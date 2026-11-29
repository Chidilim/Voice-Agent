"""Append-only local JSONL, serialized and deduplicated per session."""
import asyncio
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from .inventory import now


def event(kind: str, **fields) -> dict:
    return {'id': str(uuid4()), 'at': now(), 'type': kind, **fields}


class TranscriptStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.lock = asyncio.Lock()

    def path(self, session_id: str) -> Path:
        if str(UUID(session_id)) != session_id:
            raise ValueError('Invalid session ID')
        return self.directory / f'{session_id}.jsonl'

    async def create(self, config: dict, identity: dict | None = None) -> str:
        session_id = str(uuid4())
        events = [event('session', state='started'), event('session_config', config=config)]
        if identity:
            events = [{**item, 'identity': identity} for item in events]
        def write():
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with os.fdopen(os.open(self.path(session_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as file:
                file.write(''.join(json.dumps(item, ensure_ascii=False, allow_nan=False) + '\n' for item in events))
        await asyncio.to_thread(write)
        return session_id

    async def exists(self, session_id: str) -> bool:
        try:
            return await asyncio.to_thread(self.path(session_id).is_file)
        except ValueError:
            return False

    async def append(self, session_id: str, events: list[dict]):
        # One process/one user. Re-read IDs under the lock, including after restart.
        async with self.lock:
            def write():
                path = self.path(session_id)
                lines = path.read_text().splitlines()
                parsed = [json.loads(line) for line in lines if line.strip()]
                seen = {item['id'] for item in parsed}
                identity = parsed[0].get('identity') if parsed else None
                pending = []
                for item in events:
                    if item['id'] not in seen:
                        if identity:
                            item = {**item, 'identity': identity}
                        pending.append(json.dumps(item, ensure_ascii=False, allow_nan=False) + '\n')
                        seen.add(item['id'])
                if pending:
                    with path.open('a') as file:
                        file.writelines(pending)
            # Keep the lock until the disk write finishes, even if the caller is cancelled.
            writing = asyncio.create_task(asyncio.to_thread(write))
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                await writing
                raise
