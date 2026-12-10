# Night Watch — Byte City Bank real-time rule engine

RUET CSE Fest 2K27 · BYTE CITY AI Hackathon · Mission 01

A single HTTP service that receives the events of simulated banking nights, puts them back in order,
keeps every night's ledger, compiles the risk desk's spoken English rules into exact rules, and returns
the one correct decision for every event.

## Endpoints
| Method | Path | |
|---|---|---|
| GET | `/health` | `{"status":"ok"}` |
| POST | `/decide` | one event in, one decision out |

## Architecture
```
POST /decide
  └─ validate (400: MALFORMED_JSON, MISSING_FIELD, INVALID_FIELD, UNKNOWN_TYPE, UNKNOWN_SESSION, UNKNOWN_ACCOUNT)
  └─ idempotency (duplicate → stored answer; changed payload → 409 PAYLOAD_MISMATCH; given-up seq → 409 STALE_SEQ)
  └─ per-night ordering buffer: events wait until every lower seq is processed;
     a missing seq is given up after config.gap_timeout_ms
  └─ in-order processing (one asyncio lock per night → no double-spend in a rush)
       money in  → credit, APPROVE
       money out → frozen? → funds? → rule engine → hold capacity → freeze → apply ledger
       ANALYST_VERDICT → release / capture holds, mark confirmed-fraud payees
       RULES_UPDATE    → swap in the compiled ruleset (422 COMPILATION_FAILED keeps the old one)
```

| File | Role |
|---|---|
| `app.py` | HTTP, validation, ordering/gap timeout, idempotency, ledger, decision pipeline |
| `features.py` | every `f.*` feature and built-in fact from the keyword table, computed from the night's history |
| `rules.py` | condition evaluator (strict types, missing semantics, NFC `contains_any`) and the rule compiler |
| `fallback.py` | deterministic backup compiler for the spoken rules |
| `prompt.py` | compiler prompt: the desk's speaking conventions and the full keyword table |
| `rule_cache.json` | pre-compiled rules (Night 0) — compiled texts are cached in memory by SHA-256 |

### How rules are compiled
Each enabled rule's English text is sent to an LLM (temperature 0) with the conventions of Rule Language §1.7
and the whole keyword table. The returned JSON is validated (operators, outcome enums, and every fact must be
`event.*`, a table keyword, or `undefined.*` for things the table does not define, which always read as missing).
Invalid output is retried until the request's time budget runs out. All rules of a ruleset compile in parallel,
and a `RULES_UPDATE` starts compiling the moment it arrives, even while it waits for its turn in the order.

### Backup compiler (no AI needed)
`fallback.py` is a deterministic parser for the desk's conventions (§1.7): fixed outcome words, boundary words,
explicit grouping (`both…and`, `either…or`, `all of these:`, `any one of these:`, `N things:`,
`it is not the case that`), quoted values, typed values, empty lists, and a phrase→keyword mapper for every
fact and feature. It runs when no API key is set, the API errors or times out, or the AI output fails validation.
Only if both fail is `422 COMPILATION_FAILED` returned. `python tests/test_fallback.py` checks 25 phrasings.

### Decision semantics
* Rules run by `priority`, ties by `id` (code-point order); disabled rules are skipped.
* A matching `stop` rule ends evaluation.
* Final decision = most severe matched decision (DECLINE > HOLD > APPROVE); `reason_codes` = reasons of the
  matched rules in evaluation order (NONE dropped unless nothing else); no match → ruleset default.
* `facts` = every feature/built-in fact read by an enabled rule, `null` when missing.

## Run locally
```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...          # or OPENAI_API_KEY (+ OPENAI_BASE_URL for any OpenAI-compatible API)
uvicorn app:app --port 8000 --workers 1
python tests/replay.py tests/Night_Watch_Night_0.json   # replays the practice night, diffs every graded field
python tests/scenarios.py                          # 28 edge cases: validation, idempotency, gaps, ledger, rush
```

Environment variables (all optional; without a key the backup parser is used): `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`, optional `OPENAI_BASE_URL`, optional `LLM_MODEL`.

**Always run exactly one worker process**: all night state lives in memory.

## Deploy
Render: push this repo, "New → Blueprint" (uses `render.yaml`), set `ANTHROPIC_API_KEY`.
Any Docker host works too (`Dockerfile`).
