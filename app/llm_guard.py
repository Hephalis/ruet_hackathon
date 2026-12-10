"""Guards around the optional Claude fallback of the rule compiler.

The model never sees anything secret and has no tools. It receives one rule text and returns JSON,
which is checked here before it can be used. So the realistic abuse is cost: /decide is public, and
anyone can send rulesets that make the service call the model on our API credit ("LLM-jacking").
Every call therefore has to pass:

  - a spend ledger with a hard cap, persisted across restarts; the worst-case cost of a call is
    reserved before it starts and the real cost settled afterwards, so the cap holds even with
    calls in flight or cut off by a timeout;
  - rate limits per minute, per hour and per night, and a size limit on the text;
  - a grounding check on the answer: known keywords only, and every number and quoted value must
    appear in the rule text itself.

When any guard says no, the compiler uses the deterministic parser instead. Nothing here can make
a request fail.
"""
import contextvars
import json
import logging
import os
import re
import tempfile
import time
from collections import deque

log = logging.getLogger("llm_guard")

# USD per million tokens. An unknown model id is priced as an expensive one.
PRICES = {
    "claude-opus-5-5": {"in": 4.0, "out": 20.0, "cache_write": 5.0, "cache_read": 0.20},
}
UNKNOWN_PRICE = {"in": 10.0, "out": 50.0, "cache_write": 12.5, "cache_read": 1.0}

SPEND_CAP_USD = float(os.environ.get("NW_SPEND_CAP_USD", "19.0"))
MAX_PER_MIN = int(os.environ.get("NW_MODEL_MAX_PER_MIN", "20"))
MAX_PER_HOUR = int(os.environ.get("NW_MODEL_MAX_PER_HOUR", "200"))
MAX_PER_NIGHT = int(os.environ.get("NW_MODEL_MAX_PER_NIGHT", "12"))
MAX_TEXT_CHARS = int(os.environ.get("NW_MODEL_MAX_TEXT", "2000"))
MAX_CONCURRENT = int(os.environ.get("NW_MODEL_MAX_CONCURRENT", "4"))


# --------------------------------------------------------------------------- API key
def api_key():
    """The key comes from a systemd credential file (preferred) or the environment. Never logged."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        if cred_dir:
            try:
                with open(os.path.join(cred_dir, "anthropic_api_key"), encoding="utf-8") as fh:
                    key = fh.read().strip()
            except OSError:
                key = ""
    if key.startswith("ANTHROPIC_API_KEY="):
        key = key.split("=", 1)[1].strip()
    return key or None


# --------------------------------------------------------------------------- cost
def price(model: str) -> dict:
    return PRICES.get(model, UNKNOWN_PRICE)


def cost_of(model: str, usage) -> float:
    p = price(model)
    g = lambda name: getattr(usage, name, 0) or 0  # noqa: E731
    return (g("input_tokens") * p["in"] + g("cache_creation_input_tokens") * p["cache_write"]
            + g("cache_read_input_tokens") * p["cache_read"] + g("output_tokens") * p["out"]) / 1e6


def worst_case(model: str, prompt_chars: int, max_tokens: int) -> float:
    """Upper bound for one call: every prompt character a token at the dearest input price, plus
    the full output allowance. Charged in full when a call ends without a usage report."""
    p = price(model)
    return (prompt_chars * max(p["in"], p["cache_write"]) + max_tokens * p["out"]) / 1e6


class SpendLedger:
    def __init__(self, path: str, cap: float):
        self.path, self.cap = path, cap
        self.spent, self.reserved, self.calls = 0.0, 0.0, 0
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.spent, self.calls = float(data.get("spent_usd", 0.0)), int(data.get("calls", 0))
        except (OSError, ValueError, TypeError):
            pass
        log.info("model spend so far: $%.4f of $%.2f (%d calls), ledger %s",
                 self.spent, self.cap, self.calls, path)

    def try_reserve(self, amount: float) -> bool:
        if self.spent + self.reserved + amount > self.cap:
            return False
        self.reserved += amount
        return True

    def settle(self, reserved: float, actual: float):
        self.reserved = max(0.0, self.reserved - reserved)
        self.spent += actual
        self.calls += 1
        self._save()
        log.info("model call cost $%.4f; total $%.4f of $%.2f (%d calls)",
                 actual, self.spent, self.cap, self.calls)

    def _save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"spent_usd": round(self.spent, 6), "calls": self.calls,
                           "cap_usd": self.cap, "updated": int(time.time())}, fh)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.error("could not save the spend ledger (%s); the in-memory total still applies", exc)


def _ledger_path() -> str:
    explicit = os.environ.get("NW_SPEND_FILE")
    if explicit:
        return explicit
    base = os.environ.get("STATE_DIRECTORY") or tempfile.gettempdir()  # systemd StateDirectory=
    return os.path.join(base.split(":")[0], "model_spend.json")


ledger = SpendLedger(_ledger_path(), SPEND_CAP_USD)


# --------------------------------------------------------------------------- rate limits
# The night whose ruleset is being compiled; set by the session, inherited by the compile tasks.
current_night: contextvars.ContextVar = contextvars.ContextVar("nw_night", default=None)


class RateLimiter:
    def __init__(self):
        self.minute, self.hour = deque(), deque()
        self.per_night: dict[str, int] = {}

    def refuse(self, night):
        """None if a call may start now, otherwise the reason it may not."""
        now = time.monotonic()
        while self.minute and now - self.minute[0] >= 60:
            self.minute.popleft()
        while self.hour and now - self.hour[0] >= 3600:
            self.hour.popleft()
        if len(self.minute) >= MAX_PER_MIN:
            return "per-minute model limit"
        if len(self.hour) >= MAX_PER_HOUR:
            return "per-hour model limit"
        if night is not None and self.per_night.get(night, 0) >= MAX_PER_NIGHT:
            return "per-night model limit"
        return None

    def record(self, night):
        now = time.monotonic()
        self.minute.append(now)
        self.hour.append(now)
        if night is not None:
            if len(self.per_night) > 20000:
                self.per_night.clear()
            self.per_night[night] = self.per_night.get(night, 0) + 1


limiter = RateLimiter()


# --------------------------------------------------------------------------- grounding
ENUM_VALUES = {
    "NPSB", "BEFTN", "RTGS", "INTERNAL",
    "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL",
    "18-25", "26-35", "36-45", "46-59", "60+",
    "ONLINE", "POS", "FRAUD", "LEGIT",
    "LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET", "BENEFICIARY_ADD", "TRANSFER",
    "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT",
}
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?![\w.])")
_QUOTED = re.compile(r'"([^"]*)"|“([^”]*)”')


def _walk(cond):
    if "fact" in cond:
        yield cond
        return
    if "not" in cond:
        yield from _walk(cond["not"])
        return
    for child in cond.get("all", cond.get("any", [])):
        yield from _walk(child)


def _has_empty_group(cond) -> bool:
    if "fact" in cond:
        return False
    if "not" in cond:
        return _has_empty_group(cond["not"])
    kids = cond.get("all", cond.get("any", []))
    return not kids or any(_has_empty_group(k) for k in kids)


def ungrounded(rule: dict, text: str, known_facts) -> str | None:
    """Why a model answer cannot be trusted, or None if every leaf is grounded in the text."""
    if _has_empty_group(rule["when"]) and "empty list" not in text.lower():
        return "empty group that the text does not say"
    numbers = {int(n) for n in _NUMBER.findall(text)}
    quoted = {a or b for a, b in _QUOTED.findall(text)}
    for leaf in _walk(rule["when"]):
        fact = leaf["fact"]
        if fact not in known_facts and not fact.startswith("undefined."):
            return f"unknown fact {fact!r}"
        if leaf["op"] == "is_missing":
            continue
        value = leaf["value"]
        if leaf["op"] in ("in", "not_in", "contains_any"):
            if not isinstance(value, list):
                return f"{leaf['op']} needs a list"
            values = value
        else:
            values = [value]
        for v in values:
            if v is None or isinstance(v, bool):
                continue
            if isinstance(v, int):
                if v not in numbers:
                    return f"number {v} is not in the text"
            elif isinstance(v, str):
                if v not in quoted and v not in ENUM_VALUES:
                    return f"value {v!r} is not in the text"
            else:
                return f"value of type {type(v).__name__} is not allowed"
    return None


_DECISION_WORD = {"APPROVE": "approve", "HOLD": "hold", "DECLINE": "decline"}
_REASON_WORDS = {
    "ACCOUNT_TAKEOVER": "account takeover", "MULE_ACTIVITY": "mule activity",
    "SOCIAL_ENGINEERING_SCAM": "social engineering scam", "CARD_TESTING": "card testing",
    "DORMANT_REACTIVATION": "dormant reactivation", "NONE": "no fraud reason",
}


def outcome_in_text(rule: dict, text: str) -> bool:
    """Used only when the parser could not read the outcome: the model's outcome words must be said."""
    low = text.lower().replace("’", "'")
    then = rule["then"]
    if _DECISION_WORD.get(then["decision"], "\0") not in low:
        return False
    if _REASON_WORDS.get(then["reason"], "\0") not in low:
        return False
    if then.get("freeze") and "freeze the account" not in low:
        return False
    stop_said = "don't check any further rules" in low or "do not check any further rules" in low
    return bool(rule["stop"]) == stop_said
