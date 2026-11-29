"""Build gold_5.jsonl from the recorded driver run runtime/transcripts/test1-gold5.jsonl.

Run from the repo root:  .venv/bin/python gold_transcripts/build_gold_5.py

What changes from the recorded run:
  1. The session_config carries the current driver prompt (it now asks the agent to
     announce manager decisions), so promptSha256 matches the agent being graded.
  2. "I would like to drop off four bananas, please." -> the agent wrongly asked how many.
     Gold reads the 4 back for confirmation instead. The user then changes it to 10,
     so the next turn is a revised read-back, exactly as the prompt requires.
  3. The four manager decisions made in the GUI during the run (times and reasons taken
     from runtime/warehouse.sqlite3) are added as movement_update events, each followed
     by the spoken announcement the agent should give. No tool calls in those turns.
Everything else (user questions, tool calls, tool results, the other answers) is kept.
"""
import json
import sys
from pathlib import Path
from uuid import uuid5, NAMESPACE_URL

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backend.agent import evaluation_config  # noqa: E402

SOURCE = ROOT / 'runtime' / 'transcripts' / 'test1-gold5.jsonl'
TARGET = ROOT / 'gold_transcripts' / 'gold_5.jsonl'

FIXED_ANSWERS = {
    # itemId of the wrong reply -> what the agent should have said
    'item_EkaXGiKgH7mRVY0BDm0gD': 'Submit a drop-off of 4 bananas for manager approval?',
}

# Manager decisions recorded in the GUI during this run (stock_movements table).
DECISIONS = [
    {'id': '5551ca57-2b75-4248-96b9-d01abe9bb6b5', 'kind': 'pickup', 'fruit': 'apples', 'quantity': 5,
     'status': 'approved', 'reason': None, 'stockBefore': 120, 'stockAfter': 115,
     'decidedAt': '2026-11-15T19:49:40.533Z',
     'say': 'Your pickup of 5 apples was approved.'},
    {'id': '937c3582-9bf1-4c7a-a041-c655e583a16e', 'kind': 'pickup', 'fruit': 'durians', 'quantity': 10,
     'status': 'rejected', 'reason': 'Insufficient stock: 0 available; 10 requested.', 'stockBefore': 0, 'stockAfter': 0,
     'decidedAt': '2026-11-15T19:50:19.293Z',
     'say': 'Your pickup of 10 durians was rejected; the manager said: "Insufficient stock: 0 available; 10 requested."'},
    {'id': '2ce4532e-1533-4e81-b6a2-9355469f17b7', 'kind': 'dropoff', 'fruit': 'bananas', 'quantity': 10,
     'status': 'approved', 'reason': None, 'stockBefore': 80, 'stockAfter': 90,
     'decidedAt': '2026-11-15T19:51:09.901Z',
     'say': 'Your drop-off of 10 bananas was approved.'},
    {'id': '12c1d195-6a08-4c78-95de-e8550289e077', 'kind': 'dropoff', 'fruit': 'durians', 'quantity': 5,
     'status': 'rejected', 'reason': 'We want any durians right now.', 'stockBefore': 0, 'stockAfter': 0,
     'decidedAt': '2026-11-15T19:51:54.087Z',
     'say': 'Your drop-off of 5 durians was rejected; the manager said: "We want any durians right now."'},
]


def shift(iso, ms):
    """ISO timestamp plus ms milliseconds (only used for small offsets inside one minute)."""
    from datetime import datetime, timedelta
    t = datetime.strptime(iso, '%Y-%m-%dT%H:%M:%S.%fZ') + timedelta(milliseconds=ms)
    return t.strftime('%Y-%m-%dT%H:%M:%S.') + f'{t.microsecond // 1000:03d}Z'


def stable_id(*parts):
    return str(uuid5(NAMESPACE_URL, 'gold_5/' + '/'.join(parts)))


def main():
    events = [json.loads(line) for line in SOURCE.read_text().splitlines() if line.strip()]
    identity = events[0]['identity']
    assert identity == {'userId': 'driver001', 'role': 'driver'}, identity

    out = []
    for e in events:
        if e['type'] == 'session_config':
            e = {**e, 'config': evaluation_config(e['config']['model'], identity['role'])}
        if e['type'] == 'message' and e['message']['itemId'] in FIXED_ANSWERS:
            e = {**e, 'message': {**e['message'], 'text': FIXED_ANSWERS[e['message']['itemId']]}}
        out.append(e)

    for d in DECISIONS:
        update = {k: d[k] for k in ('id', 'kind', 'fruit', 'quantity', 'status', 'reason', 'stockBefore', 'stockAfter', 'decidedAt')}
        out.append({'id': stable_id(d['id'], 'update'), 'at': d['decidedAt'], 'type': 'movement_update',
                    'update': update, 'identity': identity})
        said_at = shift(d['decidedAt'], 1500)
        out.append({'id': stable_id(d['id'], 'say'), 'at': shift(said_at, 300), 'type': 'message',
                    'message': {'itemId': 'gold_' + d['id'][:8], 'role': 'assistant', 'text': d['say'],
                                'status': 'final', 'timestamp': said_at},
                    'identity': identity})

    # Session start/config stay first and the end marker stays last; everything else by time.
    head, tail = out[:2], [e for e in out[2:] if e['type'] == 'session' and e['state'] == 'ended']
    body = sorted((e for e in out[2:] if e not in tail), key=lambda e: e['at'])
    TARGET.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in head + body + tail))
    print(f'wrote {TARGET.relative_to(ROOT)} ({len(head + body + tail)} events)')


if __name__ == '__main__':
    main()
