import asyncio
import json

import pytest

from backend.agent import evaluation_config
from backend.inventory import read_inventory
from backend.realtime import VoiceSession
from backend.transcripts import TranscriptStore
from conftest import FakeProvider


async def fixture(tmp_path, stock_path, lookup=read_inventory):
    store = TranscriptStore(tmp_path / 'transcripts')
    session_id = await store.create(evaluation_config('test-model'))
    messages = []
    async def emit(value):
        messages.append(value)
    provider = FakeProvider()
    session = VoiceSession(session_id, 'test-model', stock_path, store, provider, emit, lookup=lookup)
    await session.connect('v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n')
    return session, provider, messages


def logs(session):
    return [json.loads(line) for line in session.store.path(session.id).read_text().splitlines()]


def response(call_id='call1', arguments='{"fruit":"apples"}', name='get_inventory', response_id='r1', status='completed'):
    return {'type': 'response.done', 'response': {'id': response_id, 'status': status, 'output': [
        {'id': f'item_{call_id}', 'type': 'function_call', 'call_id': call_id, 'name': name, 'arguments': arguments}]}}


async def drain(session):
    await asyncio.gather(*list(session.tasks))


async def test_fresh_tool_results_and_exact_eval_log(tmp_path, stock_path):
    session, provider, messages = await fixture(tmp_path, stock_path)
    first = response(arguments=' { "fruit": "apples" } ')
    await session.handle(first)
    await drain(session)
    await session.handle(first)  # Replayed event must not execute again.
    data = json.loads(stock_path.read_text())
    data['items'][0]['quantity'] = 7
    stock_path.write_text(json.dumps(data))
    await session.handle(response(call_id='call2', response_id='r2'))
    await drain(session)
    entries = logs(session)
    calls = [x for x in entries if x['type'] == 'tool_call']
    results = [x for x in entries if x['type'] == 'tool_result']
    assert len(calls) == len(results) == 2
    assert calls[0]['argumentsRaw'] == ' { "fruit": "apples" } '
    assert calls[0]['arguments'] == {'fruit': 'apples'}
    assert [x['result']['items'][0]['quantity'] for x in results] == [120, 7]
    outputs = [x['item']['output'] for x in provider.socket.sent if x['type'] == 'conversation.item.create']
    assert outputs == [x['outputRaw'] for x in results]
    assert all(x['delivery'] == 'submitted' and x['durationMs'] >= 0 for x in results)
    assert len([x for x in provider.socket.sent if x['type'] == 'response.create']) == 2
    assert len([x for x in messages if x['type'] == 'inventory']) == 2
    await session.close()


@pytest.mark.parametrize('arguments,name', [('{bad', 'get_inventory'), ('{"fruit":"oranges"}', 'get_inventory'), ('{"fruit":"all","reserve":1}', 'get_inventory'), ('{"fruit":"all"}', 'reserve_stock'), ('NaN', 'get_inventory')])
async def test_invalid_tool_calls_return_explicit_error(tmp_path, stock_path, arguments, name):
    session, provider, _ = await fixture(tmp_path, stock_path)
    await session.handle(response(arguments=arguments, name=name))
    await drain(session)
    result = [x for x in logs(session) if x['type'] == 'tool_result'][0]
    assert result['status'] == 'error'
    assert 'items' not in result['result']
    assert 'error' in result['result']
    await session.close()


async def test_lookup_failure_does_not_reuse_old_stock(tmp_path, stock_path):
    session, _, messages = await fixture(tmp_path, stock_path)
    await session.handle(response())
    await drain(session)
    stock_path.unlink()
    await session.handle(response('call2', response_id='r2'))
    await drain(session)
    result = [x for x in logs(session) if x['type'] == 'tool_result'][-1]
    assert result['status'] == 'error'
    assert result['result'] == {'error': 'Inventory cannot be retrieved right now. Do not use old results or estimate counts.'}
    assert messages[-1] == {'type': 'inventory', 'inventory': None}
    await session.close()


@pytest.mark.parametrize('action', ['speech', 'edit', 'end'])
async def test_pending_lookup_cancelled_and_late_result_not_submitted(tmp_path, stock_path, action):
    started, release = asyncio.Event(), asyncio.Event()
    async def slow(path, args):
        started.set()
        await release.wait()
        return await read_inventory(path, args)
    session, provider, _ = await fixture(tmp_path, stock_path, lookup=slow)
    await session.handle({'type': 'response.created', 'response': {'id': 'r1'}})
    await session.handle(response())
    await started.wait()
    if action == 'speech':
        await session.handle({'type': 'input_audio_buffer.speech_started'})
    elif action == 'edit':
        await session.pause(True)
    else:
        await session.close()
    release.set()
    await drain(session)
    result = [x for x in logs(session) if x['type'] == 'tool_result'][0]
    assert result['status'] == 'cancelled' and result['delivery'] == 'not_submitted'
    assert result['outputRaw'] is None
    assert not any(x['type'] == 'conversation.item.create' for x in provider.socket.sent)
    await session.close()


async def test_parallel_tool_calls_continue_once(tmp_path, stock_path):
    session, provider, _ = await fixture(tmp_path, stock_path)
    data = response()
    data['response']['output'] += response('call2', '{"fruit":"bananas"}')['response']['output']
    await session.handle(data)
    await drain(session)
    assert len([x for x in logs(session) if x['type'] == 'tool_result']) == 2
    assert len([x for x in provider.socket.sent if x['type'] == 'response.create']) == 1
    await session.close()


async def test_correction_waits_for_cancellation_and_preserves_both_versions(tmp_path, stock_path):
    session, provider, _ = await fixture(tmp_path, stock_path)
    await session.handle({'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'q1', 'transcript': 'Apples?'})
    await session.handle({'type': 'response.output_audio_transcript.delta', 'item_id': 'a1', 'delta': 'There are'})
    await session.handle({'type': 'response.created', 'response': {'id': 'r1'}})
    await session.pause(True)
    correcting = asyncio.create_task(session.correct('q1', 'Bananas?', 'correction_' + 'a' * 20))
    await asyncio.sleep(0)
    assert not any(x['type'] == 'response.create' for x in provider.socket.sent)
    await session.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'cancelled', 'output': []}})
    await correcting
    assert session.messages['q1']['superseded']
    assert session.messages['a1']['superseded'] and session.messages['a1']['status'] == 'interrupted'
    correction = [x for x in logs(session) if x['type'] == 'correction'][0]
    assert correction['originalText'] == 'Apples?' and correction['correctedText'] == 'Bananas?'
    payload = [x for x in provider.socket.sent if x['type'] == 'conversation.item.create'][-1]
    assert 'fresh relevant lookup' in payload['item']['content'][0]['text']
    await session.handle(response('newcall', '{"fruit":"bananas"}', response_id='r2'))
    await drain(session)
    assert [x for x in logs(session) if x['type'] == 'tool_result'][-1]['result']['items'][0]['fruit'] == 'bananas'
    await session.close()


async def test_interrupted_partial_text_survives_and_shutdown_closes_resources(tmp_path, stock_path):
    session, provider, _ = await fixture(tmp_path, stock_path)
    await session.handle({'type': 'response.output_audio_transcript.delta', 'item_id': 'a1', 'delta': 'There are'})
    await session.handle({'type': 'output_audio_buffer.started'})
    await session.handle({'type': 'input_audio_buffer.speech_started'})
    await session.handle({'type': 'response.output_audio_transcript.done', 'item_id': 'a1', 'transcript': ''})
    assert session.messages['a1']['text'] == 'There are'
    assert session.messages['a1']['status'] == 'interrupted'
    await session.close()
    await session.close()
    assert provider.hungup == ['rtc_test'] and provider.socket.closed
    assert logs(session)[-1]['state'] == 'ended'


async def test_audio_and_credentials_never_enter_logs(tmp_path, stock_path):
    session, _, messages = await fixture(tmp_path, stock_path)
    await session.handle({'type': 'response.output_audio.delta', 'delta': 'SECRET_AUDIO_DATA'})
    await session.handle({'type': 'session.created', 'session': {'client_secret': 'SECRET_KEY'}})
    assert 'SECRET_' not in session.store.path(session.id).read_text()
    assert not messages
    await session.close()


async def test_transport_cleanup_still_runs_when_transcript_disk_fails(tmp_path, stock_path):
    session, provider, _ = await fixture(tmp_path, stock_path)
    await session.handle({'type': 'response.output_audio_transcript.delta', 'item_id': 'a1', 'delta': 'Partial'})
    async def broken_append(*_):
        raise OSError('disk full')
    session.store.append = broken_append
    with pytest.raises(OSError):
        await session.close()
    assert provider.socket.closed and provider.hungup == ['rtc_test']


async def test_failed_tool_send_logs_result_with_unknown_delivery(tmp_path, stock_path):
    session, provider, _ = await fixture(tmp_path, stock_path)
    original_send = provider.socket.send
    async def broken_send(raw):
        if json.loads(raw)['type'] == 'conversation.item.create':
            raise ConnectionError('lost connection during send')
        await original_send(raw)
    provider.socket.send = broken_send
    await session.handle(response())
    await drain(session)
    result = [x for x in logs(session) if x['type'] == 'tool_result'][0]
    assert result['delivery'] == 'unknown'
    assert result['result']['items'][0]['quantity'] == 120
    assert json.loads(result['outputRaw']) == result['result']
    await session.close()


async def test_lagging_transcription_keeps_question_before_answer(tmp_path, stock_path):
    session, _, _ = await fixture(tmp_path, stock_path)
    await session.handle({'type': 'input_audio_buffer.speech_started', 'item_id': 'q1'})
    await session.handle({'type': 'response.output_audio_transcript.done', 'item_id': 'a1', 'transcript': '120 apples.'})
    await session.handle({'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'q1', 'transcript': 'Apples?'})
    assert list(session.messages) == ['q1', 'a1']
    await session.correct('q1', 'Bananas?', 'correction_' + 'a' * 20)
    assert session.messages['a1']['superseded']
    await session.close()
