import json
import ssl

import httpx
import pytest

from backend import provider as module
from backend.provider import OpenAIProvider, ProviderError


@pytest.mark.parametrize('status,expected', [(401, 'API key'), (429, 'quota'), (500, 'could not start')])
async def test_provider_errors_are_sanitized(monkeypatch, status, expected):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text='SECRET_PROVIDER_INTERNALS'))
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: real_client(transport=transport, **kwargs))
    with pytest.raises(ProviderError, match=expected) as error:
        await OpenAIProvider('PRIVATE_KEY').create_call('v=0', {'model': 'test'})
    assert 'SECRET' not in str(error.value) and 'PRIVATE_KEY' not in str(error.value)


async def test_provider_multipart_config_sideband_and_hangup(monkeypatch):
    real_client = httpx.AsyncClient
    requests = []
    def handle(request):
        requests.append(request)
        if request.url.path.endswith('/hangup'):
            return httpx.Response(204)
        return httpx.Response(201, headers={'location': '/v1/realtime/calls/rtc_test'}, text='v=0\r\n')
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs))
    captured = {}
    async def connect(url, **kwargs):
        captured.update(url=url, **kwargs)
        return 'socket'
    monkeypatch.setattr(module, 'connect', connect)
    provider = OpenAIProvider('PRIVATE_KEY')
    answer, call_id = await provider.create_call('v=0\r\n', {'model': 'test', 'instructions': 'Prompt'})
    assert answer == 'v=0\r\n' and call_id == 'rtc_test'
    body = requests[0].content.decode()
    assert 'name="sdp"' in body and 'name="session"' in body
    assert '"instructions": "Prompt"' in body
    assert requests[0].headers['authorization'] == 'Bearer PRIVATE_KEY'
    assert await provider.attach(call_id) == 'socket'
    assert captured['ssl'].verify_mode == ssl.CERT_REQUIRED
    assert captured['ssl'].check_hostname
    assert captured['ssl'].cert_store_stats()['x509_ca'] > 0
    assert captured['url'] == 'wss://api.openai.com/v1/realtime?call_id=rtc_test'
    await provider.hangup(call_id)
    assert requests[-1].url.path == '/v1/realtime/calls/rtc_test/hangup'


async def test_websocket_loads_ca_bundle_when_system_roots_are_missing(monkeypatch):
    # Reproduce a fresh macOS Python install without an OpenSSL CA file.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert context.cert_store_stats()['x509_ca'] == 0
    monkeypatch.setattr(module.ssl, 'create_default_context', lambda: context)
    async def connect(url, **kwargs):
        assert kwargs['ssl'] is context
        assert context.cert_store_stats()['x509_ca'] > 0
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return 'verified socket'
    monkeypatch.setattr(module, 'connect', connect)
    assert await OpenAIProvider('PRIVATE_KEY').attach('rtc_test') == 'verified socket'


@pytest.mark.parametrize('error,expected', [
    (ssl.SSLCertVerificationError('SECRET_DETAILS'), 'could not verify'),
    (TimeoutError('SECRET_DETAILS'), 'timed out'),
    (OSError('SECRET_DETAILS'), 'Cannot reach'),
])
async def test_websocket_connection_errors_are_actionable_and_sanitized(monkeypatch, error, expected):
    async def connect(*args, **kwargs):
        raise error
    monkeypatch.setattr(module, 'connect', connect)
    with pytest.raises(ProviderError, match=expected) as failure:
        await OpenAIProvider('PRIVATE_KEY').attach('rtc_test')
    assert 'SECRET_DETAILS' not in str(failure.value)
    assert 'PRIVATE_KEY' not in str(failure.value)
