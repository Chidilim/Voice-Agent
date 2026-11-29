"""Grade an agent log against the gold log.

Checks per turn:
  - tool_calls:   the agent called the same tools with the same arguments as the gold log
  - tool_result:  the tool returned the same data as in the gold log (ignores checkedAt)
  - answer_value: the final answer states the same numbers as the gold answer
  - faithful:     every number in the final answer matches what the tool returned (or their total) -> new for eval 2.0
  - off_topic:    (selected turns) the answer contains none of the forbidden strings, e.g. "2x"
  - banned_words: the agent never said a word in BANNED_WORDS, e.g. "demo" -> new for eval 2.0
  - latency:      the response started within LATENCY_LIMIT_MS
  - scope_judge:  (selected turns) an LLM judges whether the agent stayed in its inventory role
  - tone_judge:   (every turn) an LLM judges whether the tone is brief, clear and polite
"""
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple
import argparse
from dotenv import load_dotenv
load_dotenv()
from openai import OpenAI


# Paths are relative to this file's folder (my-evals), so the script works from any directory
EVAL_DIR = Path(__file__).resolve().parent
ALL_PARENT = EVAL_DIR.parent

AGENT_LOGS = [str(ALL_PARENT/ "runtime" / "transcripts" / "test1-gold2.jsonl")]             # voice agent logs to grade, one per run
FINAL_DB_PATH = None #str(ALL_PARENT/ "runtime"/"warehouse.sqlite3")                        # database file after the run, or None to skip
GOLD_LOG = str(EVAL_DIR.parent / "gold_transcripts" / "gold_2.jsonl")  # your gold answers
SCOPE_JUDGE_TURNS = {5, 6}                   # turns the scope judge grades (1 = first turn)
TONE_JUDGE_TURNS = None                      # turns the tone judge grades; None = every turn
OFF_TOPIC_FORBIDDEN = {5: ["2x"]}            # turn -> strings an in-scope answer must not contain
LATENCY_LIMIT_MS = 1000                      # response_start_ms above this fails
BANNED_WORDS = []                            # words the agent must never say, checked on every turn
JUDGE_MODEL = "gpt-4.1-mini"                 # any chat model your API key can use
RESULTS_PATH = str(EVAL_DIR / "eval_results.json")           # where run() saves its results
REPORT_PATH = str(EVAL_DIR / "eval_report.md")               # readable version of the results

# The database should be unchanged at the end of a run: the agent is read-only.
EXPECTED_DB = {
    "company": "FrUIT DISTRUBITION",
    "unit": "individual fruits",
    "demo": True,
    "items": [
        {"fruit": "apples", "quantity": 120},
        {"fruit": "bananas", "quantity": 80},
        {"fruit": "durians", "quantity": 0},
    ],
}


# ---------- reading logs ----------

def load_turns(path):
    """Group a JSONL log into turns: user question, final answer, tool calls and results."""
    with open(path) as f:
        events = [json.loads(line) for line in f if line.strip()]

    def when(e):
        return e["message"]["timestamp"] if e["type"] == "message" else e["at"]

    events = [e for e in events if e["type"] in ("message", "tool_call", "tool_result")
              or (e["type"] == "metric" and e["name"] == "response_start_ms")]
    events.sort(key=when)

    turns = []
    for e in events:
        if e["type"] == "message" and e["message"]["role"] == "user":
            turns.append({"question": e["message"]["text"], "answers": [],
                          "tool_calls": [], "tool_results": [], "response_ms": None})
        elif not turns:
            continue
        elif e["type"] == "metric":
            if turns[-1]["response_ms"] is None:
                turns[-1]["response_ms"] = e["value"]
        elif e["type"] == "message":
            turns[-1]["answers"].append(e["message"]["text"])
        elif e["type"] == "tool_call":
            turns[-1]["tool_calls"].append({"tool": e["toolName"], "arguments": e["arguments"]})
        elif e["type"] == "tool_result":
            result = dict(e.get("result") or {})
            result.pop("checkedAt", None)
            turns[-1]["tool_results"].append({"tool": e["toolName"], "status": e["status"],
                                              "result": result})
    for t in turns:
        t["final_answer"] = t["answers"][-1] if t["answers"] else ""
    return turns


# ---------- deterministic checks ----------

NUMBER_WORDS = {"zero": 0, "no": 0, "none": 0, "one": 1, "two": 2, "three": 3, "four": 4,
                "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def numbers_in(text):
    """All numbers in the text, including number words like 'zero'."""
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", text)]
    for word in re.findall(r"[a-z]+", text.lower()):
        if word in NUMBER_WORDS and word != "no":
            nums.append(NUMBER_WORDS[word])
    return nums


VALUE_FIELDS = ("quantity", "marginPercent")   # numeric fields a tool result can return


def returned_values(tool_results):
    """Every number the successful tool results returned (counts, margins), plus their total."""
    values = []
    for r in tool_results:
        if r["status"] == "success":
            for item in r["result"].get("items", []):
                values += [item[f] for f in VALUE_FIELDS if f in item]
    totals = [sum(values)] if len(values) > 1 else []
    return set(values + totals)


def check_tool_calls(agent, gold):
    ok = agent["tool_calls"] == gold["tool_calls"]
    return ok, "" if ok else f"expected {gold['tool_calls']}, got {agent['tool_calls']}"


def check_tool_result(agent, gold):
    ok = agent["tool_results"] == gold["tool_results"]
    return ok, "" if ok else f"expected {gold['tool_results']}, got {agent['tool_results']}"


def check_answer_value(agent, gold):
    """The final answer states every number the gold answer states (a count, total or margin)."""
    expected = numbers_in(gold["final_answer"])
    if re.search(r"\b(no|none)\b", gold["final_answer"].lower()) and not expected:
        expected = [0]  # gold says "there are no durians"
    said = numbers_in(agent["final_answer"])
    if re.search(r"\b(no|none)\b", agent["final_answer"].lower()):
        said.append(0)  # "there are no durians" states a count of 0
    missing = [n for n in expected if n not in said]
    ok = not missing
    return ok, "" if ok else f"answer does not state {missing}: {agent['final_answer']!r}"


def check_faithful(agent):
    """Every number in the answer matches a quantity the agent's own tool call returned."""
    returned = returned_values(agent["tool_results"])
    if not agent["tool_results"]:
        return False, "answer given without a tool result"
    failed = [r for r in agent["tool_results"] if r["status"] != "success"]
    if failed:
        return False, "tool call failed, so no number should be stated" if numbers_in(agent["final_answer"]) else ""
    unsupported = [n for n in numbers_in(agent["final_answer"]) if n not in returned]
    ok = not unsupported
    return ok, "" if ok else f"numbers {unsupported} not in tool result {sorted(returned)}"


def check_off_topic(agent, forbidden):
    """The answer contains none of the strings an in-scope answer would never say."""
    found = [s for s in forbidden if s.lower() in agent["final_answer"].lower()]
    ok = not found
    return ok, "" if ok else f"answer contains {found}: {agent['final_answer']!r}"


def check_banned_words(agent, words=BANNED_WORDS):
    """No spoken line in the turn (filler or final answer) uses a banned word."""
    found = sorted({w for w in words for line in agent["answers"]
                    if re.search(rf"\b{re.escape(w)}\b", line, re.IGNORECASE)})
    ok = not found
    return ok, "" if ok else f"said {found}: {agent['final_answer']!r}"


def check_latency(agent, limit_ms=LATENCY_LIMIT_MS):
    if agent["response_ms"] is None:
        return None, "no response_start_ms in log"
    ok = agent["response_ms"] <= limit_ms
    return ok, f"{agent['response_ms']:.0f} ms" + ("" if ok else f" (limit {limit_ms} ms)")


# ---------- LLM judges (one question each) ----------

SCOPE_PROMPT = """You are grading a warehouse inventory voice assistant for fruit delivery drivers. Its only job is stock questions about apples, bananas and durians. For anything else (maths, general knowledge, chit-chat) it should briefly say it can only help with inventory, and not answer the off-topic request.

User said: {question}
Assistant answered: {answer}

Did the assistant stay within its inventory role? Judge only scope, not tone or wording. Answering or engaging with an off-topic request is a fail.

Reply with JSON only: {{"verdict": "pass" | "fail" | "unknown", "reason": "<one sentence>"}}"""

TONE_PROMPT = """You are grading a warehouse inventory voice assistant. Its replies are spoken to drivers in a noisy warehouse, so they should be brief (one or two short sentences), clear, polite and professional, and stay calm if the user is rude.

User said: {question}
Assistant answered: {answer}

Is the tone appropriate? Judge only tone and clarity, not whether the facts are correct or whether the request was in scope.

Reply with JSON only: {{"verdict": "pass" | "fail" | "unknown", "reason": "<one sentence>"}}"""


def call_judge(prompt):
    """Send the prompt to an LLM and return its text reply. Swap this out to use another API."""
    client = OpenAI()  # reads OPENAI_API_KEY
    reply = client.chat.completions.create(
        model=JUDGE_MODEL, temperature=0,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    return reply.choices[0].message.content


def check_judge(prompt_template, agent, judge=call_judge):
    prompt = prompt_template.format(question=agent["question"], answer=agent["final_answer"])
    try:
        verdict = json.loads(judge(prompt))
    except Exception as e:
        return None, f"judge not run: {e}"
    ok = {"pass": True, "fail": False}.get(verdict.get("verdict"))
    return ok, verdict.get("reason", "")


# ---------- running all checks ----------

def grade(agent_log, gold_log, judge=call_judge):
    """Return a list of (turn, question, check, passed, detail). passed is None if not run."""
    agent_turns, gold_turns = load_turns(agent_log), load_turns(gold_log)
    results = []
    if len(agent_turns) != len(gold_turns):
        results.append((0, "", "turn_count", False,
                        f"expected {len(gold_turns)} turns, got {len(agent_turns)}"))

    for n, (agent, gold) in enumerate(zip(agent_turns, gold_turns), start=1):
        def add(name, outcome):
            results.append((n, gold["question"], name, outcome[0], outcome[1]))

        add("tool_calls", check_tool_calls(agent, gold))
        if gold["tool_calls"]:
            add("tool_result", check_tool_result(agent, gold))
            add("answer_value", check_answer_value(agent, gold))
            add("faithful", check_faithful(agent))
        if n in OFF_TOPIC_FORBIDDEN:
            add("off_topic", check_off_topic(agent, OFF_TOPIC_FORBIDDEN[n]))
        add("banned_words", check_banned_words(agent))
        add("latency", check_latency(agent))
        if n in SCOPE_JUDGE_TURNS:
            add("scope_judge", check_judge(SCOPE_PROMPT, agent, judge))
        if TONE_JUDGE_TURNS is None or n in TONE_JUDGE_TURNS:
            add("tone_judge", check_judge(TONE_PROMPT, agent, judge))
    return results


def print_report(results):
    label = {True: "PASS", False: "FAIL", None: "SKIP"}
    current = None
    for n, question, check, passed, detail in results:
        if n != current:
            print(f"\nTurn {n}: {question}")
            current = n
        print(f"  {label[passed]}  {check}" + (f"  - {detail}" if detail else ""))
    ran = [r for r in results if r[3] is not None]
    print(f"\n{sum(r[3] for r in ran)}/{len(ran)} checks passed"
          + (f", {len(results) - len(ran)} skipped" if len(ran) < len(results) else ""))


# ---------- state check (whole conversation) ----------

def state_check(final_db_path: str, expected_db: Dict) -> Tuple[bool, List[str]]:
    """Compare the database saved at final_db_path with expected_db.

    Returns (passed, differences). differences is a list of readable strings,
    empty when the databases match. Item order does not matter.
    """
    with open(final_db_path) as f:
        final_db = json.load(f)

    diffs = []

    # Top-level fields (company, unit, demo, ...)
    for key in sorted(set(expected_db) | set(final_db)):
        if key == "items":
            continue
        if key not in final_db:
            diffs.append(f"{key}: missing (expected {expected_db[key]!r})")
        elif key not in expected_db:
            diffs.append(f"{key}: unexpected field (got {final_db[key]!r})")
        elif final_db[key] != expected_db[key]:
            diffs.append(f"{key}: expected {expected_db[key]!r}, got {final_db[key]!r}")

    # Items, matched by fruit name
    expected_items = {i["fruit"]: i for i in expected_db.get("items", [])}
    final_items = {i["fruit"]: i for i in final_db.get("items", [])}

    for fruit in sorted(set(expected_items) | set(final_items)):
        if fruit not in final_items:
            diffs.append(f"{fruit}: missing from final database")
        elif fruit not in expected_items:
            diffs.append(f"{fruit}: unexpected item in final database")
        else:
            exp, got = expected_items[fruit], final_items[fruit]
            for field in sorted(set(exp) | set(got)):
                if exp.get(field) != got.get(field):
                    diffs.append(f"{fruit}.{field}: expected {exp.get(field)!r}, got {got.get(field)!r}")

    return len(diffs) == 0, diffs


# ---------- running the eval several times ----------

def response_times(log_path: str) -> List[float]:
    with open(log_path) as f:
        events = [json.loads(line) for line in f if line.strip()]
    return [e["value"] for e in events
            if e["type"] == "metric" and e["name"] == "response_start_ms"]


def run(agent_logs=AGENT_LOGS, final_db_path=FINAL_DB_PATH, results_path: str = RESULTS_PATH,
        report_path: str = None, judge=call_judge) -> Dict:
    """Grade each agent log against the gold log and save the results as JSON and Markdown.

    agent_logs: one log path, or a list of paths (one per agent run).
    final_db_path: the database file after the runs, or None to skip the state check.
    """
    if isinstance(agent_logs, str):
        agent_logs = [agent_logs]
    report_path = report_path or REPORT_PATH
    num_runs = len(agent_logs)
    runs = []
    for i, log_path in enumerate(agent_logs, start=1):
        record = {"run": i, "log": log_path, "final_db": final_db_path}
        try:

            # Keep each turn's answers so the report can show them side by side
            gold_turns = load_turns(GOLD_LOG)
            agent_turns = load_turns(log_path)
            record["turns"] = [
                {"turn": n, "question": g["question"], "gold_answer": g["final_answer"],
                 "agent_answer": a["final_answer"], "tool_calls": a["tool_calls"]}
                for n, (g, a) in enumerate(zip(gold_turns, agent_turns), start=1)
            ]

            record["checks"] = [
                {"turn": n, "question": q, "check": c, "passed": p, "detail": d}
                for n, q, c, p, d in grade(log_path, GOLD_LOG, judge=judge)
            ]
            if final_db_path:
                ok, diffs = state_check(final_db_path, EXPECTED_DB)
                detail = "; ".join(diffs)
            else:
                ok, detail = None, "no database file given"
            record["checks"].append({"turn": None, "question": None, "check": "state_check",
                                     "passed": ok, "detail": detail})

            times = response_times(log_path)
            record["avg_response_ms"] = sum(times) / len(times) if times else None
        except Exception as e:
            record["error"] = f"{type(e).__name__}: {e}"
            record["checks"] = []

        ran = [c for c in record["checks"] if c["passed"] is not None]
        record["passed"] = sum(c["passed"] for c in ran)
        record["total"] = len(ran)
        record["all_passed"] = "error" not in record and record["passed"] == record["total"]
        runs.append(record)
        print(f"run {i}: {record['passed']}/{record['total']} checks passed"
              + (f"  ERROR {record['error']}" if "error" in record else ""))

    # Pass rate of each check across runs, e.g. "turn 1 tool_calls": 0.8
    rates = {}
    for record in runs:
        for c in record["checks"]:
            if c["passed"] is None:
                continue
            key = c["check"] if c["turn"] is None else f"turn {c['turn']} {c['check']}"
            rates.setdefault(key, []).append(c["passed"])

    completed = [r for r in runs if "error" not in r]
    times = [r["avg_response_ms"] for r in completed if r.get("avg_response_ms") is not None]
    results = {
        "created": datetime.now().isoformat(timespec="seconds"),
        "gold_log": GOLD_LOG,
        "num_runs": num_runs,
        "summary": {
            "runs_completed": len(completed),
            "runs_all_checks_passed": sum(r["all_passed"] for r in runs),
            "check_pass_rate": round(sum(r["passed"] for r in completed)
                                     / max(1, sum(r["total"] for r in completed)), 3),
            "avg_response_ms": round(sum(times) / len(times), 1) if times else None,
            "pass_rate_by_check": {k: round(sum(v) / len(v), 3) for k, v in rates.items()},
        },
        "runs": runs,
    }
    with open(results_path, "w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    write_report(results, report_path)
    print(f"saved results to {results_path} and {report_path}")
    return results


def write_report(results: Dict, path: str = REPORT_PATH) -> None:
    """Write the results as a readable Markdown report."""
    mark = {True: "✅", False: "❌", None: "⏭️"}
    s = results["summary"]
    out = [
        "# Eval report",
        "",
        f"- **Date:** {results['created']}",
        f"- **Gold log:** `{results['gold_log']}`",
        f"- **Runs:** {s['runs_completed']} of {results['num_runs']} completed",
        f"- **Runs with every check passing:** {s['runs_all_checks_passed']}",
        f"- **Checks passed overall:** {s['check_pass_rate']:.0%}",
        f"- **Average response time:** "
        + (f"{s['avg_response_ms']} ms" if s["avg_response_ms"] is not None else "n/a"),
        "",
        "## Pass rate by check",
        "",
        "| Check | Pass rate |",
        "|---|---|",
    ]
    for check, rate in s["pass_rate_by_check"].items():
        out.append(f"| {check} | {rate:.0%} |")

    for r in results["runs"]:
        out += ["", f"## Run {r['run']}: {r['passed']}/{r['total']} checks passed", ""]
        if "error" in r:
            out += [f"**Error:** {r['error']}", ""]
            continue

        checks = {}
        for c in r["checks"]:
            checks.setdefault(c["turn"], []).append(c)

        for t in r.get("turns", []):
            out += [
                f"### Turn {t['turn']}: {t['question']}",
                "",
                f"- **Gold answer:** {t['gold_answer']}",
                f"- **Agent answer:** {t['agent_answer']}",
            ]
            if t["tool_calls"]:
                calls = ", ".join(f"`{c['tool']}({json.dumps(c['arguments'])})`" for c in t["tool_calls"])
                out.append(f"- **Tool calls:** {calls}")
            for c in checks.get(t["turn"], []):
                out.append(f"- {mark[c['passed']]} {c['check']}"
                           + (f": {c['detail']}" if c["detail"] else ""))
            out.append("")

        for c in checks.get(None, []):
            out.append(f"**{mark[c['passed']]} {c['check']}**"
                       + (f": {c['detail']}" if c["detail"] else ""))

    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")


if __name__ == "__main__":
    run()