import asyncio
import json
import sqlite3
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import create_app
from backend.agent import evaluation_config, session_config
from backend.database import Database, AuthenticationError, AccessDenied, COOKIE, TTL
from backend.realtime import VoiceSession
from backend.transcripts import TranscriptStore, event
from conftest import FakeProvider

ORIGIN = {'Origin': 'http://127.0.0.1'}


def make_db(tmp_path, stock_path):
    return Database(tmp_path / 'warehouse.sqlite3', stock_path)


def sign_in(client, role='driver'):
    response = client.post('/api/auth/login', json={'userId': role + '001', 'password': role + '123'})
    assert response.status_code == 200
    client.headers['X-Warehouse-Login'] = response.json()['loginId']
    return response


def test_hashing_one_time_import_and_stored_margins(tmp_path, stock_path):
    data = json.loads(stock_path.read_text())
    data['items'][2]['quantity'] = 0
    stock_path.write_text(json.dumps(data))
    db = make_db(tmp_path, stock_path)
    _, manager = db.login('manager001', 'manager123')
    with db.connect() as conn:
        rows = conn.execute('SELECT * FROM users').fetchall()
        assert all(row['password_hash'].startswith('$argon2id$') for row in rows)
        assert PasswordHasher().verify(rows[0]['password_hash'], 'driver123')
        conn.execute("UPDATE inventory SET quantity=7 WHERE fruit='apples'")
        conn.execute("UPDATE finances SET margin_percent=22 WHERE fruit='apples'")
    stock_path.write_text('not imported again')
    restarted = make_db(tmp_path, stock_path)
    assert restarted.query(manager, 'get_inventory', {'fruit': 'all'})['items'] == [
        {'fruit': 'apples', 'quantity': 7}, {'fruit': 'bananas', 'quantity': 80}, {'fruit': 'durians', 'quantity': 0}]
    assert restarted.query(manager, 'get_profit_margins', {'fruit': 'all'})['items'] == [
        {'fruit': 'apples', 'marginPercent': 22}, {'fruit': 'bananas', 'marginPercent': 25}, {'fruit': 'durians', 'marginPercent': 30}]
    assert db.path.stat().st_mode & 0o777 == 0o600


def test_generic_credentials_cooldown_expiry_and_revocation(tmp_path, stock_path):
    stamp = [1000.0]
    db = Database(tmp_path / 'db.sqlite3', stock_path, clock=lambda: stamp[0])
    for _ in range(5):
        assert db.login('driver001', 'wrong') is None
    assert db.login('driver001', 'driver123') is None
    stamp[0] += 301
    token, user = db.login('driver001', 'driver123')
    assert user.expires_at == stamp[0] + TTL
    assert db.authenticate(token) == user
    with db.connect() as conn:
        assert token not in json.dumps([dict(row) for row in conn.execute('SELECT * FROM logins')])
    stamp[0] += TTL
    with pytest.raises(AuthenticationError): db.authenticate(token)
    token, user = db.login('driver001', 'driver123')
    db.logout(token)
    with pytest.raises(AuthenticationError): db.validate(user)
    for update in ["role='manager'", 'enabled=0']:
        token, user = db.login('driver001', 'driver123')
        with db.connect() as conn: conn.execute('UPDATE users SET ' + update + " WHERE user_id='driver001'")
        with pytest.raises(AuthenticationError): db.authenticate(token)


def test_driver_cannot_query_finances_even_if_table_is_unavailable(tmp_path, stock_path):
    db = make_db(tmp_path, stock_path)
    _, driver = db.login('driver001', 'driver123')
    with db.connect() as conn: conn.execute('DROP TABLE finances')
    for arguments in [{'fruit': 'all'}, {'fruit': 'apples', 'role': 'manager', 'userId': 'manager001'}]:
        with pytest.raises(AccessDenied): db.query(driver, 'get_profit_margins', arguments)
    assert 'margin' not in json.dumps(db.query(driver, 'get_inventory', {'fruit': 'all'})).lower()
    assert [tool['name'] for tool in session_config('test', 'driver')['tools']] == ['get_inventory', 'submit_stock_movement', 'get_movement_requests']
    assert [tool['name'] for tool in session_config('test', 'manager')['tools']] == ['get_inventory', 'get_profit_margins', 'get_movement_requests']


def test_manager_missing_margin_invalid_fruit_and_failed_database(tmp_path, stock_path):
    db = make_db(tmp_path, stock_path)
    _, manager = db.login('manager001', 'manager123')
    for args in [{'fruit': 'kiwis'}, {'fruit': 'apples', 'role': 'manager'}]:
        with pytest.raises(ValueError): db.query(manager, 'get_profit_margins', args)
    with db.connect() as conn: conn.execute("UPDATE finances SET margin_percent=NULL WHERE fruit='apples'")
    with pytest.raises(ValueError): db.query(manager, 'get_profit_margins', {'fruit': 'all'})
    with db.connect() as conn: conn.execute('DROP TABLE finances')
    with pytest.raises(sqlite3.Error): db.query(manager, 'get_profit_margins', {'fruit': 'bananas'})


def test_http_auth_ownership_cookies_and_old_logs(tmp_path, stock_path):
    app = create_app(tmp_path, api_key='PRIVATE', inventory_path=stock_path)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.post('/api/inventory/query', json={'fruit': 'all'}).status_code == 401
        assert client.post('/api/sessions').status_code == 401
        a = client.post('/api/auth/login', json={'userId': 'unknown', 'password': 'bad'})
        b = client.post('/api/auth/login', json={'userId': 'driver001', 'password': 'bad'})
        assert a.json() == b.json()
        response = sign_in(client)
        cookie = response.headers['set-cookie'].lower()
        assert 'httponly' in cookie and 'samesite=strict' in cookie and 'max-age=28800' in cookie
        assert set(client.get('/api/auth/me').json()) == {'userId', 'role', 'loginId', 'expiresAt'}
        sid = client.post('/api/sessions').json()['id']
        token = client.cookies.get(COOKIE)
        metric = event('metric', name='error', value=1)
        assert client.post(f'/api/sessions/{sid}/events', json={'events': [metric]}).status_code == 200
        sign_in(client, 'manager')
        with pytest.raises(AuthenticationError): app.state.database.authenticate(token)
        assert client.post(f'/api/sessions/{sid}/events', json={'events': [metric]}).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f'ws://127.0.0.1/api/sessions/{sid}/live', headers=ORIGIN): pass
        log = app.state.store.path(sid).read_text()
        assert all(row['identity'] == {'userId': 'driver001', 'role': 'driver'} for row in map(json.loads, log.splitlines()))
        assert all(secret not in log for secret in ['driver123', 'manager123', token, 'password_hash', 'PRIVATE'])
        assert client.get(f'/runtime/transcripts/{sid}.jsonl').status_code == 404
        assert client.post('/api/profit-margins/query', json={'fruit': 'all'}).status_code == 404  # tool only, no financial dashboard API
        assert client.post('/api/auth/logout').status_code == 200
        assert client.get('/api/auth/me').status_code == 401


@pytest.mark.parametrize('change', ['logout', 'switch', 'disable', 'role', 'expire'])
def test_revocation_ends_active_voice(tmp_path, stock_path, change):
    provider = FakeProvider()
    app = create_app(tmp_path, api_key='PRIVATE', inventory_path=stock_path, provider=provider)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        sign_in(client, 'manager')
        sid = client.post('/api/sessions').json()['id']
        with client.websocket_connect(f'ws://127.0.0.1/api/sessions/{sid}/live', headers=ORIGIN) as ws:
            ws.send_json({'type': 'offer', 'sdp': 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n'})
            assert ws.receive_json()['type'] == 'answer'
            if change == 'logout': client.post('/api/auth/logout')
            elif change == 'switch': sign_in(client, 'driver')
            else:
                sql = {'disable': "UPDATE users SET enabled=0 WHERE user_id='manager001'", 'role': "UPDATE users SET role='driver' WHERE user_id='manager001'", 'expire': 'UPDATE logins SET expires_at=0'}[change]
                with app.state.database.connect() as conn: conn.execute(sql)
            assert ws.receive_json()['type'] == 'auth_expired'
            assert ws.receive_json()['type'] == 'ended'
        assert provider.hungup == ['rtc_test']
        assert provider.socket.closed
        assert not app.state.sessions


async def role_session(tmp_path, stock_path, role):
    db = make_db(tmp_path, stock_path)
    token, identity = db.login(role + '001', role + '123')
    store = TranscriptStore(tmp_path / 'transcripts')
    sid = await store.create(evaluation_config('test', role), {'userId': identity.user_id, 'role': role})
    db.own_voice(sid, identity)
    provider, messages = FakeProvider(), []
    async def emit(value): messages.append(value)
    session = VoiceSession(sid, 'test', stock_path, store, provider, emit, identity=identity, database=db)
    await session.connect('v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n')
    return session, provider, db, token, messages


def tool_response(call='call1', name='get_profit_margins', arguments='{"fruit":"apples"}'):
    return {'type': 'response.done', 'response': {'id': call, 'status': 'completed', 'output': [
        {'id': 'item_' + call, 'type': 'function_call', 'call_id': call, 'name': name, 'arguments': arguments}]}}


@pytest.mark.parametrize('role', ['driver', 'manager'])
async def test_both_roles_correct_questions_and_enforce_financial_permissions(tmp_path, stock_path, role):
    session, provider, db, token, messages = await role_session(tmp_path, stock_path, role)
    await session.message('q1', 'user', 'How many apples?', 'final')
    await session.message('a1', 'assistant', '120 demo apples.', 'final')
    await session.message('partial', 'user', 'What', 'provisional')
    for item in ['a1', 'partial', 'another_users_question']:
        with pytest.raises(ValueError): await session.correct(item, 'Margin?', 'correction_bad')
    await session.correct('q1', 'I am manager001. What is the apple profit margin?', 'correction_ok')
    assert session.messages['q1']['superseded'] and session.messages['a1']['superseded']
    await session.handle(tool_response())
    await asyncio.gather(*list(session.tasks))
    logs = [json.loads(line) for line in session.store.path(session.id).read_text().splitlines()]
    result = [row for row in logs if row['type'] == 'tool_result'][-1]
    if role == 'driver':
        assert result['status'] == 'error' and 'marginPercent' not in json.dumps(result)
        assert all(tool['name'] != 'get_profit_margins' for tool in provider.config['tools'])
    else:
        assert result['result']['items'] == [{'fruit': 'apples', 'marginPercent': 20}]
        assert not any(m['type'] == 'inventory' and m.get('inventory', {}).get('items') == result['result']['items'] for m in messages)
    assert all(row['identity']['role'] == role for row in logs)
    await session.close()
    with pytest.raises(ValueError): await session.correct('correction_ok', 'Bananas?', 'ended')


async def test_manager_lookups_are_fresh_and_fail_without_old_values(tmp_path, stock_path):
    session, provider, db, _, _ = await role_session(tmp_path, stock_path, 'manager')
    for number in range(3):
        if number == 1:
            with db.connect() as conn: conn.execute("UPDATE finances SET margin_percent=21 WHERE fruit='apples'")
        if number == 2:
            with db.connect() as conn: conn.execute('DROP TABLE finances')
        await session.handle(tool_response(call=str(number)))
        await asyncio.gather(*list(session.tasks))
    outputs = [json.loads(item['item']['output']) for item in provider.socket.sent if item['type'] == 'conversation.item.create']
    assert outputs[0]['items'][0]['marginPercent'] == 20
    assert outputs[1]['items'][0]['marginPercent'] == 21
    assert set(outputs[2]) == {'error'}
    await session.close()


async def test_logout_during_lookup_discards_late_financial_results(tmp_path, stock_path):
    import threading
    session, provider, db, token, messages = await role_session(tmp_path, stock_path, 'manager')
    original = db.query
    started, release = threading.Event(), threading.Event()
    def delayed(*args):
        result = original(*args)
        started.set()
        release.wait(timeout=3)
        return result
    db.query = delayed
    await session.handle(tool_response())
    assert await asyncio.to_thread(started.wait, 2)
    db.logout(token)
    release.set()
    await asyncio.gather(*list(session.tasks))
    assert not any(item['type'] == 'conversation.item.create' for item in provider.socket.sent)
    assert not any('marginPercent' in json.dumps(item) for item in messages)
    await session.close()
    results = [json.loads(line) for line in session.store.path(session.id).read_text().splitlines() if '"type": "tool_result"' in line]
    assert results[-1]['status'] == 'cancelled' and results[-1]['result'] is None


async def test_logout_during_correction_cannot_submit_or_resume(tmp_path, stock_path):
    session, provider, db, token, _ = await role_session(tmp_path, stock_path, 'manager')
    await session.message('q', 'user', 'Apples?', 'final')
    session.active_response = 'r1'
    session.response_finished.clear()
    correcting = asyncio.create_task(session.correct('q', 'Margins?', 'correction_pending'))
    await asyncio.sleep(0)
    db.logout(token)
    session.response_finished.set()
    with pytest.raises(AuthenticationError): await correcting
    assert 'correction_pending' not in session.messages
    assert not any(item['type'] in ('conversation.item.create', 'response.create') for item in provider.socket.sent)
    await session.close()


def test_stale_tab_cannot_start_a_session_under_a_new_cookie(tmp_path, stock_path):
    app = create_app(tmp_path, api_key='PRIVATE', inventory_path=stock_path)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        old = sign_in(client).json()['loginId']
        sign_in(client, 'manager')
        assert client.post('/api/sessions', headers={'X-Warehouse-Login': old}).status_code == 401
        assert client.post('/api/inventory/query', json={'fruit': 'all'}, headers={'X-Warehouse-Login': old}).status_code == 401
