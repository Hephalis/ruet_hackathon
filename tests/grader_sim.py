#!/usr/bin/env python
"""Adversarial grader simulator for Night Watch.

    python -m tests.grader_sim                      # in-process app (httpx.ASGITransport)
    python -m tests.grader_sim --url https://host   # deployed service
    python -m tests.grader_sim --only 2,5 -v        # some areas, list every check
    python -m tests.grader_sim --parallel --seed 3  # all areas at once, other shuffle
    NW_DEGRADE=0 python -m tests.grader_sim --only 3   # in-process: make the app answer 422, test its duplicate

Every expected answer comes from the tiny `Model` below, written from the Problem
Statement (5.1, 6, 8, 10, 12) and never from the app. Rule texts use only the
documented desk phrasing, so they compile without an API key. Session ids carry a
random run id, so it can be run against the same deployment again and again.

Areas
  1 concurrency   three 30-request rushes on one night, all at once, shuffled, with in-flight duplicates:
                  ledger race, hold-capacity race, and holds + verdicts + freeze + RULES_UPDATE mid-rush
  2 out-of-order  staggered waves (80-100 ms), 14 events fully reversed after an idle pause, a dropped seq
                  (gap timeout), a straggler inside the gap window, two dropped in a row, late copies >= 4 s
                  later (409 STALE_SEQ), SESSION_END overtaking; every latency checked against 8 s
  3 duplicates    same payload (re-ordered keys, \\u escapes, after RULES_UPDATE, x5 at once, SESSION_START),
                  other payload (409 PAYLOAD_MISMATCH, also while held back), 422 and its duplicate
  4 isolation     5 nights interleaved with the same account ids/seqs, then 5 rushes (150 requests) at once
  5 validation    ~100 invalid bodies, one problem each, every 400 code; none takes its seq's turn
  6 ledger        hold capacity per Dhaka hour, verdict effects, confirmed_fraud, freeze, defaults, big integers

Exit code 0 only if every check passes. "note:" lines are behaviours the spec leaves open.
"""
import argparse
import asyncio
import copy
import json
import os
import random
import statistics
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DHAKA = timezone(timedelta(hours=6))
BASE = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA)
RUN = uuid.uuid4().hex[:6]
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
HTTP_LIMIT_S = 8.0


def at(sec: int) -> str:
    return (BASE + timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%S") + "+06:00"


# ------------------------------------------------------------------ event builders
def cust(acct):
    return {"id": "C-" + acct[2:], "segment": "SALARIED", "age_band": "26-35",
            "account_age_days": 1460, "last_active_days": 1, "avg_monthly_out": 30000,
            "home_geo": "Rajshahi"}


def env(sid, seq, sec, typ, lag=2):
    return {"session_id": sid, "seq": seq, "type": typ, "ts": at(sec), "received_at": at(sec + lag)}


def transfer(sid, seq, sec, acct, amount, to="X-900", rail="NPSB", lag=2):
    e = env(sid, seq, sec, "TRANSFER", lag)
    e.update(customer=cust(acct), account_id=acct, amount=amount, rail=rail, device_id="D-1",
             geo="Rajshahi", memo="rent",
             counterparty={"account_id": to, "bank": "Byte City Bank" if rail == "INTERNAL" else "Eastern Bank",
                           "name": "Payee", "first_seen": "2025-01-01"})
    return e


def billpay(sid, seq, sec, acct, amount):
    e = env(sid, seq, sec, "BILL_PAY")
    e.update(customer=cust(acct), account_id=acct, amount=amount, biller_category="ELECTRICITY")
    return e


def cashout(sid, seq, sec, acct, amount):
    e = env(sid, seq, sec, "MFS_CASHOUT")
    e.update(customer=cust(acct), account_id=acct, amount=amount, agent_id="AG-1", geo="Rajshahi")
    return e


def card(sid, seq, sec, acct, amount):
    e = env(sid, seq, sec, "CARD_TXN")
    e.update(customer=cust(acct), account_id=acct, amount=amount, card_id="K-1",
             merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, entry_mode="POS")
    return e


def salary(sid, seq, sec, acct, amount):
    e = env(sid, seq, sec, "SALARY_CREDIT")
    e.update(customer=cust(acct), account_id=acct, amount=amount, source="ACME Ltd")
    return e


def remit(sid, seq, sec, acct, amount):
    e = env(sid, seq, sec, "REMITTANCE_IN")
    e.update(customer=cust(acct), account_id=acct, amount=amount, source_country="AE")
    return e


def verdict(sid, seq, sec, ref, v):
    e = env(sid, seq, sec, "ANALYST_VERDICT")
    e.update(ref_seq=ref, verdict=v)
    return e


def login(sid, seq, sec, acct, success=True):
    e = env(sid, seq, sec, "LOGIN")
    e.update(customer=cust(acct), device_id="D-1", geo="Rajshahi", success=success)
    return e


def simple(sid, seq, sec, typ, acct="A-1", **extra):
    e = env(sid, seq, sec, typ)
    e["customer"] = cust(acct)
    e.update(extra)
    return e


def end(sid, seq, sec):
    return env(sid, seq, sec, "SESSION_END", lag=0)


def wire(rules):
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rules]


def ruleset(rules, version="R-1", default=("APPROVE", "NONE")):
    return {"version": version, "default": {"decision": default[0], "reason": default[1]}, "rules": wire(rules)}


def rules_update(sid, seq, sec, rules, version="R-2", default=("APPROVE", "NONE")):
    e = env(sid, seq, sec, "RULES_UPDATE", lag=0)
    e["rules"] = ruleset(rules, version, default)
    return e


def start(sid, accounts, rules=(), cap=5, gap=1500, default=("APPROVE", "NONE")):
    e = env(sid, 1, 0, "SESSION_START", lag=0)
    e["config"] = {"night_start": at(0), "night_end": at(6 * 3600), "hold_capacity_per_hour": cap,
                   "gap_timeout_ms": gap,
                   "accounts": [{"account_id": a, "customer_id": "C-" + a[2:], "balance": b}
                                for a, b in accounts.items()],
                   "rules": ruleset(rules, "R-1", default)}
    return e


# ------------------------------------------------------------------ rules (text + independent meaning)
def R_HOLD(n, rid="R-HOLD", prio=30):
    return dict(id=rid, priority=prio, enabled=True,
                text=f"If the amount is {n} Taka or more, hold it for the analysts as mule activity, "
                     "and keep checking the rest.",
                _pred=lambda ev, m: ev["amount"] >= n, _dec="HOLD", _reason="MULE_ACTIVITY",
                _freeze=False, _stop=False, _reads=[])


def R_FRZ(n, rid="R-FRZ", prio=10):
    return dict(id=rid, priority=prio, enabled=True,
                text=f"If the amount is {n} Taka or more, decline it as an account takeover, "
                     "freeze the account, and don't check any further rules.",
                _pred=lambda ev, m: ev["amount"] >= n, _dec="DECLINE", _reason="ACCOUNT_TAKEOVER",
                _freeze=True, _stop=True, _reads=[])


def R_CF(rid="R-CF", prio=20):
    return dict(id=rid, priority=prio, enabled=True,
                text="If the analysts have confirmed this payee as a fraudster, decline it as a social "
                     "engineering scam, and don't check any further rules.",
                _pred=lambda ev, m: ev["type"] == "TRANSFER" and ev["counterparty"]["account_id"] in m.fraud,
                _dec="DECLINE", _reason="SOCIAL_ENGINEERING_SCAM", _freeze=False, _stop=True,
                _reads=["counterparty.confirmed_fraud"])


def R_DENY(rid="R-DENY", prio=10):
    return dict(id=rid, priority=prio, enabled=True,
                text="If the amount is 1 Taka or more, decline it with no fraud reason, "
                     "and don't check any further rules.",
                _pred=lambda ev, m: ev["amount"] >= 1, _dec="DECLINE", _reason="NONE",
                _freeze=False, _stop=True, _reads=[])


# ------------------------------------------------------------------ expected-value model (spec §10)
class Model:
    """Feed it the events the service must process, in seq order."""

    def __init__(self, accounts, rules=(), cap=5, default=("APPROVE", "NONE")):
        self.bal = dict(accounts)
        self.rules, self.cap, self.default = list(rules), cap, default
        self.frozen, self.fraud = set(), set()
        self.holds = {}       # seq -> open hold
        self.used = {}        # 'YYYY-MM-DDTHH' (Dhaka; ts is always +06:00) -> final HOLDs
        self.seen = {}        # seq -> processed event

    def apply(self, ev):
        typ = ev["type"]
        out = {"status": 200, **copy.deepcopy(ACK)}
        if typ == "RULES_UPDATE":
            self.rules = list(ev["_rules"]) if "_rules" in ev else self.rules
            if "_default" in ev:
                self.default = ev["_default"]
        elif typ == "ANALYST_VERDICT":
            self._verdict(ev)
        elif typ in MONEY_IN or typ in MONEY_OUT:
            out = self._money(ev)
        self.seen[ev["seq"]] = ev
        return out

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        tgt = self.seen.get(ref)
        if tgt is None or ref >= ev["seq"]:
            return
        h = self.holds.pop(ref, None)
        if h:
            if ev["verdict"] == "FRAUD":
                self.bal[h["acct"]] += h["amount"]            # released
            elif h["to"]:
                self.bal[h["to"]] += h["amount"]              # captured, INTERNAL credit
        if ev["verdict"] == "FRAUD" and tgt["type"] == "TRANSFER":
            self.fraud.add(tgt["counterparty"]["account_id"])

    def _money(self, ev):
        a, amt, typ = ev["account_id"], ev["amount"], ev["type"]

        def resp(dec, reasons, matched=(), actions=(), facts=None):
            r = {"status": 200, "decision": dec, "reason_codes": list(reasons), "matched_rules": list(matched),
                 "actions": list(actions), "balance_after": self.bal[a]}
            if facts is not None:
                r["facts"] = facts
            return r

        if typ in MONEY_IN:                                    # step 1
            self.bal[a] += amt
            return resp("APPROVE", ["NONE"])
        if a in self.frozen:                                   # step 2
            return resp("DECLINE", ["ACCOUNT_FROZEN"])
        if self.bal[a] < amt:                                  # step 3
            return resp("DECLINE", ["INSUFFICIENT_FUNDS"])
        live = sorted((r for r in self.rules if r["enabled"]), key=lambda r: (r["priority"], r["id"]))
        matched = []
        for r in live:                                         # step 4
            if r["_pred"](ev, self):
                matched.append(r)
                if r["_stop"]:
                    break
        if matched:
            assert len({r["_dec"] for r in matched}) == 1, "sim scenario must not mix decisions"
            dec = matched[0]["_dec"]
            reasons = []
            for r in matched:
                if r["_reason"] != "NONE" and r["_reason"] not in reasons:
                    reasons.append(r["_reason"])
            reasons = reasons or ["NONE"]
        else:
            dec, reasons = self.default[0], [self.default[1]]
        facts = {}
        for r in live:
            for name in r["_reads"]:
                if name == "counterparty.confirmed_fraud":
                    facts[name] = (ev["counterparty"]["account_id"] in self.fraud) if typ == "TRANSFER" else None
        if dec == "HOLD":                                      # step 5
            hour = ev["ts"][:13]
            if self.used.get(hour, 0) >= self.cap:
                dec, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.used[hour] = self.used.get(hour, 0) + 1
        actions = []
        if dec == "DECLINE" and any(r["_dec"] == "DECLINE" and r["_freeze"] for r in matched):   # step 6
            actions = [{"type": "FREEZE", "account_id": a}]
            self.frozen.add(a)
        to = ev["counterparty"]["account_id"] if typ == "TRANSFER" and ev["rail"] == "INTERNAL" else None
        if dec == "APPROVE":                                   # step 7
            self.bal[a] -= amt
            if to:
                self.bal[to] += amt
        elif dec == "HOLD":
            self.bal[a] -= amt
            self.holds[ev["seq"]] = {"acct": a, "amount": amt, "to": to}
        return resp(dec, reasons, [r["id"] for r in matched], actions, facts)


def err(status, code):
    return {"status": status, "error": code}


def strict_eq(a, b):
    return a == b and type(a) is type(b)


def diff(exp, resp):
    out = []
    status, body = resp.status, resp.body
    if status != exp["status"]:
        out.append(f"status want {exp['status']} got {status} {json.dumps(body)[:160]}")
        return out
    if "error" in exp:
        if body.get("error") != exp["error"]:
            out.append(f"error want {exp['error']} got {body.get('error')!r}")
        return out
    for k in ("decision", "reason_codes", "matched_rules", "actions"):
        if body.get(k) != exp[k]:
            out.append(f"{k} want {exp[k]!r} got {body.get(k)!r}")
    if "balance_after" in exp:
        if not strict_eq(body.get("balance_after"), exp["balance_after"]):
            out.append(f"balance_after want {exp['balance_after']!r} got {body.get('balance_after')!r}")
        if not isinstance(body.get("explanation"), str):
            out.append("explanation missing on a money event (§8.2: required)")
    elif body.get("balance_after") is not None:
        out.append(f"balance_after {body.get('balance_after')!r} on a non-money event")
    for name, v in (exp.get("facts") or {}).items():
        gv = (body.get("facts") or {}).get(name, "<absent>")
        if v is None:
            if gv not in (None, "<absent>") and name in (body.get("facts") or {}):
                out.append(f"facts.{name} want null got {gv!r}")
            elif name not in (body.get("facts") or {}):
                out.append(f"facts.{name} want null, key absent")
        elif not strict_eq(gv, v):
            out.append(f"facts.{name} want {v!r} got {gv!r}")
    return out


class Resp:
    def __init__(self, status, body, dt):
        self.status, self.body, self.dt = status, body, dt

    def same(self, other):
        return self.status == other.status and self.body == other.body


class Ctx:
    def __init__(self, client, seed, verbose):
        self.client, self.seed, self.verbose = client, seed, verbose
        self.lat, self.held, self.areas, self.notes = [], [], {}, []

    async def post(self, ev=None, delay=0.0, raw=None, waits=False):
        if delay:
            await asyncio.sleep(delay)
        if raw is None:
            raw = json.dumps({k: v for k, v in ev.items() if not k.startswith("_")}, ensure_ascii=False).encode()
        t0 = time.perf_counter()
        try:
            r = await self.client.post("/decide", content=raw, headers={"content-type": "application/json"})
            status, text = r.status_code, r.text
        except httpx.HTTPError as exc:
            status, text = -1, json.dumps({"_transport": repr(exc)})
        dt = time.perf_counter() - t0
        (self.held if waits else self.lat).append(dt)   # waits: sent into an out-of-order wave
        try:
            body = json.loads(text)
        except ValueError:
            body = {"_raw": text[:200]}
        if not isinstance(body, dict):
            body = {"_raw": body}
        return Resp(status, body, dt)

    def check(self, area, ok, msg):
        a = self.areas.setdefault(area, [0, 0, []])
        a[0 if ok else 1] += 1
        if not ok:
            a[2].append(msg)
            print(f"  FAIL [{area}] {msg}")
        elif self.verbose:
            print(f"  ok   [{area}] {msg.split(':')[0]}")

    def expect(self, area, label, exp, resp):
        d = diff(exp, resp)
        self.check(area, not d, f"{label}: " + "; ".join(d))
        self.check(area, resp.dt < HTTP_LIMIT_S, f"{label}: answered in {resp.dt:.2f}s (limit 8s)")

    def note(self, msg):
        self.notes.append(msg)


async def run_seq(ctx, area, m, events, label=""):
    """Send events one at a time, in order, and check each against the model."""
    out = []
    for e in events:
        r = await ctx.post(e)
        ctx.expect(area, f"{label}seq {e['seq']} {e['type']}", m.apply(e), r)
        out.append(r)
    return out


def rush_night(sid, k=0):
    """30 events (seq 2..31) of one Dhaka hour whose answers all depend on seq order. k varies the night."""
    acc = {"A-1": 2_000_000 + 1000 * k, "A-2": 400_000 + 77 * k}
    rules = [R_FRZ(90000), R_CF(), R_HOLD(50000 + 1000 * k)]
    late_rules = [R_CF(), R_HOLD(700, rid="R-H2")]
    cap = 3
    evs = []
    for i in range(30):
        seq, sec, j = 2 + i, 600 + 10 * i, i % 10
        if j == 0:
            e = transfer(sid, seq, sec, "A-1", 60000 + i + k, to=f"X-{i}")          # HOLD while capacity lasts
        elif j == 1:
            e = verdict(sid, seq, sec, seq - 1, "FRAUD" if (i < 15) ^ (k % 2 == 1) else "LEGIT")
        elif j == 2:
            e = transfer(sid, seq, sec, "A-1", 100 + i, to=f"X-{i - 2}")            # payee maybe a fraudster now
        elif j == 3:
            e = transfer(sid, seq, sec, "A-1", 20000 + k, to="A-2", rail="INTERNAL")
        elif j == 4:
            e = cashout(sid, seq, sec, "A-2", 30000)
        elif j == 5:
            e = transfer(sid, seq, sec, "A-2", 95000 if i == (5 if k % 2 else 15) else 1000, to="X-77")  # freeze
        elif j == 6:
            e = billpay(sid, seq, sec, "A-2", 500)
        elif j == 7:
            e = salary(sid, seq, sec, "A-2", 250 + k)
        elif j == 8:
            e = card(sid, seq, sec, "A-1", 700)
        elif i == 19:
            e = rules_update(sid, seq, sec, late_rules)                             # rules change mid-rush
            e["_rules"] = late_rules
        else:
            e = login(sid, seq, sec, "A-1", success=False)
        evs.append(e)
    return acc, rules, cap, evs


# ================================================================== 1. concurrency
async def area_concurrency(ctx):
    A = "1 concurrency"
    rng = random.Random(ctx.seed)

    # burst A: 30 money events on one account, all at once, shuffled, with in-flight duplicates
    sid = f"SIM-{RUN}-c1"
    acc = {"A-1": 100000, "A-2": 0}
    m = Model(acc)
    s = start(sid, acc)
    ctx.expect(A, "burstA start", m.apply(s), await ctx.post(s))
    evs = []
    for i in range(30):
        seq, sec = 2 + i, 600 + 10 * i
        amt = rng.choice([3000, 5000, 7000, 9000, 11000])
        k = i % 6
        if k == 0:
            e = transfer(sid, seq, sec, "A-1", amt)
        elif k == 1:
            e = cashout(sid, seq, sec, "A-1", amt)
        elif k == 2:
            e = card(sid, seq, sec, "A-1", amt)
        elif k == 3:
            e = billpay(sid, seq, sec, "A-1", amt)
        elif k == 4:
            e = transfer(sid, seq, sec, "A-1", amt, to="A-2", rail="INTERNAL")
        else:
            e = salary(sid, seq, sec, "A-1", 2000) if i % 12 == 5 else transfer(sid, seq, sec, "A-2", amt // 2)
        evs.append(e)
    exp = {e["seq"]: m.apply(e) for e in evs}
    decs = {x["reason_codes"][0] for x in exp.values()}
    assert "INSUFFICIENT_FUNDS" in decs and "NONE" in decs, "sim: burst must mix approvals and declines"
    sends = evs + rng.sample(evs, 10)
    rng.shuffle(sends)
    res = await asyncio.gather(*(ctx.post(e) for e in sends))
    first = {}
    for e, r in zip(sends, res):
        seq = e["seq"]
        ctx.expect(A, f"burstA seq {seq} {e['type']}", exp[seq], r)
        bal = r.body.get("balance_after")
        ctx.check(A, not (isinstance(bal, int) and bal < 0), f"burstA seq {seq}: balance went negative ({bal})")
        if seq in first:
            ctx.check(A, r.same(first[seq]), f"burstA seq {seq}: in-flight duplicate differs: "
                                             f"{json.dumps(first[seq].body)[:120]} vs {json.dumps(r.body)[:120]}")
        else:
            first[seq] = r
    res2 = await asyncio.gather(*(ctx.post(e) for e in evs))
    for e, r in zip(evs, res2):
        ctx.check(A, r.same(first[e["seq"]]), f"burstA seq {e['seq']}: replay after the burst differs")
    await run_seq(ctx, A, m, [salary(sid, 32, 1000, "A-1", 1), salary(sid, 33, 1010, "A-2", 1)], "burstA final ")

    # burst B: 30 holds racing for 5 slots of one Dhaka hour -> the 5 lowest seqs get them
    sid = f"SIM-{RUN}-c2"
    acc = {"A-1": 10_000_000}
    rules = [R_HOLD(50000)]
    m = Model(acc, rules, cap=5)
    s = start(sid, acc, rules, cap=5)
    ctx.expect(A, "burstB start", m.apply(s), await ctx.post(s))
    evs = [transfer(sid, 2 + i, 600 + 10 * i, "A-1", 50000 + i) for i in range(30)]
    exp = {e["seq"]: m.apply(e) for e in evs}
    sends = list(evs)
    rng.shuffle(sends)
    res = await asyncio.gather(*(ctx.post(e) for e in sends))
    for e, r in zip(sends, res):
        ctx.expect(A, f"burstB seq {e['seq']} hold-capacity race", exp[e["seq"]], r)
    await run_seq(ctx, A, m, [salary(sid, 32, 1000, "A-1", 1)], "burstB final ")

    # burst C: holds, verdicts on the event right before them, a freeze, credits and a
    # RULES_UPDATE in one shuffled rush, with every third request sent twice
    sid = f"SIM-{RUN}-c3"
    acc, rules, cap, evs = rush_night(sid, 0)
    m = Model(acc, rules, cap=cap)
    s = start(sid, acc, rules, cap=cap)
    ctx.expect(A, "burstC start", m.apply(s), await ctx.post(s))
    exp = {e["seq"]: m.apply(e) for e in evs}
    assert "A-2" in m.frozen and m.fraud and m.holds == {} and m.used, "sim: burst C scenario drifted"
    sends = evs + evs[::3]
    rng.shuffle(sends)
    res = await asyncio.gather(*(ctx.post(e) for e in sends))
    first = {}
    for e, r in zip(sends, res):
        ctx.expect(A, f"burstC seq {e['seq']} {e['type']}", exp[e["seq"]], r)
        ctx.check(A, r.same(first.setdefault(e["seq"], r)), f"burstC seq {e['seq']}: in-flight duplicate differs")
    await run_seq(ctx, A, m, [salary(sid, 32, 1000, "A-1", 1), salary(sid, 33, 1010, "A-2", 1)], "burstC final ")


# ================================================================== 2. out of order
async def area_ooo(ctx):
    A = "2 out-of-order"
    sid = f"SIM-{RUN}-o1"
    gap = 1.5
    acc = {"A-1": 500000}
    m = Model(acc)
    s = start(sid, acc, gap=1500)
    ctx.expect(A, "start", m.apply(s), await ctx.post(s))

    async def wave(label, plan, in_order):
        """plan: [(event, delay)] as sent; in_order: events the service must process, by seq."""
        exp = {e["seq"]: m.apply(e) for e in in_order}
        res = await asyncio.gather(*(ctx.post(e, d, waits=True) for e, d in plan))
        seen = {}
        for (e, _), r in zip(plan, res):
            ctx.expect(A, f"{label} seq {e['seq']} {e['type']}", exp[e["seq"]], r)
            if e["seq"] in seen:
                ctx.check(A, r.same(seen[e["seq"]]), f"{label} seq {e['seq']}: duplicate of a held-back event differs")
            seen[e["seq"]] = r
        return res

    # wave 1: order matters for every balance; 80 ms stagger
    w = {2: transfer(sid, 2, 600, "A-1", 300000), 3: transfer(sid, 3, 660, "A-1", 250000),
         4: salary(sid, 4, 720, "A-1", 100000), 5: transfer(sid, 5, 780, "A-1", 250000),
         6: billpay(sid, 6, 840, "A-1", 60000), 7: cashout(sid, 7, 900, "A-1", 50000)}
    await wave("wave1", [(w[q], 0.08 * k) for k, q in enumerate([5, 3, 7, 2, 6, 4])], [w[q] for q in range(2, 8)])

    # wave 2: seq 8 is dropped; 9..11 must be answered after the gap timeout, as if 8 never happened
    e8 = transfer(sid, 8, 960, "A-1", 1000)
    e9, e10, e11 = billpay(sid, 9, 1020, "A-1", 100), salary(sid, 10, 1080, "A-1", 5000), card(sid, 11, 1140, "A-1", 200)
    mism = asyncio.create_task(ctx.post(dict(e9, amount=101), 0.5))
    res = await wave("drop8", [(e10, 0), (e9, 0.05), (e11, 0.1), (e9, 0.4)], [e9, e10, e11])
    gave_up_8 = time.perf_counter()
    ctx.expect(A, "other payload for a held-back seq", err(409, "PAYLOAD_MISMATCH"), await mism)
    held = res[0].dt
    ctx.note(f"single dropped seq: held-back request answered after {held:.2f}s (gap_timeout 1.5s)")
    ctx.check(A, held >= gap - 0.25, f"drop8: answered after {held:.2f}s, before gap_timeout_ms elapsed")

    # wave 3: the missing event shows up 700 ms late (inside the gap window) -> normal order
    e12, e13, e14 = transfer(sid, 12, 1200, "A-1", 2000), billpay(sid, 13, 1260, "A-1", 300), salary(sid, 14, 1320, "A-1", 1)
    res = await wave("straggler", [(e13, 0), (e14, 0.05), (e12, 0.7)], [e12, e13, e14])
    ctx.check(A, res[0].dt < gap + 0.5, f"straggler: seq 13 took {res[0].dt:.2f}s although seq 12 arrived at 0.7s")

    # wave 4: idle for 2 s, then 14 events in exactly reversed order, 100 ms apart (span 1.3 s < gap).
    # The gap clock must start when a hole is seen, not when the previous event was processed.
    await asyncio.sleep(2.0)
    rv = [salary(sid, q, 600 + 60 * q, "A-1", 10 + q) if q % 3 == 0 else billpay(sid, q, 600 + 60 * q, "A-1", 100 + q)
          for q in range(15, 29)]
    await wave("idle+reversed14", [(e, 0.1 * k) for k, e in enumerate(reversed(rv))], rv)

    # wave 5: two consecutive seqs dropped (29, 30); 31 arrives now, 32 a second later
    e29, e30 = billpay(sid, 29, 2340, "A-1", 11), billpay(sid, 30, 2400, "A-1", 12)
    e31, e32 = billpay(sid, 31, 2460, "A-1", 400), card(sid, 32, 2520, "A-1", 500)
    res = await wave("drop29+30", [(e31, 0), (e32, 1.0)], [e31, e32])
    gave_up_30 = time.perf_counter()
    ctx.note(f"two consecutive dropped seqs: held-back request answered after {res[0].dt:.2f}s (8s limit)")
    ctx.check(A, res[1].dt < gap + 0.5, f"drop29+30: seq 32 (arrived 1.0s after 31) waited {res[1].dt:.2f}s")

    # late copies, at least 4 s after the slot was given up
    await asyncio.sleep(max(0.0, gave_up_8 + 4.2 - time.perf_counter()))
    r1 = await ctx.post(e8)
    ctx.expect(A, "late copy of seq 8 (>=4s)", err(409, "STALE_SEQ"), r1)
    r2 = await ctx.post(e8)
    ctx.expect(A, "late copy of seq 8 again", err(409, "STALE_SEQ"), r2)
    await asyncio.sleep(max(0.0, gave_up_30 + 4.2 - time.perf_counter()))
    for e in (e30, e29):
        ctx.expect(A, f"late copy of seq {e['seq']} (>=4s)", err(409, "STALE_SEQ"), await ctx.post(e))
    await run_seq(ctx, A, m, [verdict(sid, 33, 2580, 8, "FRAUD"), salary(sid, 34, 2640, "A-1", 1)],
                  "after stale copies ")

    # SESSION_END overtakes the last money event
    e35, e36 = billpay(sid, 35, 2700, "A-1", 100), end(sid, 36, 2760)
    await wave("end-first", [(e36, 0), (e35, 0.08)], [e35, e36])


# ================================================================== 3. duplicates
async def area_dups(ctx):
    A = "3 duplicates"
    sid = f"SIM-{RUN}-d1"
    acc = {"A-1": 200000}
    r1 = [R_HOLD(50000)]
    m = Model(acc, r1, cap=5)
    s = start(sid, acc, r1, cap=5)
    ctx.expect(A, "start", m.apply(s), await ctx.post(s))
    e2, e3 = transfer(sid, 2, 600, "A-1", 60000), transfer(sid, 3, 660, "A-1", 10000)
    x2, x3 = m.apply(e2), m.apply(e3)
    o2, o3 = await ctx.post(e2), await ctx.post(e3)
    ctx.expect(A, "seq 2 HOLD", x2, o2)
    ctx.expect(A, "seq 3 APPROVE", x3, o3)
    ctx.check(A, (await ctx.post(e2)).same(o2), "dup seq 2: body differs from the first answer")
    ctx.check(A, (await ctx.post(e3)).same(o3), "dup seq 3: body differs from the first answer")
    rev = json.dumps(dict(reversed(list(e3.items())))).encode()          # same payload, other key order
    ctx.check(A, (await ctx.post(raw=rev)).same(o3), "dup seq 3 with re-ordered JSON keys: differs")

    e4 = rules_update(sid, 4, 720, [R_DENY()])
    e4["_rules"] = [R_DENY()]
    x4 = m.apply(e4)
    o4 = await ctx.post(e4)
    ctx.expect(A, "seq 4 RULES_UPDATE", x4, o4)
    ctx.check(A, (await ctx.post(e2)).same(o2), "dup seq 2 after RULES_UPDATE: must repeat the first answer")
    ctx.check(A, (await ctx.post(e3)).same(o3), "dup seq 3 after RULES_UPDATE: must repeat the first answer")
    ctx.check(A, (await ctx.post(e4)).same(o4), "dup of the RULES_UPDATE itself differs")
    await run_seq(ctx, A, m, [transfer(sid, 5, 780, "A-1", 10000)], "new rules live, dups not re-applied: ")

    bad = dict(e3, amount=10001)
    ctx.expect(A, "seq 3 other amount", err(409, "PAYLOAD_MISMATCH"), await ctx.post(bad))
    bad = copy.deepcopy(e2)
    bad["counterparty"]["account_id"] = "X-901"
    ctx.expect(A, "seq 2 other payee", err(409, "PAYLOAD_MISMATCH"), await ctx.post(bad))
    bad = dict(e3, type="BILL_PAY", biller_category="GAS")
    ctx.expect(A, "seq 3 other type", err(409, "PAYLOAD_MISMATCH"), await ctx.post(bad))
    ctx.check(A, (await ctx.post(s)).same(Resp(200, ACK, 0)), "dup SESSION_START: must be the same ACK")
    bad = copy.deepcopy(s)
    bad["config"]["accounts"][0]["balance"] = 999
    ctx.expect(A, "SESSION_START other balance", err(409, "PAYLOAD_MISMATCH"), await ctx.post(bad))
    r = await ctx.post(dict(e3, received_at=at(9999)))
    ctx.note(f"dup differing only in received_at -> {r.status} {r.body.get('error') or r.body.get('decision')} "
             "(spec silent; not scored here)")
    r = await ctx.post(dict(e3, delivery_attempt=2))
    ctx.note(f"dup differing only in an unlisted extra field -> {r.status} "
             f"{r.body.get('error') or r.body.get('decision')} (spec silent; not scored here)")

    # a ruleset that cannot be compiled: 422 takes the turn, dup = same 422, old rules stay
    junk = [dict(id="R-JUNK", priority=1, enabled=True, text="zzz qqq blorp, 17 times the sideways.")]
    e6 = rules_update(sid, 6, 840, junk, version="R-3")
    o6 = await ctx.post(e6)
    if o6.status == 422:
        m.apply({"type": "SESSION_END", "seq": 6})                       # takes its turn, no state change
        ctx.expect(A, "seq 6 uncompilable RULES_UPDATE", err(422, "COMPILATION_FAILED"), o6)
        ctx.check(A, (await ctx.post(e6)).same(o6), "dup of a 422 must be the same 422")
        ctx.expect(A, "seq 6 changed text after 422", err(409, "PAYLOAD_MISMATCH"),
                   await ctx.post(rules_update(sid, 6, 840, [R_DENY()], version="R-3")))
        await run_seq(ctx, A, m, [transfer(sid, 7, 900, "A-1", 10000)], "previous ruleset stays after 422: ")
    else:
        ctx.note(f"422 path skipped: junk rule text answered {o6.status} (service compiled it; "
                 "in-process, NW_DEGRADE=0 makes the app answer 422)")
        e7 = rules_update(sid, 7, 900, [R_DENY()], version="R-4")
        e7["_rules"] = [R_DENY()]
        m.apply({"type": "SESSION_END", "seq": 6})
        await run_seq(ctx, A, m, [e7])
    # five copies of a brand-new seq at once: one debit, five identical answers
    m.rules = []
    e8 = rules_update(sid, 8, 960, [], version="R-5")
    await run_seq(ctx, A, m, [e8])
    e9 = billpay(sid, 9, 1020, "A-1", 7000)
    x9 = m.apply(e9)
    res = await asyncio.gather(*(ctx.post(e9) for _ in range(5)))
    for r in res:
        ctx.expect(A, "seq 9 x5 at once", x9, r)
        ctx.check(A, r.same(res[0]), "seq 9 x5 at once: copies differ")
    await run_seq(ctx, A, m, [salary(sid, 10, 1080, "A-1", 5)], "debited once: ")
    # same payload, once as raw UTF-8 and once \u-escaped
    eu = transfer(sid, 11, 1140, "A-1", 100)
    eu["memo"] = "\u09ac\u09bf\u0995\u09be\u09b6 payment \u2713"
    xu = m.apply(eu)
    ou = await ctx.post(raw=json.dumps(eu, ensure_ascii=False).encode())
    ctx.expect(A, "seq 11 Bangla memo", xu, ou)
    ctx.check(A, (await ctx.post(raw=json.dumps(eu, ensure_ascii=True).encode())).same(ou),
              "dup seq 11 with \\u-escaped memo: differs")
    ctx.check(A, (await ctx.post(e2)).same(o2), "dup seq 2 at the end of the night differs")

    # SESSION_START that cannot be compiled: the night exists, default only (Rule Language 1.8)
    sidf = f"SIM-{RUN}-d2"
    sf = start(sidf, {"A-1": 1000}, junk)
    of = await ctx.post(sf)
    if of.status == 422:
        ctx.expect(A, "uncompilable SESSION_START", err(422, "COMPILATION_FAILED"), of)
        ctx.check(A, (await ctx.post(sf)).same(of), "dup of a 422 SESSION_START must be the same 422")
        mf = Model({"A-1": 1000})
        await run_seq(ctx, A, mf, [billpay(sidf, 2, 600, "A-1", 400), transfer(sidf, 3, 660, "A-1", 700),
                                   salary(sidf, 4, 720, "A-1", 100), transfer(sidf, 5, 780, "A-1", 700)],
                      "night after failed SESSION_START: ")
    else:
        ctx.note(f"failed-SESSION_START path skipped: junk rule text answered {of.status}")


# ================================================================== 4. isolation
async def area_isolation(ctx):
    A = "4 isolation"
    caps = [1, 0, 2, 3, 4]

    async def night(k):
        sid = f"SIM-{RUN}-i{k}"
        acc = {"A-1": 300000 + 100000 * k, "A-2": 1000 * k}
        rules = [R_CF(), R_HOLD(20000 * (k + 1))] + ([R_FRZ(90000)] if k == 0 else [])
        m = Model(acc, rules, cap=caps[k])
        s = start(sid, acc, rules, cap=caps[k])
        evs = [s,
               transfer(sid, 2, 600, "A-1", 50000, to="X-1"),
               transfer(sid, 3, 660, "A-1", 30000, to="A-2", rail="INTERNAL"),
               verdict(sid, 4, 720, 2, "FRAUD" if k == 1 else "LEGIT"),
               transfer(sid, 5, 780, "A-1", 1000, to="X-1"),
               transfer(sid, 6, 840, "A-1", 95000, to="X-5"),
               billpay(sid, 7, 900, "A-1", 100),
               billpay(sid, 8, 960, "A-2", 500),
               salary(sid, 9, 1020, "A-2", 7),
               salary(sid, 10, 1080, "A-1", 1),
               end(sid, 11, 1140)]
        for e in evs:
            ctx.expect(A, f"night {k} seq {e['seq']} {e['type']}", m.apply(e), await ctx.post(e))
            await asyncio.sleep(0)
        return m

    models = await asyncio.gather(*(night(k) for k in range(5)))
    assert len({tuple(sorted(m.bal.items())) for m in models}) == 5, "sim: nights must end differently"
    assert models[0].frozen and not models[2].frozen and models[1].fraud and not models[3].fraud

    # five rush hours at the same moment: 150 shuffled requests, same account ids and seqs everywhere
    rng = random.Random(ctx.seed + 1)
    nights, sends = [], []
    for k in range(5):
        sid = f"SIM-{RUN}-r{k}"
        acc, rules, cap, evs = rush_night(sid, k)
        nights.append((k, start(sid, acc, rules, cap=cap), Model(acc, rules, cap=cap), evs))
    res = await asyncio.gather(*(ctx.post(n[1]) for n in nights))
    exp = {}
    for (k, s0, m, evs), r in zip(nights, res):
        ctx.expect(A, f"rush night {k} start", m.apply(s0), r)
        for e in evs:
            exp[(k, e["seq"])] = m.apply(e)
            sends.append((k, e))
    assert len({json.dumps([exp[(k, q)] for q in range(2, 32)], sort_keys=True) for k in range(5)}) == 5
    rng.shuffle(sends)
    res = await asyncio.gather(*(ctx.post(e) for _, e in sends))
    for (k, e), r in zip(sends, res):
        ctx.expect(A, f"rush night {k} seq {e['seq']} {e['type']}", exp[(k, e["seq"])], r)
    for k, _, m, evs in nights:
        sid = evs[0]["session_id"]
        await run_seq(ctx, A, m, [salary(sid, 32, 1000, "A-1", 1), salary(sid, 33, 1010, "A-2", 1)],
                      f"rush night {k} final ")


# ================================================================== 5. validation
async def area_validation(ctx):
    A = "5 validation"
    sid = f"SIM-{RUN}-v1"
    acc = {"A-1": 100000, "A-2": 0}
    m = Model(acc)
    s = start(sid, acc)
    ctx.expect(A, "start", m.apply(s), await ctx.post(s))

    def t(seq):
        return transfer(sid, seq, 600 + 60 * seq, "A-1", 1000)

    def mut(fn):
        def build(seq):
            e = t(seq)
            fn(e)
            return json.dumps(e).encode()
        return build

    def setv(path, value):
        def fn(e):
            *head, last = path.split(".")
            for p in head:
                e = e[p]
            e[last] = value
        return mut(fn)

    def delv(path):
        def fn(e):
            *head, last = path.split(".")
            for p in head:
                e = e[p]
            del e[last]
        return mut(fn)

    def other(builder, **over):
        def build(seq):
            e = builder(seq)
            for k, v in over.items():
                if v is KeyError:
                    e.pop(k, None)
                else:
                    e[k] = v
            return json.dumps(e).encode()
        return build

    lg = lambda q: login(sid, q, 600 + 60 * q, "A-1")                    # noqa: E731
    cd = lambda q: card(sid, q, 600 + 60 * q, "A-1", 500)                # noqa: E731
    vd = lambda q: verdict(sid, q, 600 + 60 * q, 2, "LEGIT")             # noqa: E731
    sal = lambda q: salary(sid, q, 600 + 60 * q, "A-1", 500)             # noqa: E731
    internal = lambda q: transfer(sid, q, 600 + 60 * q, "A-1", 500, to="A-2", rail="INTERNAL")  # noqa: E731

    def cp(acct):
        def build(seq):
            e = internal(seq)
            e["counterparty"]["account_id"] = acct
            return json.dumps(e).encode()
        return build

    cases = [
        ("truncated JSON", lambda q: b'{"session_id": "' + sid.encode() + b'", "seq": ', "MALFORMED_JSON"),
        ("JSON array", lambda q: b"[1, 2, 3]", "MALFORMED_JSON"),
        ("JSON string", lambda q: b'"hello"', "MALFORMED_JSON"),
        ("JSON number", lambda q: b"42", "MALFORMED_JSON"),
        ("JSON null", lambda q: b"null", "MALFORMED_JSON"),
        ("JSON true", lambda q: b"true", "MALFORMED_JSON"),
        ("empty body", lambda q: b"", "MALFORMED_JSON"),
        ("invalid UTF-8", lambda q: b"\xff\xfe{}", "MALFORMED_JSON"),
        ("array of one event", lambda q: b"[" + json.dumps(t(q)).encode() + b"]", "MALFORMED_JSON"),
        ("amount absent", delv("amount"), "MISSING_FIELD"),
        ("amount null", setv("amount", None), "MISSING_FIELD"),
        ("customer absent", delv("customer"), "MISSING_FIELD"),
        ("customer.id null", setv("customer.id", None), "MISSING_FIELD"),
        ("customer.segment absent", delv("customer.segment"), "MISSING_FIELD"),
        ("counterparty absent", delv("counterparty"), "MISSING_FIELD"),
        ("counterparty.first_seen key absent", delv("counterparty.first_seen"), "MISSING_FIELD"),
        ("counterparty.bank null", setv("counterparty.bank", None), "MISSING_FIELD"),
        ("seq absent", delv("seq"), "MISSING_FIELD"),
        ("seq null", setv("seq", None), "MISSING_FIELD"),
        ("ts absent", delv("ts"), "MISSING_FIELD"),
        ("received_at absent", delv("received_at"), "MISSING_FIELD"),
        ("type absent", delv("type"), "MISSING_FIELD"),
        ("type null", setv("type", None), "MISSING_FIELD"),
        ("session_id absent", delv("session_id"), "MISSING_FIELD"),
        ("rail null", setv("rail", None), "MISSING_FIELD"),
        ("device_id absent", delv("device_id"), "MISSING_FIELD"),
        ("geo absent", delv("geo"), "MISSING_FIELD"),
        ("account_id absent", delv("account_id"), "MISSING_FIELD"),
        ("LOGIN success absent", other(lg, success=KeyError), "MISSING_FIELD"),
        ("VERDICT ref_seq absent", other(vd, ref_seq=KeyError), "MISSING_FIELD"),
        ("CARD merchant absent", other(cd, merchant=KeyError), "MISSING_FIELD"),
        ("amount 0", setv("amount", 0), "INVALID_FIELD"),
        ("amount -100", setv("amount", -100), "INVALID_FIELD"),
        ("amount 1.5", setv("amount", 1.5), "INVALID_FIELD"),
        ('amount "100"', setv("amount", "100"), "INVALID_FIELD"),
        ("amount true", setv("amount", True), "INVALID_FIELD"),
        ("amount [100]", setv("amount", [100]), "INVALID_FIELD"),
        ("ts with a space", setv("ts", "2026-12-10 23:00:00"), "INVALID_FIELD"),
        ("ts hour 25", setv("ts", "2026-12-10T25:61:00+06:00"), "INVALID_FIELD"),
        ("ts 30 February", setv("ts", "2026-02-30T10:00:00+06:00"), "INVALID_FIELD"),
        ("ts number", setv("ts", 1765386000), "INVALID_FIELD"),
        ("ts garbage", setv("ts", "yesterday"), "INVALID_FIELD"),
        ("received_at garbage", setv("received_at", "soon"), "INVALID_FIELD"),
        ("rail SWIFT", setv("rail", "SWIFT"), "INVALID_FIELD"),
        ("rail lower case", setv("rail", "npsb"), "INVALID_FIELD"),
        ('seq "7"', setv("seq", "7"), "INVALID_FIELD"),
        ("seq 2.5", setv("seq", 2.5), "INVALID_FIELD"),
        ("seq 0", setv("seq", 0), "INVALID_FIELD"),
        ("customer is a string", setv("customer", "C-1"), "INVALID_FIELD"),
        ("customer.segment VIP", setv("customer.segment", "VIP"), "INVALID_FIELD"),
        ("customer.age_band 99+", setv("customer.age_band", "99+"), "INVALID_FIELD"),
        ("customer.account_age_days string", setv("customer.account_age_days", "1460"), "INVALID_FIELD"),
        ("first_seen 10-12-2026", setv("counterparty.first_seen", "10-12-2026"), "INVALID_FIELD"),
        ("memo number", setv("memo", 5), "INVALID_FIELD"),
        ("VERDICT verdict MAYBE", other(vd, verdict="MAYBE"), "INVALID_FIELD"),
        ('VERDICT ref_seq "2"', other(vd, ref_seq="2"), "INVALID_FIELD"),
        ('LOGIN success "true"', other(lg, success="true"), "INVALID_FIELD"),
        ("CARD entry_mode CHIP", other(cd, entry_mode="CHIP"), "INVALID_FIELD"),
        ("type WIRE", setv("type", "WIRE"), "UNKNOWN_TYPE"),
        ("type lower case", setv("type", "transfer"), "UNKNOWN_TYPE"),
        ("type empty string", setv("type", ""), "UNKNOWN_TYPE"),
        ("unknown session", setv("session_id", f"SIM-{RUN}-never-started"), "UNKNOWN_SESSION"),
        ("unknown session, SESSION_END", other(lambda q: end(f"SIM-{RUN}-nope", q, 600 + 60 * q)), "UNKNOWN_SESSION"),
        ("account_id A-404", setv("account_id", "A-404"), "UNKNOWN_ACCOUNT"),
        ("SALARY_CREDIT to A-404", other(sal, account_id="A-404"), "UNKNOWN_ACCOUNT"),
        ("CARD_TXN from A-404", other(cd, account_id="A-404"), "UNKNOWN_ACCOUNT"),
        ("INTERNAL to A-404", cp("A-404"), "UNKNOWN_ACCOUNT"),
        ("INTERNAL to X-900", cp("X-900"), "UNKNOWN_ACCOUNT"),
    ]
    def mod(builder, fn):
        def build(seq):
            e = builder(seq)
            fn(e)
            return json.dumps(e).encode()
        return build

    ben = lambda q: simple(sid, q, 600 + 60 * q, "BENEFICIARY_ADD",                    # noqa: E731
                           beneficiary={"account_id": "X-5", "bank": "Eastern Bank", "name": "Karim"})
    dev = lambda q: simple(sid, q, 600 + 60 * q, "DEVICE_CHANGE", old_device_id="D-1", new_device_id="D-2")  # noqa: E731
    pwd = lambda q: simple(sid, q, 600 + 60 * q, "PASSWORD_RESET", device_id="D-1", method="SMS_OTP")        # noqa: E731
    sim = lambda q: simple(sid, q, 600 + 60 * q, "SIM_SWAP")                           # noqa: E731
    bil = lambda q: billpay(sid, q, 600 + 60 * q, "A-1", 500)                          # noqa: E731
    mfs = lambda q: cashout(sid, q, 600 + 60 * q, "A-1", 500)                          # noqa: E731
    rem = lambda q: remit(sid, q, 600 + 60 * q, "A-1", 500)                            # noqa: E731
    upd = lambda q: rules_update(sid, q, 600 + 60 * q, [])                             # noqa: E731
    cases += [
        ("trailing garbage", lambda q: json.dumps(t(q)).encode() + b" xyz", "MALFORMED_JSON"),
        ("single quotes", lambda q: b"{'session_id': 'x', 'seq': 2}", "MALFORMED_JSON"),
        ("trailing comma", lambda q: json.dumps(t(q)).encode()[:-1] + b",}", "MALFORMED_JSON"),
        ("100k unclosed brackets", lambda q: b"[" * 100000, "MALFORMED_JSON"),
        ("CARD merchant.country absent", mod(cd, lambda e: e["merchant"].pop("country")), "MISSING_FIELD"),
        ("BENEFICIARY_ADD beneficiary absent", other(ben, beneficiary=KeyError), "MISSING_FIELD"),
        ("BENEFICIARY_ADD beneficiary.account_id null",
         mod(ben, lambda e: e["beneficiary"].update(account_id=None)), "MISSING_FIELD"),
        ("DEVICE_CHANGE new_device_id absent", other(dev, new_device_id=KeyError), "MISSING_FIELD"),
        ("PASSWORD_RESET method absent", other(pwd, method=KeyError), "MISSING_FIELD"),
        ("SIM_SWAP customer absent", other(sim, customer=KeyError), "MISSING_FIELD"),
        ("SALARY_CREDIT source absent", other(sal, source=KeyError), "MISSING_FIELD"),
        ("REMITTANCE_IN source_country null", other(rem, source_country=None), "MISSING_FIELD"),
        ("BILL_PAY biller_category absent", other(bil, biller_category=KeyError), "MISSING_FIELD"),
        ("MFS_CASHOUT agent_id absent", other(mfs, agent_id=KeyError), "MISSING_FIELD"),
        ("RULES_UPDATE rules absent", other(upd, rules=KeyError), "MISSING_FIELD"),
        ("VERDICT verdict null", other(vd, verdict=None), "MISSING_FIELD"),
        ("counterparty is a string", setv("counterparty", "X-900"), "INVALID_FIELD"),
        ("CARD merchant is a list", other(cd, merchant=["M-1"]), "INVALID_FIELD"),
        ("LOGIN success 1", other(lg, success=1), "INVALID_FIELD"),
        ("device_id number", setv("device_id", 5), "INVALID_FIELD"),
        ("VERDICT ref_seq 1.5", other(vd, ref_seq=1.5), "INVALID_FIELD"),
        ("seq true", setv("seq", True), "INVALID_FIELD"),
        ("seq -3", setv("seq", -3), "INVALID_FIELD"),
        ("SALARY_CREDIT amount 0", other(sal, amount=0), "INVALID_FIELD"),
        ("CARD_TXN amount 2.5", other(cd, amount=2.5), "INVALID_FIELD"),
        ("BILL_PAY amount -1", other(bil, amount=-1), "INVALID_FIELD"),
        ("VERDICT type lower case", other(vd, type="analyst_verdict"), "UNKNOWN_TYPE"),
        ("MFS_CASHOUT from A-404", other(mfs, account_id="A-404"), "UNKNOWN_ACCOUNT"),
        ("REMITTANCE_IN to X-900", other(rem, account_id="X-900"), "UNKNOWN_ACCOUNT"),
    ]
    cur = 2
    for i, (name, build, code) in enumerate(cases):
        r = await ctx.post(raw=build(cur))
        ctx.expect(A, f"{name} (seq {cur})", err(400, code), r)
        if i % 5 == 4:                         # the valid copy of that seq is then processed normally
            e = t(cur)
            r = await ctx.post(e)
            ctx.expect(A, f"valid copy of seq {cur} after invalid ones", m.apply(e), r)
            ctx.check(A, r.dt < 1.2, f"valid copy of seq {cur} took {r.dt:.2f}s (invalid event held a slot?)")
            cur += 1

    # an invalid event for a FUTURE seq must not open a hole or occupy the slot
    r = await ctx.post(raw=setv("amount", 0)(cur + 1))
    ctx.expect(A, f"invalid seq {cur + 1} sent ahead of its turn", err(400, "INVALID_FIELD"), r)
    r = await ctx.post(raw=setv("account_id", "A-404")(cur + 1))
    ctx.expect(A, f"unknown account seq {cur + 1} sent ahead of its turn", err(400, "UNKNOWN_ACCOUNT"), r)
    for q in (cur, cur + 1):
        e = t(q) if q == cur else internal(q)
        r = await ctx.post(e)
        ctx.expect(A, f"valid seq {q} after invalid seq {cur + 1}", m.apply(e), r)
        ctx.check(A, r.dt < 1.2, f"valid seq {q} took {r.dt:.2f}s (invalid event opened a hole?)")
    cur += 2
    # non-INTERNAL transfer to an account outside config.accounts is fine
    await run_seq(ctx, A, m, [transfer(sid, cur, 600 + 60 * cur, "A-1", 10, to="X-12345"),
                              salary(sid, cur + 1, 660 + 60 * cur, "A-2", 1)], "chain after validation: ")

    # extra unknown fields are ignored (§7.2)
    e = dict(t(cur + 2), channel="APP", risk={"score": 3})
    ctx.expect(A, "unknown extra fields ignored", m.apply(e), await ctx.post(e))
    cur += 3
    # valid edge shapes: optional memo null / absent / empty, first_seen null, zeros in the profile,
    # and every non-money type gets the plain ACK
    e1 = t(cur)
    e1["memo"] = None
    e1["counterparty"]["first_seen"] = None
    e2 = t(cur + 1)
    del e2["memo"]
    e2["customer"].update(avg_monthly_out=0, account_age_days=0, last_active_days=0)
    e3 = mfs(cur + 2)
    e3["memo"] = ""
    await run_seq(ctx, A, m, [e1, e2, e3, lg(cur + 3), sim(cur + 4), dev(cur + 5), pwd(cur + 6), ben(cur + 7),
                              vd(cur + 8), upd(cur + 9), sal(cur + 10), end(sid, cur + 11, 600 + 60 * (cur + 11))],
                  "valid edge ")

    # invalid SESSION_START creates no night
    sid2 = f"SIM-{RUN}-v2"
    good = start(sid2, {"A-1": 500})
    bad = copy.deepcopy(good)
    del bad["config"]["accounts"]
    ctx.expect(A, "SESSION_START without config.accounts", err(400, "MISSING_FIELD"), await ctx.post(bad))
    bad = copy.deepcopy(good)
    bad["config"]["gap_timeout_ms"] = "1500"
    ctx.expect(A, 'SESSION_START gap_timeout_ms "1500"', err(400, "INVALID_FIELD"), await ctx.post(bad))
    ctx.expect(A, "event for a night whose SESSION_START was invalid", err(400, "UNKNOWN_SESSION"),
               await ctx.post(billpay(sid2, 2, 600, "A-1", 10)))
    m2 = Model({"A-1": 500})
    await run_seq(ctx, A, m2, [good, billpay(sid2, 2, 600, "A-1", 10)], "night v2 ")
    r = await ctx.post(raw=b'{"session_id": "' + sid.encode() + b'", "seq": 99, "amount": NaN}')
    ctx.note(f"body with bare NaN (not valid JSON) -> {r.status} {r.body.get('error')} (strictly MALFORMED_JSON)")


# ================================================================== 6. holds, verdicts, freeze
async def area_ledger(ctx):
    A = "6 holds/verdicts/freeze"
    sid = f"SIM-{RUN}-h1"
    acc = {"A-1": 1_000_000, "A-2": 5000, "A-3": 300000, "A-4": 100000}
    rules = [R_FRZ(90000), R_CF(), R_HOLD(50000)]
    m = Model(acc, rules, cap=2)
    H = 3600                                   # BASE is 22:00:00 Dhaka
    evs = [
        start(sid, acc, rules, cap=2),
        transfer(sid, 2, 40 * 60, "A-1", 60000, to="X-1"),                         # 22:40 HOLD 1/2
        transfer(sid, 3, 45 * 60, "A-1", 50000, to="A-2", rail="INTERNAL"),        # 22:45 HOLD 2/2, A-2 not credited
        transfer(sid, 4, 50 * 60, "A-1", 70000, to="X-2", lag=700),                # 22:50 (received 23:01) capacity
        billpay(sid, 5, 55 * 60, "A-2", 6000),                                     # A-2 still 5000 -> INSUFFICIENT
        transfer(sid, 6, H - 1, "A-1", 50001, to="X-7"),                           # 22:59:59 still hour 22
        transfer(sid, 7, H, "A-1", 55000, to="X-3"),                               # 23:00:00 new hour -> HOLD 1/2
        verdict(sid, 8, H + 60, 3, "LEGIT"),                                       # capture, credit A-2
        billpay(sid, 9, H + 120, "A-2", 6000),                                     # now funded
        verdict(sid, 10, H + 180, 2, "FRAUD"),                                     # release to A-1, X-1 fraudster
        transfer(sid, 11, H + 240, "A-3", 100, to="X-1"),                          # other account, same payee
        transfer(sid, 12, H + 300, "A-1", 60000, to="X-1"),                        # R-CF stops before R-HOLD
        verdict(sid, 13, H + 360, 2, "FRAUD"),                                     # repeated: nothing more
        verdict(sid, 14, H + 420, 2, "LEGIT"),                                     # already resolved
        verdict(sid, 15, H + 480, 4, "FRAUD"),                                     # was APPROVE: no money, X-2 fraudster
        transfer(sid, 16, H + 540, "A-1", 10, to="X-2"),
        verdict(sid, 17, H + 600, 99, "FRAUD"),                                    # future seq
        verdict(sid, 18, H + 660, 9, "FRAUD"),                                     # a BILL_PAY, not held
        verdict(sid, 19, H + 720, 13, "LEGIT"),                                    # a verdict, not a money event
        transfer(sid, 20, H + 780, "A-1", 51000, to="X-3"),                        # HOLD 2/2 of hour 23
        verdict(sid, 21, H + 840, 7, "LEGIT"),                                     # resolving gives no capacity back
        transfer(sid, 22, H + 900, "A-1", 52000, to="X-4"),                        # capacity exceeded
        transfer(sid, 23, H + 960, "A-3", 95000, to="X-9"),                        # decline + FREEZE A-3
        billpay(sid, 24, H + 1020, "A-3", 10),                                     # ACCOUNT_FROZEN
        billpay(sid, 25, H + 1080, "A-3", 999_999_999),                            # frozen beats insufficient funds
        salary(sid, 26, H + 1140, "A-3", 1000),                                    # money in still credited
        remit(sid, 27, H + 1200, "A-3", 500),
        transfer(sid, 28, H + 1260, "A-1", 100, to="A-3", rail="INTERNAL"),        # credit into a frozen account
        salary(sid, 29, H + 1320, "A-3", 1),
        transfer(sid, 30, 2 * H, "A-1", 50000, to="A-2", rail="INTERNAL"),         # 00:00:00 next day: HOLD
        verdict(sid, 31, 2 * H + 60, 30, "FRAUD"),                                 # released; A-2 not credited; A-2 fraudster
        salary(sid, 32, 2 * H + 120, "A-2", 1),
        transfer(sid, 33, 2 * H + 180, "A-1", 5, to="A-2", rail="INTERNAL"),       # payee A-2 confirmed fraud
        transfer(sid, 34, 2 * H + 240, "A-4", 60000, to="X-5"),                    # HOLD 2/2 of hour 0 -> avail 40000
        transfer(sid, 35, 2 * H + 300, "A-4", 45000, to="X-5"),                    # reserved money is not available
        verdict(sid, 36, 2 * H + 360, 34, "FRAUD"),                                # released -> 100000; X-5 fraudster
        billpay(sid, 37, 2 * H + 420, "A-4", 45000),                               # funded again; non-transfer fact null
        cashout(sid, 38, 2 * H + 480, "A-4", 55000),                               # exactly the balance -> 0
        card(sid, 39, 2 * H + 540, "A-4", 1),                                      # INSUFFICIENT at 0
        transfer(sid, 40, 2 * H + 600, "A-1", 10, to="X-1"),                       # LEGIT at seq 14 did not clear X-1
        end(sid, 41, 2 * H + 660),
    ]
    await run_seq(ctx, A, m, evs)
    assert m.bal["A-4"] == 0 and "A-3" in m.frozen and {"X-1", "X-2", "A-2", "X-5"} <= m.fraud, "sim scenario drifted"

    # capacity 0, disabled rules, integers beyond 2^53
    sid = f"SIM-{RUN}-h2"
    big = 9_007_199_254_740_993
    acc = {"A-1": 200000, "A-9": big}
    rules = [R_HOLD(50000), dict(R_FRZ(1, rid="R-OFF", prio=1), enabled=False),
             dict(R_CF(rid="R-CF-OFF", prio=2), enabled=False)]
    m = Model(acc, rules, cap=0)
    res = await run_seq(ctx, A, m, [
        start(sid, acc, rules, cap=0),
        transfer(sid, 2, 600, "A-1", 50000),                      # HOLD -> APPROVE / HOLD_CAPACITY_EXCEEDED
        verdict(sid, 3, 660, 2, "FRAUD"),                         # nothing to release
        billpay(sid, 4, 720, "A-1", 1),
        transfer(sid, 5, 780, "A-1", 10),                         # payee is a fraudster, but that rule is disabled
        billpay(sid, 6, 840, "A-9", 1),                           # 2^53 + 1 - 1: floats would lose it
        salary(sid, 7, 900, "A-9", 3),
        transfer(sid, 8, 960, "A-9", 5_000_000_000_000),
        billpay(sid, 9, 1020, "A-9", 1)], "cap0 ")
    ctx.check(A, "counterparty.confirmed_fraud" not in (res[4].body.get("facts") or {}),
              "cap0 seq 5: echoes a fact only a disabled rule reads (§8.2: do not echo)")
    assert m.bal["A-9"] == big + 1 - 5_000_000_000_000, "sim scenario drifted"


    # default HOLD / DECLINE, state that survives RULES_UPDATE, priority ties by code point
    sid = f"SIM-{RUN}-h3"
    acc = {"A-1": 100000, "A-2": 100000}
    r1 = [R_HOLD(999_999_999, prio=-5)]
    m = Model(acc, r1, cap=1, default=("HOLD", "NONE"))
    r2 = [R_DENY(rid="R-b", prio=5), R_FRZ(1, rid="R-B", prio=5), R_HOLD(1, rid="R-A", prio=6)]
    u4 = rules_update(sid, 4, 720, r2, version="R-2", default=("DECLINE", "NONE"))
    u4.update(_rules=r2, _default=("DECLINE", "NONE"))
    u7 = rules_update(sid, 7, 900, [], version="R-3")
    u7.update(_rules=[], _default=("APPROVE", "NONE"))
    r4 = [R_FRZ(1, rid="R-9", prio=1), R_DENY(rid="R-10", prio=1)]
    u10 = rules_update(sid, 10, 1080, r4, version="R-4")
    u10.update(_rules=r4, _default=("APPROVE", "NONE"))
    u12 = rules_update(sid, 12, 1200, [], version="R-5", default=("DECLINE", "NONE"))
    u12.update(_rules=[], _default=("DECLINE", "NONE"))
    await run_seq(ctx, A, m, [
        start(sid, acc, r1, cap=1, default=("HOLD", "NONE")),
        billpay(sid, 2, 600, "A-1", 1000),          # default HOLD takes the hour's only slot
        cashout(sid, 3, 660, "A-1", 2000),          # default HOLD, capacity used up
        u4,
        verdict(sid, 5, 780, 2, "FRAUD"),           # the hold survived the update: released
        billpay(sid, 6, 840, "A-1", 10),            # R-B before R-b (code points): decline + freeze
        u7,
        billpay(sid, 8, 960, "A-1", 10),            # still frozen under the new ruleset
        billpay(sid, 9, 1020, "A-2", 10),
        u10,
        billpay(sid, 11, 1140, "A-2", 10),          # "R-10" before "R-9" (code points): no freeze
        u12,
        billpay(sid, 13, 1260, "A-2", 10),          # default DECLINE / NONE
        salary(sid, 14, 1320, "A-2", 1),
        end(sid, 15, 1380)], "defaults ")
    assert m.frozen == {"A-1"}, "sim scenario drifted"


AREAS = {"1": area_concurrency, "2": area_ooo, "3": area_dups, "4": area_isolation,
         "5": area_validation, "6": area_ledger}


async def main(a):
    if a.url:
        # No pool cap: a held-back request keeps its connection, so a capped pool can starve the very
        # seq the service is waiting for and turn it into a (client-made) STALE_SEQ.
        client = httpx.AsyncClient(base_url=a.url.rstrip("/"), timeout=12,
                                   limits=httpx.Limits(max_connections=a.pool, max_keepalive_connections=a.pool))
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim", timeout=12)
    ctx = Ctx(client, a.seed, a.verbose)
    picked = [x.strip() for x in a.only.split(",")] if a.only else list(AREAS)
    async with client:
        h = await client.get("/health")
        ok = h.status_code == 200 and h.json() == {"status": "ok"}
        print(f"health: {h.status_code} {h.text[:60]} {'ok' if ok else 'FAIL'}")
        async def guarded(key):
            fn = AREAS[key]
            print(f"--- area {key}: {fn.__name__[5:]}")
            try:
                await fn(ctx)
            except Exception as exc:  # noqa: BLE001 - a crash in one area must not hide the others
                ctx.check(f"{key} (crashed)", False, f"simulator exception {type(exc).__name__}: {exc!r}")

        if a.parallel:                       # all areas at once: many nights and gap timers interleaved
            await asyncio.gather(*(guarded(k) for k in picked))
        else:
            for key in picked:
                await guarded(key)
    print("\n=== summary (run id %s, seed %s) ===" % (RUN, a.seed))
    bad = 0
    for name in sorted(ctx.areas):
        p, f, _ = ctx.areas[name]
        bad += f
        print(f"{'PASS' if not f else 'FAIL'}  {name:<28} {p}/{p + f} checks")
    for n in ctx.notes:
        print("note:", n)
    lat, held = sorted(ctx.lat), sorted(ctx.held)
    if lat:
        print(f"latency, {len(lat)} requests that never wait on a hole: p50 {statistics.median(lat) * 1000:.1f} ms, "
              f"p95 {lat[int(len(lat) * 0.95)] * 1000:.1f} ms, max {lat[-1] * 1000:.1f} ms")
    if held:
        print(f"latency, {len(held)} requests inside out-of-order/dropped waves: "
              f"p50 {statistics.median(held) * 1000:.0f} ms, max {held[-1] * 1000:.0f} ms")
    print(f"requests over the 8 s limit: {sum(x >= HTTP_LIMIT_S for x in lat + held)}")
    return bad == 0 and ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", help="base URL of a deployed service (default: in-process app)")
    ap.add_argument("--only", help="comma list of areas, e.g. 2,5")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--parallel", action="store_true", help="run all areas at the same time")
    ap.add_argument("--pool", type=int, default=None, help="cap client connections (default: unlimited)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sys.exit(0 if asyncio.run(main(ap.parse_args())) else 1)
