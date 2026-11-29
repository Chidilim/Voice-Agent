"""Manager-approved stock movements. Every stock change and its audit event commit together."""
import asyncio
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .database import AccessDenied
from .inventory import Fruit, now


class MovementConflict(Exception):
    pass


class MovementInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    kind: Literal['pickup', 'dropoff']
    fruit: Fruit
    quantity: int = Field(gt=0, le=1_000_000_000)


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    decision: Literal['approve', 'reject']
    reason: str = Field(default='', max_length=300)


class EmptyInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


def install_schema(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS stock_movements (
            id TEXT PRIMARY KEY, driver_id TEXT NOT NULL REFERENCES users(user_id),
            source_session TEXT NOT NULL REFERENCES voice_sessions(id), source_item TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('pickup','dropoff')),
            fruit TEXT NOT NULL REFERENCES inventory(fruit),
            quantity INTEGER NOT NULL CHECK(typeof(quantity)='integer' AND quantity>0 AND quantity<=1000000000),
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected','cancelled')),
            created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT REFERENCES users(user_id),
            reason TEXT, stock_before INTEGER, stock_after INTEGER,
            UNIQUE(source_session,source_item)
        );
        CREATE INDEX IF NOT EXISTS movements_driver_status ON stock_movements(driver_id,status);
        CREATE TABLE IF NOT EXISTS movement_events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL REFERENCES stock_movements(id),
            action TEXT NOT NULL, actor_id TEXT NOT NULL REFERENCES users(user_id), actor_role TEXT NOT NULL,
            at TEXT NOT NULL, reason TEXT, stock_before INTEGER, stock_after INTEGER
        );
    ''')


class MovementService:
    def __init__(self, database):
        self.database = database
        with database.connect() as db:
            install_schema(db)

    def _row(self, db, request_id):
        row = db.execute('SELECT m.*, i.quantity AS available FROM stock_movements m JOIN inventory i ON i.fruit=m.fruit WHERE m.id=?', (request_id,)).fetchone()
        if not row:
            raise AccessDenied()
        return row

    @staticmethod
    def project(row):
        return {'id': row['id'], 'driverId': row['driver_id'], 'kind': row['kind'], 'fruit': row['fruit'],
                'quantity': row['quantity'], 'status': row['status'], 'createdAt': row['created_at'],
                'decidedAt': row['decided_at'], 'decidedBy': row['decided_by'], 'reason': row['reason'],
                'stockBefore': row['stock_before'], 'stockAfter': row['stock_after'],
                'availableStock': row['available'],
                'insufficientStock': row['status'] == 'pending' and row['kind'] == 'pickup' and row['quantity'] > row['available']}

    @staticmethod
    def audit(db, row, actor, action, reason=None, before=None, after=None):
        db.execute('INSERT INTO movement_events(request_id,action,actor_id,actor_role,at,reason,stock_before,stock_after) VALUES (?,?,?,?,?,?,?,?)',
                   (row['id'], action, actor.user_id, actor.role, now(), reason, before, after))

    def submit(self, identity, source_session, source_item, arguments):
        data = MovementInput.model_validate(arguments)
        if not source_item:
            raise MovementConflict('Repeat the pickup or drop-off details before submitting.')
        with self.database.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.database.validate(identity, db)
            if identity.role != 'driver':
                raise AccessDenied()
            owner = db.execute('SELECT * FROM voice_sessions WHERE id=? AND login_id=? AND ended=0', (source_session, identity.login_id)).fetchone()
            if not owner:
                raise AccessDenied()
            existing = db.execute('SELECT id,kind,fruit,quantity FROM stock_movements WHERE source_session=? AND source_item=?', (source_session, source_item)).fetchone()
            if existing:
                if (existing['kind'], existing['fruit'], existing['quantity']) != (data.kind, data.fruit, data.quantity):
                    raise MovementConflict('This turn already submitted a different request. Review it in the GUI; cancel it if pending before reporting a replacement.')
                return {'request': self.project(self._row(db, existing['id'])), 'replayed': True, 'stockChanged': False}
            request_id = str(uuid4())
            db.execute('INSERT INTO stock_movements(id,driver_id,source_session,source_item,kind,fruit,quantity,created_at) VALUES (?,?,?,?,?,?,?,?)',
                       (request_id, identity.user_id, source_session, source_item, data.kind, data.fruit, data.quantity, now()))
            row = self._row(db, request_id)
            self.audit(db, row, identity, 'submitted')
            return {'request': self.project(row), 'replayed': False, 'stockChanged': False,
                    'message': 'Pending manager approval. Stock has not changed.'}

    def list_requests(self, identity):
        with self.database.connect() as db:
            db.execute('BEGIN')
            self.database.validate(identity, db)
            owner = '' if identity.role == 'manager' else ' AND driver_id=?'
            args = () if identity.role == 'manager' else (identity.user_id,)
            # All pending requests plus the latest 100 decisions; no pending request is hidden.
            rows = db.execute(f'''SELECT m.*, i.quantity AS available FROM stock_movements m
                JOIN inventory i ON i.fruit=m.fruit WHERE m.id IN (
                    SELECT id FROM stock_movements WHERE status='pending' {owner}
                    UNION SELECT id FROM (SELECT id FROM stock_movements WHERE status!='pending' {owner}
                    ORDER BY decided_at DESC, id DESC LIMIT 100))
                ORDER BY CASE WHEN m.status='pending' THEN 0 ELSE 1 END, CASE WHEN m.status='pending' THEN m.created_at ELSE m.decided_at END DESC, m.id DESC''', args + args).fetchall()
            return {'company': 'FrUIT DISTRUBITION', 'demo': True, 'requests': [self.project(row) for row in rows]}

    def decide(self, identity, request_id, arguments):
        decision = Decision.model_validate(arguments)
        with self.database.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.database.validate(identity, db)
            if identity.role != 'manager':
                raise AccessDenied()
            row = self._row(db, request_id)
            target = 'approved' if decision.decision == 'approve' else 'rejected'
            if row['status'] == target:
                return {'request': self.project(row), 'replayed': True, 'stockChanged': False}
            if row['status'] != 'pending':
                raise MovementConflict('This request has already been decided or cancelled. Refresh the request list.')
            before, after = row['available'], row['available']
            reason = decision.reason.strip() or None
            if target == 'approved':
                if row['kind'] == 'pickup':
                    # The conditional write and decision share one write transaction.
                    changed = db.execute('UPDATE inventory SET quantity=quantity-? WHERE fruit=? AND quantity>=?',
                                         (row['quantity'], row['fruit'], row['quantity'])).rowcount
                    if not changed:
                        raise MovementConflict(f"Insufficient stock: {before} {row['fruit']} available; {row['quantity']} requested. Reject this request or wait for stock.")
                    after = before - row['quantity']
                else:
                    if before > 9_007_199_254_740_991 - row['quantity']:
                        raise MovementConflict('Stock total is too large to update safely.')
                    after = before + row['quantity']
                    db.execute('UPDATE inventory SET quantity=? WHERE fruit=?', (after, row['fruit']))
            else:
                reason = reason or (f"Insufficient stock: {before} available; {row['quantity']} requested." if row['kind'] == 'pickup' and before < row['quantity'] else 'Rejected by manager.')
            db.execute('UPDATE stock_movements SET status=?,decided_at=?,decided_by=?,reason=?,stock_before=?,stock_after=? WHERE id=?',
                       (target, now(), identity.user_id, reason, before, after, request_id))
            self.audit(db, row, identity, target, reason, before, after)
            return {'request': self.project(self._row(db, request_id)), 'replayed': False, 'stockChanged': target == 'approved'}

    def cancel(self, identity, request_id):
        with self.database.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.database.validate(identity, db)
            row = self._row(db, request_id)
            if identity.role != 'driver' or row['driver_id'] != identity.user_id:
                raise AccessDenied()
            if row['status'] == 'cancelled':
                return {'request': self.project(row), 'replayed': True, 'stockChanged': False}
            if row['status'] != 'pending':
                raise MovementConflict('Only pending requests can be cancelled. An approved stock change cannot be undone by editing a question.')
            reason = 'Cancelled by driver.'
            db.execute("UPDATE stock_movements SET status='cancelled',decided_at=?,decided_by=?,reason=? WHERE id=?", (now(), identity.user_id, reason, request_id))
            self.audit(db, row, identity, 'cancelled', reason)
            return {'request': self.project(self._row(db, request_id)), 'replayed': False, 'stockChanged': False}


class MovementUpdates:
    """Wake each live GUI after a commit; reconnect always sends a full fresh snapshot."""
    def __init__(self):
        self.listeners = set()

    def subscribe(self):
        queue = asyncio.Queue(maxsize=1)
        self.listeners.add(queue)
        return queue

    def publish(self):
        for queue in self.listeners:
            if queue.empty():
                queue.put_nowait(True)
