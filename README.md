# Night Watch — Byte City AI Hackathon (Mission 01)

A real-time fraud rule engine for Byte City Bank. The service exposes `GET /health` and `POST /decide`.
For every event it puts the night back in order, keeps balances, holds and freezes, compiles the risk desk's
**spoken English rules** into exact rules with an LLM, and returns one decision.

## How it works

| Part | File | What it does |
|---|---|---|
| HTTP layer | `app/main.py` | `/health`, `/decide`, JSON parsing, error codes |
| Validation | `app/validate.py` | `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, timestamps, enums |
| Night state + ordering | `app/engine.py` | Per-session reorder buffer (waits up to `gap_timeout_ms` for a missing seq, then gives it up), duplicates (`PAYLOAD_MISMATCH`, `STALE_SEQ`), ledger, holds and hold capacity per Dhaka hour, analyst verdicts, freezes, the decision pipeline (§10.2) |
| Features | `app/features.py` | Every keyword of the table (counts, distinct counts, sums, maxima, "minutes since", last values) computed from the night's history |
| Rule evaluation | `app/rules.py` | Strict-typed operators, `all`/`any`/`not`, priority order, stop flag |
| AI rule compiler | `app/compiler.py` | Sends the English rule texts plus the keyword table and the desk's conventions to an LLM and gets back exact JSON rules. The outcome (decision, reason, freeze, stop) is also parsed deterministically from the fixed outcome words. Checks that every number and quoted value in the text survives. Results cached by text. |

Concurrency: one process, asyncio, one lock per night, so events of a night are processed strictly in seq order
while many nights run in parallel.

## Run locally

```bash
pip install -r requirements.txt
export GEMINI_API_KEY=...        # and/or CEREBRAS_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY
uvicorn app.main:app --port 8000 --workers 1
python tests/replay.py http://localhost:8000 tests/Night_Watch_Night_0.json
```

Offline test without an LLM (uses the compiled rules published in the Rule Language document):

```bash
COMPILE_FIXTURES=tests/night0_fixtures.json uvicorn app.main:app --port 8000
```

`POST /debug/compile` with a ruleset shows what the compiler produces.

Other tests: `python tests/scenarios.py http://localhost:8000` (live server) and `python tests/test_fixes.py`
(in-process, no network).

Compile accuracy: `tests/compile_cases.json` holds 52 rule texts written to Rule Language §1.7, each with the
compiled rule the spec gives it. `python tests/compile_eval.py --env-file .env --repeat 3` compiles them with
the configured providers under the real 7 s budget and reports correct / wrong / failed-to-compile and timings.
It is only a measuring tool: the service never loads these answers.

## Configuration

| Env var | Meaning |
|---|---|
| `LLM_PROVIDERS` | Order to try, default `gemini,cerebras,groq,openrouter` (providers without a key are skipped); `tokensbd` can be listed too |
| `GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `TOKENSBD_API_KEY` | API keys; several comma-separated keys are rotated |
| `GEMINI_MODEL`, `CEREBRAS_MODEL`, `GROQ_MODEL`, `TOKENSBD_MODEL` | Model overrides (tokensbd default `deepseek-ai/deepseek-v4.1-flash-1017`) |
| `REASONING_EFFORT` | `low` (default), `medium`, `high` |
| `HEDGE_AFTER_S` | If the first LLM call has not answered after this many seconds (default 3.5), the next provider is called in parallel; a failed call is replaced at once; the first valid answer wins |

Each SESSION_START / RULES_UPDATE may compile for 7.0 s minus the time since its request arrived (at least 0.5 s must be left, else 422 COMPILATION_FAILED). Sessions idle for over 2 hours are dropped every 10 minutes.

## Deploy

Render free web service (`render.yaml`): single always-on process, `--workers 1` (state is in memory, so it must be one process).

The free plan stops a service after 15 minutes without inbound traffic, and waking it takes longer than the 8 s limit and loses every night held in memory. So on Render the app GETs its own public `/health` (`RENDER_EXTERNAL_URL`, set by Render) every 10 minutes. `KEEPALIVE_URL` overrides the URL and `KEEPALIVE_INTERVAL_S=0` turns it off. A redeploy or crash still starts with no sessions.

## Tech stack

Python 3.12, FastAPI, Uvicorn, httpx. LLMs via OpenAI-compatible APIs: Google Gemini 3.5 Flash-Lite (default; reasoning effort sent), gpt-oss-120b (Cerebras / Groq).

## AI tools used

- **Claude (Anthropic)** and **Claude Code**: design, implementation and tests.
- **DeepSeek V4.1 Flash (via tokens.bd), Gemini 3.5 Flash-Lite**: runtime translation of the English rules into exact rules.
- **Antigravity** with **Gemini 4 Neon** (used by Faiaz): analysis and reviewing.

## Credits

FastAPI, Uvicorn, httpx (open source). Problem: Byte City AI Hackathon, RUET CSE Fest 2K27.
