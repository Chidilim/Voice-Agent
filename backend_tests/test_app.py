import asyncio
import hashlib
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.agent import INSTRUCTIONS, TOOL_PARAMETERS
from backend.app import create_app
from backend.transcripts import TranscriptStore, event
from conftest import FakeProvider


def client_for(tmp_path, stock_path, **kwargs):
    app = create_app(tmp_path, inventory_path=stock_path, api_key='PRIVATE_KEY', **kwargs)
    client = TestClient(app, base_url='http://127.0.0.1')
    login = client.post('/api/auth/login', json={'userId': 'driver001', 'password': 'driver123'})
    assert login.status_code == 200
    client.headers['X-Warehouse-Login'] = login.json()['loginId']
    return client, app


def test_inventory_validation_freshness_and_read_only(tmp_path, stock_path):
    client, app = client_for(tmp_path, stock_path)
    with client:
        assert client.get('/api/health').json()['backend'] == 'python'
        assert len(client.post('/api/inventory/query', json={'fruit': 'all'}).json()['items']) == 3
        for args in [{'fruit': 'orange'}, {'fruit': 'apples', 'quantity': 4}, {}]:
            assert client.post('/api/inventory/query', json=args).status_code == 400
        assert client.post('/api/inventory/update', json={'fruit': 'apples'}).status_code == 404
        with app.state.database.connect() as db:
            db.execute("UPDATE inventory SET quantity=8 WHERE fruit='apples'")
        assert client.post('/api/inventory/query', json={'fruit': 'apples'}).json()['items'][0]['quantity'] == 8
        with app.state.database.connect() as db:
            db.execute('DROP TABLE finances')
            db.execute('DROP TABLE inventory')
        assert client.post('/api/inventory/query', json={'fruit': 'apples'}).status_code == 503


def test_session_snapshot_no_credentials_and_browser_cannot_forge_tools(tmp_path, stock_path):
    provider = FakeProvider()
    client, app = client_for(tmp_path, stock_path, provider=provider)
    with client:
        response = client.post('/api/sessions')
        assert response.status_code == 200 and set(response.json()) == {'id'}
        session_id = response.json()['id']
        path = app.state.store.path(session_id)
        entries = [json.loads(line) for line in path.read_text().splitlines()]
        config = entries[1]['config']
        assert config['prompt'] == INSTRUCTIONS
        assert config['promptSha256'] == hashlib.sha256(INSTRUCTIONS.encode()).hexdigest()
        assert config['tools'][0]['parameters'] == TOOL_PARAMETERS
        assert 'PRIVATE_KEY' not in path.read_text()
        assert provider.config is None  # No paid call until an audio offer exists.
        metric = event('metric', name='connection_ms', value=35)
        for _ in range(2):
            assert client.post(f'/api/sessions/{session_id}/events', json={'events': [metric]}).status_code == 200
        assert path.read_text().count(metric['id']) == 1
        assert client.post(f'/api/sessions/{session_id}/events', json={'events': [event('tool_call', arguments={'fruit': 'apples'})]}).status_code == 400
        assert client.post(f'/api/sessions/{session_id}/events', json={'events': [{**metric, 'apiKey': 'nope'}]}).status_code == 400


def test_local_origin_and_size_checks_include_websockets(tmp_path, stock_path):
    client, _ = client_for(tmp_path, stock_path)
    with client:
        assert client.get('/api/health', headers={'Host': 'evil.example'}).status_code == 403
        assert client.post('/api/sessions', headers={'Host': '127.0.0.1', 'Origin': 'https://evil.example'}).status_code == 403
        assert client.post('/api/sessions', content='x' * (256 * 1024 + 1)).status_code == 413
        session_id = client.post('/api/sessions').json()['id']
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f'ws://127.0.0.1/api/sessions/{session_id}/live', headers={'Host': '127.0.0.1', 'Origin': 'https://evil.example'}):
                pass


def test_audio_only_offer_sideband_and_cleanup(tmp_path, stock_path):
    provider = FakeProvider()
    client, app = client_for(tmp_path, stock_path, provider=provider)
    with client:
        session_id = client.post('/api/sessions').json()['id']
        with client.websocket_connect(f'ws://127.0.0.1/api/sessions/{session_id}/live', headers={'Host': '127.0.0.1', 'Origin': 'http://127.0.0.1'}) as ws:
            ws.send_json({'type': 'offer', 'sdp': 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n'})
            assert ws.receive_json()['type'] == 'answer'
            assert provider.config['instructions'] == INSTRUCTIONS
            assert provider.config['tools'][0]['name'] == 'get_inventory'
            ws.send_json({'type': 'end'})
            assert ws.receive_json()['type'] == 'ended'
        assert provider.hungup == ['rtc_test']
        assert not app.state.sessions
        assert json.loads(app.state.store.path(session_id).read_text().splitlines()[-1])['state'] == 'ended'


def test_rejects_browser_agent_data_channel(tmp_path, stock_path):
    provider = FakeProvider()
    client, _ = client_for(tmp_path, stock_path, provider=provider)
    with client:
        session_id = client.post('/api/sessions').json()['id']
        with client.websocket_connect(f'ws://127.0.0.1/api/sessions/{session_id}/live', headers={'Host': '127.0.0.1', 'Origin': 'http://127.0.0.1'}) as ws:
            ws.send_json({'type': 'offer', 'sdp': 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n'})
            assert ws.receive_json()['type'] == 'error'
            assert ws.receive_json()['type'] == 'ended'
        assert provider.config is None


def test_missing_key_and_provider_failure_are_actionable(tmp_path, stock_path):
    with TestClient(create_app(tmp_path, inventory_path=stock_path), base_url='http://127.0.0.1') as client:
        client.headers['X-Warehouse-Login'] = client.post('/api/auth/login', json={'userId': 'driver001', 'password': 'driver123'}).json()['loginId']
        assert client.post('/api/sessions').status_code == 503
    class BrokenProvider(FakeProvider):
        async def attach(self, call_id):
            raise ConnectionError('SECRET_INTERNAL_DETAIL')
    provider = BrokenProvider()
    client, _ = client_for(tmp_path, stock_path, provider=provider)
    with client:
        session_id = client.post('/api/sessions').json()['id']
        with client.websocket_connect(f'ws://127.0.0.1/api/sessions/{session_id}/live', headers={'Host': '127.0.0.1', 'Origin': 'http://127.0.0.1'}) as ws:
            ws.send_json({'type': 'offer', 'sdp': 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n'})
            error = ws.receive_json()
            assert error['type'] == 'error' and 'SECRET' not in error['message']
            assert ws.receive_json()['type'] == 'ended'
        assert provider.hungup == ['rtc_test']
        log = (tmp_path / 'runtime' / 'transcripts' / f'{session_id}.jsonl').read_text()
        assert 'provider_attach: ConnectionError' in log
        assert 'SECRET_INTERNAL_DETAIL' not in log


async def test_transcript_append_serializes_and_deduplicates_after_restart(tmp_path):
    store = TranscriptStore(tmp_path)
    session_id = await store.create({'model': 'test'})
    item = event('metric', name='lookup_ms', value=2)
    await asyncio.gather(*(store.append(session_id, [item]) for _ in range(10)))
    restarted = TranscriptStore(tmp_path)
    await restarted.append(session_id, [item])
    assert store.path(session_id).read_text().count(item['id']) == 1
    assert store.path(session_id).stat().st_mode & 0o777 == 0o600
    assert not await store.exists('../bad')
