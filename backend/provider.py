"""OpenAI Realtime WebRTC negotiation and server-side control connection."""
import json
import re
import ssl

import certifi

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


class ProviderError(Exception):
    pass


class OpenAIProvider:
    def __init__(self, api_key: str):
        self.api_key = api_key

    async def create_call(self, sdp: str, config: dict) -> tuple[str, str]:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                'https://api.openai.com/v1/realtime/calls',
                headers={'Authorization': f'Bearer {self.api_key}'},
                files={'sdp': (None, sdp), 'session': (None, json.dumps(config))},
            )
        if not response.is_success:
            message = {401: 'OpenAI rejected the API key. Check OPENAI_API_KEY and restart.',
                       429: 'OpenAI quota or rate limit reached. Check API billing or try again later.'}.get(
                           response.status_code, 'OpenAI could not start voice. Check your network and configured model access.')
            raise ProviderError(message)
        call_id = response.headers.get('location', '').rsplit('/', 1)[-1]
        if not re.fullmatch(r'rtc_[A-Za-z0-9_-]+', call_id) or not response.text.startswith('v=0'):
            raise ProviderError('OpenAI returned an invalid voice connection. Please try again.')
        return response.text, call_id

    async def attach(self, call_id: str):
        # Some python.org macOS installs have no default CA bundle. Add the same
        # maintained roots used by httpx, retaining system/custom roots and verification.
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        try:
            return await connect(
                f'wss://api.openai.com/v1/realtime?call_id={call_id}',
                additional_headers={'Authorization': f'Bearer {self.api_key}'},
                ssl=context, open_timeout=15, close_timeout=3, max_size=2**20,
            )
        except ssl.SSLCertVerificationError as error:
            raise ProviderError('Python could not verify OpenAI’s secure connection. Update the app’s certifi package and check any network proxy certificates.') from error
        except InvalidStatus as error:
            status = error.response.status_code
            message = {
                401: 'OpenAI rejected the voice control connection. Check OPENAI_API_KEY and restart.',
                403: 'OpenAI denied the voice control connection. Check your API project permissions.',
                404: 'The OpenAI voice call expired before its control connection opened. Start a new session.',
                429: 'OpenAI quota or rate limit reached. Check API billing or try again later.',
            }.get(status, f'OpenAI rejected the voice control connection (HTTP {status}). Please try again.')
            raise ProviderError(message) from error
        except TimeoutError as error:
            raise ProviderError('The OpenAI voice control connection timed out. Check your network and try again.') from error
        except OSError as error:
            raise ProviderError('Cannot reach OpenAI’s voice control connection. Check your internet connection, VPN or proxy.') from error

    async def hangup(self, call_id: str):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f'https://api.openai.com/v1/realtime/calls/{call_id}/hangup',
                headers={'Authorization': f'Bearer {self.api_key}'},
            )
            # A closed WebRTC connection may already have ended the call.
            if response.status_code not in (200, 204, 404):
                raise ProviderError('Provider call cleanup could not be confirmed.')
