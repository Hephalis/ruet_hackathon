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
MAX_PER_MIN = int(os.environ.get("NW_MODEL_MAX_PER_MIN", "10"))
MAX_PER_HOUR = int(os.environ.get("NW_MODEL_MAX_PER_HOUR", "60"))
MAX_PER_CLIENT_HOUR = int(os.environ.get("NW_MODEL_MAX_PER_CLIENT_HOUR", "20"))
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
    return (prompt_chars / 2 * max(p["in"], p["cache_write"]) + max_tokens * p["out"]) / 1e6


class SpendLedger:
    def __init__(self, path: str, cap: float):
        self.path, self.cap = path, cap
        self.spent, self.reserved, self.calls = 0.0, 0.0, 0
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.spent, self.calls = float(data.get("spent_usd", 0.0)), int(data.get("calls", 0))
            if not 0.0 <= self.spent < float("inf"):
                raise ValueError(f"bad spent_usd {self.spent!r}")
        except FileNotFoundError:
            pass  # first start
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # A ledger that exists but cannot be read must not reset the total to zero: no calls.
            self.spent = cap
            log.error("spend ledger %s is unreadable (%s); model calls stay off until it is fixed", path, exc)
        log.info("model spend so far: $%.4f of $%.2f (%d calls), ledger %s",
                 self.spent, self.cap, self.calls, path)

    def try_reserve(self, amount: float) -> bool:
        if self.spent + self.reserved + amount > self.cap:
            return False
        self.reserved += amount
        # Write-ahead: the reservation is on disk before the call starts, so a call cut off by a
        # crash or kill still counts in full after the restart. No call if it cannot be written.
        if not self._save():
            self.reserved = max(0.0, self.reserved - amount)
            return False
        return True

    def settle(self, reserved: float, actual: float):
        self.reserved = max(0.0, self.reserved - reserved)
        self.spent += actual
        self.calls += 1
        self._save()
        log.info("model call cost $%.4f; total $%.4f of $%.2f (%d calls)",
                 actual, self.spent, self.cap, self.calls)

    def _save(self) -> bool:
        """Persist spent + reserved (calls in flight count as spent until they are settled)."""
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"spent_usd": round(self.spent + self.reserved, 6), "calls": self.calls,
                           "cap_usd": self.cap, "updated": int(time.time())}, fh)
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            log.error("could not save the spend ledger (%s); the in-memory total still applies", exc)
            return False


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
# The client address of the HTTP request that triggered the compile (Caddy's X-Forwarded-For).
current_client: contextvars.ContextVar = contextvars.ContextVar("nw_client", default=None)


class RateLimiter:
    def __init__(self):
        self.minute, self.hour = deque(), deque()
        self.per_night: dict[str, int] = {}
        self.per_client: dict[str, deque] = {}

    def refuse(self, night, client=None):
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
        if client is not None:
            q = self.per_client.get(client)
            while q and now - q[0] >= 3600:
                q.popleft()
            if q is not None and len(q) >= MAX_PER_CLIENT_HOUR:
                return "per-client model limit"
        return None

    def record(self, night, client=None):
        now = time.monotonic()
        self.minute.append(now)
        self.hour.append(now)
        if client is not None:
            if len(self.per_client) > 20000:
                self.per_client.clear()
            self.per_client.setdefault(client, deque()).append(now)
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
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?!\w|\.\d)")  # a full stop after a number ends the sentence
_ENUM_WORD = re.compile(r"(?<![\w\"])(NPSB|BEFTN|RTGS|POS|ONLINE|FRAUD|LEGIT)(?![\w\"])")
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
    text = text.replace("\u2212", "-")  # a typographic minus sign is still a minus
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
    return _unused_in_answer(rule, numbers, quoted, text)


# Numbers that are part of a feature's own definition, so a correct answer does not repeat them.
FEATURE_CONSTANTS = {"f.dev_big_60m": {10000}, "f.small_card_10m": {100}}


def _unused_in_answer(rule: dict, numbers: set, quoted: set, text: str):
    """The other direction: every number and quoted value the text says must be used by the answer,
    so a model that drops a clause is not trusted."""
    facts, ints, strs = [], set(), set()
    for leaf in _walk(rule["when"]):
        facts.append(leaf["fact"])
        values = leaf.get("value")
        for v in (values if isinstance(values, list) else [values]):
            if isinstance(v, int) and not isinstance(v, bool):
                ints.add(v)
            elif isinstance(v, str):
                strs.add(v)
    if any(f.startswith("undefined.") for f in facts):
        return None  # a phrase the table does not define keeps its numbers; that leaf reads as missing anyway
    constants = set().union(*(FEATURE_CONSTANTS.get(f, set()) for f in facts)) if facts else set()
    for n in numbers:
        digits = str(abs(n))
        if n in ints or n in constants or any(digits in s for s in strs):
            continue
        if any(re.search(rf"(?<!\d){digits}(?!\d)", f) for f in facts):
            continue  # a window in the keyword name, e.g. "10 minutes" -> f.out_count_10m
        return f"number {n} from the text is not used"
    for q in quoted:
        if q not in strs:
            return f"quoted value {q!r} from the text is not used"
    for word in _ENUM_WORD.findall(text):  # rails, entry modes, verdicts written as they are ("by RTGS")
        if word in ENUM_VALUES and word not in strs and word not in quoted:
            return f"value {word!r} from the text is not used"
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
