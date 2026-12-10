"""The keyword table (Rule Language §2) as data.

Everything a rule may read is listed here. Any fact name not in this module
counts as *missing* (Rule Language §1.5, §1.6 item 5).
"""

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT
OUTGOING = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

# event.<path> keywords the table defines.
EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id",
    "event.customer.id", "event.customer.segment", "event.customer.age_band",
    "event.customer.account_age_days", "event.customer.last_active_days",
    "event.customer.avg_monthly_out", "event.customer.home_geo",
    "event.geo", "event.device_id", "event.rail", "event.memo",
    "event.counterparty.account_id", "event.counterparty.bank",
    "event.counterparty.name", "event.counterparty.first_seen",
    "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country",
    "event.success", "event.old_device_id", "event.new_device_id",
    "event.method", "event.beneficiary.account_id", "event.beneficiary.bank",
    "event.beneficiary.name", "event.ref_seq", "event.verdict",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg", "counterparty.is_new",
    "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def _f(agg, types, key, window=None, include_current=False, field=None, where=None):
    return {"agg": agg, "types": set(types), "key": key, "window": window,
            "include_current": include_current, "field": field, "where": where}


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


def _amount_at_least(n):
    return lambda e: _is_int(e.get("amount")) and e["amount"] >= n


def _amount_at_most(n):
    return lambda e: _is_int(e.get("amount")) and e["amount"] <= n


def _payee_new(e):
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# agg: count | distinct | sum | max | latest | mins_since
FEATURES = {
    "f.agents_90m": _f("distinct", ["MFS_CASHOUT"], "account_id", 90, True, "agent_id"),
    "f.bills_20m": _f("count", ["BILL_PAY"], "account_id", 20),
    "f.card_30m": _f("count", ["CARD_TXN"], "card_id", 30),
    "f.card_cnt_5m": _f("count", ["CARD_TXN"], "card_id", 5),
    "f.card_count_10m": _f("count", ["CARD_TXN"], "card_id", 10),
    "f.card_max_120m": _f("max", ["CARD_TXN"], "card_id", 120, True, "amount"),
    "f.card_max_30m": _f("max", ["CARD_TXN"], "card_id", 30, False, "amount"),
    "f.card_txn_15m": _f("count", ["CARD_TXN"], "card_id", 15),
    "f.cash_count_60m": _f("count", ["MFS_CASHOUT"], "customer.id", 60),
    "f.cash_max_45m": _f("max", ["MFS_CASHOUT"], "account_id", 45, False, "amount"),
    "f.cashouts_10m": _f("count", ["MFS_CASHOUT"], "account_id", 10),
    "f.cp_senders_30m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 30, True, "account_id"),
    "f.cust_amt_60m": _f("sum", ["TRANSFER", "LOGIN"], "customer.id", 60, False, "amount"),
    "f.dev_big_60m": _f("count", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60, where=_amount_at_least(10000)),
    "f.dev_fail_30m": _f("count", ["LOGIN"], "device_id", 30, where=_failed),
    "f.dev_people_60m": _f("distinct", ["LOGIN", "TRANSFER"], "device_id", 60, False, "customer.id"),
    "f.devices_60m": _f("distinct", ["LOGIN"], "customer.id", 60, False, "device_id"),
    "f.failed_25m": _f("count", ["LOGIN"], "customer.id", 25, where=_failed),
    "f.last_memo": _f("latest", ["TRANSFER"], "account_id", field="memo"),
    "f.last_out_memo": _f("latest", ["TRANSFER", "MFS_CASHOUT"], "account_id", field="memo"),
    "f.last_reset_method": _f("latest", ["PASSWORD_RESET"], "customer.id", field="method"),
    "f.mins_since_device_change": _f("mins_since", ["DEVICE_CHANGE"], "customer.id"),
    "f.mins_since_fail": _f("mins_since", ["LOGIN"], "customer.id", where=_failed),
    "f.mins_since_login": _f("mins_since", ["LOGIN"], "customer.id", where=_succeeded),
    "f.mins_since_out": _f("mins_since", OUTGOING, "account_id"),
    "f.mins_since_reset": _f("mins_since", ["PASSWORD_RESET"], "customer.id"),
    "f.mins_since_sim_swap": _f("mins_since", ["SIM_SWAP"], "customer.id"),
    "f.new_device": _f("latest", ["DEVICE_CHANGE"], "customer.id", field="new_device_id"),
    "f.out_cnt_60m": _f("count", OUTGOING, "account_id", 60),
    "f.out_new_sum_90m": _f("sum", ["TRANSFER"], "account_id", 90, False, "amount", where=_payee_new),
    "f.out_sum_30m_inc": _f("sum", OUTGOING, "account_id", 30, True, "amount"),
    "f.payers_60m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 60, False, "account_id"),
    "f.senders_15m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 15, True, "account_id"),
    "f.senders_to_cp_60m": _f("distinct", ["TRANSFER"], "counterparty.account_id", 60, True, "account_id"),
    "f.small_card_10m": _f("count", ["CARD_TXN"], "card_id", 10, where=_amount_at_most(100)),
    "f.tr_max_60m": _f("max", ["TRANSFER"], "account_id", 60, False, "amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _f("count", ["LOGIN"], "customer.id", _n, where=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _f("count", OUTGOING, "account_id", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _f("sum", OUTGOING, "account_id", _n, False, "amount")

# Facts that are echoed in `facts` (Problem Statement §8.2): built-ins + features, never event.*
REPORTABLE = BUILTINS | set(FEATURES)
KNOWN_FACTS = EVENT_FIELDS | REPORTABLE

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}
OPERATORS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in",
             "contains_any", "is_missing"}
