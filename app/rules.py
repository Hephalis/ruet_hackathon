"""Facts, features and the rule evaluator (Rule Language §1.3-§1.6)."""
import unicodedata
from datetime import date, datetime, timedelta, timezone

from .keywords import (BUILTINS, DECISIONS, EVENT_FIELDS, FEATURES, MONEY_OUT,
                       OPERATORS, REASONS, REPORTABLE)

DHAKA = timezone(timedelta(hours=6))
MISSING = object()  # sentinel: fact is missing (distinct from a present null)


# ---------------------------------------------------------------- helpers
def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")


def get_path(obj, path: str):
    """Dotted lookup; absent or null -> MISSING."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def same_type(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if is_int(a) or is_int(b):
        return is_int(a) and is_int(b)
    return type(a) is type(b)


def strict_eq(a, b) -> bool:
    return same_type(a, b) and a == b


def typed(v):
    """Hashable value where values of different types differ."""
    return (type(v).__name__, v)


# ---------------------------------------------------------------- features
def compute_feature(name: str, ev: dict, t: datetime, history: list):
    spec = FEATURES[name]
    cur_key = get_path(ev, spec["key"])
    if cur_key is MISSING:
        return MISSING

    def qualifies(e):
        if e["type"] not in spec["types"]:
            return False
        k = get_path(e, spec["key"])
        if k is MISSING or not strict_eq(k, cur_key):
            return False
        return spec["where"] is None or spec["where"](e)

    agg, field, window = spec["agg"], spec["field"], spec["window"]

    if agg in ("latest", "mins_since"):
        for h in reversed(history):
            if qualifies(h["e"]):
                if agg == "mins_since":
                    return int((t - h["t"]).total_seconds() // 60)
                return get_path(h["e"], field)  # may be MISSING
        return MISSING

    lo = t - timedelta(minutes=window)
    pool = [h["e"] for h in history if lo <= h["t"] <= t and qualifies(h["e"])]
    if spec["include_current"] and qualifies(ev):
        pool.append(ev)

    if agg == "count":
        return len(pool)
    values = [v for v in (get_path(e, field) for e in pool) if v is not MISSING]
    if agg == "distinct":
        return len({typed(v) for v in values})
    nums = [v for v in values if is_int(v)]
    if agg == "sum":
        return sum(nums)
    if agg == "max":
        return max(nums) if nums else MISSING
    raise ValueError(agg)


# ---------------------------------------------------------------- built-ins
def compute_builtin(name: str, ev: dict, t: datetime, ctx) -> object:
    typ = ev["type"]
    out = typ in MONEY_OUT
    if name == "account.balance":
        return ctx.balance_of(ev["account_id"]) if out else MISSING
    if name == "txn.hour":
        return t.astimezone(DHAKA).hour if out else MISSING
    if name == "txn.geo_is_home":
        if not out or get_path(ev, "geo") is MISSING:
            return MISSING
        return ev["geo"] == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if is_int(avg) else 0
        return ev["amount"] * 100 // max(1, avg)
    if typ != "TRANSFER":
        return MISSING  # remaining built-ins are TRANSFER only
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        return (t.astimezone(DHAKA).date() - date.fromisoformat(fs)).days
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        for h in reversed(ctx.history):
            e = h["e"]
            if (e["type"] == "BENEFICIARY_ADD"
                    and strict_eq(get_path(e, "customer.id"), cust)
                    and strict_eq(get_path(e, "beneficiary.account_id"), payee)):
                return int((t - h["t"]).total_seconds() // 60)
        return MISSING
    return MISSING


class FactResolver:
    """Lazily computes and caches every fact for one event."""

    def __init__(self, ev, t, ctx):
        self.ev, self.t, self.ctx, self.cache = ev, t, ctx, {}

    def get(self, name: str):
        if name not in self.cache:
            if name in EVENT_FIELDS:
                v = get_path(self.ev, name[len("event."):])
            elif name in BUILTINS:
                v = compute_builtin(name, self.ev, self.t, self.ctx)
            elif name in FEATURES:
                v = compute_feature(name, self.ev, self.t, self.ctx.history)
            else:
                v = MISSING  # not in the keyword table
            self.cache[name] = v
        return self.cache[name]


# ---------------------------------------------------------------- evaluator
def eval_leaf(fact, op, value) -> bool:
    if op == "is_missing":
        return fact is MISSING
    if fact is MISSING:
        return False
    if op == "eq":
        return strict_eq(fact, value)
    if op == "neq":
        return same_type(fact, value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if not (is_int(fact) and is_int(value)):
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(strict_eq(fact, v) for v in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        hay = unicodedata.normalize("NFC", fact).lower()
        return any(isinstance(v, str) and unicodedata.normalize("NFC", v).lower() in hay
                   for v in value)
    return False


def eval_cond(cond, facts: FactResolver) -> bool:
    if "all" in cond:
        return all(eval_cond(c, facts) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, facts) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], facts)
    return eval_leaf(facts.get(cond["fact"]), cond["op"], cond.get("value"))


def facts_read(cond, acc: set) -> set:
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")):
            facts_read(c, acc)
    elif "not" in cond:
        facts_read(cond["not"], acc)
    else:
        acc.add(cond["fact"])
    return acc


# ---------------------------------------------------------------- compiled-rule shape check
def check_condition(c, depth=0):
    if not isinstance(c, dict) or depth > 12:
        raise ValueError("bad condition")
    if "all" in c or "any" in c:
        kids = c.get("all", c.get("any"))
        if not isinstance(kids, list):
            raise ValueError("all/any must be a list")
        for k in kids:
            check_condition(k, depth + 1)
    elif "not" in c:
        check_condition(c["not"], depth + 1)
    else:
        if not isinstance(c.get("fact"), str) or c.get("op") not in OPERATORS:
            raise ValueError(f"bad leaf {c}")
        if c["op"] != "is_missing" and "value" not in c:
            raise ValueError(f"leaf without value {c}")


def check_compiled(rule: dict):
    check_condition(rule["when"])
    then = rule["then"]
    if then.get("decision") not in DECISIONS or then.get("reason") not in REASONS:
        raise ValueError(f"bad outcome {then}")
    then["freeze"] = bool(then.get("freeze", False)) and then["decision"] == "DECLINE"
    if not isinstance(rule.get("stop"), bool):
        raise ValueError("stop must be boolean")


__all__ = ["MISSING", "REPORTABLE", "FactResolver", "eval_cond", "facts_read",
           "check_compiled", "parse_ts", "get_path", "is_int", "DHAKA"]
