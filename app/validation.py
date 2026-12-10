"""Request validation -> 400 error codes (Problem Statement §7, §8.4)."""
import re
from datetime import date, datetime

from .keywords import EVENT_TYPES, MONEY

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Invalid(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code, self.status = code, status


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        return False
    try:
        datetime.strptime(v, "%Y-%m-%dT%H:%M:%S%z")
        return True
    except ValueError:
        return False


def _date(v):
    if not isinstance(v, str) or not DATE_RE.match(v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def _enum(*vals):
    s = set(vals)
    return lambda v: isinstance(v, str) and v in s


STR = lambda v: isinstance(v, str)          # noqa: E731
BOOL = lambda v: isinstance(v, bool)        # noqa: E731
POS_INT = lambda v: _int(v) and v > 0       # noqa: E731
NONNEG_INT = lambda v: _int(v) and v >= 0   # noqa: E731
OBJ = lambda v: isinstance(v, dict)         # noqa: E731

CUSTOMER = {
    "id": STR,
    "segment": _enum("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
    "age_band": _enum("18-25", "26-35", "36-45", "46-59", "60+"),
    "account_age_days": NONNEG_INT,
    "last_active_days": NONNEG_INT,
    "avg_monthly_out": NONNEG_INT,
    "home_geo": STR,
}
COUNTERPARTY = {"account_id": STR, "bank": STR, "name": STR}  # + first_seen (key required, may be null)
MERCHANT = {"id": STR, "category": STR, "country": STR}
BENEFICIARY = {"account_id": STR, "bank": STR, "name": STR}

C, AMT = ("customer", CUSTOMER), ("amount", POS_INT)
FIELDS = {
    "ANALYST_VERDICT": [("ref_seq", POS_INT), ("verdict", _enum("FRAUD", "LEGIT"))],
    "BENEFICIARY_ADD": [C, ("beneficiary", BENEFICIARY)],
    "BILL_PAY": [C, ("account_id", STR), AMT, ("biller_category", STR)],
    "CARD_TXN": [C, ("account_id", STR), AMT, ("card_id", STR), ("merchant", MERCHANT),
                 ("entry_mode", _enum("ONLINE", "POS"))],
    "DEVICE_CHANGE": [C, ("old_device_id", STR), ("new_device_id", STR)],
    "LOGIN": [C, ("device_id", STR), ("geo", STR), ("success", BOOL)],
    "MFS_CASHOUT": [C, ("account_id", STR), AMT, ("agent_id", STR), ("geo", STR)],
    "PASSWORD_RESET": [C, ("device_id", STR), ("method", STR)],
    "REMITTANCE_IN": [C, ("account_id", STR), AMT, ("source_country", STR)],
    "RULES_UPDATE": [("rules", OBJ)],
    "SALARY_CREDIT": [C, ("account_id", STR), AMT, ("source", STR)],
    "SESSION_END": [],
    "SESSION_START": [("config", OBJ)],
    "SIM_SWAP": [C],
    "TRANSFER": [C, ("account_id", STR), AMT, ("rail", _enum("NPSB", "BEFTN", "RTGS", "INTERNAL")),
                 ("device_id", STR), ("geo", STR), ("counterparty", COUNTERPARTY)],
}


def _check(obj: dict, name: str, rule):
    if name not in obj or obj[name] is None:
        raise Invalid("MISSING_FIELD")
    v = obj[name]
    if isinstance(rule, dict):
        if not isinstance(v, dict):
            raise Invalid("INVALID_FIELD")
        for sub, subrule in rule.items():
            _check(v, sub, subrule)
    elif not rule(v):
        raise Invalid("INVALID_FIELD")


def _check_ruleset(rs):
    if not isinstance(rs, dict):
        raise Invalid("INVALID_FIELD")
    for k in ("default", "rules"):
        if k not in rs or rs[k] is None:
            raise Invalid("MISSING_FIELD")
    if not isinstance(rs["rules"], list) or not isinstance(rs["default"], dict):
        raise Invalid("INVALID_FIELD")


def validate_shape(ev) -> None:
    """Everything that does not need session state."""
    if not isinstance(ev, dict):
        raise Invalid("MALFORMED_JSON")
    if ev.get("type") is not None and not (isinstance(ev["type"], str) and ev["type"] in EVENT_TYPES):
        raise Invalid("UNKNOWN_TYPE")
    for name, rule in (("session_id", STR), ("seq", POS_INT), ("type", STR),
                       ("ts", _ts), ("received_at", _ts)):
        _check(ev, name, rule)
    typ = ev["type"]
    for name, rule in FIELDS[typ]:
        _check(ev, name, rule)
    if typ == "TRANSFER":
        cp = ev["counterparty"]
        if "first_seen" not in cp:
            raise Invalid("MISSING_FIELD")
        if cp["first_seen"] is not None and not _date(cp["first_seen"]):
            raise Invalid("INVALID_FIELD")
    if typ in ("TRANSFER", "MFS_CASHOUT") and ev.get("memo") is not None and not isinstance(ev["memo"], str):
        raise Invalid("INVALID_FIELD")
    if typ == "SESSION_START":
        cfg = ev["config"]
        for name, rule in (("night_start", _ts), ("night_end", _ts),
                           ("hold_capacity_per_hour", NONNEG_INT), ("gap_timeout_ms", NONNEG_INT)):
            _check(cfg, name, rule)
        if cfg.get("accounts") is None or cfg.get("rules") is None:
            raise Invalid("MISSING_FIELD")
        if not isinstance(cfg["accounts"], list):
            raise Invalid("INVALID_FIELD")
        for acc in cfg["accounts"]:
            if not isinstance(acc, dict):
                raise Invalid("INVALID_FIELD")
            for name, rule in (("account_id", STR), ("customer_id", STR), ("balance", NONNEG_INT)):
                _check(acc, name, rule)
        _check_ruleset(cfg["rules"])
    if typ == "RULES_UPDATE":
        _check_ruleset(ev["rules"])


def validate_accounts(ev, accounts: dict) -> None:
    """UNKNOWN_ACCOUNT needs the session's account list."""
    if ev["type"] in MONEY and ev["account_id"] not in accounts:
        raise Invalid("UNKNOWN_ACCOUNT")
    if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" \
            and ev["counterparty"]["account_id"] not in accounts:
        raise Invalid("UNKNOWN_ACCOUNT")
