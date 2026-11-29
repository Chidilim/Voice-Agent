"""Local identity and read-only business data. Never trust a client-supplied role."""
import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError

from .inventory import InventoryFile, InventoryQuery, now

COOKIE = 'warehouse_session'
TTL = 8 * 60 * 60


class AuthenticationError(Exception):
    pass


class AccessDenied(Exception):
    pass


@dataclass(frozen=True)
class Identity:
    login_id: str
    user_id: str
    role: str
    expires_at: float

    def public(self):
        # login_id is a change detector, never an authentication credential.
        return {'userId': self.user_id, 'role': self.role, 'loginId': self.login_id, 'expiresAt': self.expires_at}


class Database:
    def __init__(self, path: Path, inventory_path: Path, clock=time.time):
        self.path, self.clock = path, clock
        self.hasher = PasswordHasher(type=Type.ID)
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Reserve with restrictive permissions before SQLite opens the file.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('driver','manager')), enabled INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS inventory (fruit TEXT PRIMARY KEY CHECK(fruit IN ('apples','bananas','durians')),
                    quantity INTEGER NOT NULL CHECK(quantity >= 0));
                CREATE TABLE IF NOT EXISTS finances (fruit TEXT PRIMARY KEY REFERENCES inventory(fruit),
                    margin_percent REAL CHECK(margin_percent >= 0 AND margin_percent <= 100));
                CREATE TABLE IF NOT EXISTS logins (id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
                    user_id TEXT NOT NULL REFERENCES users(user_id), role TEXT NOT NULL, expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS attempts (user_id TEXT PRIMARY KEY, failures INTEGER NOT NULL, blocked_until REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS voice_sessions (id TEXT PRIMARY KEY, login_id TEXT NOT NULL REFERENCES logins(id),
                    user_id TEXT NOT NULL, role TEXT NOT NULL, ended INTEGER NOT NULL DEFAULT 0);
                CREATE TRIGGER IF NOT EXISTS revoke_changed_users AFTER UPDATE OF role, enabled, password_hash ON users
                BEGIN UPDATE logins SET revoked=1 WHERE user_id=NEW.user_id; END;
            ''')
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM metadata WHERE key='initialized'").fetchone():
                stock = InventoryFile.model_validate(json.loads(inventory_path.read_text()))
                for item in stock.items:
                    db.execute('INSERT OR IGNORE INTO inventory VALUES (?,?)', (item.fruit, item.quantity))
                for fruit, margin in [('apples', 20), ('bananas', 25), ('durians', 30)]:
                    db.execute('INSERT OR IGNORE INTO finances VALUES (?,?)', (fruit, margin))
                for user_id, password, role in [('driver001', 'driver123', 'driver'), ('manager001', 'manager123', 'manager')]:
                    db.execute('INSERT OR IGNORE INTO users(user_id,password_hash,role) VALUES (?,?,?)', (user_id, self.hasher.hash(password), role))
                db.execute("INSERT INTO metadata VALUES ('initialized','1')")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def login(self, user_id, password):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            stamp = self.clock()
            attempt = db.execute('SELECT * FROM attempts WHERE user_id=?', (user_id,)).fetchone()
            if attempt and attempt['blocked_until'] > stamp:
                return None
            user = db.execute('SELECT * FROM users WHERE user_id=?', (user_id,)).fetchone()
            try:
                valid = self.hasher.verify(user['password_hash'] if user else self.dummy_hash, password)
            except VerificationError:
                valid = False
            if not valid or not user or not user['enabled']:
                failures = (attempt['failures'] if attempt and not attempt['blocked_until'] else 0) + 1
                db.execute('INSERT OR REPLACE INTO attempts VALUES (?,?,?)', (user_id, failures, stamp + 300 if failures >= 5 else 0))
                return None
            db.execute('DELETE FROM attempts WHERE user_id=?', (user_id,))
            token, login_id = secrets.token_urlsafe(32), str(uuid4())
            identity = Identity(login_id, user_id, user['role'], stamp + TTL)
            db.execute('INSERT INTO logins(id,token_hash,user_id,role,expires_at) VALUES (?,?,?,?,?)',
                       (login_id, hashlib.sha256(token.encode()).hexdigest(), user_id, user['role'], identity.expires_at))
            return token, identity

    def authenticate(self, token):
        if not token:
            raise AuthenticationError()
        with self.connect() as db:
            row = db.execute('SELECT * FROM logins WHERE token_hash=?', (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
            if not row:
                raise AuthenticationError()
            identity = Identity(row['id'], row['user_id'], row['role'], row['expires_at'])
            self.validate(identity, db)
            return identity

    def validate(self, identity, db=None):
        if db is None:
            with self.connect() as connection:
                return self.validate(identity, connection)
        row = db.execute('SELECT l.*, u.enabled, u.role AS current_role FROM logins l JOIN users u USING(user_id) WHERE l.id=?', (identity.login_id,)).fetchone()
        if not row or row['revoked'] or not row['enabled'] or row['expires_at'] <= self.clock() or row['current_role'] != identity.role or row['user_id'] != identity.user_id:
            raise AuthenticationError()
        return identity

    def logout(self, token):
        if token:
            with self.connect() as db:
                db.execute('UPDATE logins SET revoked=1 WHERE token_hash=?', (hashlib.sha256(token.encode()).hexdigest(),))

    def own_voice(self, session_id, identity):
        with self.connect() as db:
            self.validate(identity, db)
            db.execute('INSERT INTO voice_sessions(id,login_id,user_id,role) VALUES (?,?,?,?)', (session_id, identity.login_id, identity.user_id, identity.role))

    def check_voice(self, session_id, identity, active=False):
        with self.connect() as db:
            self.validate(identity, db)
            row = db.execute('SELECT * FROM voice_sessions WHERE id=? AND login_id=?', (session_id, identity.login_id)).fetchone()
            if not row or (active and row['ended']):
                raise AccessDenied()

    def end_voice(self, session_id):
        with self.connect() as db:
            db.execute('UPDATE voice_sessions SET ended=1 WHERE id=?', (session_id,))

    def query(self, identity, tool, arguments):
        with self.connect() as db:
            # Authorization before any financial-table read, including forged calls.
            self.validate(identity, db)
            if tool == 'get_profit_margins' and identity.role != 'manager':
                raise AccessDenied()
            if tool not in ('get_inventory', 'get_profit_margins'):
                raise AccessDenied()
            query = InventoryQuery.model_validate(arguments)
            fruits = ['apples', 'bananas', 'durians'] if query.fruit == 'all' else [query.fruit]
            items = []
            for fruit in fruits:
                if tool == 'get_inventory':
                    row = db.execute('SELECT quantity FROM inventory WHERE fruit=?', (fruit,)).fetchone()
                    if not row or type(row['quantity']) is not int or row['quantity'] < 0:
                        raise ValueError('Inventory unavailable')
                    items.append({'fruit': fruit, 'quantity': row['quantity']})
                else:
                    row = db.execute('SELECT margin_percent FROM finances WHERE fruit=?', (fruit,)).fetchone()
                    if not row or row['margin_percent'] is None:
                        raise ValueError('Margin unavailable')
                    items.append({'fruit': fruit, 'marginPercent': row['margin_percent']})
            result = {'company': 'FrUIT DISTRUBITION', 'demo': True, 'items': items, 'checkedAt': now()}
            if tool == 'get_inventory':
                result['unit'] = 'individual fruits'
            return result
