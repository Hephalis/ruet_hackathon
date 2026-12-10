# Night Watch: architecture and the production-banking view

This document explains how the contest engine is built and how each part would map to a real bank's fraud control. It separates three things throughout:

- **Built**: what the code in this repository does today.
- **Expressed as rules**: bank controls that need no code, because the desk can say them in the rule language.
- **Production only**: what a bank would add. None of it is implemented here.

The contest sets one hard constraint. It forbids logic beyond the rule text: "Adding fraud checks of your own, however sensible, makes your answers wrong" (Rule Language §1.6). A fact the keyword table does not define must be read as missing, never computed. The engine therefore contains no fraud knowledge of its own. Every control below enters as a rule text or as data.

## 1. Request path

```mermaid
flowchart TD
    G["Client or grader"] -->|"HTTPS"| C["Caddy: TLS, reverse proxy"]
    C -->|"HTTP on loopback"| U["uvicorn: one worker, one event loop"]
    U --> V{"Valid JSON and fields?"}
    V -->|"no"| E400["400 error, nothing stored"]
    V -->|"yes"| S{"Night known, or SESSION_START?"}
    S -->|"no"| E400
    S -->|"yes"| D{"seq seen before?"}
    D -->|"same payload"| R1["Return the stored answer"]
    D -->|"different payload"| E409["409 PAYLOAD_MISMATCH"]
    D -->|"night moved past it"| E409S["409 STALE_SEQ"]
    D -->|"new"| B["Reorder buffer: wait for its turn, at most one gap timeout"]
    B --> P["Process under the lock of the night, strictly in seq order"]
    P --> T{"Event type"}
    T -->|"SESSION_START, RULES_UPDATE"| K["Compile ruleset: cache, parser, Claude fallback"]
    T -->|"ANALYST_VERDICT"| AV["Release or capture the hold, record fraud payee"]
    T -->|"other non-money"| H["History"]
    T -->|"money"| M1{"Step 1: money in?"}
    M1 -->|"yes"| CR["Credit, APPROVE"]
    M1 -->|"no"| M2{"Step 2: account frozen?"}
    M2 -->|"yes"| DF["DECLINE ACCOUNT_FROZEN"]
    M2 -->|"no"| M3{"Step 3: enough balance?"}
    M3 -->|"no"| DI["DECLINE INSUFFICIENT_FUNDS"]
    M3 -->|"yes"| M4["Step 4: rule engine, facts and features from the history of the night"]
    M4 --> M5["Step 5: hold capacity for this hour"]
    M5 --> M6["Step 6: freeze if a matched DECLINE rule says so"]
    M6 --> M7["Step 7: apply to the ledger"]
    K --> H
    AV --> H
    CR --> H
    DF --> H
    DI --> H
    M7 --> H
    H --> ST["Store the answer under its seq"]
    ST --> RESP["HTTP response"]
```

Everything from the reorder buffer to the stored answer runs in one process with no I/O. The only step that waits on the network is the Claude fallback during ruleset compilation, and only when the parser is unsure.

## 2. How bank controls map to the engine

| Bank control | In this engine | Status |
|---|---|---|
| Regulatory limits (Bangladesh Bank): per transaction, per rail, per channel | A desk rule on `event.amount`, `event.rail`, `event.type`, and the rolling sums `f.out_sum_*` | Expressed as rules |
| Bank internal rules | Desk rules with a priority; lower number is evaluated first | Expressed as rules |
| Sanction and block lists (customer, payee or merchant) | `is one of` lists on `event.customer.id`, `event.counterparty.account_id`, `event.merchant.id`, `event.merchant.country`; `contains any of` on `event.counterparty.name`. DECLINE, freeze, stop, at the lowest priority number | Expressed as rules |
| Confirmed fraudster returns | `counterparty.confirmed_fraud`, fed by analyst FRAUD verdicts during the night | Built |
| Account state: frozen, insufficient funds | Pipeline steps 2 and 3, before any rule | Built |
| Customer behaviour over time | Features keyed by customer, account, device, card and payee (section 3) | Built |
| Tactics change during the night | `RULES_UPDATE` replaces the whole ruleset at a seq boundary; features still see all earlier events | Built |
| Suspicious but not certain | HOLD: funds reserved until an analyst verdict; limited by analyst capacity per hour | Built |

Static and dynamic rules use the same language. A static rule compares fields of the current event with fixed values. A dynamic rule also reads a feature of the night's history. Both are replaced the same way.

The examples below use the desk's wording. We ran each text through `app/parser.py`, and it compiles to the condition shown:

| Control | Rule text | Compiled condition |
|---|---|---|
| Sanctioned merchant country | If the merchant's country is one of these: "KP", "IR", decline it with no fraud reason, freeze the account, and don't check any further rules. | `event.merchant.country in ["KP","IR"]` |
| Blocked payee account | If the payee's account is one of these: "X-9001", "X-9002", decline it as mule activity, freeze the account, and don't check any further rules. | `event.counterparty.account_id in [...]` |
| Limit per rail | If the amount is 500000 Taka or more and the transfer is sent by NPSB, hold it for the analysts with no fraud reason, and keep checking the rest. | `event.amount >= 500000` and `event.rail == "NPSB"` |
| Unusual for this customer | If the amount as a whole percentage of the customer's average monthly outgoing amount is 300 or more, and the hour on a Dhaka clock when the event happened is less than 6, hold it for the analysts as a social engineering scam, and keep checking the rest. | `txn.amount_pct_of_monthly_avg >= 300` and `txn.hour < 6` |
| Dormant account | If the customer's last activity before tonight was 180 days ago or more and the amount is 10000 Taka or more, hold it for the analysts as a dormant reactivation, and keep checking the rest. | `event.customer.last_active_days >= 180` and `event.amount >= 10000` |

The thresholds and list entries are placeholders, not regulatory values.

What does not fit:

- **Sanction screening at bank scale.** Real lists have thousands of entries and need fuzzy name matching. Here a list is spoken inside a rule text and matched exactly. In production the list would live in a screening service and reach the engine as one fact (for example a boolean "sanction hit"). That fact would need a new keyword.
- **Calendar-day limits.** The keyword table only has windows in minutes within one night. A daily or monthly limit needs a new keyword backed by the core banking ledger.
- **Reason codes.** The contest has five fraud families and `NONE`. A sanction decline has no code of its own.

## 3. Customer-wise transaction behaviour

The engine keeps every processed event of the night in order. A feature is a question about that history, asked from the point of view of the current event.

| Key shared with the current event | What it captures | Examples from the keyword table |
|---|---|---|
| Customer | Authentication and account-change signals | Failed logins in a window, minutes since SIM swap, device change, password reset, last reset method |
| Account | Outgoing velocity and volume | Count and sum of outgoing payments in a window, largest transfer, minutes since last outgoing payment |
| Card | Card testing | Card payments in 5, 10, 15, 30 minutes; small payments of 100 Taka or less |
| Device | Shared or hijacked devices | Different customers on one device, failed logins on a device |
| Payee account | Mule collection | Different sending accounts paying one payee in a window |

Each feature is one line of data in `app/keywords.py`: aggregate (count, distinct, sum, max, latest, minutes since), event types, key, window, filter, and whether the current event counts. One generic function computes all of them.

The customer's longer-term baseline arrives on each event in the customer block: `avg_monthly_out`, `last_active_days`, `account_age_days`, `home_geo`, `segment`, `age_band`. Built-in facts compare the current event with it: `txn.amount_pct_of_monthly_avg`, `txn.geo_is_home`, `txn.hour`.

Production only: the baseline would come from a profile store that a batch job rebuilds from the core banking history (30 and 90 day spend, usual hours, usual payees, usual devices). The engine would read it as facts. A model score, if the bank uses one, would enter the same way, as one more fact a rule can compare with a threshold. The decision would then stay explainable by rule id.

## 4. Authentication: passkeys instead of SMS OTP

The engine does not authenticate anyone. It consumes authentication events and lets rules read them.

SMS OTP is the weak point because the code goes to the SIM, so after a SIM swap the attacker receives it. A fake login page can also collect it.

Passkeys (FIDO2/WebAuthn) remove both paths:

- The private key is created on the customer's device and stays there. The bank stores the public key.
- Login and transaction approval are a signed challenge, unlocked by fingerprint, face or device PIN. Nothing is typed and nothing travels by SMS.
- The key is bound to the bank's real domain, so a fake site cannot obtain a valid signature.
- The phone number is no longer a credential, so a SIM swap alone gives no access.

What remains is recovery ("I lost my phone, register a new passkey"), a stolen unlocked phone, and a real customer who is talked into approving a payment. Those are problems for fraud rules, which read the following events:

| Event | Fact a rule reads | Use |
|---|---|---|
| `SIM_SWAP` | `f.mins_since_sim_swap` | A recent swap before a transfer to a new payee: the Night 0 account-takeover rule |
| `DEVICE_CHANGE` | `f.mins_since_device_change`, `f.new_device` | A new device followed by a large outgoing payment |
| `PASSWORD_RESET` | `f.mins_since_reset`, `f.last_reset_method` | A reset by `SMS_OTP` or `CALL_CENTER` shortly before money moves |
| `LOGIN` (failed) | `f.failed_logins_*`, `f.dev_fail_30m` | Guessing before a takeover |
| `BENEFICIARY_ADD` | `counterparty.mins_since_beneficiary_add` | A payee added minutes before a large transfer |

These events are acknowledged with a plain ACK and kept in the history. No rule is evaluated when they arrive. Rules read them later, when a money event follows.

Production only: passkey enrolment and recovery would be events of their own. They would carry the passkey id and whether the device is new, with keywords such as "minutes since passkey enrolment". A recent SIM swap should delay or block recovery. SMS OTP should be removed as a fallback, or a reset by that method should be treated as a risk signal, which `f.last_reset_method` already allows.

## 5. Card traffic: ISO 8583 response codes

ATM and POS authorisations travel as ISO 8583 messages. In production an adapter would sit between the card switch and the engine. It would turn an authorisation request into a `CARD_TXN` event and the decision into the response code (field 39). The adapter is not built. The mapping would be:

| Engine result | Response code | Meaning |
|---|---|---|
| APPROVE | 00 | Approved |
| APPROVE with `HOLD_CAPACITY_EXCEEDED` | 00 | Approved; queued for review after the fact |
| DECLINE, `INSUFFICIENT_FUNDS` | 51 | Not sufficient funds |
| DECLINE, `ACCOUNT_FROZEN` | 62 | Restricted card |
| DECLINE by a rule with a fraud family (`CARD_TESTING`, `ACCOUNT_TAKEOVER`, ...) | 59 | Suspected fraud |
| DECLINE by a rule with reason `NONE` | 05 | Do not honour |
| HOLD | 59 or 01 (refer to issuer), by bank policy | See below |
| 400 validation error | 30 | Format error |
| 409 duplicate with a different payload | 94 | Duplicate transmission |
| No answer in time | 91 or 96 | Issuer unavailable or system malfunction |

Notes:

- These are the two-digit codes of the 1987 edition, which is still widely deployed. The 1993 and 2003 editions carry the same meanings as longer action codes. The final table must be taken from the interface specification of the switch in use.
- A card authorisation cannot wait for an analyst. HOLD therefore becomes a decline or a referral at the terminal, plus a case for the analyst. For account transfers (NPSB, BEFTN, RTGS, MFS) HOLD maps directly: the payment is queued and the funds are earmarked, which is what the engine's reservation does.
- A FREEZE action corresponds to a card or account block in the card management system.
- Repeat messages from the switch map to the engine's duplicate handling: same identity, same payload, same answer.
- Reversals are not modelled in the contest.

## 6. Latency budget

The contest allows 8 s per request. The banking requirement is a hard limit of 10 s and a goal of 1 s.

| Step | Cost | Bound |
|---|---|---|
| TLS and proxy | Network | Outside the engine |
| JSON parse, validation, session lookup | CPU, in memory | Microseconds to a millisecond |
| Reorder wait | 0 when events arrive in order | One `gap_timeout_ms` (1500 ms in the contest) per request, however many events are missing in front of it |
| Rule evaluation and features | CPU, in memory; one scan of the night's history per feature read | Grows with history length times features read |
| Ledger update, store answer | Integer arithmetic, dictionary writes | Microseconds |
| Ruleset compilation | Only on `SESSION_START` and `RULES_UPDATE`. Parser: milliseconds. Claude fallback: network | Capped at 6 s for the whole ruleset, 5.5 s per model call |

We measured the engine locally, in process, without network or TLS, on a laptop CPU (Intel i5-8265U). The workload was a night of 600 events and a two-rule ruleset reading four facts, with events sent one at a time. Per `/decide` call, the median was 0.9 ms, the 99th percentile 2.3 ms and the maximum 4.2 ms. We have not measured this on the deployment VM.

Two cases go past 1 s by design:

- **A missing event.** A request behind a hole waits up to one gap timeout, counted from its own arrival. The contest sets that value. A bank that receives per-account ordered traffic from its switch would not have a night-wide sequence and would not pay this wait.
- **A rules update that needs the model.** Events of that night queue behind it, because they must be judged by the new ruleset. Other nights are not blocked.

Production only: rules would be compiled, reviewed by a second person and tested off the decision path, then activated at a sequence point. No model call would sit in front of a payment. The parser-first design already keeps the model out of the path for every text that follows the conventions.

## 7. State: why it is in memory, and what production would use

**Built.** All state of a night (balances, open holds, freeze set, confirmed-fraud payees, event history, stored answers, reorder buffer) is held in Python objects in one process.

Why:

- Every decision reads and updates that state. With one writer per night and no I/O between check and debit, a balance cannot be raced and a decision cannot be half-applied.
- The latency is CPU only. There is no connection pool, no lock wait in a database and no timeout path to handle inside the 8 s limit.
- Nights are isolated and short. Nothing has to outlive the night.

What it costs:

- A restart loses the nights in progress. systemd brings the process back in about a second, but the state is gone and later events of those nights are answered `UNKNOWN_SESSION`.
- One process on one machine. No standby and no scaling out.

This is acceptable for a contest night but not for a bank.

**Production only.** The same engine would keep its in-memory state as a cache in front of durable storage:

1. **Append-only event journal.** Every accepted event and its decision is written and replicated before the response is released. The engine is deterministic: the same events in the same order give the same answers. Replaying the journal therefore rebuilds balances, holds, freezes and features exactly. `tests/replay_night.py` exercises this property against the practice night. The compiled form of each ruleset is journalled as well, so a replay never depends on a model call.
2. **Replicated system of record for money.** Balances and holds belong in the core banking database with synchronous replication, so an acknowledged debit survives the loss of the primary. Two options are Oracle Data Guard with synchronous redo transport and PostgreSQL synchronous replication. Updates take a row lock per account, which plays the role of the engine's per-night lock.
3. **Idempotency table.** A unique key on the message identity with the stored response, in the same transaction as the ledger update. This is the durable form of the engine's answer store.
4. **Partitioning.** One writer per partition of accounts instead of one process for everything. Features keyed by device or payee cross partitions and need a shared feature store or an agreed routing rule.
5. **Standby engine.** A second instance follows the journal and takes over on failure.
6. **Window indexes.** Per-key rolling windows instead of a history scan, so the cost per feature does not grow with the length of the stream.

## 8. What is deliberately absent

- No fraud checks beyond the rule text, no model score and no list of the engine's own. The contest forbids them.
- No authentication, no ISO 8583 adapter, no durable store. Sections 4, 5 and 7 describe where they would attach.
- No real customer data. All events in the contest are synthetic.

## 9. Issuer, acquirer and NPSB: where this engine sits

Not built. This section places the engine in Bangladesh's payment flow.

Take a City Bank customer who uses a City Bank card at a BRAC Bank ATM or POS terminal.

- **Issuer:** City Bank. It issued the card and holds the account, so it decides whether the money may leave. Fraud detection for the customer runs here.
- **Acquirer:** BRAC Bank. It owns the terminal or the merchant relationship. It forwards the request and can screen its own terminals and merchants, but it does not decide on the customer's debit.
- **Switch:** NPSB (National Payment Switch Bangladesh, run by Bangladesh Bank) routes the request from the acquirer to the issuer and the answer back.

An interbank transfer over NPSB works the same way. The sending bank (City Bank) checks the debit before it leaves, which is this engine's job. The receiving bank (BRAC Bank) watches incoming credits for mule patterns. The features `f.cp_senders_30m`, `f.payers_60m` and `f.senders_to_cp_60m` (many senders paying one account) are that check.

Night Watch is the issuer-side engine: approve, hold or decline on money leaving the customer's account, and always credit money coming in (Problem Statement §10.1).

### The ISO 8583 path

Card and NPSB traffic travels as ISO 8583 messages. An adapter at the issuer would sit between the switch interface and the engine:

1. The acquirer sends an authorisation or financial request (MTI 0100 or 0200; 2100 or 2200 in the 2003 edition) through NPSB.
2. The adapter maps the message to a `CARD_TXN` event:

| ISO 8583 data element | Event field |
|---|---|
| DE2 primary account number (tokenised) | `card_id`, and through the card the account and customer |
| DE4 transaction amount, DE49 currency | `amount` (in Taka) |
| DE7 transmission date and time, DE12/DE13 local time and date | `ts` |
| DE18 merchant category code | `merchant.category` |
| DE22 POS entry mode | `entry_mode` (ONLINE or POS) |
| DE42 card acceptor ID, DE43 name and location | `merchant.id`, `merchant.country` |
| DE32 acquiring institution ID | the acquirer, for acquirer-level rules |
| DE11 STAN, DE37 retrieval reference number | message identity, used for duplicate detection |

3. The engine decides in about a millisecond (section 6).
4. The adapter answers with the matching response (0110 or 0210) and the decision in DE39 (section 5).

Duplicate and retried messages from the switch map to the engine's idempotency: same identity, same answer. Reversals (MTI 0400 and 0420) are not modelled in the contest and would need their own event type.

## 10. Production roadmap from the team's design board

Not built. These are the pieces a bank deployment would add around the engine, in the order the data flows.

1. **Event stream.** The core banking system, the NPSB interface and the digital channels publish every event to Kafka, partitioned by account. Ordering per account comes from the partition, so the night-wide gap wait of the contest (section 6) goes away.
2. **Lakehouse as the single source of truth.** An ETL or streaming job writes every event and decision to open table-format tables (Apache Iceberg or Delta Lake) on object storage. ACID commits keep balances and history consistent. Time travel lets an auditor replay any past decision. This is where 20 to 40 TB of transaction history would live.
3. **Customer profile store.** A customer-centric key-value store holds precomputed features per customer, account, card and device: 30- and 90-day spend, usual hours, usual payees, usual devices. It is updated on every transaction and rebuilt from the lakehouse, so the engine reads a profile in under a millisecond. The engine already reads facts by name, so each profile value becomes one more keyword.
4. **Watch lists.** The Bangladesh Bank red list, sanctions lists and the bank's own block lists, matched on names with full-text and fuzzy search (for example OpenSearch). A hit reaches the engine as a fact ("sanction hit") that a desk rule declines on. Section 2 shows today's exact-match version.
5. **AI pattern detection.** A model trained on the lakehouse history scores each transaction against the customer's profile. The score enters as a fact that a rule compares with a threshold, so every decision is still explained by a rule id. Retraining uses labelled outcomes: analyst verdicts and confirmed fraud.
6. **Data classification.** Personal data in the lakehouse is tagged and masked, so analysts and models see only what they need.
7. **Static rules.** Bangladesh Bank limits and the bank's own rules stay desk rules in the existing language (section 2), versioned and activated at a sequence point.

The contest version keeps one night's history in memory and computes each feature by scanning it. Items 1 to 3 replace that with durable, indexed storage. Items 4 and 5 add new facts. The rule language and the decision pipeline stay the same.
