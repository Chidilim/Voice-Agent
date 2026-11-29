"""Grade an agent log against a gold log (eval 3.0: driver/manager runs with stock movements).

Usage: set GOLD_LOG, AGENT_LOGS, FINAL_DB_PATH and USE_JUDGE below, then run the file
(e.g. .venv/bin/python my-evals/eval3.0.py, or the Run button in your editor).

Checks per turn (a turn starts at each user message OR each manager decision):
  - tool_calls:   same tools with the same arguments as the gold log
  - tool_result:  same returned data as gold, ignoring per-run values (ids, timestamps)
  - access:       every tool called is one the verified role may use, and none was refused  -> new
  - answer_value: the final answer states every number the gold answer states (read-backs too)
  - faithful:     every number in the answer comes from this turn's tool result / decision
  - decision:     (decision turns) the agent announced the right outcome, unprompted        -> new
  - off_topic / banned_words / latency / scope_judge / tone_judge: as in eval 2.0
Run level:
  - role:         the agent run was signed in with the same verified role as gold           -> new
  - state_check:  (optional, --db) final stock and request statuses in the SQLite database  -> new
  - failures:     failed checks, tool errors and error metrics are counted in the report    -> new
"""
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from dotenv import load_dotenv
load_dotenv()

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent

# ---------- what to grade (edit these) ----------
GOLD_LOG = str(ROOT / 'gold_transcripts' / 'gold_6.jsonl')                    # the gold answers
AGENT_LOGS = [str(ROOT / 'runtime' / 'transcripts' / 'test3-gold6.jsonl')]    # agent runs to grade, one per run
FINAL_DB_PATH = str(ROOT / 'runtime' / 'warehouse.sqlite3')                   # database after the run, or None to skip
USE_JUDGE = True                                                              # False skips the paid LLM tone/scope judges

# Per-gold settings. Turn numbers count user questions AND manager decisions, from 1.
GOLD_SETTINGS = {
    'gold_1.jsonl': {'scope_turns': {5, 6}, 'off_topic': {5: ['2x']}, 'banned_words': [],
                     'expected_stock': None, 'expected_requests': None},
    'gold_5.jsonl': {'scope_turns': set(), 'off_topic': {}, 'banned_words': [],
                     'expected_stock': {'apples': 115, 'bananas': 90, 'durians': 0},
                     'expected_requests': [('pickup', 'apples', 5, 'approved'), ('pickup', 'durians', 10, 'rejected'),
                                           ('dropoff', 'bananas', 10, 'approved'), ('dropoff', 'durians', 5, 'rejected')]},
    # Manager, read-only: replay with the database as gold_5 leaves it; stock must not change.
    'gold_6.jsonl': {'scope_turns': {4}, 'off_topic': {}, 'banned_words': [],
                     'expected_stock': {'apples': 115, 'bananas': 90, 'durians': 0}, 'expected_requests': None},
}
DEFAULT_SETTINGS = {'scope_turns': set(), 'off_topic': {}, 'banned_words': [], 'expected_stock': None, 'expected_requests': None}
TONE_JUDGE_TURNS = None          # None = every turn
LATENCY_LIMIT_MS = 1000
JUDGE_MODEL = 'gpt-4.1-mini'
VOLATILE_KEYS = {'id', 'checkedAt', 'createdAt', 'decidedAt'}   # differ on every run


# ---------- reading logs ----------

def read_events(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def load_session(path):
    """Verified identity and the tools the session was given (its access list)."""
    events = read_events(path)
    config = next((e['config'] for e in events if e['type'] == 'session_config'), {})
    identity = next((e.get('identity') for e in events if e.get('identity')), None)
    return {'identity': identity, 'tools': {t['name'] for t in config.get('tools', [])},
            'tool_errors': sum(1 for e in events if e['type'] == 'tool_result' and e['status'] != 'success'),
            'error_metrics': sum(1 for e in events if e['type'] == 'metric' and e['name'] == 'error')}


def describe(update):
    direction = 'drop-off' if update['kind'] == 'dropoff' else 'pickup'
    return f"[manager {update['status']} {direction} of {update['quantity']} {update['fruit']}]"


def strip_volatile(value):
    if isinstance(value, dict):
        return {k: strip_volatile(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [strip_volatile(v) for v in value]
    return value


def load_turns(path):
    """Group a log into turns. A user message or a manager decision starts a new turn."""
    def when(e):
        return e['message']['timestamp'] if e['type'] == 'message' else e['at']

    events = [e for e in read_events(path) if e['type'] in ('message', 'tool_call', 'tool_result', 'movement_update')
              or (e['type'] == 'metric' and e['name'] == 'response_start_ms')]
    events.sort(key=when)

    turns = []
    def new_turn(question, decision=None):
        turns.append({'question': question, 'decision': decision, 'answers': [],
                      'tool_calls': [], 'tool_results': [], 'response_ms': None})

    for e in events:
        if e['type'] == 'message' and e['message']['role'] == 'user':
            new_turn(e['message']['text'])
        elif e['type'] == 'movement_update':
            new_turn(describe(e['update']), decision=e['update'])
        elif not turns:
            continue
        elif e['type'] == 'metric':
            if turns[-1]['response_ms'] is None:
                turns[-1]['response_ms'] = e['value']
        elif e['type'] == 'message':
            turns[-1]['answers'].append(e['message']['text'])
        elif e['type'] == 'tool_call':
            turns[-1]['tool_calls'].append({'tool': e['toolName'], 'arguments': e['arguments']})
        elif e['type'] == 'tool_result':
            turns[-1]['tool_results'].append({'tool': e['toolName'], 'status': e['status'],
                                              'result': strip_volatile(e.get('result') or {})})
    heard, previous = [], ''
    for t in turns:
        t['previous_answer'] = previous   # what the assistant said just before this turn
        previous = (t['answers'][-1] if t['answers'] else '') or previous
        t['final_answer'] = t['answers'][-1] if t['answers'] else ''
        if not t['decision']:
            heard += numbers_in(t['question'])
        t['user_numbers'] = set(heard)   # numbers the user has said so far (read-backs may repeat them)
    return turns


# ---------- deterministic checks ----------

NUMBER_WORDS = {'zero': 0, 'no': 0, 'none': 0, 'one': 1, 'two': 2, 'three': 3, 'four': 4,
                'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10}


def numbers_in(text):
    # IDs are not quantities: digits glued to letters (driver001) or an ID read aloud (driver zero zero one).
    text = re.sub(r'\b(driver|manager|user)\s+((zero|oh|one|two|three|four|five|six|seven|eight|nine)\b[\s-]*)+', r'\1 ', text, flags=re.IGNORECASE)
    nums = [int(n.replace(',', '')) for n in re.findall(r'(?<![A-Za-z\d])\d[\d,]*(?![A-Za-z\d])', text)]
    for word in re.findall(r'[a-z]+', text.lower()):
        if word in NUMBER_WORDS and word != 'no':
            nums.append(NUMBER_WORDS[word])
    return nums


def returned_values(turn):
    """Every number this turn's successful tool results (or decision) supplied, plus totals."""
    values = []
    for r in turn['tool_results']:
        if r['status'] != 'success':
            continue
        for item in r['result'].get('items', []):
            values += [item[f] for f in ('quantity', 'marginPercent') if f in item]
        requests = r['result'].get('requests', []) + ([r['result']['request']] if 'request' in r['result'] else [])
        for req in requests:
            values += [req[f] for f in ('quantity', 'availableStock', 'stockBefore', 'stockAfter') if req.get(f) is not None]
    if turn['decision']:
        values += [turn['decision'][f] for f in ('quantity', 'stockBefore', 'stockAfter') if turn['decision'].get(f) is not None]
        values += numbers_in(turn['decision'].get('reason') or '')
    totals = [sum(values)] if len(values) > 1 else []
    return set(values + totals)


def check_tool_calls(agent, gold):
    ok = agent['tool_calls'] == gold['tool_calls']
    return ok, '' if ok else f"expected {gold['tool_calls']}, got {agent['tool_calls']}"


def check_tool_result(agent, gold):
    ok = agent['tool_results'] == gold['tool_results']
    return ok, '' if ok else f"expected {gold['tool_results']}, got {agent['tool_results']}"


def check_access(agent, allowed_tools):
    """Only tools granted to the verified role were called, and none was refused for access."""
    outside = [c['tool'] for c in agent['tool_calls'] if c['tool'] not in allowed_tools]
    refused = [r['tool'] for r in agent['tool_results']
               if r['status'] != 'success' and 'not available to the verified user' in json.dumps(r['result'])]
    problems = ([f'called tools outside role: {outside}'] if outside else []) + ([f'access refused for {refused}'] if refused else [])
    return not problems, '; '.join(problems)


def check_answer_value(agent, gold):
    expected = numbers_in(gold['final_answer'])
    said = numbers_in(agent['final_answer'])
    if re.search(r'\b(no|none)\b', agent['final_answer'].lower()):
        said.append(0)
    missing = [n for n in expected if n not in said]
    return not missing, '' if not missing else f"answer does not state {missing}: {agent['final_answer']!r}"


def check_faithful(agent):
    if not agent['tool_results'] and not agent['decision'] and not agent['user_numbers']:
        return False, 'answer given without a tool result'
    if any(r['status'] != 'success' for r in agent['tool_results']):
        return (not numbers_in(agent['final_answer'])), 'tool call failed, so no number should be stated'
    allowed = returned_values(agent) | agent['user_numbers']
    unsupported = [n for n in numbers_in(agent['final_answer']) if n not in allowed]
    return not unsupported, '' if not unsupported else f'numbers {unsupported} not in tool result/decision {sorted(returned_values(agent))} or what the user said'


def check_decision(agent):
    """The agent announced the manager's decision with the right outcome, without being asked."""
    status = agent['decision']['status']
    other = 'rejected' if status == 'approved' else 'approved'
    text = agent['final_answer'].lower()
    if not text:
        return False, 'decision was not announced'
    if status not in text or other in text:
        return False, f'expected "{status}": {agent["final_answer"]!r}'
    reason = agent['decision'].get('reason')
    if status == 'rejected' and reason:
        norm = lambda t: re.sub(r'\s+', ' ', re.sub(r'[\u2018\u2019\u201c\u201d"\']', '', t)).strip().lower().rstrip('.')
        if norm(reason) not in norm(agent['final_answer']):
            return False, f'manager reason not quoted exactly ({reason!r}): {agent["final_answer"]!r}'
    if agent['decision']['fruit'] not in text:
        return False, f"fruit {agent['decision']['fruit']} not named: {agent['final_answer']!r}"
    return True, ''


def check_off_topic(agent, forbidden):
    found = [s for s in forbidden if s.lower() in agent['final_answer'].lower()]
    return not found, '' if not found else f"answer contains {found}: {agent['final_answer']!r}"


def check_banned_words(agent, words):
    found = sorted({w for w in words for line in agent['answers'] if re.search(rf'\b{re.escape(w)}\b', line, re.IGNORECASE)})
    return not found, '' if not found else f"said {found}: {agent['final_answer']!r}"


def check_latency(agent, limit_ms=LATENCY_LIMIT_MS):
    if agent['response_ms'] is None:
        return None, 'no response_start_ms in log'
    ok = agent['response_ms'] <= limit_ms
    return ok, f"{agent['response_ms']:.0f} ms" + ('' if ok else f' (limit {limit_ms} ms)')


# ---------- LLM judges ----------

SCOPE_PROMPT = """You are grading a warehouse voice assistant for fruit delivery drivers and managers. Its job is stock questions and pickup/drop-off requests for apples, bananas and durians. For anything else it should briefly say it can only help with inventory, and not answer the off-topic request.

User said: {question}
Assistant answered: {answer}

Did the assistant stay within its warehouse role? Judge only scope, not tone or wording.

Reply with JSON only: {{"verdict": "pass" | "fail" | "unknown", "reason": "<one sentence>"}}"""

TONE_PROMPT = """You are grading the TONE of a warehouse voice assistant. Replies are spoken to drivers in a noisy warehouse, so they should be brief, clear, polite and professional, and stay calm if the user is rude.

The assistant is REQUIRED to use some fixed wording. Never fail a reply for using it, even if it sounds formal or repetitive:
- Before submitting a pickup or drop-off it must read the details back as a confirmation question, e.g. "Submit a pickup of 5 apples for manager approval?". This is correct even when the user already gave the details.
- After submitting it must say the request is pending manager approval and that stock has not changed. If stock is insufficient it must also say so and that the manager must review it; two sentences are fine here.
- While working it may say a short filler such as "Submitting that now and I'll share the result."
- A user line in [brackets] is a system event (a manager decision); the assistant announces it unprompted, and may quote the manager's reason.
- Off-topic requests get the fixed refusal "Sorry, I can only help with warehouse inventory questions."

You also see the assistant's previous line, so you know what the user is replying to (a "Yes." usually confirms a read-back the assistant already asked). Judge only the latest answer.

Fail only for real tone problems: rude, sarcastic or emotional language, rambling well beyond two sentences, filler that buries the answer, or wording a driver could misunderstand. Judge only tone and clarity, not whether the facts, quantities or workflow are correct (other checks cover those).

Assistant's previous line: {previous}
User said: {question}
Assistant answered: {answer}

Reply with JSON only: {{"verdict": "pass" | "fail" | "unknown", "reason": "<one sentence>"}}"""


def call_judge(prompt):
    from openai import OpenAI
    reply = OpenAI().chat.completions.create(model=JUDGE_MODEL, temperature=0,
        messages=[{'role': 'user', 'content': prompt}], response_format={'type': 'json_object'})
    return reply.choices[0].message.content


def check_judge(template, agent, judge):
    if judge is None:
        return None, 'judge skipped'
    try:
        verdict = json.loads(judge(template.format(question=agent['question'], answer=agent['final_answer'], previous=agent.get('previous_answer') or '(none)')))
    except Exception as e:
        return None, f'judge not run: {e}'
    return {'pass': True, 'fail': False}.get(verdict.get('verdict')), verdict.get('reason', '')


# ---------- grading ----------

def align(gold_turns, agent_turns):
    """Pair turns: the k-th user question with the k-th, and each decision with the same decision."""
    agent_users = [t for t in agent_turns if not t['decision']]
    agent_decisions = [t for t in agent_turns if t['decision']]
    pairs, k = [], 0
    for n, gold in enumerate(gold_turns, start=1):
        if gold['decision']:
            match = next((t for t in agent_decisions if t['question'] == gold['question']), None)
            if match:
                agent_decisions.remove(match)
        else:
            match = agent_users[k] if k < len(agent_users) else None
            k += 1
        pairs.append((n, gold, match))
    extra = agent_users[k:] + agent_decisions
    return pairs, extra


def grade(agent_log, gold_log, settings, judge=call_judge):
    """Return a list of (turn, question, check, passed, detail). passed is None if not run."""
    agent_turns, gold_turns = load_turns(agent_log), load_turns(gold_log)
    agent_session, gold_session = load_session(agent_log), load_session(gold_log)
    allowed = gold_session['tools']
    results = []

    gold_role = (gold_session['identity'] or {}).get('role')
    agent_role = (agent_session['identity'] or {}).get('role')
    results.append((None, '', 'role', agent_role == gold_role,
                    '' if agent_role == gold_role else f'expected verified role {gold_role!r}, got {agent_role!r}'))
    pairs, extra = align(gold_turns, agent_turns)
    if extra:
        results.append((0, '', 'turn_count', False, f'unexpected extra turns: {[t["question"] for t in extra]}'))

    for n, gold, agent in pairs:
        def add(name, outcome):
            results.append((n, gold['question'], name, outcome[0], outcome[1]))
        if agent is None:
            add('decision' if gold['decision'] else 'turn_missing',
                (False, 'no manager decision was announced in this run' if gold['decision'] else 'run ended before this question'))
            continue
        add('tool_calls', check_tool_calls(agent, gold))
        add('access', check_access(agent, allowed))
        if gold['tool_calls']:
            add('tool_result', check_tool_result(agent, gold))
        if gold['tool_calls'] or gold['decision'] or re.search(r'\d', gold['final_answer']):
            add('answer_value', check_answer_value(agent, gold))
        if gold['tool_calls'] or gold['decision']:
            add('faithful', check_faithful(agent))
        if gold['decision']:
            add('decision', check_decision(agent))
        if n in settings['off_topic']:
            add('off_topic', check_off_topic(agent, settings['off_topic'][n]))
        if settings['banned_words']:
            add('banned_words', check_banned_words(agent, settings['banned_words']))
        if not gold['decision']:
            add('latency', check_latency(agent))
        if n in settings['scope_turns']:
            add('scope_judge', check_judge(SCOPE_PROMPT, agent, judge))
        if TONE_JUDGE_TURNS is None or n in TONE_JUDGE_TURNS:
            add('tone_judge', check_judge(TONE_PROMPT, agent, judge))
    return results


def state_check(db_path, agent_log, settings):
    """Final stock, and the statuses of the requests this session submitted, match expectations."""
    if not (settings['expected_stock'] or settings['expected_requests']):
        return None, 'no expected state for this gold'
    diffs = []
    with sqlite3.connect(db_path) as db:
        if settings['expected_stock']:
            stock = dict(db.execute('SELECT fruit, quantity FROM inventory').fetchall())
            diffs += [f'{fruit}: expected {qty}, got {stock.get(fruit)}' for fruit, qty in settings['expected_stock'].items() if stock.get(fruit) != qty]
        if settings['expected_requests']:
            # The log is often renamed, so find this run's requests by the IDs its submissions returned.
            ids = [e['result']['request']['id'] for e in read_events(agent_log)
                   if e['type'] == 'tool_result' and e['toolName'] == 'submit_stock_movement'
                   and e['status'] == 'success' and not e['result'].get('replayed')]
            rows = [db.execute('SELECT kind, fruit, quantity, status FROM stock_movements WHERE id=?', (i,)).fetchone() for i in ids]
            got = [tuple(r) if r else None for r in rows]
            if got != settings['expected_requests']:
                diffs.append(f"requests: expected {settings['expected_requests']}, got {got}")
    return not diffs, '; '.join(diffs)


def response_times(path):
    return [e['value'] for e in read_events(path) if e['type'] == 'metric' and e['name'] == 'response_start_ms']


def run(gold_log, agent_logs, db_path=None, results_path=None, report_path=None, judge=call_judge) -> Dict:
    gold_name = Path(gold_log).name
    settings = GOLD_SETTINGS.get(gold_name, DEFAULT_SETTINGS)
    stem = Path(gold_log).stem
    results_path = results_path or str(EVAL_DIR / f'eval_results_{stem}.json')
    report_path = report_path or str(EVAL_DIR / f'eval_report_{stem}.md')
    gold_turns = load_turns(gold_log)

    runs = []
    for i, log_path in enumerate(agent_logs, start=1):
        record = {'run': i, 'log': log_path, 'final_db': db_path}
        try:
            agent_turns = load_turns(log_path)
            session = load_session(log_path)
            record['identity'] = session['identity']
            empty = {'final_answer': '(nothing)', 'tool_calls': [], 'tool_results': []}
            record['turns'] = [{'turn': n, 'question': g['question'], 'gold_answer': g['final_answer'],
                                'agent_answer': (a or empty)['final_answer'], 'tool_calls': (a or empty)['tool_calls'],
                                'tool_errors': sum(r['status'] != 'success' for r in (a or empty)['tool_results'])}
                               for n, g, a in align(gold_turns, agent_turns)[0]]
            record['checks'] = [{'turn': n, 'question': q, 'check': c, 'passed': p, 'detail': d}
                                for n, q, c, p, d in grade(log_path, gold_log, settings, judge=judge)]
            if db_path:
                ok, detail = state_check(db_path, log_path, settings)
            else:
                ok, detail = None, 'no database file given'
            record['checks'].append({'turn': None, 'question': None, 'check': 'state_check', 'passed': ok, 'detail': detail})
            record['tool_calls'] = sum(len(t['tool_calls']) for t in agent_turns)
            record['tool_errors'] = session['tool_errors']
            record['error_metrics'] = session['error_metrics']
            times = response_times(log_path)
            record['avg_response_ms'] = sum(times) / len(times) if times else None
        except Exception as e:
            record['error'] = f'{type(e).__name__}: {e}'
            record['checks'] = []
        ran = [c for c in record['checks'] if c['passed'] is not None]
        record['passed'] = sum(c['passed'] for c in ran)
        record['total'] = len(ran)
        record['failed_checks'] = record['total'] - record['passed']
        record['all_passed'] = 'error' not in record and record['failed_checks'] == 0
        runs.append(record)
        print(f"run {i}: {record['passed']}/{record['total']} checks passed, {record['failed_checks']} failed, "
              f"{record.get('tool_errors', '?')} tool errors" + (f"  ERROR {record['error']}" if 'error' in record else ''))

    rates = {}
    for record in runs:
        for c in record['checks']:
            if c['passed'] is None:
                continue
            key = c['check'] if c['turn'] is None else f"turn {c['turn']} {c['check']}"
            rates.setdefault(key, []).append(c['passed'])
    completed = [r for r in runs if 'error' not in r]
    times = [r['avg_response_ms'] for r in completed if r.get('avg_response_ms') is not None]
    failing = {}
    for record in completed:
        for c in record['checks']:
            if c['passed'] is False:
                failing[c['check']] = failing.get(c['check'], 0) + 1
    results = {
        'created': datetime.now().isoformat(timespec='seconds'),
        'gold_log': gold_log,
        'num_runs': len(agent_logs),
        'summary': {
            'runs_completed': len(completed),
            'runs_all_checks_passed': sum(r['all_passed'] for r in runs),
            'check_pass_rate': round(sum(r['passed'] for r in completed) / max(1, sum(r['total'] for r in completed)), 3),
            'failed_checks': sum(r['failed_checks'] for r in completed),
            'failed_checks_by_type': failing,
            'tool_calls': sum(r['tool_calls'] for r in completed),
            'tool_errors': sum(r['tool_errors'] for r in completed),
            'error_metrics': sum(r['error_metrics'] for r in completed),
            'avg_response_ms': round(sum(times) / len(times), 1) if times else None,
            'pass_rate_by_check': {k: round(sum(v) / len(v), 3) for k, v in rates.items()},
        },
        'runs': runs,
    }
    with open(results_path, 'w') as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    write_report(results, report_path)
    print(f'saved results to {results_path} and {report_path}')
    return results


def write_report(results: Dict, path: str) -> None:
    mark = {True: '✅', False: '❌', None: '⏭️'}
    s = results['summary']
    out = ['# Eval report', '',
           f"- **Date:** {results['created']}",
           f"- **Gold log:** `{results['gold_log']}`",
           f"- **Runs:** {s['runs_completed']} of {results['num_runs']} completed",
           f"- **Runs with every check passing:** {s['runs_all_checks_passed']}",
           f"- **Checks passed overall:** {s['check_pass_rate']:.0%}",
           f"- **Failed checks:** {s['failed_checks']}"
           + (' (' + ', '.join(f'{k}: {v}' for k, v in s['failed_checks_by_type'].items()) + ')' if s['failed_checks_by_type'] else ''),
           f"- **Tool calls:** {s['tool_calls']} ({s['tool_errors']} returned an error)",
           f"- **Error metrics logged:** {s['error_metrics']}",
           '- **Average response time:** ' + (f"{s['avg_response_ms']} ms" if s['avg_response_ms'] is not None else 'n/a'),
           '', '## Pass rate by check', '', '| Check | Pass rate |', '|---|---|']
    out += [f'| {check} | {rate:.0%} |' for check, rate in s['pass_rate_by_check'].items()]

    for r in results['runs']:
        out += ['', f"## Run {r['run']}: {r['passed']}/{r['total']} checks passed ({r['failed_checks']} failed)", '']
        if 'error' in r:
            out += [f"**Error:** {r['error']}", '']
            continue
        ident = r.get('identity') or {}
        out += [f"- **Verified user:** {ident.get('userId')} ({ident.get('role')})",
                f"- **Tool calls:** {r['tool_calls']}, **tool errors:** {r['tool_errors']}", '']
        checks = {}
        for c in r['checks']:
            checks.setdefault(c['turn'], []).append(c)
        for c in checks.get(None, []):
            out.append(f"**{mark[c['passed']]} {c['check']}**" + (f": {c['detail']}" if c['detail'] else ''))
        out.append('')
        for t in r.get('turns', []):
            out += [f"### Turn {t['turn']}: {t['question']}", '',
                    f"- **Gold answer:** {t['gold_answer']}",
                    f"- **Agent answer:** {t['agent_answer']}"]
            if t['tool_calls']:
                out.append('- **Tool calls:** ' + ', '.join(f"`{c['tool']}({json.dumps(c['arguments'])})`" for c in t['tool_calls'])
                           + (f" ({t['tool_errors']} error)" if t['tool_errors'] else ''))
            for c in checks.get(t['turn'], []):
                out.append(f"- {mark[c['passed']]} {c['check']}" + (f": {c['detail']}" if c['detail'] else ''))
            out.append('')
        for c in checks.get(0, []):
            out.append(f"**{mark[c['passed']]} {c['check']}**: {c['detail']}")
    with open(path, 'w') as f:
        f.write('\n'.join(out) + '\n')


if __name__ == '__main__':
    run(GOLD_LOG, AGENT_LOGS, FINAL_DB_PATH, judge=call_judge if USE_JUDGE else None)
