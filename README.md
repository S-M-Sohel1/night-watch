# Night Watch — real-time fraud rule engine

Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01.

A single HTTP service that receives a banking night event by event, keeps
each night's ledger, turns the risk desk's spoken-English rules into exact
rules with Claude, and returns one decision per event.

- `GET /health` → `{"status":"ok"}`
- `POST /decide` → one event in, one decision out (see the problem statement)

## How it works

| Part | File | Notes |
|---|---|---|
| HTTP + validation | `app/main.py`, `app/validation.py` | 400/409 error codes, raw-body JSON parsing |
| Night state & ordering | `app/session.py` | one pump per session processes events strictly in `seq` order; early events wait inside their request; a missing seq is given up after `gap_timeout_ms`; duplicates return the stored response |
| Ledger & pipeline | `app/session.py` (`_money`) | credit → frozen → funds → rules → hold capacity → freeze → apply |
| Rule language | `app/rules.py` | strict typing, missing facts, `all/any/not`, operator semantics |
| Facts & features | `app/features.py` | every keyword in the table, data-driven (`FEATURES`) |
| **AI rule compiler** | `app/compiler.py` | Claude translates each English rule text into a compiled rule (JSON condition tree + outcome), validated, cached by text, compiled in parallel; RULES_UPDATE compilation starts as soon as it arrives |

State is kept in memory in **one process** (single asyncio event loop),
which is why the service must run as exactly one replica with one worker.

## Run locally

```bash
python -m venv .venv
.venv/Scripts/activate          # Windows; use source .venv/bin/activate elsewhere
pip install -r requirements.txt
export NW_API_KEY=...            # TokenHarbor key, needed to compile rules
uvicorn app.main:app --port 8000 --workers 1
```

## Tests

```bash
python -m tests.test_engine                  # ordering, duplicates, ledger, holds, freeze, validation
python -m tests.replay                       # Night 0 with the spec's compiled rules (no key needed)
python -m tests.replay --live                # Night 0 compiling the rules with Claude
python -m tests.rule_cases --repeat 2        # 14 harder rule texts, checked against hand-written answers
python -m tests.replay --url https://<app>.up.railway.app --session-suffix -run1
```

## Deploy (Railway)

1. Push this repo to GitHub, then in Railway: New Project → Deploy from GitHub repo.
2. Variables: `NW_API_KEY` (TokenHarbor key, required); optional `NW_BASE_URL`, `NW_MODEL`, `NW_EFFORT`, `NW_COMPILE_TIMEOUT`.
3. Settings → Networking → Generate Domain (gives the public HTTPS URL).
4. `railway.json` pins 1 replica, 1 worker, no sleeping, health check on `/health`.
5. After the final deploy, turn off automatic deploys so nothing changes during evaluation.

## Tech stack

Python 3.12, FastAPI, Uvicorn, Anthropic Python SDK pointed at TokenHarbor (Claude Haiku 5.5, `claude-haiku-5.5`), httpx (tests).

## AI tools used

- **Claude Haiku 5.5 via TokenHarbor** at runtime, to compile the desk's English rules into exact rules.
- **Claude Code** as an AI coding assistant while building this repository.

## Credits

FastAPI, Uvicorn, httpx, Anthropic Python SDK. Night 0 sample (`tests/fixtures`) from the organisers.
