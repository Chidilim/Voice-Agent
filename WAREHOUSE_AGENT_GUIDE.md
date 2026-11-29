# FrUIT DISTRUBITION — application and database guide

**Edition: 15 November 2026**  
**Audience:** anyone receiving the project, SQLite database, or evaluation results.  
**Status:** local demonstration using illustrative inventory and financial data.

This guide explains what the warehouse voice agent does, how to run it, what is inside its database, and what the available evaluation evidence does—and does not—establish. File paths below are relative to the downloaded project folder, unless stated otherwise.

## 1. What you have downloaded

The application lets warehouse drivers ask inventory questions and report fruit pickups or drop-offs by voice. Managers can review those requests in a live browser interface, approve or reject them, and ask for stored profit margins. The company name is intentionally written **FrUIT DISTRUBITION**.

**The database alone is not the application.** `runtime/warehouse.sqlite3` stores records; it contains neither the browser interface nor a running language model. To use voice, you also need the project source, its dependencies, internet access, and your own funded OpenAI API account. A database-only recipient can inspect the data using SQLite without an API key.

| Component | Purpose |
|---|---|
| `backend/` | Python/FastAPI server, authentication, prompts, tools and stock transactions |
| `src/` and `shared/` | React/TypeScript browser interface and shared contracts |
| `runtime/warehouse.sqlite3` | Current users, stock, margins, sessions, requests and movement audit |
| `data/inventory.json` | One-time inventory import for a newly initialized database |
| `runtime/transcripts/` | Separate JSONL conversation and evaluation logs; not stored inside SQLite |
| `gold_transcripts/` | Expected conversations and results used for evaluation |
| `my-evals/` | Evaluation scripts and saved reports |
| `backend_tests/` and `tests/` | Automated implementation tests |
| `requirements-lock.txt`, `package.json`, `package-lock.json` | Dependency/setup records |
| `.env` | Local configuration and API key; create your own, do not distribute it |

A complete handover should include this guide, the application source and dependency files. Include a database snapshot if recipients need its existing state. Include only intentionally shared transcripts/evaluation records. Neither `node_modules` nor a developer's `.venv` is needed in a download; recipients install dependencies themselves.

## 2. Functionality and permissions

The app tracks **apples, bananas and durians**, in counts of **individual fruits**, for one aggregate warehouse.

| Capability | Driver | Manager |
|---|---|---|
| Ask current stock counts, totals and contextual follow-ups | Yes | Yes |
| See the live transcript and hear answers | Yes | Yes |
| Edit own finalized question during an active session | Yes | Yes |
| Edit assistant answers | No | No |
| Submit a pickup/drop-off request by voice | Yes, for self | No |
| View movement requests | Own requests | All requests |
| Cancel a pending request | Own requests | No driver-cancellation action |
| Approve/reject a request | No | Yes, in the GUI |
| Ask stored profit margins | No | Yes |
| Set inventory directly, change margins or change account roles in the GUI | No | No |

Python checks the authenticated role and ownership. Saying “I am a manager,” altering a question, or supplying a role in tool arguments does not grant access. Drivers are not given the financial tool. Passwords authenticate the user; an ID alone does not verify identity.

### Inventory and margin questions

Examples include “How many apples do we have?”, “What about bananas?” and “How many fruits in total?” Each supported inventory question requires a fresh database lookup. Unsupported fruit and unclear questions should receive a short explanation or clarification, not a guessed count.

Managers can ask “What is the banana profit margin?” The seeded stored margins are apples **20%**, bananas **25%**, durians **30%**. These are illustrative percentages, not calculated business performance. A zero stock count does not remove a stored margin. Revenue, cost, realized profit and average-margin calculations are unsupported.

The agent is instructed to speak briefly and professionally, refuse unrelated requests, and explicitly report failed lookups. Prompt instructions guide model behavior; they are not a guarantee that every spoken response will comply.

### Pickup and drop-off workflow

1. The driver starts voice and reports one direction, one fruit and a positive whole-number quantity, for example “Report a pickup of five apples.”
2. The agent reads back the details and asks for confirmation. It is instructed to wait for an affirmative reply before submitting. Confirming speech is a model behavior to evaluate, not a separate deterministic confirmation validator.
3. Submission creates a **pending** request. It does not change or reserve stock.
4. The manager reviews the driver, fruit, direction, quantity and available stock in the live queue. An optional decision note can be entered.
5. **Approve pickup:** subtract the quantity. **Approve drop-off:** add the quantity. **Reject:** leave stock unchanged.
6. Both interfaces receive the committed status and updated stock. The current code also attempts a short spoken decision announcement to the driver's active voice session. If voice is unavailable, paused or fails, check the GUI; successful stock approval is not dependent on successful speech delivery.

An insufficient-stock pickup is still sent to the manager. It is flagged, its Approve button is disabled, and Python independently blocks approval. It remains pending until rejected, cancelled by its driver, or enough stock becomes available. There is no partial approval. Stock is checked again when approval occurs, so stale screens and competing pickups cannot spend the same available stock.

The stock update, decision and audit entry commit in one SQLite transaction. Repeated delivery of the same approval does not apply it twice. Submission deduplication uses the source voice session and utterance; it is not a general detector for a driver deliberately submitting the same details in a new turn.

Pending requests survive End, logout and restart. There is no automatic request expiry. Approval updates the database immediately; the app does not independently verify physical loading or unloading.

### Question editing and interruptions

Both roles can edit their own finalized, non-superseded questions while their voice session is active. Editing pauses microphone input and the current reply. Sending the correction creates a new turn, preserves the original text and marks the associated earlier answer superseded. The corrected turn receives the same authorization and lookup rules.

Assistant answers and provisional text are read-only. Already-played speech cannot be undone. **Editing a transcript does not edit, cancel or reverse a submitted stock request.** Cancel a pending request in the GUI before reporting a replacement. There is no built-in reversal of approved movements.

## 3. Run the application

### Requirements

- Python **3.10 or later** and a virtual environment.
- Node.js/npm for building the GUI; `package.json` requires Node **20.11 or later**. Node 22 was used in the implementation environment.
- A browser supporting WebRTC and microphone access; Chrome or Edge with a headset is the intended setup.
- A writable local project/runtime directory.
- Internet and a funded OpenAI API account for voice. Signed-in stock browsing and manager GUI review do not require a model call.

These instructions describe the repository's setup. Dependency availability and API model access depend on your environment/account.

### First installation: macOS/Linux

Open a terminal in the extracted project folder. Replace the first path with your own:

```bash
cd "/path/to/Voice-Agent"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-lock.txt
npm ci
```

Create a plain-text `.env` file in the project root if one does not already exist. The inspected project does not include `.env.example`, so do not rely on a copy command for that file. Add:

```dotenv
OPENAI_API_KEY=YOUR_OWN_OPENAI_API_KEY
OPENAI_REALTIME_MODEL=gpt-realtime-2.1
PORT=3000
```

The model above is the code's configured default, not a promise of account availability. Use a supported model available to your account if necessary. Do not replace another person's existing configuration or commit/share an API key.

If using a supplied database, place a **copy** at `runtime/warehouse.sqlite3` before the first start. Preserve any database already there instead of overwriting it. If no database exists, startup creates one and imports `data/inventory.json` once.

Build and start:

```bash
npm run dev
```

Open **http://127.0.0.1:3000/**. This command builds the React GUI and starts the Python server. Stop it with **Ctrl+C**. For later runs without source changes, use `npm start`. Restart Python after backend, prompt or `.env` changes; rebuild after frontend changes. Refresh the browser and start a new voice conversation to use a changed prompt.

To reactivate an existing environment later:

```bash
cd "/path/to/Voice-Agent"
source .venv/bin/activate
```

### Windows PowerShell

The npm start/dev scripts use Unix virtual-environment paths. On Windows, use the following equivalent commands from the project folder, then create `.env` as described above:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
npm ci
npm run build
.\.venv\Scripts\python.exe -m backend
```

This avoids requiring PowerShell activation. The Windows route is provided from the project's Python entry point; it was not tested during this documentation review.

### Sign in and demonstrate both roles

A newly initialized database seeds these local testing accounts only:

| User ID | Password | Role |
|---|---|---|
| `driver001` | `driver123` | Driver |
| `manager001` | `manager123` | Manager |

An existing downloaded database retains its existing accounts, password hashes and roles. These credentials may not work if its operator changed or disabled them; initialization does not reset them.

Use **separate browser profiles**, or a normal and private window, to test both roles simultaneously. Ordinary tabs share a login, and account switching clears the previous user's workspace. Keep one active voice session as the driver; the manager can approve through the GUI without starting voice.

For a demonstration, request a pickup, confirm it, and approve it as manager. Then request more stock than is available and verify it is flagged and cannot be approved. Use an isolated database copy for testing because approvals persist.

The server binds to localhost. Visiting `localhost` on a separate phone points to that phone, not this computer. Telephone calls, remote mobile access and public hosting are not implemented.

## 4. Understand the database

SQLite is the source of truth after initialization. Changing `data/inventory.json` later does not update existing stock. Deleting the database is not a stock-refresh operation: it also discards users, sessions, requests and audit history.

The JSON currently seeds **120 apples, 80 bananas and 0 durians**. During the read-only documentation inspection on 15 November 2026, the existing working database contained **115 apples, 90 bananas and 0 durians**, reflecting subsequent activity. These are snapshots, not permanent expected values for every download.

### Data dictionary

| Table | Main fields | Meaning |
|---|---|---|
| `metadata` | `key`, `value` | Initialization marker; prevents repeat seeding |
| `users` | `user_id`, `password_hash`, `role`, `enabled` | Verified accounts; salted Argon2id hashes, not plaintext passwords |
| `inventory` | `fruit`, `quantity` | Non-negative individual-fruit counts for the three canonical fruits |
| `finances` | `fruit`, `margin_percent` | Stored percentage from 0 to 100, linked to inventory; a missing/null margin is not a zero margin |
| `logins` | `id`, `token_hash`, `user_id`, `role`, `expires_at`, `revoked` | Login ownership, captured role and expiry; stores token hashes, not raw cookies |
| `attempts` | `user_id`, `failures`, `blocked_until` | Failed-login cooldown state |
| `voice_sessions` | `id`, `login_id`, `user_id`, `role`, `ended` | Ownership of a voice session by a particular login |
| `stock_movements` | `id`, `driver_id`, `source_session`, `source_item`, `kind`, `fruit`, `quantity`, `status`, `created_at`, `decided_at`, `decided_by`, `reason`, `stock_before`, `stock_after` | Request, source utterance, decision and stock change |
| `movement_events` | `sequence`, `request_id`, `action`, `actor_id`, `actor_role`, `at`, `reason`, `stock_before`, `stock_after` | Application audit of submission, cancellation, approval and rejection |
| `sqlite_sequence` | SQLite-managed values | Internal sequence bookkeeping; not application inventory |

Movement quantities must be positive integers up to 1,000,000,000. `kind` is `pickup` or `dropoff`; status is `pending`, `approved`, `rejected` or `cancelled`. Each source-session/source-item pair can submit one request. Submission and cancellation audit entries can have null before/after counts; approval/rejection records carry the decision's stock values. Current available stock is read from `inventory`, not inferred from an old request's `stock_after`.

A request references its driver, fruit and originating voice session. Audit events reference the request and record the actor. The app enables SQLite foreign-key checks on its connections. A trigger revokes existing logins after a user's password hash, role or enabled state changes.

Login expiry and cooldown fields use Unix seconds. Movement and transcript timestamps are ISO-formatted UTC strings; the browser displays dates in the local browser timezone. Saved report `created` timestamps have no timezone suffix and should not be treated as confirmed UTC.

### Inspect a database-only download

Use a SQLite viewer in read-only mode, or Python's standard library. This example does not start the app or modify the database:

```python
from pathlib import Path
import sqlite3

path = Path("runtime/warehouse.sqlite3").resolve()
with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
    print(db.execute("SELECT fruit, quantity FROM inventory ORDER BY fruit").fetchall())
    print(db.execute("SELECT kind, fruit, quantity, status FROM stock_movements").fetchall())
```

Useful read-only audit query:

```sql
SELECT m.id, m.driver_id, m.kind, m.fruit, m.quantity, m.status,
       e.action, e.actor_id, e.at, e.stock_before, e.stock_after
FROM stock_movements AS m
JOIN movement_events AS e ON e.request_id = m.id
ORDER BY e.sequence;
```

Do not sum all audit rows as stock changes: submission/cancellation/rejection are not additions or removals. The database audit is not tamper-proof against someone with operating-system access.

### Copying and sharing

Stop the server before copying the database, or use SQLite's backup facility to obtain a consistent snapshot while it is open. Keep the original and work from a copy. The database contains accounts, password/token hashes, financial records and activity history; it is not encrypted by the app. Share it only with intended recipients. An application role restriction does not restrict someone who can open the SQLite file directly.

Transcripts can contain user speech, IDs and manager financial answers. They are separate files and are not automatically included when copying the database. Exclude `.env`, API keys and unrelated personal data from a handover. Known testing passwords are suitable only for this localhost demo.

## 5. Architecture and agent files

```text
Browser React GUI <-- audio/WebRTC --> OpenAI Realtime
       |                                     |
       | local HTTP/WebSocket                | sideband WebSocket
       v                                     v
                     Python FastAPI
                          |
                   SQLite + JSONL logs
```

Python negotiates the call and owns prompts, tool configuration and execution. The browser sends microphone audio directly to OpenAI and plays its audio output. The permanent API key stays on the server. The implementation uses the Realtime protocol through Python `httpx` and `websockets`; it is not currently using the browser Agents SDK. The app does not record audio locally. Text, tool results and audio needed for voice are transmitted to the provider during a session; “local demo” does not mean offline model processing.

| File | What to inspect or change |
|---|---|
| `backend/agent.py` | `BASE_INSTRUCTIONS`, role instructions, `instructions_for(role)`, `tools_for(role)`, voice/VAD settings and prompt hash |
| `backend/realtime.py` | Function-call handling, authorization checks, cancellation, corrections, decision announcements and logs |
| `backend/database.py` | Authentication, initialization, inventory and stored-margin queries |
| `backend/movements.py` | Request validation, ownership, atomic stock decisions, shortage checks and audit |
| `backend/app.py` | HTTP/WebSocket routes, authenticated GUI connections and decision notification |
| `backend/provider.py` | Provider negotiation, sideband connection and hangup |
| `backend/transcripts.py` | JSONL persistence and duplicate-event handling |
| `src/realtime.ts`, `src/voice-controller.ts` | Browser audio, edit/mute/end lifecycle and timing metrics |
| `src/movements.tsx` | Approval queue, driver status/cancellation and reconnect behavior |

Both roles receive `get_inventory` and `get_movement_requests`. Drivers additionally receive `submit_stock_movement`; managers additionally receive `get_profit_margins`. Approval/rejection has no model-facing tool. Inventory and margins accept a canonical fruit or `all`; movement submission accepts one `kind`, `fruit` and `quantity`.

Change the role instruction constants/functions when adjusting behavior. Editing the legacy `INSTRUCTIONS` alias alone is not the right way to update both role-specific session prompts. Backend authorization remains necessary regardless of prompt wording.

## 6. Logs and evaluation records

Each voice session writes `runtime/transcripts/<session-id>.jsonl`. One JSON event occupies each line. New events include authenticated `userId` and `role`; historical files may predate these fields.

| Event | Evidence recorded |
|---|---|
| `session_config` | Configured model, exact prompt, prompt SHA-256 and tool schemas |
| `message` | User/assistant text, item ID, final/interrupted status and correction annotations |
| `correction` | Original question, corrected text and new item ID |
| `tool_call` | Call ID, tool name, exact raw arguments, parsed arguments and parse validity |
| `tool_result` | Raw/parsed output, success/error/cancelled status, duration and delivery status |
| `movement_update` | Manager decision supplied to an active driver's agent for announcement in the current implementation |
| `metric` / `session` | Timing, errors, interruptions and session lifecycle |

Join tool calls/results by `callId`. A `submitted` delivery means the send completed, not proof that the model used the result. `unknown` means delivery could not be confirmed. A submitted request can remain committed even when its spoken response is interrupted or delivery fails; inspect SQLite and the GUI before submitting a replacement.

The latest message snapshot for an `itemId` determines its final status; retain earlier snapshots for audit. A superseded answer is not the agent's final answer to the correction. A `movement_update` event alone is not proof of an audible announcement: review the subsequent answer and listen during a live test.

Passwords, password hashes, login tokens, API keys and audio are excluded from these transcript logs. The database separately stores authentication hashes. Logs remain local until manually deleted or shared. A hard process crash can lose in-flight logging; transcript files and SQLite do not form one atomic cross-file transaction.

## 7. How the agent was evaluated and assessed

Evaluation has three separate layers. Passing one does not establish that the others pass.

### A. Automated implementation tests

Tests simulate provider events and exercise Python services and frontend behavior without a paid model call. They cover authentication, hashing, cooldown/expiry, financial denial, session ownership, fresh lookups, failures, corrections, interruption/cleanup, logging, shortage checks, competing approvals, duplicate deliveries, transaction rollback, live updates and decision-notification plumbing.

On **15 November 2026**, verification for this guide completed with **71 Python tests and 25 frontend tests passing: 96 tests in total**. TypeScript checking and the production build also passed. These are implementation tests, not 96 live voice conversations. The preceding implementation verification on 14 November additionally included the isolated browser checks described below.

The browser checks used a separate test database: approving a 10-apple pickup changed 120→110, approving a 12-banana drop-off changed 80→92, and rejecting a 5-durian pickup left zero stock unchanged. The driver view showed decisions without manager approval controls. Those tests did not change the working database.

Run the suites yourself from the project root:

```bash
npm run test:all
npm run build
```

On Windows, use `npm test`, `.\.venv\Scripts\python.exe -m pytest -q` and `npm run build` separately.

### B. Saved-conversation checks and LLM judges

The evaluators grade recorded text and tool events against gold JSONL files. They do not generate a new conversation or measure audio quality.

- **Deterministic checks:** tool names/arguments, returned values, numbers stated in answers, numerical support from results, selected forbidden words, recorded response latency and optional final database state.
- **LLM-as-judge:** a configured `gpt-4.1-mini` judge assesses scope and/or tone using supplied question/answer text. Tone criteria ask for brief, clear, polite, professional responses suitable for a noisy warehouse. Judge calls use API access and incur usage costs.
- **Role/movement checks in `eval3.0.py`:** verified role, allowed tools, movement-result comparison, decision-announcement turns, error counts and expected final request statuses/stock.

A passing aggregate means the scored checks passed for that particular run. It is not a percentage accuracy across all possible conversations. Skipped/unknown judgments are excluded from scored totals rather than counted as passes. Judge selection and scope coverage vary by evaluator version and gold configuration.

### C. Recorded results

These results were read from existing JSON reports, not recreated by making new model calls. Dates below are report date labels; their timestamps do not specify a timezone.

| Saved result | Scenario | Scored checks | Mean recorded response start | Interpretation |
|---|---|---:|---:|---|
| Root `eval_results.json` — 14 Nov | Initial evaluation invocation | No completed run | Not available | Missing gold-file path; setup failure, not evidence of agent quality |
| `my-evals/eval_results_test1_gold1.json` — 14 Nov | Six-turn inventory/scope baseline | 20/28 (71.4%) | 619.0 ms | Answered algebra; engaged emotionally with an insult; several tone failures |
| `my-evals/eval_results_test2_gold1.json` — 14 Nov | Inventory/scope rerun after prompt changes | 28/28 (100%) | 626.0 ms | All scored checks passed for this one six-turn scenario |
| `my-evals/eval_results.json` — 14 Nov | Manager inventory/margin scenario using gold 2 | 28/36 (77.8%) | 856.8 ms | Five banned-word failures for “demo,” two tone failures and one 1,575 ms latency failure; final database check skipped |
| `my-evals/eval_results_gold_5.json` — 15 Nov | Driver pickups/drop-offs and manager decisions | 51/56 (91.1%) | 622.7 ms | Four missing decision-announcement checks and one quantity-readback failure; five tool calls, zero tool errors and zero logged error metrics |

The matching Markdown reports contain turn-by-turn answers and reasons. The baseline report's original `runtime/transcripts/test1.jsonl` path was absent during this review; its saved report remains available. Historical reports can contain the original developer's absolute paths, which must be replaced for reproduction elsewhere.

The gold-5 run passed its final database-state check: 115 apples, 90 bananas, zero durians, with the expected approved/rejected request statuses. Its four announcement failures **do not mean four stock transactions failed**. The quantity failure occurred when “drop off four bananas” was answered with “How many bananas do you want to drop off?” Tone judging was skipped in that report. Gold 5's current `scope_turns` setting is empty, so it does not establish scope-judge coverage for those turns.

The current source contains a manager-decision announcement path and a corresponding mocked test. The inspected gold-5 source log has no `movement_update` events. No later successful live rerun was found among the inspected reports, so the announcement change is not established as fixed in real voice by the saved score.

The earlier scope/tone feedback led to concise, professional off-topic refusal instructions. The 28/28 rerun supports improvement on that narrow scenario; it does not prove immunity to future off-topic prompts. The old gold answer for an insult encouraged an emotional reply that conflicted with the scope judge. Similarly, gold-2's ban on “demo” conflicts with the current prompt's instruction to identify sample data. Resolve these rubric conflicts before treating failures as product defects or changing prompts to optimize a score.

### Measurement and evaluator limitations

- The scripts use a **1,000 ms** response-start threshold. This is an evaluator setting, not an application-enforced service guarantee or a validated warehouse requirement.
- `response_start_ms` measures browser receipt of speech-stopped to output-buffer-started events, not the acoustic instant the user hears speech. `connection_ms` includes setup; tool/lookup timings include local processing/logging overhead. Reported means lack evidence of p95/p99 performance or confidence intervals.
- Number-matching is heuristic. It can miss meaning, quantity-to-fruit association and spoken-number variants. Exact tool matching may reject valid alternative call sequences.
- Gold answers, evaluator version and database snapshot must match the recorded scenario. Legacy read-only expected stock is inappropriate after approved movements.
- LLM verdicts are fallible and may vary; temperature zero is not a substitute for human review. Recorded tone judgments are not measurements of intelligibility in machinery noise.
- Source prompt hashes identify prompts, not the whole application or a fixed provider model revision. Reports do not consistently preserve complete evaluator/judge provenance.
- No controlled multi-run warehouse-noise study, measured speech-recognition error rate, acoustic latency evaluation or production reliability assessment is established by these records.

### Reproduce or extend an evaluation

1. Work from an isolated project/database copy. Record starting stock, accounts/roles and expected manager decisions. Do not reset a shared working database to fit a gold file.
2. Start a new conversation after any prompt/code change. Use the correct role, follow the gold scenario, and capture the complete session log. For movement scenarios, have a manager perform the specified GUI decisions during the driver's active session.
3. Preserve the ending database snapshot immediately after the run, before unrelated stock changes. Keep the prompt hash, source version, model setting, evaluator version, gold file and judge configuration alongside the results.
4. Run deterministic checks first, then optionally paid judge checks. Review every failure, skipped check and missing turn; do not rely only on an aggregate percentage.
5. Listen to representative live sessions with a headset and warehouse noise. Check confirmation, interruptions, corrections, announcements and user comprehension. Acceptance remains the project owner's judgment.

For a new stock-movement log, from the project root:

```bash
python my-evals/eval3.0.py \
  --gold gold_transcripts/gold_5.jsonl \
  --logs runtime/transcripts/YOUR_SESSION.jsonl \
  --db runtime/warehouse.sqlite3 \
  --no-judge
```

Replace `YOUR_SESSION.jsonl` with the actual log. Gold 5 assumes its specified starting conditions and final stock of 115/90/0. For a different scenario, supply matching gold and update that evaluator's per-gold expected-state settings; copying a gold file to a new name does not automatically retain its settings.

**The eval3.0 command overwrites** `my-evals/eval_results_gold_5.json` and `my-evals/eval_report_gold_5.md` when used with that gold filename. Copy previous reports to a separate evaluation archive first, or run in an isolated project copy. The CLI does not expose custom output-path flags.

To enable LLM judging, install its additional dependency (`python -m pip install openai`) in the virtual environment, then omit `--no-judge`. The application's lockfile does not include `openai`; the core voice backend uses its direct protocol integration instead. Record the installed judge SDK version for reproducibility. Do not assume enabling judging runs every scope check—inspect the selected gold's settings.

The older role-aware evaluator has different CLI flags:

```bash
python my-evals/eval.py \
  --agent-log runtime/transcripts/YOUR_SESSION.jsonl \
  --gold-log gold_transcripts/YOUR_MATCHING_GOLD.jsonl \
  --database '' \
  --results my-evals/new-results.json \
  --report my-evals/new-report.md \
  --no-judge
```

Here `--database ''` intentionally skips its legacy fixed-state assertion; it does not verify movement transactions. Prefer eval3.0 and a matching snapshot for movement evaluation. `eval2.0.py` and its historical reports use another rubric; their scores are not directly comparable across versions.

## 8. Limits and operational boundaries

- **Reserved and damaged stock are not tracked or deducted. Consequently, reported availability may overstate usable stock in a real warehouse.**
- One company, one aggregate warehouse, three fruits, English and individual-fruit units only. No locations, batches, expiry, weights, boxes/pallet conversion, orders or reservations.
- Stored margins are demo values. There is no accounting integration, price/cost model or realized-profit calculation.
- Localhost deployment, one Python worker and one active voice connection. The live manager queue is separate from voice. Multiple-worker operation, telephony and public access are outside this version.
- Automatic turn detection, interruption and noise reduction help, but background speech and machinery can still cause errors. The GUI correction and confirmation flows are important; real noisy-warehouse performance remains unvalidated.
- Model confirmation and concise/refusal behavior are prompt-driven. Server-side role checks and transactional stock checks enforce database access and stock constraints independently.
- No registration, password reset, account-management UI, role editing, partial approval or reversal workflow. A trusted machine operator manages deployment/files; the app does not secure the database against that operator.
- Login cookies are HttpOnly and SameSite=Strict, expire after eight hours, and are intended for local HTTP. Five failed attempts per ID trigger a five-minute cooldown. This is not a full public-service authentication or abuse-protection design.
- Text logs and audit data have no automatic retention/deletion policy. Pending requests remain until a supported decision/cancellation. Backups, operational reconciliation and disaster recovery are the operator's responsibility.
- A manager approval records an authorized database change, not proof of physical delivery. Network loss can leave uncertainty about spoken confirmation even when a database action committed; inspect the request's recorded state before retrying.

## 9. Troubleshooting

| Symptom | What to do |
|---|---|
| `GET /api/auth/me` returns 401 before login | Expected when no valid login cookie exists. Sign in. If repeated after login, refresh, check account validity/expiry and use separate profiles for separate users. |
| Voice is unavailable | Check your own `.env`, API access/billing, model configuration and internet connection; restart Python after changes. |
| Microphone access fails | Open the localhost URL in a supported browser, allow its microphone permission and check the selected headset. |
| Queue says reconnecting | Wait for a fresh live snapshot; decisions are disabled during disconnect. Confirm the Python server is running. |
| Pickup approval conflicts | Another action may have changed stock or the request. Refresh/read the live state; insufficient stock requires rejection or waiting for replenishment. |
| No spoken manager notification | Check the GUI's authoritative status. Confirm the driver still has an active voice session; inspect `movement_update`, replies and error logs. Do not repeat an approval to force speech. |
| Transcript saving/database error | Check disk space, directory permissions and server output. Preserve files before troubleshooting. |
| Port 3000 is in use | Stop the prior app instance with Ctrl+C, or choose another `PORT` and open that localhost port. The optional Vite development proxy defaults to backend port 3000. |
| Changing inventory JSON has no effect | Expected after first initialization; SQLite is now authoritative. Do not delete the database to refresh stock. |
| Eval says file not found or unexpected state | Run from the project root, use paths that exist on your machine, and match gold, role, log and ending database snapshot. |

## 10. Handover and acceptance

A recipient should be able to start the app, sign in separately as each role, inspect current stock, complete an approved pickup/drop-off, reject a shortage, correct a question without editing an answer, and locate the resulting database audit and transcript events.

Before real operational use, repeat fresh role-specific voice evaluations after the latest changes, resolve rubric conflicts, test representative noise and interruption cases, and establish deployment, account, backup and physical-stock reconciliation procedures. The existing evidence supports a functioning local demo with tested access/transaction logic; it does not establish production readiness or that every latest voice scenario passes.

**Evidence used:** current source and SQLite schema; `README.md` and `decisions.md`; saved JSON/Markdown evaluation reports named above; selected transcript metadata; the current Python/frontend test reruns and build; and the preceding browser verification record. No paid model evaluation was run to write this guide. The working database was inspected read-only and was not reset or edited.
