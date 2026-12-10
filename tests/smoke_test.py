"""End-to-end smoke test, no network and no API key needed.

    python -m tests.smoke_test        (from the project root)
"""
import asyncio
import copy
import json
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("NW_RULE_CACHE", os.path.join(HERE, "fixtures", "rule_cache.json"))

import httpx  # noqa: E402

from app.compiler import CompilationFailed, compiler  # noqa: E402
from app.main import app  # noqa: E402

CACHE = json.load(open(os.environ["NW_RULE_CACHE"], encoding="utf-8"))
TEXTS = list(CACHE)
FAILS = []


def ts(hhmm, day=10):
    return f"2026-12-{day:02d}T{hhmm}:00+06:00"


def cust(cid, home="Rajshahi"):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": home}


def ev(sid, seq, typ, at, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": at, "received_at": at}
    e.update(kw)
    return e


def transfer(sid, seq, at, acct, cid, amount, payee, first_seen=None, rail="NPSB"):
    return ev(sid, seq, "TRANSFER", at, customer=cust(cid), account_id=acct, amount=amount,
              rail=rail, device_id="D-1", geo="Dhaka",
              counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen})


def ruleset(version, rules, default=("APPROVE", "NONE")):
    return {"version": version, "default": {"decision": default[0], "reason": default[1]},
            "rules": [{"id": i, "priority": p, "enabled": True, "text": t} for i, p, t in rules]}


def check(label, got, status=200, **want):
    st, body = got
    ok = st == status and all(body.get(k) == v for k, v in want.items())
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        FAILS.append(label)
        print(f"     got {st} {json.dumps(body)}\n     want {status} {want}")


async def post(c, payload, raw=None):
    r = await c.post("/decide", content=raw if raw is not None else json.dumps(payload))
    return r.status_code, r.json()


# ---------------------------------------------------------------- night 1: P-03 style
async def night_main(c):
    S = "T-MAIN"
    start = ev(S, 1, "SESSION_START", ts("23:00"), config={
        "night_start": ts("22:00"), "night_end": ts("06:00", 11),
        "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 20000}],
        "rules": ruleset("R-1", [("R-ATO-02", 10, TEXTS[0])])})
    check("session start ACK", await post(c, start), decision="ACK")
    check("unknown session", await post(c, ev("NOPE", 2, "SIM_SWAP", ts("23:01"), customer=cust("C-1"))),
          400, error="UNKNOWN_SESSION")
    check("malformed json", await post(c, None, raw=b"{not json"), 400, error="MALFORMED_JSON")
    check("unknown type", await post(c, ev(S, 2, "WIRE", ts("23:01"))), 400, error="UNKNOWN_TYPE")

    check("sim swap", await post(c, ev(S, 2, "SIM_SWAP", ts("23:01"), customer=cust("C-1"))), decision="ACK")

    login = lambda seq, at: ev(S, seq, "LOGIN", ts(at), customer=cust("C-1"), device_id="D-9",  # noqa: E731
                               geo="Dhaka", success=False)
    # out-of-order wave: 4 before 3, plus a duplicate of 3
    r4, r3, r3dup = await asyncio.gather(post(c, login(4, "23:03")), post(c, login(3, "23:02")),
                                         post(c, login(3, "23:02")))
    check("ooo seq 4", r4, decision="ACK")
    check("ooo seq 3", r3, decision="ACK")
    check("duplicate of 3 while in flight", r3dup, decision="ACK")

    upd = ev(S, 5, "RULES_UPDATE", ts("23:10"),
             rules=ruleset("R-2", [("R-ATO-02", 10, TEXTS[1]), ("R-ATO-03", 20, TEXTS[2])]))
    check("rules update ACK", await post(c, upd), decision="ACK")

    t6 = transfer(S, 6, ts("23:20"), "A-1", "C-1", 5000, "X-9")
    want6 = dict(decision="HOLD", reason_codes=["ACCOUNT_TAKEOVER"], matched_rules=["R-ATO-03"],
                 actions=[], balance_after=95000,
                 facts={"counterparty.is_new": True, "f.failed_logins_45m": 2,
                        "f.mins_since_sim_swap": 19, "f.out_count_10m": 0})
    check("seq 6 HOLD via R-ATO-03 (feature sees pre-update logins)", await post(c, t6), **want6)

    bad = copy.deepcopy(transfer(S, 7, ts("23:25"), "A-1", "C-1", 3000, "X-9"))
    del bad["amount"]
    check("missing amount -> 400, no turn taken", await post(c, bad), 400, error="MISSING_FIELD")
    bad2 = transfer(S, 7, ts("23:25"), "A-1", "C-1", -5, "X-9")
    check("negative amount", await post(c, bad2), 400, error="INVALID_FIELD")

    check("seq 7 DECLINE + FREEZE", await post(c, transfer(S, 7, ts("23:25"), "A-1", "C-1", 3000, "X-9")),
          decision="DECLINE", reason_codes=["ACCOUNT_TAKEOVER"], matched_rules=["R-ATO-02"],
          actions=[{"type": "FREEZE", "account_id": "A-1"}], balance_after=95000)
    check("duplicate of 6 after rules changed returns first answer", await post(c, t6), **want6)

    t8 = transfer(S, 8, ts("23:26"), "A-1", "C-1", 1000, "X-2", first_seen="2026-01-01")
    check("seq 8 frozen", await post(c, t8), decision="DECLINE", reason_codes=["ACCOUNT_FROZEN"],
          matched_rules=[], balance_after=95000)
    t8b = dict(t8, amount=999)
    check("payload mismatch", await post(c, t8b), 409, error="PAYLOAD_MISMATCH")

    # seq 9 (salary) is dropped; 10 arrives, waits 1.5 s, slot 9 given up
    verdict = ev(S, 10, "ANALYST_VERDICT", ts("23:30"), ref_seq=6, verdict="FRAUD")
    check("seq 10 processed after gap timeout", await post(c, verdict), decision="ACK")
    late9 = ev(S, 9, "SALARY_CREDIT", ts("23:27"), customer=cust("C-1"), account_id="A-1",
               amount=10000, source="ACME")
    check("late copy of dropped seq", await post(c, late9), 409, error="STALE_SEQ")

    bad_int = transfer(S, 11, ts("23:31"), "A-2", "C-2", 2000, "A-404", rail="INTERNAL")
    check("internal to unknown account", await post(c, bad_int), 400, error="UNKNOWN_ACCOUNT")
    check("insufficient funds", await post(c, transfer(S, 11, ts("23:31"), "A-2", "C-2", 25000, "A-1",
                                                       first_seen="2026-12-01", rail="INTERNAL")),
          decision="DECLINE", reason_codes=["INSUFFICIENT_FUNDS"], balance_after=20000)
    check("internal approve, default", await post(c, transfer(S, 12, ts("23:32"), "A-2", "C-2", 2000, "A-1",
                                                               first_seen="2026-12-01", rail="INTERNAL")),
          decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=18000,
          facts={"counterparty.is_new": False, "f.failed_logins_45m": 0,
                 "f.mins_since_sim_swap": None, "f.out_count_10m": 1})
    # A-1: 100000 -5000 hold, +5000 released by FRAUD verdict, +2000 internal credit = 102000
    check("credit into frozen account still lands",
          await post(c, ev(S, 13, "REMITTANCE_IN", ts("23:35"), customer=cust("C-1"), account_id="A-1",
                           amount=1000, source_country="AE")),
          decision="APPROVE", balance_after=103000)
    check("session end", await post(c, ev(S, 14, "SESSION_END", ts("23:40"))), decision="ACK")


# ---------------------------------------------------------------- night 2: rush hour
async def night_rush(c):
    S = "T-RUSH"
    await post(c, ev(S, 1, "SESSION_START", ts("22:00"), config={
        "night_start": ts("22:00"), "night_end": ts("06:00", 11), "hold_capacity_per_hour": 0,
        "gap_timeout_ms": 1500, "accounts": [{"account_id": "A-9", "customer_id": "C-9", "balance": 10000}],
        "rules": ruleset("R-0", [])}))
    order = list(range(2, 32))
    random.shuffle(order)
    res = await asyncio.gather(*(post(c, transfer(S, s, ts(f"22:{s:02d}"), "A-9", "C-9", 1000, "X-1",
                                                     first_seen="2026-01-01")) for s in order))
    by_seq = dict(zip(order, res))
    approved = [s for s in sorted(by_seq) if by_seq[s][1]["decision"] == "APPROVE"]
    check("rush: exactly the first 10 seqs approved", (200, {"a": approved}), a=list(range(2, 12)))
    check("rush: final balance 0", by_seq[31], decision="DECLINE", reason_codes=["INSUFFICIENT_FUNDS"],
          balance_after=0)


# ---------------------------------------------------------------- night 3: hold capacity
async def night_capacity(c):
    S = "T-CAP"
    await post(c, ev(S, 1, "SESSION_START", ts("23:00"), config={
        "night_start": ts("22:00"), "night_end": ts("06:00", 11), "hold_capacity_per_hour": 1,
        "gap_timeout_ms": 1500, "accounts": [{"account_id": "A-5", "customer_id": "C-5", "balance": 50000}],
        "rules": ruleset("R-H", [("H", 1, TEXTS[3])])}))
    check("cap: first hold", await post(c, transfer(S, 2, ts("23:10"), "A-5", "C-5", 1000, "X")),
          decision="HOLD", matched_rules=["H"], balance_after=49000)
    check("cap: exceeded", await post(c, transfer(S, 3, ts("23:50"), "A-5", "C-5", 1000, "X")),
          decision="APPROVE", reason_codes=["HOLD_CAPACITY_EXCEEDED"], matched_rules=["H"], balance_after=48000)
    check("cap: LEGIT verdict on hold keeps debit", await post(c, ev(S, 4, "ANALYST_VERDICT", ts("23:55"),
                                                                     ref_seq=2, verdict="LEGIT")), decision="ACK")
    check("cap: new hour has capacity", await post(c, transfer(S, 5, ts("00:05", 11), "A-5", "C-5", 1000, "X")),
          decision="HOLD", balance_after=47000)


# ---------------------------------------------------------------- extra edge cases
def _rule(when, decision, reason, freeze=False, stop=False):
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def _amt(n):
    return {"fact": "event.amount", "op": "gte", "value": n}


# Pre-compiled test rules (the English is irrelevant here: these tests are about the pipeline).
compiler.cache.update({
    "TEST M1": _rule(_amt(100), "APPROVE", "NONE"),
    "TEST M2": _rule(_amt(200), "HOLD", "MULE_ACTIVITY"),
    "TEST M3": _rule(_amt(300), "DECLINE", "ACCOUNT_TAKEOVER"),
    "TEST M4": _rule(_amt(400), "DECLINE", "MULE_ACTIVITY", freeze=True, stop=True),
    "TEST M5": _rule(_amt(100), "HOLD", "CARD_TESTING"),
    "TEST CF": _rule({"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                     "DECLINE", "SOCIAL_ENGINEERING_SCAM", stop=True),
    "TEST H1000": _rule(_amt(1000), "HOLD", "MULE_ACTIVITY"),
})
_compile_text = compiler.compile_text


async def _compile_text_or_fail(text):
    if text.startswith("TEST-FAIL"):
        raise CompilationFailed("test")
    return await _compile_text(text)


compiler.compile_text = _compile_text_or_fail


def start(sid, accounts, rules, cap=10):
    return ev(sid, 1, "SESSION_START", ts("22:00"), config={
        "night_start": ts("22:00"), "night_end": ts("06:00", 11), "hold_capacity_per_hour": cap,
        "gap_timeout_ms": 1500,
        "accounts": [{"account_id": a, "customer_id": c, "balance": b} for a, c, b in accounts],
        "rules": rules})


async def night_gaps(c):
    """Several lost events in front of parked requests: ONE gap timeout, not one per hole."""
    S = "T-GAP"
    await post(c, start(S, [("A-1", "C-1", 10000)], ruleset("R-0", [])))
    pay = lambda seq, amount: transfer(S, seq, ts(f"22:{seq:02d}"), "A-1", "C-1", amount, "X-1",  # noqa: E731
                                       first_seen="2026-01-01")
    swap = lambda seq: ev(S, seq, "SIM_SWAP", ts(f"22:{seq:02d}"), customer=cust("C-1"))  # noqa: E731
    t0 = time.monotonic()
    # seqs 2, 3, 4 and 6 never arrive; 7 and 5 arrive together
    r7, r5 = await asyncio.gather(post(c, pay(7, 2000)), post(c, pay(5, 1000)))
    took = time.monotonic() - t0
    check("gaps: seq 5 answered after three lost events", r5, decision="APPROVE", balance_after=9000)
    check("gaps: seq 7 answered behind a second hole", r7, decision="APPROVE", balance_after=7000)
    check(f"gaps: every hole given up after one gap timeout ({took:.2f}s)",
          (200, {"ok": 1.4 < took < 2.6}), ok=True)
    for seq in (2, 3, 4, 6):
        check(f"gaps: late copy of lost seq {seq}", await post(c, swap(seq)), 409, error="STALE_SEQ")
    check("gaps: duplicate of 5 still gets its first answer", await post(c, pay(5, 1000)),
          decision="APPROVE", balance_after=9000)
    # a wave with stagger: 9 first, 8 a little later -> nothing is given up
    t9 = asyncio.create_task(post(c, swap(9)))
    await asyncio.sleep(0.3)
    check("gaps: seq 8 arriving 0.3 s after 9 is not stale", await post(c, swap(8)), decision="ACK")
    check("gaps: seq 9 answered after 8", await t9, decision="ACK")


async def night_multi(c):
    """Several matched rules: most severe decision, reasons of all matched rules in order."""
    S = "T-MULTI"
    await post(c, start(S, [("A-1", "C-1", 100000)], ruleset("R-M", [
        ("M5", 5, "TEST M5"), ("M4", 4, "TEST M4"), ("M3", 3, "TEST M3"),
        ("M2", 2, "TEST M2"), ("M1", 1, "TEST M1")])))
    pay = lambda seq, amount: transfer(S, seq, ts(f"22:{seq:02d}"), "A-1", "C-1", amount, "X-1")  # noqa: E731
    check("multi: APPROVE + HOLD -> HOLD, NONE not listed", await post(c, pay(2, 150)),
          decision="HOLD", reason_codes=["CARD_TESTING"], matched_rules=["M1", "M5"], actions=[],
          balance_after=99850)
    check("multi: two HOLDs, reasons in evaluation order", await post(c, pay(3, 250)),
          decision="HOLD", reason_codes=["MULE_ACTIVITY", "CARD_TESTING"],
          matched_rules=["M1", "M2", "M5"], balance_after=99600)
    check("multi: DECLINE beats HOLD, no freeze flag -> no action", await post(c, pay(4, 350)),
          decision="DECLINE", reason_codes=["MULE_ACTIVITY", "ACCOUNT_TAKEOVER", "CARD_TESTING"],
          matched_rules=["M1", "M2", "M3", "M5"], actions=[], balance_after=99600)
    check("multi: any matched DECLINE rule with freeze -> FREEZE; stop ends evaluation; reasons de-duplicated",
          await post(c, pay(5, 450)),
          decision="DECLINE", reason_codes=["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"],
          matched_rules=["M1", "M2", "M3", "M4"], actions=[{"type": "FREEZE", "account_id": "A-1"}],
          balance_after=99600)
    check("multi: frozen account declines before rules", await post(c, pay(6, 50)),
          decision="DECLINE", reason_codes=["ACCOUNT_FROZEN"], matched_rules=[], actions=[], balance_after=99600)
    check("multi: salary still lands on the frozen account",
          await post(c, ev(S, 7, "SALARY_CREDIT", ts("22:07"), customer=cust("C-1"), account_id="A-1",
                           amount=1000, source="ACME")),
          decision="APPROVE", reason_codes=["NONE"], matched_rules=[], actions=[], balance_after=100600)


async def night_verdicts(c):
    """Verdicts on INTERNAL holds, confirmed-fraud payees, a failed RULES_UPDATE."""
    S = "T-VERD"
    await post(c, start(S, [("A-1", "C-1", 10000), ("A-2", "C-2", 0), ("A-3", "C-3", 5000)],
                        ruleset("R-V", [("CF", 1, "TEST CF"), ("H", 2, "TEST H1000")])))
    internal = lambda seq, amount: transfer(S, seq, ts(f"22:{seq:02d}"), "A-1", "C-1", amount, "A-2",  # noqa: E731
                                            rail="INTERNAL")
    verdict = lambda seq, ref, v: ev(S, seq, "ANALYST_VERDICT", ts(f"22:{seq:02d}"), ref_seq=ref,  # noqa: E731
                                     verdict=v)
    check("verdict: internal hold reserves", await post(c, internal(2, 3000)), decision="HOLD",
          balance_after=7000, facts={"counterparty.confirmed_fraud": False})
    check("verdict: second internal hold", await post(c, internal(3, 2000)), decision="HOLD", balance_after=5000)
    check("verdict: LEGIT is a plain ACK", await post(c, verdict(4, 2, "LEGIT")),
          decision="ACK", reason_codes=["NONE"], matched_rules=[], actions=[])
    check("verdict: repeated LEGIT", await post(c, verdict(5, 2, "LEGIT")), decision="ACK")
    check("verdict: FRAUD releases the other hold", await post(c, verdict(6, 3, "FRAUD")), decision="ACK")
    check("verdict: on a seq still in the future", await post(c, verdict(7, 99, "FRAUD")), decision="ACK")
    check("verdict: receiver credited once (LEGIT only)",
          await post(c, transfer(S, 8, ts("22:08"), "A-2", "C-2", 500, "X-9")),
          decision="APPROVE", reason_codes=["NONE"], balance_after=2500)
    check("verdict: sender got the FRAUD hold back; payee is now confirmed fraud",
          await post(c, internal(9, 100)), decision="DECLINE", reason_codes=["SOCIAL_ENGINEERING_SCAM"],
          matched_rules=["CF"], actions=[], balance_after=7000, facts={"counterparty.confirmed_fraud": True})
    bad = ev(S, 10, "RULES_UPDATE", ts("22:10"), rules=ruleset("R-BAD", [("Z", 1, "TEST-FAIL gibberish")]))
    check("422: failed RULES_UPDATE", await post(c, bad), 422, error="COMPILATION_FAILED")
    check("422: its duplicate gets the same 422", await post(c, bad), 422, error="COMPILATION_FAILED")
    check("422: it took its turn and the previous ruleset stays in force",
          await post(c, transfer(S, 11, ts("22:11"), "A-3", "C-3", 1500, "X-1")),
          decision="HOLD", reason_codes=["MULE_ACTIVITY"], matched_rules=["H"], balance_after=3500)


async def bad_bodies(c):
    for label, raw in (("NaN literal", b'{"session_id": "T-MAIN", "seq": 50, "amount": NaN}'),
                       ("JSON array", b"[1, 2]"), ("JSON null", b"null"), ("empty body", b""),
                       ("invalid utf-8", b'{"session_id": "\xff"}')):
        check(f"malformed: {label}", await post(c, None, raw=raw), 400, error="MALFORMED_JSON")


async def main():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=10) as c:
        r = await c.get("/health")
        check("health", (r.status_code, {"s": r.json().get("status")}), s="ok")
        await asyncio.gather(night_main(c), night_rush(c), night_capacity(c), night_gaps(c),
                             night_multi(c), night_verdicts(c), bad_bodies(c))  # nights run concurrently
    print(f"\n{'ALL PASSED' if not FAILS else f'{len(FAILS)} FAILED'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
