# Night Watch — reference implementation

A reference build of the RUET Byte City "Night Watch" service: `GET /health` and `POST /decide`.
Python + FastAPI, all state in memory, one process.

```
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...            # optional: fallback when the parser is unsure
uvicorn app.main:app --port 8000 --workers 1
python -m tests.smoke_test              # offline end-to-end test (no key needed)
python -m tests.test_parser             # English -> rule parser tests
python -m tests.replay_night Night_Watch_Night_0.json [--url https://...]
```

## Layout

| File | What it does | Spec |
|---|---|---|
| `app/main.py` | HTTP layer, JSON parsing, session lookup | PS §5, §8.4 |
| `app/validation.py` | 400 errors: MALFORMED_JSON, MISSING_FIELD, INVALID_FIELD, UNKNOWN_TYPE, UNKNOWN_ACCOUNT | PS §7, §8.4 |
| `app/session.py` | One night: seq ordering, gap timeout, duplicates, ledger, holds, freezes, verdicts, the 7-step pipeline | PS §6, §10 |
| `app/rules.py` | Facts, features, condition evaluator (strict types, missing = false) | RL §1.3–1.6 |
| `app/keywords.py` | The keyword table as data (every feature's types / key / window / filter) | RL §2 |
| `app/parser.py` | Deterministic English → rule parser built on the desk's conventions; no API needed | RL §1.7 |
| `app/compiler.py` | Cache → parser → (only if the parser is unsure **and** a key is set) Claude; compiled in parallel | RL §1.7–1.8 |

## How the hard parts are handled

- **Ordering.** Each night has `next_seq` and a buffer. A request for a future seq is parked on a future and answered once its turn comes. When a hole appears (a later seq is waiting), a timer of `gap_timeout_ms` starts; when it fires, the missing seq is given up and a late copy later gets `409 STALE_SEQ`.
- **Duplicates.** Every answer (including 422) is stored by seq. Same payload → same answer, even after a rules update. A different payload → `409 PAYLOAD_MISMATCH`. Invalid (400) events are never stored and don't take a turn.
- **Concurrency.** A single asyncio loop owns all state, and each night processes one event at a time under a lock, so balances can't race. Run exactly **one worker**.
- **Features** scan the night's processed history (all decisions, any ruleset), so a rule added mid-night sees earlier events.
- **Compiling rules.** One model call per rule text, all rules of a ruleset in parallel, with a 7 s budget (the grader's limit is 8 s). On failure: `422 COMPILATION_FAILED`; a failed SESSION_START leaves the default only, and a failed update keeps the previous ruleset. Set `NW_RULE_CACHE=file.json` to preload compiled rules (used by the tests).

Config: `NW_MODEL` (default `claude-opus-5-5`), `NW_EFFORT` (default `low`), `NW_COMPILE_BUDGET_S` (default `7.0`).

## Assumptions the PDFs don't settle (check against Night 0)

1. **Several matched rules:** final decision = most severe (DECLINE > HOLD > APPROVE); `reason_codes` = reasons of the matched rules in evaluation order, de-duplicated, without NONE (`["NONE"]` if nothing is left). See `Session._money`.
2. **No rule matched:** `reason_codes = [default.reason]`.
3. **Duplicate detection** ignores `received_at`. Everything else must match.
4. **Gap clock** starts when a later seq is waiting behind the hole.
5. Customer integer fields must be ≥ 0, `amount` > 0, and account balances in config ≥ 0; anything else is `INVALID_FIELD`.
