import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import create_app
from backend.database import AccessDenied, AuthenticationError, Database
from backend.movements import MovementService, MovementConflict, MovementUpdates
from backend.agent import evaluation_config
from backend.realtime import VoiceSession
from backend.transcripts import TranscriptStore
from conftest import FakeProvider


@pytest.fixture
def setup(tmp_path, stock_path):
    db = Database(tmp_path / 'db.sqlite3', stock_path)
    service = MovementService(db)
    driver_token, driver = db.login('driver001', 'driver123')
    manager_token, manager = db.login('manager001', 'manager123')
    sid = str(uuid4())
    db.own_voice(sid, driver)
    return db, service, driver, manager, sid, driver_token, manager_token


def submit(setup, quantity=10, kind='pickup', fruit='apples', item=None):
    db, service, driver, _, sid, *_ = setup
    return service.submit(driver, sid, item or str(uuid4()), {'kind': kind, 'fruit': fruit, 'quantity': quantity})['request']


def stock(db, identity, fruit='apples'):
    return db.query(identity, 'get_inventory', {'fruit': fruit})['items'][0]['quantity']


def test_submission_does_not_change_stock_and_approval_updates_once(setup):
    db, service, driver, manager, *_ = setup
    row = submit(setup)
    assert row['status'] == 'pending' and stock(db, driver) == 120
    assert service.list_requests(manager)['requests'][0]['driverId'] == 'driver001'
    result = service.decide(manager, row['id'], {'decision': 'approve'})
    assert result['stockChanged'] and result['request']['stockBefore'] == 120 and result['request']['stockAfter'] == 110
    assert stock(db, driver) == 110
    assert service.decide(manager, row['id'], {'decision': 'approve'})['replayed']
    assert stock(db, driver) == 110
    with pytest.raises(MovementConflict): service.decide(manager, row['id'], {'decision': 'reject'})
    dropoff = submit(setup, quantity=7, kind='dropoff')
    service.decide(manager, dropoff['id'], {'decision': 'approve'})
    assert stock(db, driver) == 117
    with db.connect() as conn:
        events = conn.execute('SELECT action,actor_id,stock_before,stock_after FROM movement_events WHERE request_id=? ORDER BY sequence', (row['id'],)).fetchall()
        assert [tuple(event) for event in events] == [('submitted', 'driver001', None, None), ('approved', 'manager001', 120, 110)]
    assert db.query(manager, 'get_profit_margins', {'fruit': 'apples'})['items'][0]['marginPercent'] == 20


def test_shortage_stays_pending_for_manager_rejection(setup):
    db, service, driver, manager, *_ = setup
    row = submit(setup, quantity=121)
    assert row['insufficientStock'] and row['availableStock'] == 120
    with pytest.raises(MovementConflict, match='Insufficient stock'):
        service.decide(manager, row['id'], {'decision': 'approve'})
    assert service.list_requests(driver)['requests'][0]['status'] == 'pending'
    assert stock(db, driver) == 120
    result = service.decide(manager, row['id'], {'decision': 'reject'})
    assert result['request']['status'] == 'rejected' and 'Insufficient stock' in result['request']['reason']
    assert stock(db, driver) == 120


def test_stock_rechecked_when_two_pickups_compete(setup):
    db, service, driver, manager, *_ = setup
    rows = [submit(setup, quantity=80), submit(setup, quantity=80)]
    assert all(not row['insufficientStock'] for row in rows)
    def approve(row):
        try: return service.decide(manager, row['id'], {'decision': 'approve'})['request']['status']
        except MovementConflict: return 'blocked'
    with ThreadPoolExecutor(max_workers=2) as pool: outcomes = list(pool.map(approve, rows))
    assert sorted(outcomes) == ['approved', 'blocked']
    assert stock(db, driver) == 40
    assert sum(row['status'] == 'pending' and row['insufficientStock'] for row in service.list_requests(manager)['requests']) == 1


def test_duplicate_approvals_and_submissions_are_idempotent(setup):
    db, service, driver, manager, sid, *_ = setup
    args = {'kind': 'dropoff', 'fruit': 'apples', 'quantity': 10}
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = list(pool.map(lambda _: service.submit(driver, sid, 'one-question', args), range(2)))
    assert requests[0]['request']['id'] == requests[1]['request']['id']
    with pytest.raises(MovementConflict): service.submit(driver, sid, 'one-question', {**args, 'quantity': 20})
    request_id = requests[0]['request']['id']
    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(lambda _: service.decide(manager, request_id, {'decision': 'approve'}), range(2)))
    assert sum(result['stockChanged'] for result in decisions) == 1
    assert stock(db, driver) == 130


def test_decision_and_stock_rollback_together_on_audit_failure(setup):
    db, service, driver, manager, *_ = setup
    row = submit(setup)
    with db.connect() as conn:
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON movement_events WHEN NEW.action='approved' BEGIN SELECT RAISE(ABORT,'audit failure'); END")
    with pytest.raises(Exception, match='audit failure'): service.decide(manager, row['id'], {'decision': 'approve'})
    assert stock(db, driver) == 120
    assert service.list_requests(manager)['requests'][0]['status'] == 'pending'


@pytest.mark.parametrize('arguments', [
    {'kind': 'pickup', 'fruit': 'apples', 'quantity': 0}, {'kind': 'pickup', 'fruit': 'apples', 'quantity': -1},
    {'kind': 'pickup', 'fruit': 'apples', 'quantity': True}, {'kind': 'dropoff', 'fruit': 'apples', 'quantity': 1.5},
    {'kind': 'pickup', 'fruit': 'kiwi', 'quantity': 3}, {'kind': 'reserve', 'fruit': 'apples', 'quantity': 3},
    {'kind': 'pickup', 'fruit': 'apples', 'quantity': 3, 'role': 'manager'},
])
def test_invalid_reports_cannot_create_requests(setup, arguments):
    db, service, driver, _, sid, *_ = setup
    with pytest.raises(ValueError): service.submit(driver, sid, 'item', arguments)
    assert service.list_requests(driver)['requests'] == []
    assert stock(db, driver) == 120


def test_ownership_roles_revocation_and_cancellation(setup):
    db, service, driver, manager, sid, _, manager_token = setup
    row = submit(setup)
    with pytest.raises(AccessDenied): service.decide(driver, row['id'], {'decision': 'approve'})
    with pytest.raises(AccessDenied): service.decide(driver, row['id'], {'decision': 'reject'})
    with pytest.raises(AccessDenied): service.submit(manager, sid, 'other', {'kind': 'dropoff', 'fruit': 'apples', 'quantity': 10})
    with db.connect() as conn:
        conn.execute('INSERT INTO users(user_id,password_hash,role) VALUES (?,?,?)', ('driver002', db.hasher.hash('test'), 'driver'))
    _, other = db.login('driver002', 'test')
    assert service.list_requests(other)['requests'] == []
    with pytest.raises(AccessDenied): service.cancel(other, row['id'])
    with pytest.raises(AccessDenied): service.submit(other, sid, 'other', {'kind': 'pickup', 'fruit': 'apples', 'quantity': 10})
    assert service.cancel(driver, row['id'])['request']['status'] == 'cancelled'
    with pytest.raises(MovementConflict): service.decide(manager, row['id'], {'decision': 'approve'})
    assert stock(db, driver) == 120
    row = submit(setup)
    db.logout(manager_token)
    with pytest.raises(AuthenticationError): service.decide(manager, row['id'], {'decision': 'approve'})
    db.end_voice(sid)
    with pytest.raises(AccessDenied): submit(setup)


def test_new_dropoff_can_make_pending_pickup_approvable(setup):
    db, service, driver, manager, *_ = setup
    pickup = submit(setup, quantity=130)
    dropoff = submit(setup, quantity=10, kind='dropoff')
    service.decide(manager, dropoff['id'], {'decision': 'approve'})
    row = next(row for row in service.list_requests(manager)['requests'] if row['id'] == pickup['id'])
    assert not row['insufficientStock']
    service.decide(manager, pickup['id'], {'decision': 'approve'})
    assert stock(db, driver) == 0


def login(client, role):
    identity = client.post('/api/auth/login', json={'userId': role+'001', 'password': role+'123'}).json()
    client.headers['X-Warehouse-Login'] = identity['loginId']
    return identity


def receive_snapshot(ws):
    for _ in range(5):
        value = ws.receive_json()
        if value['type'] != 'heartbeat': return value
    raise AssertionError('Expected live snapshot')


def test_live_manager_approval_updates_driver_and_stock(tmp_path, stock_path):
    app = create_app(tmp_path, api_key='test', inventory_path=stock_path)
    with TestClient(app, base_url='http://127.0.0.1') as driver_client:
        manager_client = TestClient(app, base_url='http://127.0.0.1')
        manager_client.portal = driver_client.portal
        d = login(driver_client, 'driver'); m = login(manager_client, 'manager')
        driver = app.state.database.authenticate(driver_client.cookies.get('warehouse_session'))
        sid = driver_client.post('/api/sessions').json()['id']
        row = app.state.movements.submit(driver, sid, 'q1', {'kind': 'pickup', 'fruit': 'apples', 'quantity': 15})['request']
        headers = {'Origin': 'http://127.0.0.1'}
        with driver_client.websocket_connect(f"ws://127.0.0.1/api/movements/live?login_id={d['loginId']}", headers=headers) as dw, manager_client.websocket_connect(f"ws://127.0.0.1/api/movements/live?login_id={m['loginId']}", headers=headers) as mw:
            assert receive_snapshot(dw)['requests'][0]['status'] == 'pending'
            assert receive_snapshot(mw)['requests'][0]['driverId'] == 'driver001'
            assert driver_client.post(f"/api/movements/{row['id']}/decision", json={'decision': 'approve'}).status_code == 403
            response = manager_client.post(f"/api/movements/{row['id']}/decision", json={'decision': 'approve'})
            assert response.status_code == 200
            assert receive_snapshot(mw)['requests'][0]['status'] == 'approved'
            snapshot = receive_snapshot(dw)
            assert snapshot['requests'][0]['status'] == 'approved'
            assert snapshot['inventory']['items'][0]['quantity'] == 105
            assert 'marginPercent' not in json.dumps(snapshot)
        assert manager_client.post('/api/movements', json={'kind': 'dropoff', 'fruit': 'apples', 'quantity': 999}).status_code == 404  # no direct submission endpoint
        assert manager_client.post(f"/api/movements/{row['id']}/decision", json={'decision': 'approve', 'role': 'manager'}).status_code == 400


def test_live_feed_rejects_foreign_origin_and_stale_login(tmp_path, stock_path):
    app = create_app(tmp_path, inventory_path=stock_path)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        identity = login(client, 'driver')
        for origin, login_id in [('https://evil.example', identity['loginId']), ('http://127.0.0.1', 'another-login')]:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(f'ws://127.0.0.1/api/movements/live?login_id={login_id}', headers={'Origin': origin}): pass


async def test_voice_submission_and_spoken_approval_cannot_change_stock(tmp_path, stock_path):
    db = Database(tmp_path / 'db.sqlite3', stock_path)
    service, updates = MovementService(db), MovementUpdates()
    _, driver = db.login('driver001', 'driver123')
    store = TranscriptStore(tmp_path / 'logs')
    sid = await store.create(evaluation_config('test'), {'userId': driver.user_id, 'role': driver.role})
    db.own_voice(sid, driver)
    provider, emitted = FakeProvider(), []
    async def emit(value): emitted.append(value)
    session = VoiceSession(sid, 'test', stock_path, store, provider, emit, identity=driver, database=db, movement_service=service, movement_updates=updates)
    await session.connect('v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n')
    await session.message('q1', 'user', 'Yes, submit a pickup of 10 apples.', 'final')
    async def call(name, call_id, arguments):
        await session.handle({'type': 'response.done', 'response': {'id': call_id, 'status': 'completed', 'output': [
            {'type': 'function_call', 'id': call_id, 'call_id': call_id, 'name': name, 'arguments': json.dumps(arguments)}]}})
        await asyncio.gather(*list(session.tasks))
    await call('submit_stock_movement', 'c1', {'kind': 'pickup', 'fruit': 'apples', 'quantity': 10})
    await call('submit_stock_movement', 'c2', {'kind': 'pickup', 'fruit': 'apples', 'quantity': 10})
    assert len(service.list_requests(driver)['requests']) == 1
    assert stock(db, driver) == 120
    await call('approve_stock_movement', 'c3', {'requestId': service.list_requests(driver)['requests'][0]['id'], 'role': 'manager'})
    assert stock(db, driver) == 120
    await session.correct('q1', 'Actually a pickup of 20 apples.', 'corrected')
    assert service.list_requests(driver)['requests'][0]['quantity'] == 10  # text edits do not mutate reports
    logs = [json.loads(line) for line in store.path(sid).read_text().splitlines()]
    results = [row for row in logs if row['type'] == 'tool_result']
    assert results[0]['result']['request']['status'] == 'pending'
    assert results[1]['result']['replayed']
    assert results[2]['status'] == 'error'
    await session.close()


def test_zero_stock_pickup_and_restart_preserve_requests(setup, stock_path):
    db, service, driver, manager, *_ = setup
    with db.connect() as conn: conn.execute("UPDATE inventory SET quantity=0 WHERE fruit='durians'")
    row = submit(setup, quantity=1, fruit='durians')
    assert row['insufficientStock']
    restarted = MovementService(Database(db.path, stock_path))
    assert restarted.list_requests(manager)['requests'][0]['id'] == row['id']
    with pytest.raises(MovementConflict): restarted.decide(manager, row['id'], {'decision': 'approve'})
    assert stock(db, driver, 'durians') == 0


def test_movement_feed_clears_on_logout(tmp_path, stock_path):
    app = create_app(tmp_path, inventory_path=stock_path)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        identity = login(client, 'manager')
        with client.websocket_connect(f"ws://127.0.0.1/api/movements/live?login_id={identity['loginId']}", headers={'Origin': 'http://127.0.0.1'}) as ws:
            assert receive_snapshot(ws)['type'] == 'movements'
            client.post('/api/auth/logout')
            assert receive_snapshot(ws)['type'] == 'auth_expired'


async def test_committed_submission_is_logged_even_when_result_delivery_fails(tmp_path, stock_path):
    db = Database(tmp_path / 'db.sqlite3', stock_path)
    service = MovementService(db)
    _, driver = db.login('driver001', 'driver123')
    store = TranscriptStore(tmp_path / 'logs')
    sid = await store.create(evaluation_config('test'), {'userId': driver.user_id, 'role': driver.role})
    db.own_voice(sid, driver)
    provider = FakeProvider()
    async def emit(_): pass
    session = VoiceSession(sid, 'test', stock_path, store, provider, emit, identity=driver, database=db, movement_service=service)
    await session.connect('v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n')
    await session.message('q1', 'user', 'Yes, submit 5 apples for drop-off.', 'final')
    original_send = provider.socket.send
    async def broken(raw):
        if json.loads(raw)['type'] == 'conversation.item.create': raise ConnectionError('lost delivery')
        await original_send(raw)
    provider.socket.send = broken
    await session.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed', 'output': [
        {'type': 'function_call', 'id': 'i1', 'call_id': 'c1', 'name': 'submit_stock_movement', 'arguments': '{"kind":"dropoff","fruit":"apples","quantity":5}'}]}})
    await asyncio.gather(*list(session.tasks))
    row = service.list_requests(driver)['requests'][0]
    assert row['status'] == 'pending' and stock(db, driver) == 120
    results = [json.loads(line) for line in store.path(sid).read_text().splitlines() if '"type": "tool_result"' in line]
    assert results[0]['status'] == 'success' and results[0]['delivery'] == 'unknown'
    assert results[0]['result']['request']['id'] == row['id']
    await session.close()


async def test_manager_decisions_are_announced_to_the_drivers_live_session(tmp_path, stock_path):
    db = Database(tmp_path / 'db.sqlite3', stock_path)
    service = MovementService(db)
    _, driver = db.login('driver001', 'driver123')
    _, manager = db.login('manager001', 'manager123')
    store = TranscriptStore(tmp_path / 'logs')
    sid = await store.create(evaluation_config('test'), {'userId': driver.user_id, 'role': driver.role})
    db.own_voice(sid, driver)
    provider = FakeProvider()
    async def emit(value): pass
    session = VoiceSession(sid, 'test', stock_path, store, provider, emit, identity=driver, database=db, movement_service=service)
    await session.connect('v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n')
    approve = service.submit(driver, sid, 'q1', {'kind': 'pickup', 'fruit': 'apples', 'quantity': 5})['request']
    reject = service.submit(driver, sid, 'q2', {'kind': 'pickup', 'fruit': 'durians', 'quantity': 999})['request']
    session.notify_decision(service.decide(manager, approve['id'], {'decision': 'approve'})['request'])
    session.notify_decision(service.decide(manager, reject['id'], {'decision': 'reject'})['request'])
    session.notify_decision({**approve, 'driverId': 'someone-else', 'status': 'approved'})  # not this driver
    session.notify_decision(approve)  # still pending: nothing to announce
    await asyncio.gather(*list(session.tasks))
    notes = [x['item']['content'][0]['text'] for x in provider.socket.sent
             if x['type'] == 'conversation.item.create' and x['item'].get('role') == 'system']
    assert len(notes) == 2
    assert 'pickup request for 5 apples was APPROVED' in notes[0] and 'from 120 to 115' in notes[0]
    assert 'durians was REJECTED' in notes[1] and 'Insufficient stock' in notes[1] and 'not changed' in notes[1]
    assert len([x for x in provider.socket.sent if x['type'] == 'response.create']) == 2
    logged = [json.loads(line) for line in store.path(sid).read_text().splitlines()]
    updates = [x['update'] for x in logged if x['type'] == 'movement_update']
    assert [(u['fruit'], u['status']) for u in updates] == [('apples', 'approved'), ('durians', 'rejected')]
    assert all(x['identity']['role'] == 'driver' for x in logged if x['type'] == 'movement_update')
    await session.close()
