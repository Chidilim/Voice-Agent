# FRUIT DISTRUBITION warehouse voice agent

A voice assistant for a fruit warehouse. Drivers ask about stock and request pickups and drop-offs by voice; a manager approves or rejects each request on screen, and the agent tells the driver the outcome out loud.

| Who | Can do by voice | Cannot do |
|---|---|---|
| Driver | Check stock, request a pickup or drop-off, check their own requests, hear the manager's decision | See profit margins, approve anything |
| Manager | Check stock, stored profit margins, and all requests | Approve or submit by voice (approval is a button) |


## Evals are built from real recorded runs, with hard checks before AI judgement

I recorded real voice sessions, corrected the answers that were wrong, and saved each as a "gold" transcript. New runs are graded against the gold.

- **Why:** the checks that matter most (right tool, right arguments, right numbers, right role, final database state) are exact comparisons with no opinion involved. An AI judge is used only for tone and off-topic handling.
- **Trade-off:** each replay is spoken by hand, so most scenarios have one or two runs, not twenty. A gold is tied to a starting database state. 

## Run it

Needs Python 3.10+, Node 20+, and an OpenAI API key with access to the realtime voice model.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
npm ci
```

Update the  `.env` file in the project folder with your `OPENAI_API_KEY=your-key`. Then:

```sh
npm run dev
```

Open http://127.0.0.1:3000. Use two browser windows (one private) so both people can be signed in at once.

| User ID | Password | Role |
|---|---|---|
| driver001 | driver123 | Driver |
| manager001 | manager123 | Manager |

These are demo accounts for a local test. 

**Try this:** as the driver, start voice and say "Can I please pick up five apples?", then "Yes." In the manager window, press Approve. The agent tells the driver the pickup was approved.

## Check it

```sh
npm run test:all
```

This runs 25 interface tests and 71 server tests. None of them call the paid voice model.

To grade a recorded session against a gold transcript, set the four values at the top of `my-evals/eval3.0.py` (gold file, session log, database, AI judge on or off), then:

```sh
.venv/bin/python -m pip install openai
.venv/bin/python my-evals/eval3.0.py
```

The report is written to `my-evals/eval_report_<gold>.md`. Set `USE_JUDGE = False` to skip the paid AI tone and scope checks.

## Where things are

| Path | What it holds |
|---|---|
| `backend/agent.py` | The agent's instructions and tools for each role |
| `backend/realtime.py` | The live voice session: tool calls, interruptions, decision announcements, logging |
| `backend/movements.py` | Pickup and drop-off requests and manager decisions |
| `src/` | The browser interface |
| `gold_transcripts/` | Gold transcripts (the expected conversations) |
| `my-evals/` | The eval scripts and their saved reports |
| `runtime/transcripts/` | Every recorded voice session, one file each |

Note: `.gitignore` excludes `runtime/`, so the recorded sessions and the database are not included if the project is shared through git. Share that folder separately if a reviewer should see the raw runs.
