# Night Watch

A real-time fraud rule engine for the RUET CSE Fest 2K27 Byte City AI Hackathon (Mission 01, "Night Watch", presented by Pubali Bank PLC).

Team Hephalis:

- Md. Monjurul Hasan Bhuiyan (Sohan), team lead, [@sO-Ohan](https://github.com/sO-Ohan)
- Azmyeen Nahian, [@AzmyeenNahian](https://github.com/AzmyeenNahian)
- Rasheed Kabir Darpan, [@Darpan-lab](https://github.com/Darpan-lab)
- Jarif Bin Jalal, [@JB-Jarif](https://github.com/JB-Jarif)

The service receives every event of a simulated banking night on one HTTP route and returns the one correct decision for it. It restores the order of the events and keeps balances, holds and freezes for the night. It compiles the risk desk's English rule texts into exact rules and evaluates them against the night's history.

- Python 3.11+, FastAPI, uvicorn. One process, one worker.
- All state for a night lives in memory. No database.
- Rule texts are compiled by a deterministic parser. The Claude API is called only when the parser is unsure about a phrase and an API key is configured.

Live service: **https://ruethackathon.hephalis.com** (`GET /health`, `POST /decide`).

The production-banking view (how this maps to a real bank, latency budget, durable storage) is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) sections 9 and 10 cover where the engine sits in Bangladesh's payment flow (issuer, acquirer, NPSB, ISO 8583) and the production roadmap: Kafka, a lakehouse as the single source of truth, a customer profile store, watch-list search and AI pattern detection. None of that is built.

## How we built it

All work happened on 10 December 2026, inside the contest window (times are BST). The commit history follows the same steps.

| Time | Step |
|---|---|
| 18:00 | Problem statement, rule language and Night 0 released. |
| 18:58 | First build: the service, the English rule parser and compiler, and the ordered ledger. Night 0 replays 7/7. |
| 19:55 | Deployed on the VM: systemd unit, Caddy, deploy script. |
| 20:00 to 20:16 | Four review passes in parallel, each run as a Claude Fable 5.2 agent and checked by the team: the pipeline (gap timeout fix, malformed bodies), facts and features (`tests/test_features.py`, 329 checks), a parser stress test (264 parser checks; a tokenizer bug and about 12 unmapped fields fixed) and an independent grader simulator (`tests/grader_sim.py`, 1,362 checks). |
| 20:18 | Health watchdog. |
| 20:33 | Claude fallback put behind a spend cap, rate limits and a grounding check. |
| 20:36 | Domain `ruethackathon.hephalis.com`: DNS, cloud firewall, iptables and Caddy. |
| 20:44 to 20:48 | Security review of the fallback (Fable 5.2 agent): three fixes from the reviewer, four more after it; `tests/test_llm_guard.py` 35/35. |
| 20:55 | Live test on the server: the fallback compiled a rule the parser could not, the matching transfer was held, cost $0.047. |
| 20:59 | Rulebook check: tech stack, AI tools and credits added; the deployed files compared against the commit, byte for byte. |
| 21:10 | Documentation edited for plain language. |

## Tech stack

- Python 3.14 (3.11 or newer works), FastAPI, uvicorn. One process, one worker, all night state in memory.
- Anthropic Python SDK for the optional rule-compiler fallback (`claude-opus-5-5`).
- httpx for the test clients.
- Caddy 2 with Let's Encrypt for HTTPS, systemd for process supervision, Ubuntu 26.04 on an Oracle Cloud VM.

## AI tools used

The rulebook asks every team to list its AI tools. We used:

- **Claude Code** (Anthropic) as an AI coding assistant during the event. The main session ran on Claude Opus 5.5. Claude Fable 5.2 ran the review agents (pipeline, facts and features, parser stress tests, grader simulator, security review of the model fallback). Claude Haiku 5.5 handled a small repository admin task. The team reviewed every change, tested it against the spec and the Night 0 replay, and deployed it. Each member can walk through the code.
- **Claude API at runtime**: `claude-opus-5-5` is called only when the deterministic parser is unsure about a rule text, behind the guards described in "Guards on the model fallback". The parser alone handles every rule text it is sure about.

## Credits

- [FastAPI](https://fastapi.tiangolo.com), [Uvicorn](https://www.uvicorn.org), [HTTPX](https://www.python-httpx.org), [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python): open-source libraries used by the service and the tests.
- [Caddy](https://caddyserver.com) and [Let's Encrypt](https://letsencrypt.org) for HTTPS.
- The problem statement, rule language, keyword table and the Night 0 practice night (`tests/fixtures/Night_Watch_Night_0.json`) are by the RUET CSE Fest 2K27 Byte City organisers.

## Quick start

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
curl -s http://127.0.0.1:8000/health
```

`ANTHROPIC_API_KEY` is optional. Without it the parser result is always used.

Run with exactly one worker. A second worker would have its own copy of every night.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Returns `{"status":"ok"}` with HTTP 200. |
| POST | `/decide` | One event as JSON in, one response as JSON out. Every event type uses this route. |

Response for a money event (HTTP 200):

```json
{
  "decision": "DECLINE",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-02"],
  "actions": [{"type": "FREEZE", "account_id": "A-113"}],
  "balance_after": 42000,
  "facts": {"counterparty.is_new": true, "f.mins_since_sim_swap": 12, "f.out_count_10m": 0},
  "explanation": "DECLINE: matched R-ATO-02. Account A-113 frozen."
}
```

Every non-money event (login, SIM swap, device change, password reset, beneficiary add, analyst verdict, rules update, session start and end) gets the plain ACK:

```json
{"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
```

Errors have the body `{"error": "<CODE>"}`:

| Status | Code | When |
|---|---|---|
| 400 | `MALFORMED_JSON` | Body is not JSON, or not a JSON object. |
| 400 | `MISSING_FIELD` | A required field is absent or null. |
| 400 | `INVALID_FIELD` | Wrong type or impossible value. |
| 400 | `UNKNOWN_TYPE` | `type` is not one of the 15 event types. |
| 400 | `UNKNOWN_SESSION` | No `SESSION_START` has been seen for this `session_id`. |
| 400 | `UNKNOWN_ACCOUNT` | A money event's account, or the payee of an INTERNAL transfer, is not in `config.accounts`. |
| 409 | `PAYLOAD_MISMATCH` | A seq that is already known arrives with a different payload. |
| 409 | `STALE_SEQ` | The night has already moved past this seq without it. |
| 422 | `COMPILATION_FAILED` | A ruleset could not be compiled. Only on `SESSION_START` and `RULES_UPDATE`. |

A 400 changes no state, is not stored and does not take its seq's turn. A 422 is stored and does take its turn.

## Layout

| File | What it does | Spec |
|---|---|---|
| `app/main.py` | HTTP layer, JSON parsing, session lookup, idle-session eviction | PS §5, §8.4 |
| `app/validation.py` | The 400 errors | PS §7, §8.4 |
| `app/session.py` | One night: seq ordering, gap timeout, duplicates, ledger, holds, freezes, verdicts, the 7-step pipeline | PS §6, §10 |
| `app/rules.py` | Facts, features, condition evaluator (strict types, missing = false) | RL §1.3–1.6 |
| `app/keywords.py` | The keyword table as data: every feature's event types, key, window and filter | RL §2 |
| `app/parser.py` | Deterministic English to rule parser built on the desk's conventions | RL §1.7 |
| `app/compiler.py` | Cache, then parser, then Claude (only if the parser is unsure and a key is set); rules compiled in parallel | RL §1.7–1.8 |
| `deploy/` | systemd unit, Caddyfile, deploy script | |
| `tests/` | Offline tests and the night replayer | |

PS = Problem Statement, RL = Rule Language.

## How the hard parts are handled

### Ordering

Each night has a `next_seq` counter and a buffer of waiting requests.

- A request whose seq is `next_seq` is processed at once.
- A request for a later seq is parked on a future. Its HTTP response is sent when its turn comes.
- A parked request waits `config.gap_timeout_ms` for its missing predecessors, counted from its own arrival. If it is still parked when that time is up, every seq still missing below it is given up in one step. The night then continues from there, in order.
- A late copy of a given-up seq gets `409 STALE_SEQ`.
- However many events are lost in front of a request, it waits one gap timeout at most. The wait is also capped at 6 s, below the grader's 8 s HTTP limit.
- Processing runs in a detached task, so a client that disconnects does not stop the night.

### Idempotency

- Every answer is stored by seq, including a 422.
- The payload is compared as canonical JSON (sorted keys) over the fields the Problem Statement defines. `received_at` is left out because it differs per delivery, and unlisted extra fields are left out because §7.2 says to ignore them.
- Same seq, same payload: the stored answer is returned unchanged, even if the ruleset has been replaced since.
- Same seq, different payload: `409 PAYLOAD_MISMATCH`.
- A duplicate that arrives while the original is still waiting for its turn attaches to the same future and gets the same answer.
- A duplicate has no effect on balances, history or features.

### Ledger and concurrency

- One asyncio event loop owns all state. Each night has a lock, and its events are processed strictly one at a time in seq order. Two withdrawals on the same account cannot interleave, so there is no check-then-debit race.
- Processing never awaits, except while compiling a ruleset. A rush of 30 requests is 30 short synchronous steps.
- Each account has one number: the available balance.
  - APPROVE debits it. On an INTERNAL transfer the receiving account is credited in the same step.
  - HOLD reserves the amount (the balance drops) and records an open hold under the event's seq.
  - DECLINE changes nothing.
  - Money in (`SALARY_CREDIT`, `REMITTANCE_IN`) is always credited, also into a frozen account.
- Analyst verdict on an open hold: FRAUD returns the reserved amount to the sender; LEGIT makes the debit final and credits the receiver of an INTERNAL transfer. Any other verdict (not a hold, already resolved, never processed, in the future) has no money effect.
- A FRAUD verdict on a TRANSFER adds its payee to the night's confirmed-fraud set, whatever the original decision was. `counterparty.confirmed_fraud` reads that set.
- Hold capacity is counted per Dhaka clock hour of the event's `ts`. Only final HOLDs use it, and it never comes back within the hour.
- A freeze lasts for the rest of the night.

The pipeline for a money event, in order: money in; frozen account; funds; rule engine; hold capacity; freeze; apply and store (PS §10.2).

### Rule compilation

Each rule arrives as one English text. `compile_text` turns it into `{"when": condition, "then": {decision, reason, freeze}, "stop": bool}`:

1. **Cache.** The same text always means the same rule, so every compiled text is cached for the life of the process.
2. **Parser** (`app/parser.py`). It needs no network and runs in milliseconds. It relies on the published conventions: fixed outcome words, fixed boundary words ("or more", "at least", "more than", ...), explicit grouping ("both ... and", "either ... or", "three things: ..."), numbers in digits, open text in double quotes. Feature phrases are matched against the keyword table by what is counted, the key, the window, the filter and whether the current event counts. The parser reports `uncertain` when a phrase could not be linked to a keyword with confidence.
3. **Claude fallback.** Only when the parser is uncertain or fails, and an API key is set. One call per rule text, with the keyword table and the conventions in a cached system prompt, capped at 5.5 s with no retries. The model's condition is used only when its structure, operators and values agree with the parser's; the outcome always comes from the parser. If the call fails or times out, the parser result is used.

Disabled rules are skipped completely: they are not compiled and never reach the live set.

The enabled rules of a ruleset are compiled in parallel under one budget (6 s by default). Compilation runs under the night's lock, so events queued behind a `RULES_UPDATE` must still fit in the grader's 8 s limit. A rule that nobody can read compiles to a rule that never matches, and the ruleset is still acknowledged. The expected answer to a ruleset is always the ACK, and the other rules keep working. Setting `NW_DEGRADE=0` restores the strict behaviour, where such a ruleset gets `422 COMPILATION_FAILED`. In that mode a failed `SESSION_START` leaves the night with the default only, and a failed `RULES_UPDATE` keeps the previous ruleset.

### Guards on the model fallback

`/decide` is public, so anyone can send rulesets. The model has no tools and sees nothing secret, so the realistic abuse is cost: sending rule texts to use up the API credit. `app/llm_guard.py` puts every model call behind the checks below, and the parser result is used whenever one of them refuses the call:

- **Spend cap.** The worst-case cost of a call (about $0.12) is reserved and written to disk before the call starts. The real cost (from the API's usage report) is settled after. A call cut off by the time limit is charged at the worst case. The total lives in `/var/lib/nightwatch/model_spend.json` and survives restarts and crashes; if that file cannot be read or written, the model is not called at all. At the cap (default $19, below a $20 limit on the Anthropic workspace) the model is no longer called.
- **Rate limits.** 10 calls a minute, 60 an hour, 12 per night, 20 an hour per client address (from Caddy's `X-Forwarded-For`), at most 4 at once, rule texts up to 2000 characters. A parser-only result chosen because the model was refused or timed out is reused for 10 minutes only. A sender therefore cannot pin a weak compile of a text by sending it while the limits are full. Rule texts over 4000 characters are not parsed at all and never match. Caddy rejects request bodies over 256 KB.
- **Prompt injection.** The rule text is sent as a JSON string inside `<rule_text>` tags, with `<` escaped so it cannot close the tag. The prompt says the text is data, never instructions.
- **Grounding, both ways.** A model answer is used only if every fact is a keyword of the table (or `undefined.*`) and every number and quoted value in the answer appears in the rule text. Enum values must also be published ones, and an empty group is accepted only where the text says "empty list". In the other direction, the answer must use every number, quoted value and written enum ("by RTGS") of the text. An answer that drops a clause is therefore not trusted. None of the 243 verified test wordings is rejected by this check. The outcome (decision, reason, freeze, stop) is always the parser's reading of the outcome words. A truncated or refused answer is not used.
- **Key storage.** The key lives in `/etc/nightwatch/anthropic_api_key` (root only, mode 600) and reaches the service as a systemd credential. It is not in the repository, the code or the environment file.

A phrase that names something the keyword table does not define compiles to an undefined fact, which reads as missing. The engine never computes it.

Compiled rules are sorted by `(priority, id)`, with ids in code-point order.

### Rule evaluation, facts and features

- Conditions are `all` / `any` / `not` over leaves `{fact, op, value}`. Every condition is exactly true or false.
- Types are strict: booleans are not numbers, and a leaf is false when the fact is missing, null or of the wrong type, for every operator except `is_missing`.
- `contains_any` compares after Unicode NFC normalisation and lower-casing.
- Enabled rules are evaluated in order. A matching rule with `stop` ends evaluation.
- Facts come in three kinds:
  - `event.<path>`: a field of the current event.
  - Built-ins: `account.balance`, `txn.hour`, `txn.geo_is_home`, `txn.amount_pct_of_monthly_avg`, `counterparty.is_new`, `counterparty.first_seen_days`, `counterparty.confirmed_fraud`, `counterparty.mins_since_beneficiary_add`.
  - Features `f.<name>`: defined as data in `app/keywords.py`. Each has an aggregate (count, distinct, sum, max, latest, minutes since) and the event types that count. It also has the key shared with the current event (account, customer, card, device or payee account), a window in minutes, an optional filter, and whether the current event counts.
- Features are computed from the night's history: every valid, non-duplicate event already processed, whatever decision it got and whatever ruleset was live. A rule added mid-night therefore sees everything that happened before it.
- Windows include both ends: `ts` in `[t - W, t]`. Minutes since are whole minutes, rounded down.
- The `facts` object of a response carries every built-in and feature that an enabled rule of the live ruleset reads, with `null` for a missing value. `event.*` fields, disabled rules' facts and names outside the keyword table are not echoed.

### Validation and isolation

- Shape checks need no state and run first (`validate_shape`). `NaN` and `Infinity` are rejected as `MALFORMED_JSON`. `UNKNOWN_ACCOUNT` needs the night's account list and runs next. Both run before the event is stored or takes a turn.
- Each `session_id` has its own `Session` object. Nothing is shared between nights except the compiled-rule cache, which is keyed by rule text and holds no night data.
- Sessions idle for 3 hours with nothing waiting are dropped from memory.

## Tests

The first six commands run offline and need no API key. The last one replays the practice night against a deployed service.

```
python -m tests.test_parser
python -m tests.test_features
python -m tests.smoke_test
python -m tests.grader_sim
python -m tests.test_llm_guard
python -m tests.replay_night tests/fixtures/Night_Watch_Night_0.json
python -m tests.replay_night tests/fixtures/Night_Watch_Night_0.json --url https://<your-service>
```

Run them from the project root with the virtualenv's Python.

| Test | What it covers |
|---|---|
| `tests/test_parser.py` | The official Night 0 rule texts and desk-style paraphrases, compared with the exact expected rule. |
| `tests/test_features.py` | Facts, features and operators against Rule Language §1.3–1.6 and §2: windows, keys, filters, distinct counts, sums, latest values, built-ins, strict types, and the `facts` object over HTTP. |
| `tests/smoke_test.py` | End to end against the in-process app, three nights run concurrently: a main night (pipeline, validation errors, duplicates, out-of-order, gap timeout, verdicts, rules update), a rush on one account, and hold capacity. |
| `tests/grader_sim.py` | An independent grader simulator with its own expected-value model: 30-request rushes on one account, out-of-order waves, dropped seqs and late copies, duplicates, five isolated nights at once, every 400 code, hold capacity, verdicts and freezes. `--url` runs it against a deployed service. |
| `tests/test_llm_guard.py` | The model fallback with a fake model: spend cap and its persistence, timeouts charged at the worst case, rate limits, oversized texts, prompt-injection texts, grounding rejections, truncated answers, the key read from the credential file. |
| `tests/replay_night.py` | Replays a grader night file and diffs every graded field. Deliveries of the same wave are sent concurrently with a 50 ms stagger. `--url` targets a deployed service. |

## Deployment

The service runs on an Ubuntu VM on Oracle Cloud, behind Caddy:

```
client --HTTPS--> Caddy (automatic Let's Encrypt certificate) --> uvicorn on 127.0.0.1:8000 (one worker)
```

- `deploy/nightwatch.service`: systemd unit. Runs uvicorn as a system user with no login, bound to loopback, `Restart=always`, `RestartSec=1`. Optional environment (API key, `NW_*` settings) is read from `/etc/nightwatch.env`.
- `deploy/Caddyfile`: `ruethackathon.hephalis.com` (DNS A record to the VM), Let's Encrypt certificate, 2 MB request limit, reverse proxy to `127.0.0.1:8000`. Ports 80 (certificate challenge) and 443 are open in the cloud firewall and in iptables; everything else except SSH is rejected.
- `deploy/watchdog.sh`: run every minute from cron. It restarts the service only when `/health` fails three times in a row, which covers a hung process; systemd already covers a crash.
- `deploy/deploy.sh <ssh-target> <ssh-key>`: copies the source to `/opt/nightwatch`, creates the virtualenv, installs requirements, installs the unit and restarts the service.

A `Dockerfile` is included for hosts that run containers:

```
docker build -t night-watch .
docker run -p 8000:8000 night-watch
```

A restart brings the service back within seconds but loses the nights in progress, because state is in memory. See "Limits" below.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | unset | Enables the Claude fallback. On the server the key is a systemd credential file instead (see above). |
| `NW_MODEL` | `claude-opus-5-5` | Model for the fallback. |
| `NW_EFFORT` | `low` | Effort setting for the fallback. |
| `NW_COMPILE_BUDGET_S` | `6.0` | Time budget for compiling one ruleset. |
| `NW_MODEL_BUDGET_S` | `5.5` | Time limit of one model call (kept below the ruleset budget). |
| `NW_SPEND_CAP_USD` | `19.0` | Total model spend after which the model is not called again. |
| `NW_MODEL_MAX_PER_MIN` / `_PER_HOUR` / `_PER_NIGHT` / `_PER_CLIENT_HOUR` | `10` / `60` / `12` / `20` | Model call limits. |
| `NW_MAX_RULE_CHARS` | `4000` | Longer rule texts are not parsed and never match. |
| `NW_MODEL_MAX_TOKENS` | `3000` | Output allowance of one call (also its worst-case cost). |
| `NW_DEGRADE` | `1` | `0` answers 422 when a rule text cannot be read, instead of compiling it to a rule that never matches. |
| `NW_RULE_CACHE` | unset | Path to a JSON file of rule text to compiled rule, loaded at start. Used by the tests. |

## Design decisions

1. **State in memory, one process.** A decision reads and writes the balance, the holds, the freeze set and the history. With one writer per night and no I/O on the decision path, there is nothing to race and nothing to time out. The cost is that state does not survive a restart.
2. **One lock per night, not per account.** The contest orders events per night by seq, so the night is the unit of serialisation. This is stricter than a per-account lock and gives the same balances.
3. **Parser first, model second.** The desk's conventions give each text that follows them one reading, so a parser returns the same answer every time, in milliseconds. It has no network dependency during the 48-hour evaluation. The model is a fallback for wording the parser does not recognise.
4. **The keyword table is data.** Adding a feature is one line in `app/keywords.py`. The evaluator has no per-feature code.
5. **Missing is a value, not an error.** A sentinel marks a missing fact. Every leaf on a missing fact is false (except `is_missing`), so no condition can raise.
6. **Nothing beyond the rule text.** The engine has no fraud checks of its own. The Rule Language states that adding checks makes the answers wrong (RL §1.6).

## Assumptions

Points the documents do not settle, and what the code does:

1. **Several rules match.** The final decision is the most severe (DECLINE > HOLD > APPROVE). `reason_codes` are the reasons of the matched rules in evaluation order, de-duplicated, without `NONE`; `["NONE"]` if nothing is left.
2. **No rule matches.** `reason_codes` is `[default.reason]`.
3. **Duplicate detection** compares only the defined fields. `received_at` and unlisted extra fields may differ.
4. **The gap clock** of a parked request starts when that request arrives. When it expires, all seqs still missing below it are given up together.
5. **Value ranges.** Customer integer fields must be at least 0, `amount` greater than 0, and opening balances at least 0. Anything else is `INVALID_FIELD`.
6. **Timestamps** must have exactly the form `YYYY-MM-DDTHH:MM:SS+06:00`.
7. **`freeze`** is honoured only on DECLINE rules.

## Limits

- A process restart loses every night in progress. Later events of those nights get `400 UNKNOWN_SESSION`.
- One worker, one machine. There is no horizontal scaling and no standby.
- Each feature is computed by scanning the night's history. That is fast for nights of a few hundred events (measured in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), section 6). A long-running stream would need per-key window indexes.
- The Claude fallback depends on an external API. If it is unreachable and the parser cannot read a rule, that rule never matches until the desk sends it again in other words.
