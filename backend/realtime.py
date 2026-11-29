"""Python owns the agent session, tool execution, cancellation and evaluation log.

Browser audio stays on WebRTC. This connection carries only control/events.
"""
import asyncio
import json
from time import perf_counter

from .agent import TOOL_NAME, session_config, tools_for
from .movements import MovementInput, EmptyInput, MovementConflict
from .database import AccessDenied, AuthenticationError
from .inventory import InventoryQuery, now, read_inventory
from .transcripts import event

LOOKUP_ERROR = 'Inventory cannot be retrieved right now. Do not use old results or estimate counts.'


class VoiceSession:
    def __init__(self, session_id, model, inventory_path, store, provider, emit, lookup=read_inventory, *, identity=None, database=None, movement_service=None, movement_updates=None):
        self.id, self.model, self.inventory_path = session_id, model, inventory_path
        self.store, self.provider, self.emit, self.lookup = store, provider, emit, lookup
        self.identity, self.database = identity, database
        self.movement_service, self.movement_updates = movement_service, movement_updates
        self.role = identity.role if identity else 'driver'
        self.socket = None
        self.call_id = None
        self.reader = None
        self.tasks = set()
        self.send_lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.announce_lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.response_finished = asyncio.Event()
        self.response_finished.set()
        self.active_response = None
        self.response_revisions = {}
        self.revision = 0
        self.paused = False
        self.closed = False
        self.calls = {}
        self.messages = {}
        self.interrupted_items = set()
        self.playing = False
        self.error = None
        self.phase = 'created'

    def authorize(self):
        if self.database:
            self.database.check_voice(self.id, self.identity, active=True)

    async def record(self, kind, **fields):
        await self.store.append(self.id, [event(kind, **fields)])

    async def send(self, payload):
        if self.closed or self.socket is None:
            raise RuntimeError('Voice connection is closed')
        self.authorize()
        async with self.send_lock:
            if self.closed:
                raise RuntimeError('Voice connection is closed')
            self.authorize()
            await self.socket.send(json.dumps(payload))

    async def connect(self, sdp):
        self.phase = 'provider_create_call'
        answer, self.call_id = await self.provider.create_call(sdp, session_config(self.model, self.role))
        self.phase = 'provider_attach'
        self.socket = await self.provider.attach(self.call_id)
        self.phase = 'provider_configure'
        self.reader = asyncio.create_task(self.read_events())
        await self.send({'type': 'session.update', 'session': session_config(self.model, self.role)})
        await asyncio.wait_for(self.ready.wait(), 15)
        if self.error:
            raise RuntimeError(self.error)
        await self.record('session', state='connected')
        self.phase = 'connected'
        return answer

    async def read_events(self):
        try:
            async for raw in self.socket:
                await self.handle(json.loads(raw))
            if not self.closed:
                raise RuntimeError('Provider disconnected')
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self.closed:
                self.error = 'Voice connection failed. Check your network and API access, then start a new session.'
                self.ready.set()
                await self.emit({'type': 'error', 'message': self.error})

    async def message(self, item_id, role, text, status, **annotations):
        previous = self.messages.get(item_id, {})
        value = {
            **previous, 'itemId': item_id, 'role': role, 'text': text or previous.get('text', ''),
            'status': 'interrupted' if item_id in self.interrupted_items else status,
            'timestamp': previous.get('timestamp', now()), **annotations,
        }
        if previous == value:
            return
        self.messages[item_id] = value
        if value['status'] != 'provisional' and value['text']:
            await self.record('message', message=value)
        await self.emit({'type': 'message', 'message': value})

    async def mark_interrupted(self):
        for item in reversed(list(self.messages.values())):
            if item['role'] == 'assistant' and not item.get('superseded'):
                self.interrupted_items.add(item['itemId'])
                await self.message(item['itemId'], 'assistant', item['text'], 'interrupted')
                break
        await self.record('metric', name='interruption', value=1)
        await self.emit({'type': 'interrupted'})

    async def handle(self, data):
        self.authorize()
        kind = data.get('type')
        if kind == 'session.updated':
            self.ready.set()
        elif kind == 'error':
            # Cancellation may race a response finishing; this one error is benign.
            if data.get('error', {}).get('code') == 'response_cancel_not_active':
                self.response_finished.set()
                return
            await self.record('metric', name='error', value=1, detail='provider_error')
            self.error = 'OpenAI reported a voice error. Check model access and API billing, then restart the session.'
            self.ready.set()
            await self.emit({'type': 'error', 'message': self.error})
        elif kind == 'input_audio_buffer.speech_started':
            self.revision += 1
            if data.get('item_id'):
                await self.message(data['item_id'], 'user', '', 'provisional')
            if self.active_response or self.playing:
                await self.mark_interrupted()
            await self.emit({'type': 'activity', 'activity': 'listening'})
        elif kind == 'input_audio_buffer.committed':
            if data.get('item_id') and data['item_id'] not in self.messages:
                await self.message(data['item_id'], 'user', '', 'provisional')
        elif kind == 'input_audio_buffer.speech_stopped':
            await self.emit({'type': 'speech_stopped'})
            await self.emit({'type': 'activity', 'activity': 'thinking'})
        elif kind == 'response.created':
            response_id = data['response']['id']
            self.active_response = response_id
            self.response_revisions[response_id] = self.revision
            self.response_finished.clear()
            if self.paused:
                await self.send({'type': 'response.cancel', 'response_id': response_id})
            else:
                await self.emit({'type': 'activity', 'activity': 'thinking'})
        elif kind in ('conversation.item.input_audio_transcription.delta', 'response.output_audio_transcript.delta', 'response.output_text.delta'):
            role = 'user' if kind.startswith('conversation') else 'assistant'
            text = self.messages.get(data['item_id'], {}).get('text', '') + data.get('delta', '')
            await self.message(data['item_id'], role, text, 'provisional')
        elif kind in ('conversation.item.input_audio_transcription.completed', 'response.output_audio_transcript.done', 'response.output_text.done'):
            role = 'user' if kind.startswith('conversation') else 'assistant'
            await self.message(data['item_id'], role, data.get('transcript', data.get('text', '')), 'final')
        elif kind == 'conversation.item.input_audio_transcription.failed':
            await self.message(data['item_id'], 'user', 'Transcription unavailable. Please repeat your question.', 'interrupted')
        elif kind == 'response.output_item.done':
            item = data['item']
            if item.get('type') == 'message':
                text = ''.join(part.get('transcript', part.get('text', '')) or '' for part in item.get('content', []))
                await self.message(item['id'], item['role'], text, 'interrupted' if item.get('status') == 'incomplete' else 'final')
        elif kind == 'output_audio_buffer.started':
            self.playing = True
            if self.paused:
                await self.send({'type': 'output_audio_buffer.clear'})
            else:
                await self.emit({'type': 'audio_started'})
                await self.emit({'type': 'activity', 'activity': 'speaking'})
        elif kind in ('output_audio_buffer.stopped', 'output_audio_buffer.cleared'):
            self.playing = False
            await self.emit({'type': 'activity', 'activity': 'listening'})
        elif kind == 'response.done':
            response = data['response']
            if self.active_response == response['id']:
                self.active_response = None
                self.response_finished.set()
            revision = self.response_revisions.pop(response['id'], self.revision)
            calls = []
            for item in response.get('output', []):
                if item.get('type') != 'function_call' or item['call_id'] in self.calls:
                    continue
                raw = item.get('arguments', '')
                try:
                    arguments = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                    valid_json = True
                except (ValueError, TypeError):
                    arguments, valid_json = None, False
                call = {'callId': item['call_id'], 'toolName': item.get('name', ''), 'itemId': item['id'], 'responseId': response['id']}
                state = {'source_item': next((m['itemId'] for m in reversed(list(self.messages.values())) if m['role'] == 'user'), None), 'identity': call, 'arguments': arguments, 'start': perf_counter(), 'finished': False}
                self.calls[item['call_id']] = state
                await self.record('tool_call', **call, argumentsRaw=raw, arguments=arguments, argumentsValidJson=valid_json)
                calls.append(state)
            if calls:
                if response.get('status') != 'completed' or self.paused or revision != self.revision:
                    for call in calls:
                        await self.finish_call(call, 'cancelled', None, 'not_submitted', 'The question was interrupted or replaced.')
                else:
                    task = asyncio.create_task(self.run_tools(calls, revision))
                    task.is_tool_run = True
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)

    async def finish_call(self, call, status, result, delivery, reason=None):
        if call['finished']:
            return
        fields = {'status': status, 'result': result,
                  'outputRaw': json.dumps(result, ensure_ascii=False, separators=(',', ':')) if result is not None else None,
                  'durationMs': round((perf_counter() - call['start']) * 1000), 'delivery': delivery}
        if reason:
            fields['reason'] = reason
        # Reuse one event ID if cancellation interrupts the await after disk persistence.
        call.setdefault('result_event', event('tool_result', **call['identity'], **fields))
        await self.store.append(self.id, [call['result_event']])
        call['finished'] = True

    async def run_tools(self, calls, revision):
        try:
            for call in calls:
                status = 'success'
                try:
                    self.authorize()
                    tool = call['identity']['toolName']
                    if tool not in {item['name'] for item in tools_for(self.role)}:
                        raise AccessDenied()
                    schema = MovementInput if tool == 'submit_stock_movement' else EmptyInput if tool == 'get_movement_requests' else InventoryQuery
                    arguments = schema.model_validate(call['arguments']).model_dump()
                except AccessDenied:
                    result, status = {'error': 'This tool is not available to the verified user.'}, 'error'
                except ValueError:
                    result = {'error': 'Invalid request arguments. Use a supported fruit and the required fields; movement quantities must be positive whole counts. Ask for clarification if needed.'}
                    status = 'error'
                else:
                    try:
                        if self.closed or self.paused or revision != self.revision:
                            raise asyncio.CancelledError()
                        if tool == 'submit_stock_movement':
                            # Short synchronous transaction: cancellation cannot hide a committed request.
                            result = self.movement_service.submit(self.identity, self.id, call.get('source_item'), arguments)
                            call['outcome'] = {'status': 'success', 'result': result, 'delivery': 'not_submitted'}
                            if self.movement_updates:
                                self.movement_updates.publish()
                        elif tool == 'get_movement_requests':
                            result = self.movement_service.list_requests(self.identity)
                        else:
                            result = (await asyncio.to_thread(self.database.query, self.identity, tool, arguments)
                                      if self.database else await self.lookup(self.inventory_path, arguments))
                    except MovementConflict as error:
                        result, status = {'error': str(error)}, 'error'
                    except AuthenticationError:
                        raise
                    except AccessDenied:
                        result, status = {'error': 'This tool is not available to the verified user.'}, 'error'
                    except Exception:
                        result, status = {'error': LOOKUP_ERROR if tool == TOOL_NAME else
                            "Margins cannot be retrieved right now. Do not estimate or reuse old values." if tool == 'get_profit_margins' else
                            "Request operation could not be confirmed. Check the live request list before retrying; do not claim success or changed stock."}, 'error' 
                self.authorize()
                if self.closed or self.paused or revision != self.revision:
                    await self.finish_call(call, **call.get('outcome', {'status': 'cancelled', 'result': None, 'delivery': 'not_submitted'}), reason='The question was interrupted or replaced. A saved request remains visible in the GUI.')
                    continue
                output = json.dumps(result, ensure_ascii=False, separators=(',', ':'))
                call['outcome'] = {'status': status, 'result': result, 'delivery': 'unknown'}
                await self.send({'type': 'conversation.item.create', 'item': {'type': 'function_call_output', 'call_id': call['identity']['callId'], 'output': output}})
                call['outcome']['delivery'] = 'submitted'
                await self.finish_call(call, status, result, 'submitted')
                if status == 'success':
                    duration = round((perf_counter() - call['start']) * 1000)
                    await self.record('metric', name='lookup_ms', value=duration)
                    if call['identity']['toolName'] == TOOL_NAME:
                        await self.emit({'type': 'inventory', 'inventory': result, 'durationMs': duration})
                else:
                    await self.record('metric', name='error', value=1, detail='tool_error')
                    await self.emit({'type': 'inventory', 'inventory': None})
            if not self.closed and not self.paused and revision == self.revision:
                await self.send({'type': 'response.create'})
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.emit({'type': 'error', 'message': 'The tool or its log could not be completed. Check the request list before retrying a pickup or drop-off. End the session and check the local server.'})
        finally:
            for call in calls:
                if not call['finished']:
                    outcome = call.get('outcome', {'status': 'cancelled', 'result': None, 'delivery': 'not_submitted'})
                    await self.finish_call(call, **outcome, reason='Question cancelled, session ended, or tool delivery could not be confirmed.')

    def notify_decision(self, request):
        """Queue a spoken update when a manager approves or rejects this driver's request."""
        if (self.closed or self.role != 'driver' or not self.identity
                or request.get('driverId') != self.identity.user_id
                or request.get('status') not in ('approved', 'rejected')):
            return
        task = asyncio.create_task(self.announce_decision(request))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def announce_decision(self, request):
        update = {key: request.get(key) for key in ('id', 'kind', 'fruit', 'quantity', 'status', 'reason', 'stockBefore', 'stockAfter', 'decidedAt')}
        try:
            async with self.announce_lock:
                await self.record('movement_update', update=update)
                # Never talk over the driver or a reply/tool round that is still running.
                for _ in range(300):
                    busy = self.active_response or self.playing or any(task is not asyncio.current_task() and not task.done() for task in self.tasks if getattr(task, 'is_tool_run', False))
                    if not busy:
                        break
                    await asyncio.sleep(0.05)
                if self.closed:
                    return
                direction = 'drop-off' if update['kind'] == 'dropoff' else 'pickup'
                summary = f"Manager decision: the driver's {direction} request for {update['quantity']} {update['fruit']} was {update['status'].upper()}."
                if update['status'] == 'approved':
                    summary += f" Stock changed from {update['stockBefore']} to {update['stockAfter']}."
                else:
                    summary += f" The manager's exact reason: {json.dumps(update['reason'] or 'Rejected by manager.')}. Quote it word for word in quotation marks; do not paraphrase or correct it. Stock has not changed."
                summary += ' Tell the driver now in one short sentence.'
                await self.send({'type': 'conversation.item.create', 'item': {'type': 'message', 'role': 'system', 'content': [{'type': 'input_text', 'text': summary}]}})
                if not self.paused:
                    await self.send({'type': 'response.create'})
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.emit({'type': 'error', 'message': 'A manager decision could not be announced. Check the request list in the GUI.'})

    async def interrupt(self):
        self.revision += 1
        if self.active_response:
            await self.send({'type': 'response.cancel', 'response_id': self.active_response})
        await self.send({'type': 'output_audio_buffer.clear'})
        await self.send({'type': 'input_audio_buffer.clear'})
        if self.active_response or self.playing:
            await self.mark_interrupted()

    async def pause(self, value):
        self.paused = value
        if value:
            await self.interrupt()
        detection = session_config(self.model, self.role)['audio']['input']['turn_detection']
        detection['create_response'] = not value
        await self.send({'type': 'session.update', 'session': {'type': 'realtime', 'audio': {'input': {'turn_detection': detection}}}})
        if not value:
            await self.send({'type': 'input_audio_buffer.clear'})

    async def correct(self, original_id, text, item_id):
        self.authorize()
        if self.closed:
            raise ValueError('The voice session has ended.')
        original = self.messages.get(original_id)
        if not original or original['role'] != 'user' or original['status'] != 'final' or original.get('superseded'):
            raise ValueError('The original question is not available for correction.')
        if item_id in self.messages:
            raise ValueError('This correction has already been sent.')
        await self.interrupt()
        await asyncio.wait_for(self.response_finished.wait(), 5)
        envelope = f'Correction to my earlier question ({json.dumps(original["text"])}): {text}\nApply the same scope and verified-role restrictions. Use a fresh relevant lookup only if the corrected question is supported.'
        await self.send({'type': 'conversation.item.create', 'item': {'id': item_id, 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': envelope}]}})
        # Persist correction and UI annotations before requesting the next reply.
        await self.record('correction', originalItemId=original_id, originalText=original['text'], correctedText=text, correctedItemId=item_id)
        marking = False
        for message in list(self.messages.values()):
            if message['itemId'] == original_id:
                marking = True
            elif marking and message['role'] == 'user':
                break
            if marking:
                await self.message(message['itemId'], message['role'], message['text'], message['status'], superseded=True)
        await self.message(item_id, 'user', text, 'final', correctedFrom=original_id)
        self.paused = False
        await self.send({'type': 'response.create'})

    async def close(self, failed=False):
        async with self.close_lock:
            if self.closed:
                return
            self.closed = True
            self.revision += 1
            if self.reader:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
            tasks = list(self.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                for call in self.calls.values():
                    if not call['finished']:
                        outcome = call.get('outcome', {'status': 'cancelled', 'result': None, 'delivery': 'not_submitted'})
                        await self.finish_call(call, **outcome, reason='Session ended before tool execution completed.')
                for item in list(self.messages.values()):
                    if item['status'] == 'provisional' and item['text']:
                        await self.message(item['itemId'], item['role'], item['text'], 'interrupted')
            finally:
                # Transport cleanup must run even when transcript persistence fails.
                try:
                    if self.socket:
                        await self.socket.close()
                finally:
                    if self.call_id:
                        try:
                            await self.provider.hangup(self.call_id)
                        except Exception:
                            await self.record('metric', name='error', value=1, detail='provider_cleanup_unconfirmed')
            await self.record('session', state='failed' if failed or self.error else 'ended')
