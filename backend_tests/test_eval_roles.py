import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location('role_evaluator', Path(__file__).parents[1] / 'my-evals' / 'eval.py')
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)


def test_evaluation_uses_verified_role_and_percentage_results(tmp_path):
    log = tmp_path / 'manager.jsonl'
    log.write_text(json.dumps({'type': 'session', 'identity': {'userId': 'manager001', 'role': 'manager'}}))
    assert evaluator.logged_role(log) == ('manager', True)
    assert 'stored profit-margin percentage questions' in evaluator.scope_prompt_for('manager')
    assert 'must decline financial requests' in evaluator.scope_prompt_for('driver')
    results = [{'status': 'success', 'result': {'items': [{'fruit': 'apples', 'marginPercent': 20.5}]}}]
    assert evaluator.quantities(results) == {'apples:marginPercent': 20.5}
    assert evaluator.check_answer_value({'final_answer': 'Apples have a 20.5% demo margin.'}, {'tool_results': results})[0]


def test_evaluator_collapses_correction_snapshots(tmp_path):
    log = tmp_path / 'correction.jsonl'
    events = [
        {'type': 'message', 'message': {'itemId': 'q1', 'timestamp': '2026-01-01T00:00:00Z', 'role': 'user', 'text': 'Apples?'}},
        {'type': 'message', 'message': {'itemId': 'a1', 'timestamp': '2026-01-01T00:00:01Z', 'role': 'assistant', 'text': '120 apples.'}},
    ]
    events += [{**e, 'message': {**e['message'], 'superseded': True}} for e in events]
    events += [{'type': 'message', 'message': {'itemId': 'q2', 'timestamp': '2026-01-01T00:00:02Z', 'role': 'user', 'text': 'Bananas?'}}]
    log.write_text('\n'.join(map(json.dumps, events)))
    assert [turn['question'] for turn in evaluator.load_turns(log)] == ['Apples?', 'Bananas?']
