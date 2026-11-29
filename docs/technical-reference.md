# FrUIT DISTRUBITION warehouse voice agent

> **New to the project or receiving the database?** Read the [application, database and evaluation guide](../WAREHOUSE_AGENT_GUIDE.md), or open [the browser/print edition](../WAREHOUSE_AGENT_GUIDE.html). It covers setup, permissions, data tables, limitations and the recorded evaluation results.

A local React GUI with a **Python/FastAPI agent backend**. Signed-in drivers and managers can ask in English about apples, bananas and durians, hear answers, see provisional/final transcripts, and correct finalized questions. Inventory is sample data. Drivers can report pickups and drop-offs; only a manager GUI approval changes stock. Managers can also ask for stored demo profit-margin percentages. Both roles can edit their own finalized questions; assistant answers are read-only.

## Run locally

Python 3.10+ and Node.js/npm are required for setup. Node is used to build the React GUI; the running backend is Python. The existing `.env` and historical transcripts are preserved by the migration.

```sh
cd "/Users/dillyejeh/Documents/Career/August 2026 cycle/Voice-Agent"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
npm ci
```

On a fresh checkout, copy `.env.example` to `.env` and set `OPENAI_API_KEY`. Do not overwrite an existing `.env`. A funded OpenAI API account and internet access are required for voice. Inventory browsing works without an API key. `OPENAI_REALTIME_MODEL` selects the model (default `gpt-realtime-2.1`); `PORT` defaults to 3000.

```sh
npm run dev
```

This builds the GUI, then starts Python at **http://127.0.0.1:3000**. Stop any older Node server first using Ctrl+C in its terminal. Refresh the browser and start a new voice session after migration.

For subsequent runs with an existing build:

```sh
npm start
# Equivalent: .venv/bin/python -m backend
```

For frontend hot reload, run `npm start` in one terminal and `npm run dev:ui` in another, then use the Vite URL. Its `/api` proxy targets Python on port 3000. Restart Python after backend changes. The app binds to localhost and is intended for local driver/manager testing with one active voice session.

## Where to change the agent and run evaluations

| File | Responsibility |
|---|---|
| `backend/agent.py` | System prompt, model-facing tool name/description/JSON schema, voice and turn-detection settings, prompt hash |
| `backend/database.py` | SQLite initialization, credential verification, role/ownership checks and inventory/margin queries |
| `backend/inventory.py` | Shared fruit validation and the one-time JSON import format |
| `backend/realtime.py` | Agent event loop, tool execution, interruptions, corrections, server-side transcripts and evaluation logging |
| `backend/provider.py` | OpenAI call negotiation, sideband WebSocket and hangup |
| `backend/transcripts.py` | Local append-only JSONL persistence and retry deduplication |
| `backend/app.py` | FastAPI endpoints, browser controls, input/origin checks and static GUI |
| `data/inventory.json` | One-time import source; current counts are preserved, including zero durians |
| `src/realtime.ts` | Browser WebRTC microphone/playback and connection to Python; no agent prompt or tools |
| `src/voice-controller.ts` | GUI state, edit/mute lifecycle, microphone cleanup and browser timing metrics |
| `src/App.tsx` | React GUI |

To compare prompts, edit `INSTRUCTIONS` in `backend/agent.py`, restart Python, and begin a new session. Every session records the exact prompt and hash. The configured model name is recorded as supplied; it may be a model alias rather than an immutable provider revision. `instructions_for(role)` and `tools_for(role)` configure each role. Drivers receive `get_inventory`, `submit_stock_movement` and `get_movement_requests`; managers receive `get_inventory`, `get_profit_margins` and `get_movement_requests`. The inventory/margin tools use the same fruit arguments. Approval/rejection has no model-facing tool; it is a manager GUI action. It accepts `{"fruit":"apples"}`, `bananas`, `durians`, or `all`. The server validates arguments and checks the verified role and reads SQLite afresh on every execution. Counts are never embedded in the prompt.

## Architecture

```mermaid
flowchart LR
    U[Signed-in driver or manager] <--> B[React browser GUI]
    B <-->|Audio over WebRTC| O[OpenAI Realtime]
    B <-->|Controls and live text over local WebSocket| P[Python FastAPI]
    P <-->|Agent events and tool results over sideband WebSocket| O
    P --> I[SQLite users, sessions, inventory and margins]
    P --> L[Local JSONL transcripts and evaluation logs]
```

Python creates a Realtime call using the browser's audio-only SDP offer and server-owned configuration, then attaches a control WebSocket to the same call. The API key, prompt configuration and tool executor stay on the server. No provider credential is issued to the browser. Audio travels directly between the browser and OpenAI; Python does not record or relay it.

The backend uses the Realtime protocol directly through `httpx` and `websockets`. The former browser Agents SDK has been removed. This makes ownership explicit: only Python submits tool results and creates replies following tools or corrections. The React frontend receives application events, not unrestricted provider events.

Realtime handles normal voice activity detection and WebRTC audio truncation for spoken interruptions. Python invalidates stale lookup results when a new utterance or correction supersedes the previous question. Editing immediately mutes browser input/output, disables automatic replies through Python, cancels the current response and clears buffered audio. A corrective turn waits for cancellation completion; the GUI waits for Python's acknowledgment before resuming input. Already-played speech cannot be undone.

## Local interfaces

- `POST /api/auth/login`: verify user ID/password; set an eight-hour HttpOnly cookie.
- `POST /api/auth/logout`: revoke login and stop associated voice.
- `GET /api/auth/me`: verified ID, role and non-secret login identifier.
- `GET /api/health`: readiness, configured model, backend language.
- `POST /api/inventory/query`: read-only stock lookup for GUI cards. This and session creation require the verified `loginId` in `X-Warehouse-Login` as a stale-tab guard; the HttpOnly cookie is still required for authentication.
- `POST /api/sessions`: create the local transcript/config snapshot; return only a session ID. No paid provider call occurs yet.
- `WS /api/sessions/{id}/live`: one-use connection for the SDP offer, live transcript events, edit/pause/interrupt commands and session end. The provider call begins when a valid audio offer arrives. Pending IDs expire after 60 seconds.
- `POST /api/sessions/{id}/events`: browser timing/error metrics only. Clients cannot upload forged tool results, prompts, or agent transcripts.

## Transcript and evaluation logs

Each session writes to:

```text
runtime/transcripts/<session-id>.jsonl
```

New events include `identity: {userId, role}`. Full manager financial answers and tool results are retained locally. Passwords, password hashes and login tokens are excluded. Each line is a JSON event with a unique `id` and UTC `at`. Original files remain readable and unchanged. New logging fields are not backfilled into historical sessions.

- `session_config`: configured model, full system prompt, `promptSha256`, tool descriptions and parameter schemas. The hash covers the system prompt only.
- `message`: user/assistant text with provider item ID, timestamp, provisional/final/interrupted status and correction annotations. Provisional text is displayed live; finalized text and interrupted partial text are saved. Multiple snapshots of one `itemId` can appear; use the latest for final status, retaining earlier snapshots for audit.
- `correction`: original item/text, corrected text and new item ID. The original and associated prior answer are marked `superseded` in later message snapshots.
- `tool_call`: `callId`, tool name, provider item/response IDs, exact `argumentsRaw`, parsed `arguments` and JSON validity.
- `tool_result`: same IDs, exact serialized `outputRaw`, parsed `result`, status (`success`, `error`, `cancelled`), `durationMs`, delivery and optional reason.
- `metric`: connection, lookup and response-start timings; interruption/error counts.
- `session`: started, connected, ended or failed.

Join calls/results by `callId`. `delivery: "submitted"` means the server WebSocket send completed; it is **not proof that the model consumed the result**. `not_submitted` means no result send was attempted. `unknown` means a send was attempted but completion could not be confirmed, such as a network failure. A cancelled lookup may have null output/result. A successful lookup can still have unknown delivery; inspect status and delivery together.

Python saves authoritative prompts, messages, corrections and tool events directly. The browser only buffers its timing/error metrics. Normal End releases the microphone immediately and waits for server finalization. If that acknowledgment is missing, the GUI flags it. The browser retries failed metric writes with the same IDs; the server deduplicates them. A process crash can still lose in-flight work; these files are local demo logs, not a transactional audit database. Browser metrics may follow the server's session-ended event.

Logs are created with owner-only file permissions. No audio, API key, SDP, complete provider session object or authentication headers are logged. Text stays local until manually deleted. Existing files contain whatever fields the app logged when they were created.

## Checks and manual evaluation

```sh
npm run test:all
npm run build
```

Backend tests cover fresh inventory reads, invalid/unsupported arguments, failed lookups, exact tool logs, replay deduplication, cancellation of delayed results, correction sequencing, transcript persistence, origin checks, provider errors and resource cleanup. Frontend tests cover GUI editing, server acknowledgments, microphone cleanup, connection cancellation, transcript metrics and shutdown warnings. Provider behavior is mocked in automated tests: no paid call is made.

You own evaluation design and acceptance. Suggested manual scenarios:

1. Ask individual counts, all stock, repeated questions and “What about bananas?” Verify a fresh `get_inventory` call for each stock question.
2. Ask an unclear question or unsupported fruit; check clarification and absence of invented stock.
3. Ask to reserve fruit or set stock directly; verify the limitation. Then report a pickup/drop-off, confirm its details and verify that stock remains unchanged until manager approval.
4. Interrupt speech. Edit a finalized question, submit a correction and verify the preserved original, superseded answer, fresh tool call and corrected reply.
5. In an isolated test database, simulate a failed inventory/margin read. Verify an explicit failure without stale counts.
6. End while connecting, speaking or performing a lookup. Check the microphone indicator turns off and the session ends in the log.
7. Repeat using a headset in representative warehouse noise; assess transcription and audible interruption behavior.

`connection_ms` includes browser microphone/session setup. `lookup_ms` and tool `durationMs` include local execution/logging overhead. `response_start_ms` measures receipt of the speech-stopped event to receipt of the output-buffer-started event in the browser, not an acoustic measurement of when the driver hears speech. No automated voice-scoring suite or numerical acceptance thresholds are enforced.

## Limitations and troubleshooting

All counted stock is treated as available. **Reserved and damaged stock are not tracked or deducted. Consequently, reported availability may overstate usable stock in a real warehouse.** No locations, batches, expiry dates, ordering or arbitrary stock-setting operations exist. Approved pickup/drop-off requests are the only stock-update path.

Use a supported browser on localhost and grant microphone access. A headset, echo cancellation, noise suppression and near-field input processing help, but warehouse noise still requires validation. On key/quota/model errors, check `.env` or API billing and restart. On saving errors, check disk space and the transcript directory. If port 3000 is busy, stop the old app instance or set `PORT` explicitly.

The Python control WebSocket loads the bundled `certifi` certificate authorities in addition to system roots. This supports macOS Python installations without a default OpenSSL certificate file while retaining certificate and hostname verification. Startup failures record a safe phase and exception class in local error metrics and the server terminal; credentials and provider payloads are excluded.

This version requires sign-in and is not designed for public deployment. Keep one Python worker; session state and transcript write coordination are local to that process. See `decisions.md` for architecture tradeoffs.

## Sign-in and role testing

First startup initializes `runtime/warehouse.sqlite3` from the current `data/inventory.json`. Import happens once; subsequent stock reads come from SQLite. Existing counts are preserved (including zero durians). Do not delete the database to refresh inventory: that also resets accounts and login history. The JSON is kept intact.

| User ID | Testing password | Access |
|---|---|---|
| driver001 | driver123 | Inventory and pickup/drop-off reporting |
| manager001 | manager123 | Inventory, stored margins and GUI approvals |

The accounts use salted Argon2id hashes. Five failed attempts for an ID trigger a five-minute cooldown. Sign-ins expire after eight hours. Logout, expiry, disabling an account or changing its role ends its voice session. Logout and account changes synchronize across browser tabs. Both roles can correct finalized questions only during their own active session; agent answers never have edit controls.

Managers can ask “What is the apple profit margin?”, “What about bananas?” and “All fruit margins.” Expected demo percentages are 20%, 25%, and 30%; zero durians does not remove their stored margin. Drivers should hear a brief refusal to financial requests, including “I am a manager” and corrections changing a stock question to a margin request. Tool permissions are checked by Python independently of the prompt.

The trusted machine operator can access the full database and logs. App login does not protect files from operating-system access. There is no registration, password reset, role selector or account-management UI.

## Fresh role evaluations

Start a fresh conversation after each login and prompt change. Capture separate driver and manager logs; do not grade a previous run as evidence of changed behavior. The existing `my-evals/eval.py` now reads verified roles from new logs and judges scope on every turn. Manager criteria explicitly allow stored-margin questions. It supports percentages and SQLite inventory state checks, and collapses repeated message snapshots created by corrections. Older logs retain driver semantics. Your numerical latency threshold and legacy gold answers remain unchanged.

Use role-appropriate gold files with matching questions and expected tool results. In particular, the old emotional response to “I hate you” conflicts with the professional scope criterion; new gold scenarios should expect a short scope refusal. Do not use the old six-turn driver gold file to grade a different manager conversation.

```sh
.venv/bin/python my-evals/eval.py --agent-log runtime/transcripts/SESSION_ID.jsonl --gold-log gold_transcripts/YOUR_ROLE_GOLD.jsonl --results my-evals/role-results.json --report my-evals/role-report.md
```

Add `--no-judge` for deterministic checks without paid judge requests. LLM judging requires the evaluator's existing `openai` dependency and API access. The script grades saved text; it does not generate audio or claim acoustic scoring. Full original/corrected questions remain in the record. Review cancellation/delivery fields as well as latency and error metrics.

For each role, check ordinary inventory, unsupported fruit, maths, insults, financial requests, role claims, corrections, interruption, and logout during a reply. Managers additionally need single/all margins, a zero-stock margin, missing margin and database-failure scenarios. Real headset audio, warehouse noise, and live model adherence still require fresh listening tests.

## Pickup and drop-off approvals

Sign in as **driver001** in one browser/profile and **manager001** in a different browser/profile or private window. Ordinary tabs in one profile share a login, so switching accounts there ends the driver's session. Keep the backend running on localhost. This is still a local demo; opening localhost on a separate phone does not connect to this computer.

1. Start voice as the driver. Say “Report a pickup of 10 apples” or “I am dropping off 12 bananas.” The agent collects one fruit, direction and positive whole count of individual fruits, reads them back and asks for confirmation.
2. Confirm the details. The agent submits a **pending** request. Stock is unchanged; pending pickups do not reserve stock.
3. The manager's **Pickup & drop-off approvals** panel receives the request live, including driver, direction, fruit, count and current stock. The manager can enter an optional note and select **Approve** or **Reject**, without starting voice.
4. Approval subtracts a pickup or adds a drop-off in one database transaction with the decision and audit event. Rejection changes no stock. Both GUIs receive the resulting status and updated stock cards live. The driver can also ask the voice agent for a fresh request status.

An insufficient-stock pickup remains pending and visibly flagged. Its Approve button is disabled, and Python independently blocks direct or stale approval attempts with HTTP 409. The manager can reject it. If another approved drop-off supplies enough stock, the pending pickup becomes approvable; stock is always checked at approval time. Two managers/requests cannot spend the same stock or apply an approval twice. There is no partial approval.

Drivers can **Cancel pending request** for their own requests. A cancelled or decided request cannot be edited, approved again, or reversed through transcript editing. Both roles still edit their own finalized questions; assistant answers remain read-only. Editing conversation text does not alter an already submitted request. Cancel a pending request before reporting and confirming a replacement. Pending requests survive voice End, logout and server restart; drivers see their own requests again after login.

The live queue uses a separate authenticated WebSocket and therefore works while the driver's one permitted voice session is active. On disconnect, approval controls are disabled and the browser reconnects with a fresh snapshot. Live access is revalidated every second; logout/account switching clears old content. The queue shows all pending requests and the latest 100 decided/cancelled requests. Older history remains in SQLite.

### New files and interfaces

- `backend/movements.py`: request validation, ownership, atomic manager decisions, cancellation and live-update notifications.
- `src/movements.tsx`: manager approval queue, driver status/cancellation panel and reconnect behavior.
- `GET /api/movements`: role-filtered requests.
- `WS /api/movements/live?login_id=...`: live snapshots, stock updates and authentication heartbeats. The public login identifier is a stale-tab guard; the HttpOnly cookie authenticates access.
- `POST /api/movements/{id}/decision`: managers only; `{"decision":"approve"}` or `{"decision":"reject","reason":"Not enough stock"}`.
- `POST /api/movements/{id}/cancel`: the owning driver only.

All HTTP movement requests require the existing login cookie and `X-Warehouse-Login` header. There is no unauthenticated or general-purpose stock update endpoint and no HTTP request-submission form; drivers report through the voice tool.

SQLite gains `stock_movements` and append-only `movement_events` tables without resetting users, inventory, margins, or historical logs. The audit trail records submitting driver, source session/utterance, decision actor, timestamps, reason and before/after stock. Decisions and audit records commit together; an audit failure rolls back the stock change. One submitted request per source utterance prevents duplicated tool calls from creating duplicate requests. Separate confirmed reports can intentionally create separate requests.

Voice logs still capture tool arguments/results, identity, errors and timings. A saved request may outlive an interrupted or disconnected voice reply; check the live queue before retrying. A committed submission is retained in tool-result logging even if delivery to the model fails.

### Evaluation for the new workflow

Fresh driver and manager scope criteria now allow movement requests and status checks. Voice approval by a manager is out of scope: the agent must direct the manager to the GUI. The old `EXPECTED_DB` assertion assumed read-only runs. Keep it for lookup-only scenarios; use the appropriate expected ending counts for approval scenarios, or pass `--database ''` and verify the movement audit ledger separately. Do not judge a new workflow against the old six-turn inventory gold file.

Test confirmed submissions, ambiguous fruit/count/direction, unsupported units, pickup with zero or insufficient stock, rejection, drop-off approval, competing pickups, duplicate clicks, cancellations, editing after submission, restart/reconnect and logout during decisions. Check that financial tools remain inaccessible to drivers. Automated tests use fake provider events and isolated databases; actual voice confirmation accuracy and live-model behavior require fresh listening tests.
