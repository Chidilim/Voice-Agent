import asyncio
import json
from pathlib import Path

import pytest


@pytest.fixture
def stock_path(tmp_path):
    path = tmp_path / 'inventory.json'
    path.write_text(json.dumps({'company': 'FrUIT DISTRUBITION', 'unit': 'individual fruits', 'demo': True,
        'items': [{'fruit': 'apples', 'quantity': 120}, {'fruit': 'bananas', 'quantity': 80}, {'fruit': 'durians', 'quantity': 40}]}))
    return path


class FakeSocket:
    def __init__(self):
        self.sent = []
        self.queue = asyncio.Queue()
        self.closed = False

    async def send(self, raw):
        data = json.loads(raw)
        self.sent.append(data)
        if data['type'] == 'session.update':
            await self.queue.put(json.dumps({'type': 'session.updated', 'session': data['session']}))

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.queue.get()


class FakeProvider:
    def __init__(self):
        self.socket = FakeSocket()
        self.config = None
        self.hungup = []

    async def create_call(self, sdp, config):
        self.config = config
        return 'v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n', 'rtc_test'

    async def attach(self, call_id):
        return self.socket

    async def hangup(self, call_id):
        self.hungup.append(call_id)
