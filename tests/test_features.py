"""Facts, features and operators against Rule Language §1.3-§1.6 and §2.

    python -m tests.test_features        (from the project root)

No network, no API key. Part 1 checks the evaluator directly with a fake
ledger; part 2 drives the HTTP app with pre-compiled rules to check `facts`.
"""
import asyncio
import json
import sys

from app.keywords import BUILTINS, EVENT_FIELDS, FEATURES
from app.rules import MISSING, FactResolver, eval_cond, eval_leaf, parse_ts

FAILS = []
N = 0


def eq(label, got, want):
    global N
    N += 1
    ok = type(got) is type(want) and got == want if want is not MISSING else got is MISSING
    if not ok:
        FAILS.append(label)
        print(f"FAIL {label}\n     got {got!r}\n     want {want!r}")


# ---------------------------------------------------------------- builders
def ts(hms, day=10):
    hms = hms if hms.count(":") == 2 else hms + ":00"
    return f"2026-12-{day:02d}T{hms}+06:00"


def cust(cid, home="Rajshahi", avg=30000):
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": avg, "home_geo": home}


def E(typ, at, cid="C-1", day=10, **kw):
    e = {"session_id": "S", "seq": 0, "type": typ, "ts": at if "T" in at else ts(at, day),
         "received_at": ts("23:59"), "customer": cust(cid)}
    e.update(kw)
    return e


def transfer(at, acct="A-1", cid="C-1", amount=1000, payee="X-9", first_seen=None, dev="D-1", **kw):
    return E("TRANSFER", at, cid, account_id=acct, amount=amount, rail="NPSB", device_id=dev,
             geo="Dhaka", counterparty={"account_id": payee, "bank": "B", "name": "N",
                                        "first_seen": first_seen}, **kw)


def cashout(at, acct="A-1", cid="C-1", amount=1000, agent="AG-1", **kw):
    return E("MFS_CASHOUT", at, cid, account_id=acct, amount=amount, agent_id=agent, geo="Dhaka", **kw)


def card(at, acct="A-1", cid="C-1", amount=1000, card_id="K-1", **kw):
    return E("CARD_TXN", at, cid, account_id=acct, amount=amount, card_id=card_id,
             merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="POS", **kw)


def bill(at, acct="A-1", cid="C-1", amount=1000, **kw):
    return E("BILL_PAY", at, cid, account_id=acct, amount=amount, biller_category="GAS", **kw)


def login(at, cid="C-1", ok=True, dev="D-1", **kw):
    return E("LOGIN", at, cid, device_id=dev, geo="Dhaka", success=ok, **kw)


class Ledger:
    def __init__(self, *events, balances=None, fraud=()):
        # ts is strictly increasing with seq (Problem Statement §7.2): history is in time order
        self.history = sorted(({"e": e, "t": parse_ts(e["ts"])} for e in events), key=lambda h: h["t"])
        self.balances = balances or {"A-1": 500000, "A-2": 500000}
        self.fraud_payees = set(fraud)

    def balance_of(self, account_id):
        return self.balances[account_id]


def fact(name, ev, *history, **kw):
    return FactResolver(ev, parse_ts(ev["ts"]), Ledger(*history, **kw)).get(name)


# ---------------------------------------------------------------- the table itself
def test_table():
    eq("49 features", len(FEATURES), 49)
    eq("8 built-ins", len(BUILTINS), 8)
    eq("36 event fields", len(EVENT_FIELDS), 36)
    for n in (20, 30, 45, 60):
        eq(f"failed_logins_{n}m defined", f"f.failed_logins_{n}m" in FEATURES, True)
    for n in (10, 15, 20, 25, 30):
        eq(f"out_count_{n}m defined", f"f.out_count_{n}m" in FEATURES, True)
    for n in (15, 30, 60, 90):
        eq(f"out_sum_{n}m defined", f"f.out_sum_{n}m" in FEATURES, True)
    for undefined in ("f.failed_logins_25m", "f.failed_logins_10m", "f.out_count_60m", "f.out_count_45m",
                      "f.out_sum_10m", "f.out_sum_45m", "f.out_sum_120m", "f.risk_score", "txn.risk",
                      "event.seq", "event.ts", "event.channel", "event.customer", "amount"):
        eq(f"{undefined} is missing", fact(undefined, transfer("23:00", seq=7, channel="APP")), MISSING)


# ---------------------------------------------------------------- windows and the current event
def test_windows():
    now = transfer("23:30:00")
    # both ends included: exactly t-10m counts, one second older does not
    h = [transfer("23:19:59"), bill("23:20:00"), card("23:25:00"), cashout("23:29:59")]
    eq("out_count_10m both ends", fact("f.out_count_10m", now, *h), 3)
    eq("out_count_15m", fact("f.out_count_15m", now, *h), 4)
    eq("out_count none -> 0", fact("f.out_count_10m", now), 0)
    eq("out_count other account -> 0", fact("f.out_count_10m", now, transfer("23:25", acct="A-2", cid="C-2")), 0)
    eq("out_cnt_60m", fact("f.out_cnt_60m", now, transfer("22:30:00"), transfer("22:29:59"), *h), 5)
    # the current event does not count
    eq("out_sum_30m excludes current", fact("f.out_sum_30m", now, transfer("23:00:00", amount=7)), 7)
    eq("out_sum_30m none -> 0", fact("f.out_sum_30m", now), 0)
    # ... unless the row says it does
    eq("out_sum_30m_inc includes current", fact("f.out_sum_30m_inc", now, transfer("23:00:00", amount=7)), 1007)
    eq("out_sum_30m_inc window edge", fact("f.out_sum_30m_inc", now, transfer("22:59:59", amount=7)), 1000)
    # money-in and non-money events are not outgoing payments
    sal = E("SALARY_CREDIT", ts("23:10"), account_id="A-1", amount=999, source="X")
    rem = E("REMITTANCE_IN", ts("23:11"), account_id="A-1", amount=999, source_country="AE")
    eq("out_count ignores money-in", fact("f.out_count_30m", now, sal, rem, login("23:12")), 0)
    eq("out_sum ignores money-in", fact("f.out_sum_90m", now, sal, rem), 0)
    # history counts whatever decision it got: nothing in an event says how it was decided
    eq("bills_20m", fact("f.bills_20m", bill("23:30"), bill("23:10:00"), bill("23:09:59"), transfer("23:20")), 1)
    eq("bills_20m on a transfer (same account)", fact("f.bills_20m", now, bill("23:10:00")), 1)
    eq("cashouts_10m", fact("f.cashouts_10m", now, cashout("23:20:00"), cashout("23:19:00"), bill("23:25")), 1)
    eq("big sums stay exact", fact("f.out_sum_60m", now, transfer("23:00", amount=2 ** 70),
                                   transfer("23:01", amount=2 ** 70)), 2 ** 71)


# ---------------------------------------------------------------- keys
def test_keys():
    now = transfer("23:30:00")
    # card features: a transfer has no card_id -> missing, not 0
    for f in ("f.card_30m", "f.card_cnt_5m", "f.card_count_10m", "f.card_txn_15m", "f.small_card_10m",
              "f.card_max_30m", "f.card_max_120m"):
        eq(f"{f} missing without card_id", fact(f, now, card("23:29")), MISSING)
    c = card("23:30:00", amount=50)
    h = [card("23:00:00", amount=900), card("23:20:00", amount=100), card("23:25:00", amount=101),
         card("23:26:00", amount=5, card_id="K-2"), card("23:15:00", amount=30)]
    eq("card_30m", fact("f.card_30m", c, *h), 4)
    eq("card_cnt_5m", fact("f.card_cnt_5m", c, *h), 1)
    eq("card_count_10m", fact("f.card_count_10m", c, *h), 2)
    eq("card_txn_15m", fact("f.card_txn_15m", c, *h), 3)
    eq("small_card_10m (<=100, current excluded)", fact("f.small_card_10m", c, *h), 1)
    eq("card_max_30m", fact("f.card_max_30m", c, *h), 900)
    eq("card_max_30m none -> missing", fact("f.card_max_30m", c), MISSING)
    eq("card_max_120m counts current", fact("f.card_max_120m", c), 50)
    eq("card_max_120m", fact("f.card_max_120m", c, *h), 900)
    # same card on another account still counts: the key is card_id
    eq("card key is card_id", fact("f.card_30m", c, card("23:10", acct="A-2", cid="C-2")), 1)
    # device features: a card payment / bill carries no device_id -> missing
    eq("dev_fail_30m missing without device", fact("f.dev_fail_30m", c, login("23:20", ok=False)), MISSING)
    eq("dev_big_60m missing without device", fact("f.dev_big_60m", bill("23:30"), transfer("23:20", amount=10 ** 6)), MISSING)
    eq("dev_people_60m missing without device", fact("f.dev_people_60m", cashout("23:30"), login("23:20")), MISSING)
    # a past event with no value at the key never counts
    eq("dev_big_60m: cash-out has no device", fact("f.dev_big_60m", now, cashout("23:20", amount=10 ** 6)), 0)
    eq("dev_big_60m", fact("f.dev_big_60m", now, transfer("23:00", amount=10000), transfer("23:01", amount=9999),
                           transfer("23:02", amount=20000, dev="D-2"), transfer("22:29:59", amount=10 ** 6),
                           cashout("23:03", amount=10000, device_id="D-1"), card("23:04", amount=10 ** 6, device_id="D-1"),
                           transfer("23:05", acct="A-2", cid="C-2", amount=10000)), 3)
    # customer vs account keys
    eq("cash_count_60m (customer)", fact("f.cash_count_60m", now, cashout("22:30:00"), cashout("22:29:59"),
                                         cashout("23:00", cid="C-2", acct="A-2"), transfer("23:01")), 1)
    eq("cash_count_60m on a login", fact("f.cash_count_60m", login("23:30"), cashout("23:00")), 1)
    eq("cashouts_10m missing on a login (no account_id)", fact("f.cashouts_10m", login("23:30"), cashout("23:25")), MISSING)
    # keys compare strictly: 1, "1" and true are three different keys
    odd = card("23:30", card_id=1)
    eq("key types strict", fact("f.card_30m", odd, card("23:20", card_id="1"), card("23:21", card_id=True),
                               card("23:22", card_id=1)), 1)
    eq("null key -> missing", fact("f.card_30m", card("23:30", card_id=None), card("23:20")), MISSING)


# ---------------------------------------------------------------- logins
def test_logins():
    now = transfer("23:30:00")
    h = [login("22:30:00", ok=False), login("22:45:00", ok=False), login("23:00:00", ok=False),
         login("23:05:00", ok=False), login("23:10:00", ok=False), login("23:12:00", ok=True),
         login("23:20:00", ok=False, cid="C-2"), login("22:29:59", ok=False)]
    eq("failed_logins_20m", fact("f.failed_logins_20m", now, *h), 1)
    eq("failed_25m", fact("f.failed_25m", now, *h), 2)
    eq("failed_logins_30m", fact("f.failed_logins_30m", now, *h), 3)
    eq("failed_logins_45m", fact("f.failed_logins_45m", now, *h), 4)
    eq("failed_logins_60m", fact("f.failed_logins_60m", now, *h), 5)
    eq("failed_logins none -> 0", fact("f.failed_logins_60m", now, login("23:00")), 0)
    # the current event does not count even when it is itself a failed login
    eq("failed_logins excludes current", fact("f.failed_logins_60m", login("23:30", ok=False), *h), 5)
    # success must be the boolean false
    eq("success=0 is not false", fact("f.failed_logins_60m", now, login("23:00", ok=0), login("23:01", ok=None),
                                      login("23:02", ok="false")), 0)
    eq("mins_since_fail", fact("f.mins_since_fail", now, *h), 20)
    eq("mins_since_login (success only)", fact("f.mins_since_login", now, *h), 18)
    eq("mins_since_login none", fact("f.mins_since_login", now, login("23:00", ok=False)), MISSING)
    eq("mins_since_fail none", fact("f.mins_since_fail", now, login("23:00", ok=True)), MISSING)
    eq("mins rounded down", fact("f.mins_since_login", now, login("23:28:01")), 1)
    eq("mins 59s -> 0", fact("f.mins_since_login", now, login("23:29:01")), 0)
    eq("mins has no window", fact("f.mins_since_login", transfer("05:00:00", day=11), login("22:00:00")), 420)
    # device-keyed
    d = [login("23:00:00", ok=False, cid="C-2"), login("23:10", ok=False, dev="D-2"), login("23:15", ok=True),
         login("22:59:59", ok=False)]
    eq("dev_fail_30m (any customer, this device)", fact("f.dev_fail_30m", now, *d), 1)
    p = [login("22:30:00", cid="C-2"), transfer("23:00", cid="C-3", acct="A-2"), login("23:05", cid="C-2", ok=False),
         login("23:06", cid="C-4", dev="D-2"), cashout("23:07", cid="C-5", device_id="D-1"), login("22:29:59", cid="C-6")]
    eq("dev_people_60m", fact("f.dev_people_60m", now, *p), 2)
    eq("dev_people_60m excludes current", fact("f.dev_people_60m", now), 0)
    eq("dev_people_60m own earlier login counts", fact("f.dev_people_60m", now, login("23:00"), *p), 3)
    v = [login("22:30:00", dev="D-1"), login("23:00", dev="D-2"), login("23:01", dev="D-2", ok=False),
         login("23:02", dev="D-3", cid="C-2"), transfer("23:03", dev="D-4"), login("22:29:59", dev="D-5")]
    eq("devices_60m (logins only)", fact("f.devices_60m", now, *v), 2)
    eq("devices_60m none -> 0", fact("f.devices_60m", now), 0)
    eq("devices_60m on a card payment", fact("f.devices_60m", card("23:30"), *v), 2)


# ---------------------------------------------------------------- distinct counts
def test_distinct():
    now = cashout("23:30:00", agent="AG-1")
    h = [cashout("22:00:00", agent="AG-2"), cashout("22:30", agent="AG-1"), cashout("23:00", agent="AG-3"),
         cashout("21:59:59", agent="AG-4"), cashout("23:10", agent="AG-5", acct="A-2", cid="C-2")]
    eq("agents_90m counts current", fact("f.agents_90m", now, *h), 3)
    eq("agents_90m alone", fact("f.agents_90m", now), 1)
    eq("agents_90m on a transfer", fact("f.agents_90m", transfer("23:30"), *h), 3)
    eq("agents_90m on a transfer, none -> 0", fact("f.agents_90m", transfer("23:30")), 0)
    eq("agents_90m missing on login", fact("f.agents_90m", login("23:30"), *h), MISSING)
    # values of different types differ
    eq("distinct: 1, '1', true differ", fact("f.agents_90m", cashout("23:30", agent=1), cashout("23:00", agent="1"),
                                             cashout("23:01", agent=True), cashout("23:02", agent=1)), 3)
    # senders to the same payee, across accounts
    t = transfer("23:30:00", acct="A-1", payee="X-9")
    s = [transfer("23:15:00", acct="A-2", cid="C-2"), transfer("23:14:59", acct="A-3", cid="C-3"),
         transfer("23:00:00", acct="A-4", cid="C-4"), transfer("22:30:00", acct="A-5", cid="C-5"),
         transfer("22:29:59", acct="A-6", cid="C-6"), transfer("23:20", acct="A-7", cid="C-7", payee="X-8"),
         transfer("23:21", acct="A-2", cid="C-2"), transfer("23:22", acct="A-1")]
    eq("senders_15m (+current)", fact("f.senders_15m", t, *s), 2)
    eq("cp_senders_30m (+current)", fact("f.cp_senders_30m", t, *s), 4)
    eq("senders_to_cp_60m (+current)", fact("f.senders_to_cp_60m", t, *s), 5)
    eq("payers_60m (current excluded)", fact("f.payers_60m", t, *s[:-1]), 4)
    eq("payers_60m own earlier transfer counts", fact("f.payers_60m", t, *s), 5)
    eq("payers_60m none -> 0", fact("f.payers_60m", t), 0)
    eq("senders_15m alone", fact("f.senders_15m", t), 1)
    for f in ("f.senders_15m", "f.cp_senders_30m", "f.senders_to_cp_60m", "f.payers_60m"):
        eq(f"{f} missing without a payee", fact(f, cashout("23:30"), *s), MISSING)


# ---------------------------------------------------------------- sums and maxima
def test_sums():
    now = transfer("23:30:00", amount=5000)
    h = [transfer("22:30:00", amount=100), login("22:40", amount=7), login("22:41"),
         cashout("22:50", amount=10 ** 6), transfer("23:00", amount=20, cid="C-2", acct="A-2"),
         transfer("22:29:59", amount=10 ** 5), transfer("23:10", amount=3, acct="A-9")]
    eq("cust_amt_60m (transfers+logins, by customer)", fact("f.cust_amt_60m", now, *h), 110)
    eq("cust_amt_60m only logins without amount -> 0", fact("f.cust_amt_60m", now, login("23:00")), 0)
    eq("cust_amt_60m skips null/bool amount", fact("f.cust_amt_60m", now, login("23:00", amount=None),
                                                   login("23:01", amount=True), login("23:02", amount=4)), 4)
    n = [transfer("22:00:00", amount=1), transfer("22:10", amount=10, first_seen="2026-01-01"),
         transfer("22:20", amount=100), transfer("21:59:59", amount=1000), cashout("22:30", amount=10 ** 4),
         transfer("22:40", amount=10 ** 5, acct="A-2", cid="C-2")]
    eq("out_new_sum_90m", fact("f.out_new_sum_90m", now, *n), 101)
    eq("out_new_sum_90m excludes current", fact("f.out_new_sum_90m", now), 0)
    nofs = transfer("23:00", amount=40)
    del nofs["counterparty"]["first_seen"]
    eq("out_new_sum_90m: first_seen absent counts", fact("f.out_new_sum_90m", now, nofs), 40)
    m = [transfer("22:30:00", amount=900), transfer("22:29:59", amount=5000), cashout("23:00", amount=7000),
         transfer("23:10", amount=300), transfer("23:11", amount=10 ** 6, acct="A-2", cid="C-2")]
    eq("tr_max_60m", fact("f.tr_max_60m", now, *m), 900)
    eq("tr_max_60m none -> missing", fact("f.tr_max_60m", now, cashout("23:00")), MISSING)
    eq("tr_max_60m excludes current", fact("f.tr_max_60m", now), MISSING)
    k = [cashout("22:45:00", amount=800), cashout("22:44:59", amount=9000), cashout("23:00", amount=200),
         transfer("23:01", amount=10 ** 6)]
    eq("cash_max_45m", fact("f.cash_max_45m", now, *k), 800)
    eq("cash_max_45m excludes current", fact("f.cash_max_45m", cashout("23:30", amount=10 ** 6), *k), 800)
    eq("cash_max_45m none -> missing", fact("f.cash_max_45m", now), MISSING)
    o = [transfer("23:15:00", amount=1), bill("23:14:59", amount=10), card("23:00:00", amount=100),
         cashout("22:30:00", amount=1000), transfer("22:00:00", amount=10000), transfer("21:59:59", amount=10 ** 5)]
    eq("out_sum_15m", fact("f.out_sum_15m", now, *o), 1)
    eq("out_sum_30m", fact("f.out_sum_30m", now, *o), 111)
    eq("out_sum_60m", fact("f.out_sum_60m", now, *o), 1111)
    eq("out_sum_90m", fact("f.out_sum_90m", now, *o), 11111)


# ---------------------------------------------------------------- "latest earlier event"
def test_latest():
    now = transfer("23:30:00", memo="now")
    eq("last_memo", fact("f.last_memo", now, transfer("23:00", memo="a"), transfer("23:10", memo="b")), "b")
    # the latest event decides, even if an older one had a memo
    eq("last_memo: latest has none", fact("f.last_memo", now, transfer("23:00", memo="a"), transfer("23:10")), MISSING)
    eq("last_memo: latest is null", fact("f.last_memo", now, transfer("23:00", memo="a"), transfer("23:10", memo=None)), MISSING)
    eq("last_memo: empty string is present", fact("f.last_memo", now, transfer("23:00", memo="a"), transfer("23:10", memo="")), "")
    eq("last_memo none", fact("f.last_memo", now), MISSING)
    eq("last_memo is never the current memo", fact("f.last_memo", now, cashout("23:00", memo="c")), MISSING)
    eq("last_memo ignores cash-outs", fact("f.last_memo", now, transfer("23:00", memo="a"), cashout("23:10", memo="c")), "a")
    eq("last_out_memo sees cash-outs", fact("f.last_out_memo", now, transfer("23:00", memo="a"), cashout("23:10", memo="c")), "c")
    eq("last_out_memo: latest cash-out has none", fact("f.last_out_memo", now, transfer("23:00", memo="a"), cashout("23:10")), MISSING)
    eq("last_out_memo ignores bills", fact("f.last_out_memo", now, cashout("23:00", memo="c"), bill("23:10", memo="x")), "c")
    eq("last_memo other account", fact("f.last_memo", now, transfer("23:00", memo="a", acct="A-2", cid="C-2")), MISSING)
    eq("last_memo has no window", fact("f.last_memo", transfer("05:00", day=11), transfer("22:00", memo="old")), "old")
    eq("last_memo missing on login", fact("f.last_memo", login("23:30"), transfer("23:00", memo="a")), MISSING)
    r1 = E("PASSWORD_RESET", "23:00", device_id="D-1", method="SMS_OTP")
    r2 = E("PASSWORD_RESET", "23:10", device_id="D-1", method="CALL_CENTER")
    r3 = E("PASSWORD_RESET", "23:20", "C-2", device_id="D-1", method="EMAIL")
    eq("last_reset_method", fact("f.last_reset_method", now, r1, r2, r3), "CALL_CENTER")
    eq("last_reset_method none", fact("f.last_reset_method", now, r3), MISSING)
    eq("mins_since_reset", fact("f.mins_since_reset", now, r1, r2, r3), 20)
    eq("mins_since_reset none", fact("f.mins_since_reset", now, r3), MISSING)
    d1 = E("DEVICE_CHANGE", "23:00:30", old_device_id="D-0", new_device_id="D-1")
    d2 = E("DEVICE_CHANGE", "23:05:00", "C-2", old_device_id="D-1", new_device_id="D-7")
    eq("new_device", fact("f.new_device", now, d1, d2), "D-1")
    eq("new_device none", fact("f.new_device", now, d2), MISSING)
    eq("mins_since_device_change", fact("f.mins_since_device_change", now, d1, d2), 29)
    eq("mins_since_device_change none", fact("f.mins_since_device_change", now), MISSING)
    s1, s2 = E("SIM_SWAP", "22:30:00"), E("SIM_SWAP", "22:29:59")
    eq("mins_since_sim_swap = 60 exactly", fact("f.mins_since_sim_swap", now, s1), 60)
    eq("mins_since_sim_swap 60m01s -> 60", fact("f.mins_since_sim_swap", now, s2), 60)
    eq("mins_since_sim_swap latest wins", fact("f.mins_since_sim_swap", now, s2, s1, E("SIM_SWAP", "23:29", "C-2")), 60)
    eq("mins_since_sim_swap none", fact("f.mins_since_sim_swap", now), MISSING)
    o = [transfer("22:00"), bill("23:00:00"), login("23:10"), E("SALARY_CREDIT", "23:20", account_id="A-1", amount=5, source="x"),
         card("23:25", acct="A-2", cid="C-2")]
    eq("mins_since_out", fact("f.mins_since_out", now, *o), 30)
    eq("mins_since_out none", fact("f.mins_since_out", now, *o[2:]), MISSING)
    eq("mins_since_out missing on login", fact("f.mins_since_out", login("23:30"), *o), MISSING)


# ---------------------------------------------------------------- built-ins
def test_builtins():
    t = transfer("23:30:00", amount=5000)
    eq("account.balance", fact("account.balance", t, balances={"A-1": 12345}), 12345)
    eq("account.balance big", fact("account.balance", t, balances={"A-1": 2 ** 80}), 2 ** 80)
    eq("txn.hour", fact("txn.hour", t), 23)
    eq("txn.hour midnight", fact("txn.hour", transfer("00:00:00", day=11)), 0)
    eq("txn.hour 05:59:59", fact("txn.hour", card("05:59:59")), 5)
    eq("geo_is_home false", fact("txn.geo_is_home", t), False)
    home = transfer("23:30")
    home["geo"] = "Rajshahi"
    eq("geo_is_home true", fact("txn.geo_is_home", home), True)
    home["geo"] = "rajshahi"
    eq("geo_is_home is exact", fact("txn.geo_is_home", home), False)
    home["geo"] = "Rajshahi "
    eq("geo_is_home no trimming", fact("txn.geo_is_home", home), False)
    eq("geo_is_home on cash-out", fact("txn.geo_is_home", cashout("23:30")), False)
    eq("geo_is_home missing on card", fact("txn.geo_is_home", card("23:30")), MISSING)
    eq("geo_is_home missing on bill", fact("txn.geo_is_home", bill("23:30")), MISSING)
    eq("geo_is_home on a card that carries geo", fact("txn.geo_is_home", card("23:30", geo="Rajshahi")), True)
    eq("geo_is_home null geo", fact("txn.geo_is_home", bill("23:30", geo=None)), MISSING)

    def pct(amount, avg):
        e = transfer("23:30", amount=amount)
        e["customer"]["avg_monthly_out"] = avg
        return fact("txn.amount_pct_of_monthly_avg", e)
    eq("pct floor", pct(5000, 30000), 16)
    eq("pct exact", pct(30000, 30000), 100)
    eq("pct just under", pct(29999, 30000), 99)
    eq("pct avg 0 -> max(1, avg)", pct(5000, 0), 500000)
    eq("pct avg 1", pct(7, 1), 700)
    eq("pct big ints exact", pct(10 ** 30 + 1, 3), (10 ** 30 + 1) * 100 // 3)
    eq("pct on bill", fact("txn.amount_pct_of_monthly_avg", bill("23:30", amount=300)), 1)
    # transfer-only facts
    for name in ("counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
                 "counterparty.mins_since_beneficiary_add"):
        for other in (cashout("23:30"), card("23:30"), bill("23:30")):
            eq(f"{name} missing on {other['type']}", fact(name, other, fraud={"X-9"}), MISSING)
    eq("is_new true", fact("counterparty.is_new", t), True)
    eq("is_new false", fact("counterparty.is_new", transfer("23:30", first_seen="2026-12-10")), False)
    eq("first_seen_days missing when new", fact("counterparty.first_seen_days", t), MISSING)
    eq("first_seen_days today", fact("counterparty.first_seen_days", transfer("23:30", first_seen="2026-12-10")), 0)
    eq("first_seen_days yesterday", fact("counterparty.first_seen_days", transfer("23:59:59", first_seen="2026-12-09")), 1)
    eq("first_seen_days after Dhaka midnight", fact("counterparty.first_seen_days",
                                                    transfer("00:00:00", day=11, first_seen="2026-12-09")), 2)
    eq("first_seen_days across years", fact("counterparty.first_seen_days", transfer("23:30", first_seen="2024-02-29")), 1015)
    # the Dhaka calendar decides, whatever offset the timestamp is written in
    utc = transfer("2026-12-10T18:30:00+00:00", first_seen="2026-12-10")
    eq("first_seen_days uses the Dhaka date", fact("counterparty.first_seen_days", utc), 1)
    eq("txn.hour uses the Dhaka clock", fact("txn.hour", utc), 0)
    eq("confirmed_fraud false", fact("counterparty.confirmed_fraud", t), False)
    eq("confirmed_fraud true", fact("counterparty.confirmed_fraud", t, fraud={"X-9"}), True)
    eq("confirmed_fraud other payee", fact("counterparty.confirmed_fraud", t, fraud={"X-8"}), False)

    def add(at, cid="C-1", payee="X-9"):
        return E("BENEFICIARY_ADD", at, cid, beneficiary={"account_id": payee, "bank": "B", "name": "N"})
    name = "counterparty.mins_since_beneficiary_add"
    eq("ben add never", fact(name, t), MISSING)
    eq("ben add", fact(name, t, add("23:00:01")), 29)
    eq("ben add latest wins", fact(name, t, add("22:00"), add("23:20")), 10)
    eq("ben add other payee", fact(name, t, add("23:00", payee="X-8")), MISSING)
    eq("ben add other customer", fact(name, t, add("23:00", cid="C-2")), MISSING)
    eq("ben add: this customer's, not the latest overall", fact(name, t, add("23:00"), add("23:20", cid="C-2"),
                                                               add("23:25", payee="X-8")), 30)
    eq("ben add no window", fact(name, transfer("05:00", day=11), add("22:00")), 420)


# ---------------------------------------------------------------- operators (§1.4)
def test_operators():
    L = eval_leaf
    # strict types: booleans are not numbers
    eq("true eq 1", L(True, "eq", 1), False)
    eq("1 eq true", L(1, "eq", True), False)
    eq("true eq true", L(True, "eq", True), True)
    eq("false eq 0", L(False, "eq", 0), False)
    eq("0 eq false", L(0, "eq", False), False)
    eq("false eq false", L(False, "eq", False), True)
    eq("1 eq 1", L(1, "eq", 1), True)
    eq("1 eq '1'", L(1, "eq", "1"), False)
    eq("'A' eq 'a'", L("A", "eq", "a"), False)
    eq("'a ' eq 'a'", L("a ", "eq", "a"), False)
    eq("'' eq ''", L("", "eq", ""), True)
    eq("big eq", L(2 ** 70, "eq", 2 ** 70), True)
    eq("big neq", L(2 ** 70, "neq", 2 ** 70 + 1), True)
    # neq needs the same type too
    eq("true neq 1", L(True, "neq", 1), False)
    eq("1 neq true", L(1, "neq", True), False)
    eq("true neq false", L(True, "neq", False), True)
    eq("1 neq 2", L(1, "neq", 2), True)
    eq("1 neq 1", L(1, "neq", 1), False)
    eq("'a' neq 1", L("a", "neq", 1), False)
    eq("'a' neq 'b'", L("a", "neq", "b"), True)
    eq("'a' neq null", L("a", "neq", None), False)
    # ordering: integers only
    eq("5 gt 4", L(5, "gt", 4), True)
    eq("5 gt 5", L(5, "gt", 5), False)
    eq("5 gte 5", L(5, "gte", 5), True)
    eq("5 lt 5", L(5, "lt", 5), False)
    eq("5 lte 5", L(5, "lte", 5), True)
    eq("0 lt 1", L(0, "lt", 1), True)
    eq("true gte 1", L(True, "gte", 1), False)
    eq("true gt 0", L(True, "gt", 0), False)
    eq("false lt 1", L(False, "lt", 1), False)
    eq("1 gte true", L(1, "gte", True), False)
    eq("'5' gt 4", L("5", "gt", 4), False)
    eq("5 gt '4'", L(5, "gt", "4"), False)
    eq("big gt", L(2 ** 64 + 1, "gt", 2 ** 64), True)
    eq("big lte", L(2 ** 64, "lte", 2 ** 64), True)
    # in / not_in
    eq("in hit", L("a", "in", ["b", "a"]), True)
    eq("in miss", L("a", "in", ["b"]), False)
    eq("in []", L("a", "in", []), False)
    eq("not_in []", L("a", "not_in", []), True)
    eq("not_in hit", L("a", "not_in", ["a"]), False)
    eq("not_in miss", L("a", "not_in", ["b"]), True)
    eq("true in [1]", L(True, "in", [1]), False)
    eq("1 in [true]", L(1, "in", [True]), False)
    eq("1 in ['1']", L(1, "in", ["1"]), False)
    eq("0 in [false, 0]", L(0, "in", [False, 0]), True)
    eq("true not_in [1]", L(True, "not_in", [1]), True)
    eq("1 not_in ['1', true]", L(1, "not_in", ["1", True]), True)
    eq("in non-array", L("a", "in", "a"), False)
    eq("not_in non-array", L("a", "not_in", "b"), False)
    # contains_any
    eq("contains", L("Send bKash NOW", "contains_any", ["bkash"]), True)
    eq("contains upper element", L("send bkash now", "contains_any", ["BKASH"]), True)
    eq("contains miss", L("hello", "contains_any", ["bkash", "nagad"]), False)
    eq("contains []", L("hello", "contains_any", []), False)
    eq("contains ''", L("hello", "contains_any", [""]), True)
    eq("'' contains ''", L("", "contains_any", [""]), True)
    eq("'' contains 'a'", L("", "contains_any", ["a"]), False)
    eq("number contains", L(12345, "contains_any", ["1"]), False)
    eq("bool contains", L(True, "contains_any", ["true", ""]), False)
    eq("contains non-string element", L("a1", "contains_any", [1]), False)
    eq("contains non-array", L("abc", "contains_any", "abc"), False)
    # NFC on both sides: decomposed vs precomposed
    eq("NFC: decomposed fact, composed element", L("cafe\u0301 bill", "contains_any", ["caf\u00e9"]), True)
    eq("NFC: composed fact, decomposed element", L("CAF\u00c9 bill", "contains_any", ["cafe\u0301"]), True)
    eq("NFC + case on the element", L("caf\u00e9", "contains_any", ["CAFE\u0301"]), True)
    eq("no accent folding", L("cafe", "contains_any", ["caf\u00e9"]), False)
    # Bangla o-kar: U+09C7 U+09BE composes to U+09CB
    eq("Bangla NFC fact", L("\u099f\u09be\u0995\u09be \u0995\u09c7\u09be", "contains_any", ["\u0995\u09cb"]), True)
    eq("Bangla NFC element", L("\u0995\u09cb", "contains_any", ["\u0995\u09c7\u09be"]), True)
    eq("Bangla plain", L("\u099c\u09b0\u09c1\u09b0\u09bf \u099f\u09be\u0995\u09be", "contains_any",
                         ["\u099f\u09be\u0995\u09be"]), True)
    eq("eq does not normalize", L("cafe\u0301", "eq", "caf\u00e9"), False)
    # nothing ever raises, whatever the types
    odd = [MISSING, None, True, 0, -5, 2 ** 70, 1.5, "", "a", [], [1], [None], [[1]], {}, {"a": 1}, [{"a": 1}]]
    for f in odd:
        for op in ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing", "bogus"):
            for v in odd[1:]:
                r = L(f, op, v)
                if r is not True and r is not False or (f is MISSING and op != "is_missing" and r):
                    eq(f"leaf {f!r} {op} {v!r}", r, False)
    # missing: false for everything but is_missing
    for op, v in (("eq", 1), ("neq", 1), ("gt", 0), ("gte", 0), ("lt", 9), ("lte", 9), ("in", [1]),
                  ("not_in", [1]), ("not_in", []), ("contains_any", [""]), ("eq", None), ("neq", None)):
        eq(f"missing {op} {v!r}", L(MISSING, op, v), False)
    eq("is_missing missing", L(MISSING, "is_missing", None), True)
    eq("is_missing ignores value", L(MISSING, "is_missing", False), True)
    eq("is_missing present 0", L(0, "is_missing", True), False)
    eq("is_missing present ''", L("", "is_missing", None), False)
    eq("is_missing present false", L(False, "is_missing", None), False)
    eq("unknown operator", L(1, "between", 1), False)


def test_conditions():
    t = transfer("23:30", memo=None, amount=5000)
    card_ev = card("23:30")

    def C(cond, ev=t, *h, **kw):
        return eval_cond(cond, FactResolver(ev, parse_ts(ev["ts"]), Ledger(*h, **kw)))
    eq("empty all", C({"all": []}), True)
    eq("empty any", C({"any": []}), False)
    eq("not empty any", C({"not": {"any": []}}), True)
    eq("spec example: is_new eq 1", C({"fact": "counterparty.is_new", "op": "eq", "value": 1}), False)
    eq("is_new eq true", C({"fact": "counterparty.is_new", "op": "eq", "value": True}), True)
    # null field is missing; a surrounding not turns the false into true
    eq("null memo is_missing", C({"fact": "event.memo", "op": "is_missing"}), True)
    eq("null memo neq", C({"fact": "event.memo", "op": "neq", "value": "x"}), False)
    eq("not(null memo eq)", C({"not": {"fact": "event.memo", "op": "eq", "value": "x"}}), True)
    eq("null memo not_in", C({"fact": "event.memo", "op": "not_in", "value": ["x"]}), False)
    eq("null memo contains ''", C({"fact": "event.memo", "op": "contains_any", "value": [""]}), False)
    eq("empty memo is present", C({"fact": "event.memo", "op": "is_missing"}, transfer("23:30", memo="")), False)
    eq("empty memo contains ''", C({"fact": "event.memo", "op": "contains_any", "value": [""]}, transfer("23:30", memo="")), True)
    # a fact that does not apply to the event is missing
    eq("merchant.category on a transfer", C({"fact": "event.merchant.category", "op": "neq", "value": "GROCERY"}), False)
    eq("merchant.category on a card", C({"fact": "event.merchant.category", "op": "eq", "value": "GROCERY"}, card_ev), True)
    eq("is_new on a card: not eq true", C({"fact": "counterparty.is_new", "op": "eq", "value": False}, card_ev), False)
    eq("event path", C({"fact": "event.customer.segment", "op": "in", "value": ["ELDERLY", "SALARIED"]}), True)
    eq("event.counterparty.first_seen null", C({"fact": "event.counterparty.first_seen", "op": "is_missing"}), True)
    eq("event.success on login-less event", C({"fact": "event.success", "op": "eq", "value": False}), False)
    eq("undefined keyword is missing", C({"fact": "f.risk_score", "op": "is_missing"}), True)
    eq("undefined keyword never matches", C({"fact": "f.out_count_60m", "op": "gte", "value": 0}), False)
    eq("feature 0 gte 0", C({"fact": "f.out_cnt_60m", "op": "gte", "value": 0}), True)
    eq("feature missing lt", C({"fact": "f.card_30m", "op": "lt", "value": 5}), False)
    eq("mixed", C({"all": [{"fact": "event.type", "op": "eq", "value": "TRANSFER"},
                           {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                    {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
                  t, bill("23:20:00")), True)


# ---------------------------------------------------------------- facts in responses (§8.2), end to end
async def test_end_to_end():
    import httpx
    from app.compiler import compiler
    from app.main import app

    async def passthrough(ruleset):      # the rules below are already compiled
        rules = sorted(ruleset["rules"], key=lambda r: (r["priority"], r["id"]))
        return {"version": ruleset.get("version"), "default": ruleset["default"], "rules": rules}
    compiler.compile_ruleset = passthrough

    def rule(rid, prio, when, decision="APPROVE", reason="NONE", stop=False, enabled=True, freeze=False):
        return {"id": rid, "priority": prio, "enabled": enabled, "text": rid, "when": when,
                "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}

    def leaf(f, op, v=None):
        return {"fact": f, "op": op, "value": v}

    S, seq = "T-FEAT", [0]

    async def send(c, e):
        seq[0] += 1
        e = dict(e, session_id=S, seq=seq[0])
        r = await c.post("/decide", content=json.dumps(e))
        return r.status_code, r.json()

    rs1 = {"version": "v1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        rule("R-DECL", 1, leaf("event.amount", "gte", 90000), "DECLINE", "MULE_ACTIVITY", stop=True),
        rule("R-HOLD", 2, leaf("event.amount", "gte", 50000), "HOLD", "MULE_ACTIVITY", stop=True)]}
    rs2 = {"version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        rule("R-A", 1, {"all": [leaf("f.out_count_30m", "gte", 99), leaf("event.amount", "gte", 1),
                                leaf("f.risk_score", "gte", 1)]}, "HOLD", "MULE_ACTIVITY", stop=True),
        rule("R-B", 2, {"any": [leaf("f.out_sum_60m", "gte", 10 ** 9), leaf("account.balance", "lt", 0),
                                {"not": leaf("f.mins_since_sim_swap", "lte", 10 ** 6)},
                                leaf("f.card_30m", "gte", 99), leaf("f.last_memo", "contains_any", ["zzz"]),
                                leaf("counterparty.is_new", "eq", 1), leaf("txn.hour", "eq", 99),
                                leaf("f.tr_max_60m", "gt", 10 ** 9)]}, "HOLD", "MULE_ACTIVITY"),
        rule("R-OFF", 3, leaf("f.devices_60m", "gte", 99), enabled=False)]}
    start = E("SESSION_START", "22:00", config={
        "night_start": ts("22:00"), "night_end": ts("06:00", 11), "hold_capacity_per_hour": 5,
        "gap_timeout_ms": 1500, "rules": rs1,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 200000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 100}]})
    del start["customer"]

    def bare(typ, at, **kw):
        e = E(typ, at, **kw)
        del e["customer"]
        return e

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10) as c:
        st, b = await send(c, start)
        eq("e2e start", (st, b.get("decision")), (200, "ACK"))
        st, b = await send(c, E("SIM_SWAP", "22:59:30"))
        eq("e2e sim swap ACK", b.get("decision"), "ACK")
        st, b = await send(c, transfer("23:00:00", amount=1000, memo="first"))                # approved
        eq("e2e approved", (b.get("decision"), b.get("balance_after"), b.get("facts")), ("APPROVE", 199000, {}))
        st, b = await send(c, transfer("23:01:00", amount=95000))                             # declined by rule
        eq("e2e declined", (b.get("decision"), b.get("balance_after")), ("DECLINE", 199000))
        st, b = await send(c, transfer("23:02:00", amount=60000, memo="held"))                # held
        eq("e2e held", (b.get("decision"), b.get("balance_after")), ("HOLD", 139000))
        st, b = await send(c, transfer("23:03:00", amount=150000, memo=None))                 # insufficient funds
        eq("e2e insufficient", (b.get("decision"), b.get("reason_codes")), ("DECLINE", ["INSUFFICIENT_FUNDS"]))
        st, b = await send(c, bare("RULES_UPDATE", "23:04:00", rules=rs2))
        eq("e2e rules update ACK", (st, b.get("decision")), (200, "ACK"))
        st, b = await send(c, transfer("23:30:00", amount=500, first_seen="2026-12-01"))
        # history = approved + rule-declined + held + funds-declined transfers, all before the RULES_UPDATE
        eq("e2e decision", (b.get("decision"), b.get("matched_rules"), b.get("balance_after")), ("APPROVE", [], 138500))
        eq("e2e facts", b.get("facts"), {
            "f.out_count_30m": 4, "f.out_sum_60m": 306000, "account.balance": 139000,
            "f.mins_since_sim_swap": 30, "f.card_30m": None, "f.last_memo": None,
            "counterparty.is_new": False, "txn.hour": 23, "f.tr_max_60m": 150000})
        st, b = await send(c, card("23:31:00", amount=200))
        eq("e2e facts on a card payment", b.get("facts"), {
            "f.out_count_30m": 4, "f.out_sum_60m": 306500, "account.balance": 138500,
            "f.mins_since_sim_swap": 31, "f.card_30m": 0, "f.last_memo": None,
            "counterparty.is_new": None, "txn.hour": 23, "f.tr_max_60m": 150000})
        eq("e2e card decision", (b.get("decision"), b.get("balance_after")), ("APPROVE", 138300))
        st, b = await send(c, E("SALARY_CREDIT", "23:32:00", account_id="A-1", amount=5, source="x"))
        eq("e2e money-in has no facts", b.get("facts") or {}, {})
        st, b = await send(c, cashout("23:33:00", acct="A-2", cid="C-2", amount=101))
        eq("e2e insufficient funds: no facts", (b.get("reason_codes"), b.get("facts") or {}), (["INSUFFICIENT_FUNDS"], {}))


def main():
    for t in (test_table, test_windows, test_keys, test_logins, test_distinct, test_sums, test_latest,
              test_builtins, test_operators, test_conditions):
        try:
            t()
        except Exception as exc:  # noqa: BLE001 - "nothing ever raises an error"
            FAILS.append(f"{t.__name__} raised {exc!r}")
            print(f"FAIL {t.__name__} raised {exc!r}")
    try:
        asyncio.run(test_end_to_end())
    except Exception as exc:  # noqa: BLE001
        FAILS.append(f"test_end_to_end raised {exc!r}")
        print(f"FAIL test_end_to_end raised {exc!r}")
    print(f"\n{N - len(FAILS)}/{N} checks passed" if not FAILS else f"\n{len(FAILS)} FAILED of {N}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
