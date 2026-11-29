"""FastAPI endpoints, local access boundary, browser control channel and static GUI."""
import asyncio
import json
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic, perf_counter
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .database import Database, COOKIE, TTL, AuthenticationError, AccessDenied
from .movements import MovementService, MovementUpdates, MovementConflict, Decision
from .agent import evaluation_config
from .inventory import InventoryQuery, read_inventory
from .provider import OpenAIProvider, ProviderError
from .realtime import VoiceSession
from .transcripts import TranscriptStore, event

logger = logging.getLogger(__name__)


class Credentials(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    userId: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)


class BrowserMetric(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str
    at: str
    type: Literal['metric']
    name: Literal['connection_ms', 'response_start_ms', 'error']
    value: float = Field(ge=0, allow_inf_nan=False)
    detail: str | None = Field(default=None, max_length=300)


class MetricsBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    events: list[BrowserMetric] = Field(min_length=1, max_length=100)


def local_allowed(headers, scheme='http'):
    host = headers.get('host', '')
    try:
        hostname = urlsplit(f'http://{host}').hostname
    except ValueError:
        return False
    return hostname in ('127.0.0.1', 'localhost', '::1') and headers.get('origin', f'{scheme}://{host}') == f'{scheme}://{host}'


def create_app(root: Path, api_key='', model='gpt-realtime-2.1', provider=None, inventory_path=None, transcript_dir=None, session_factory=VoiceSession, database_path=None):
    store = TranscriptStore(transcript_dir or root / 'runtime' / 'transcripts')
    inventory_path = inventory_path or root / 'data' / 'inventory.json'
    database = Database(database_path or root / 'runtime' / 'warehouse.sqlite3', inventory_path)
    movements = MovementService(database)
    updates = MovementUpdates()
    provider = provider or OpenAIProvider(api_key)
    # IDs expire if microphone negotiation is abandoned; active sockets are single-use.
    pending = {}
    sessions = {}
    controls = {}
    last_start = 0.0

    @asynccontextmanager
    async def lifespan(_app):
        yield
        await asyncio.gather(*(session.close() for session in list(sessions.values())), return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.database = database
    app.state.movements = movements
    app.state.movement_updates = updates
    app.state.store = store
    app.state.sessions = sessions

    @app.middleware('http')
    async def local_only(request: Request, call_next):
        if not local_allowed(request.headers, request.url.scheme):
            return JSONResponse({'error': 'Local same-origin access only.'}, status_code=403)
        # Bound streamed request bodies as well as Content-Length.
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 256 * 1024:
                return JSONResponse({'error': 'Request is too large.'}, status_code=413)
        request._body = bytes(body)
        if request.url.path.startswith('/api/') and request.url.path not in ('/api/health', '/api/auth/login', '/api/auth/logout'):
            try:
                request.state.identity = database.authenticate(request.cookies.get(COOKIE))
                if (request.url.path in ('/api/sessions', '/api/inventory/query') or request.url.path.startswith('/api/movements')) and request.headers.get('x-warehouse-login') != request.state.identity.login_id:
                    raise AuthenticationError()
            except AuthenticationError:
                return JSONResponse({'error': 'Sign in to continue.'}, status_code=401)
            except Exception:
                return JSONResponse({'error': 'The local database is unavailable.'}, status_code=503)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        if request.url.path.startswith('/api'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _error):
        return JSONResponse({'error': 'Invalid request. Check the supplied values.'}, status_code=400)

    @app.exception_handler(sqlite3.Error)
    async def database_error(_request, _error):
        return JSONResponse({'error': 'The local database is unavailable. Check the server and try again.'}, status_code=503)

    @app.exception_handler(AuthenticationError)
    async def auth_error(_request, _error):
        return JSONResponse({'error': 'Sign in to continue.'}, status_code=401)

    @app.exception_handler(AccessDenied)
    async def denied(_request, _error):
        return JSONResponse({'error': 'Access denied.'}, status_code=403)

    async def stop_revoked():
        tasks = []
        for session_id, (identity, task, finished) in list(controls.items()):
            try:
                database.validate(identity)
            except Exception:
                task.cancel()
                tasks.append(finished.wait())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @app.post('/api/auth/login')
    async def login(request: Request, credentials: Credentials):
        result = await asyncio.to_thread(database.login, credentials.userId, credentials.password)
        if result is None:
            return JSONResponse({'error': 'Invalid user ID or password. After five failed attempts, wait five minutes.'}, status_code=401)
        token, identity = result
        database.logout(request.cookies.get(COOKIE))
        await stop_revoked()
        response = JSONResponse(identity.public())
        response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, samesite='strict', path='/')
        return response

    @app.post('/api/auth/logout')
    async def logout(request: Request):
        database.logout(request.cookies.get(COOKIE))
        await stop_revoked()
        response = JSONResponse({'ok': True})
        response.delete_cookie(COOKIE, path='/', httponly=True, samesite='strict')
        return response

    @app.get('/api/auth/me')
    async def me(request: Request):
        return request.state.identity.public()

    @app.exception_handler(MovementConflict)
    async def movement_conflict(_request, error):
        return JSONResponse({'error': str(error)}, status_code=409)

    @app.get('/api/movements')
    async def list_movements(request: Request):
        return movements.list_requests(request.state.identity)

    @app.post('/api/movements/{request_id}/decision')
    async def decide_movement(request: Request, request_id: str, decision: Decision):
        result = movements.decide(request.state.identity, request_id, decision.model_dump())
        updates.publish()
        if not result.get('replayed'):
            # Let the driver's live voice session (if any) announce the decision.
            for session in list(sessions.values()):
                notify = getattr(session, 'notify_decision', None)
                if notify:
                    notify(result['request'])
        return result

    @app.post('/api/movements/{request_id}/cancel')
    async def cancel_movement(request: Request, request_id: str):
        result = movements.cancel(request.state.identity, request_id)
        updates.publish()
        return result

    @app.websocket('/api/movements/live')
    async def live_movements(websocket: WebSocket):
        if not local_allowed(websocket.headers) or 'origin' not in websocket.headers:
            await websocket.close(code=1008)
            return
        try:
            identity = database.authenticate(websocket.cookies.get(COOKIE))
            if websocket.query_params.get('login_id') != identity.login_id:
                raise AuthenticationError()
        except Exception:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue = updates.subscribe()
        try:
            while True:
                database.validate(identity)
                snapshot = movements.list_requests(identity)
                inventory = database.query(identity, 'get_inventory', {'fruit': 'all'})
                database.validate(identity)
                await websocket.send_json({'type': 'movements', **snapshot, 'inventory': inventory})
                # Push committed changes immediately; heartbeat revalidates access every second.
                while True:
                    try:
                        await asyncio.wait_for(queue.get(), timeout=1)
                        break
                    except asyncio.TimeoutError:
                        database.validate(identity)
                        await websocket.send_json({'type': 'heartbeat'})
        except AuthenticationError:
            await websocket.send_json({'type': 'auth_expired'})
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception:
            try:
                await websocket.send_json({'type': 'error', 'message': 'Live requests are unavailable. Reconnecting; approval controls are disabled.'})
            except (RuntimeError, WebSocketDisconnect):
                pass
        finally:
            updates.listeners.discard(queue)
            try:
                await websocket.close()
            except (RuntimeError, WebSocketDisconnect):
                pass

    @app.get('/api/health')
    async def health():
        return {'ok': True, 'voiceConfigured': bool(api_key), 'model': model, 'backend': 'python'}

    @app.post('/api/inventory/query')
    async def inventory(request: Request, query: InventoryQuery):
        start = perf_counter()
        try:
            return {**database.query(request.state.identity, 'get_inventory', query.model_dump()), 'durationMs': round((perf_counter() - start) * 1000)}
        except Exception:
            return JSONResponse({'error': 'Inventory cannot be retrieved right now. No stock estimate is available.'}, status_code=503)

    @app.post('/api/sessions')
    async def start(request: Request):
        nonlocal last_start
        if not api_key:
            return JSONResponse({'error': 'Voice is not configured. Add OPENAI_API_KEY to .env and restart the server.'}, status_code=503)
        if sessions or monotonic() - last_start < 2:
            return JSONResponse({'error': 'End the current session and wait a moment before starting another.'}, status_code=429)
        last_start = monotonic()
        for session_id, created in list(pending.items()):
            if monotonic() - created > 60:
                pending.pop(session_id)
        try:
            session_id = await store.create(evaluation_config(model, request.state.identity.role), {'userId': request.state.identity.user_id, 'role': request.state.identity.role})
        except OSError:
            return JSONResponse({'error': 'Cannot save transcripts. Check runtime/transcripts permissions and disk space.'}, status_code=503)
        database.own_voice(session_id, request.state.identity)
        pending[session_id] = monotonic()
        return {'id': session_id}

    @app.post('/api/sessions/{session_id}/events')
    async def save_metrics(request: Request, session_id: str, batch: MetricsBatch):
        database.check_voice(session_id, request.state.identity)
        # Agent messages, corrections, configuration and tools are server-owned.
        try:
            UUID(session_id)
            for item in batch.events:
                UUID(item.id)
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T.+Z', item.at):
                    raise ValueError()
        except ValueError:
            return JSONResponse({'error': 'Invalid transcript event.'}, status_code=400)
        if not await store.exists(session_id):
            return JSONResponse({'error': 'Transcript session not found.'}, status_code=404)
        try:
            await store.append(session_id, [item.model_dump(exclude_none=True) for item in batch.events])
            return {'saved': True}
        except OSError:
            return JSONResponse({'error': 'Transcript could not be saved. Check disk space and directory permissions.'}, status_code=503)

    @app.websocket('/api/sessions/{session_id}/live')
    async def live(websocket: WebSocket, session_id: str):
        if not local_allowed(websocket.headers) or 'origin' not in websocket.headers:
            await websocket.close(code=1008)
            return
        try:
            identity = database.authenticate(websocket.cookies.get(COOKIE))
            database.check_voice(session_id, identity, active=True)
        except Exception:
            await websocket.close(code=1008)
            return
        created = pending.pop(session_id, None)
        if created is None or monotonic() - created > 60 or sessions:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        send_lock = asyncio.Lock()
        alive = True

        async def emit(value):
            if alive:
                if value['type'] not in ('ended', 'error', 'auth_expired'):
                    try:
                        database.validate(identity)
                    except Exception:
                        return
                async with send_lock:
                    try:
                        await websocket.send_json(value)
                    except (RuntimeError, WebSocketDisconnect):
                        pass

        session = session_factory(session_id, model, inventory_path, store, provider, emit, identity=identity, database=database, movement_service=movements, movement_updates=updates)
        sessions[session_id] = session
        failed = False
        phase = 'browser_offer'
        owner_task = asyncio.current_task()
        finished = asyncio.Event()
        controls[session_id] = (identity, owner_task, finished)

        async def monitor():
            while True:
                await asyncio.sleep(0.25)
                try:
                    database.validate(identity)
                except Exception:
                    owner_task.cancel()
                    return

        watcher = asyncio.create_task(monitor())
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), 30)
            offer = json.loads(raw)
            if len(raw) > 65536 or set(offer) != {'type', 'sdp'} or offer['type'] != 'offer' or not isinstance(offer['sdp'], str) or not offer['sdp'].startswith('v=0'):
                raise ValueError('Invalid audio connection offer.')
            # No data channel: the browser owns audio, Python owns every agent command.
            if 'm=application' in offer['sdp'] or 'm=video' in offer['sdp'] or 'm=audio' not in offer['sdp']:
                raise ValueError('Only an audio WebRTC connection is supported.')
            phase = 'provider_connect'
            answer = await session.connect(offer['sdp'])
            await emit({'type': 'answer', 'sdp': answer})
            phase = 'browser_control'
            while True:
                raw = await websocket.receive_text()
                if len(raw) > 16000:
                    raise ValueError('Voice control message is too large.')
                database.check_voice(session_id, identity, active=True)
                command = json.loads(raw)
                kind = command.get('type')
                if kind == 'end' and set(command) == {'type'}:
                    break
                if kind == 'pause' and set(command) == {'type', 'value'} and type(command['value']) is bool:
                    await session.pause(command['value'])
                elif kind == 'interrupt' and set(command) == {'type'}:
                    await session.interrupt()
                elif kind == 'correction' and set(command) == {'type', 'originalItemId', 'text', 'itemId'}:
                    if not isinstance(command['text'], str) or not 1 <= len(command['text'].strip()) <= 4000 or not re.fullmatch(r'correction_[a-f0-9]{20}', command['itemId']) or not isinstance(command['originalItemId'], str):
                        raise ValueError('Invalid corrected question.')
                    try:
                        await session.correct(command['originalItemId'], command['text'].strip(), command['itemId'])
                        await emit({'type': 'correction_saved', 'itemId': command['itemId']})
                    except ValueError as error:
                        await emit({'type': 'correction_error', 'itemId': command['itemId'], 'message': str(error)})
                else:
                    raise ValueError('Unsupported voice control message.')
        except asyncio.CancelledError:
            await emit({'type': 'auth_expired'})
        except WebSocketDisconnect:
            alive = False
        except Exception as error:
            failed = True
            failure_phase = getattr(session, 'phase', phase) if phase == 'provider_connect' else phase
            # Record only a stage and exception class, never credentials, SDP or raw
            # provider responses. This also works before a session is connected.
            detail = f'{failure_phase}: {type(error).__name__}'
            logger.warning('Voice session failed: %s', detail)
            try:
                await store.append(session_id, [event('metric', name='error', value=1, detail=detail)])
            except OSError:
                logger.warning('Could not persist voice failure diagnostic')
            message = str(error) if isinstance(error, ProviderError) else 'Voice could not continue. Check your connection, API access, and transcript directory, then restart.'
            await emit({'type': 'error', 'message': message})
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            try:
                await session.close(failed)
                await emit({'type': 'ended'})
            except Exception:
                await emit({'type': 'error', 'message': 'The final transcript could not be saved. Check disk space and server permissions.'})
            finally:
                sessions.pop(session_id, None)
                controls.pop(session_id, None)
                try:
                    database.end_voice(session_id)
                    if alive:
                        await websocket.close()
                finally:
                    finished.set()

    @app.api_route('/api/{path:path}', methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'])
    async def unknown_api(path: str):
        return JSONResponse({'error': 'Endpoint not found.'}, status_code=404)

    dist = root / 'dist'
    if (dist / 'assets').is_dir():
        app.mount('/assets', StaticFiles(directory=dist / 'assets'), name='assets')

    @app.get('/')
    async def index():
        if not (dist / 'index.html').is_file():
            return JSONResponse({'error': 'Build the GUI with npm run build, then restart the server.'}, status_code=503)
        return FileResponse(dist / 'index.html')

    return app
