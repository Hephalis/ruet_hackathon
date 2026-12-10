"""English rule text -> compiled rule (Rule Language §1.1, §1.7).

The desk's wording is free, so this uses Claude to link phrases to keywords.
Every rule text is compiled once and cached (the same text always means the
same rule). Rules of one ruleset are compiled in parallel to stay inside the
8-second budget.

Offline/testing: set NW_RULE_CACHE=path/to/cache.json, a JSON object mapping
rule text -> {"when":..., "then":..., "stop":...}. Texts found there never call the API.
"""
import asyncio
import json
import logging
import os

from .keywords import FEATURES
from .parser import ParseError, parse_rule
from .rules import check_compiled

log = logging.getLogger("compiler")

MODEL = os.environ.get("NW_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("NW_EFFORT", "low")
BUDGET_S = float(os.environ.get("NW_COMPILE_BUDGET_S", "7.0"))


class CompilationFailed(Exception):
    pass


# --------------------------------------------------------------------------- prompt
_KEY_WORDS = {
    "account_id": "same account", "customer.id": "same customer",
    "card_id": "same card", "device_id": "same device",
    "counterparty.account_id": "same payee account",
}
_AGG_WORDS = {
    "count": "number of", "distinct": "number of different values of event.{field} among",
    "sum": "sum of event.{field} over", "max": "largest event.{field} among",
    "latest": "event.{field} of the latest earlier", "mins_since": "whole minutes since the latest earlier",
}


def _feature_lines():
    lines = []
    for name, s in sorted(FEATURES.items()):
        what = _AGG_WORDS[s["agg"]].format(field=s["field"])
        types = "/".join(sorted(s["types"]))
        win = f"in the {s['window']} minutes before this event" if s["window"] else "no window"
        cur = "current event ALSO counts" if s["include_current"] else "current event does not count"
        filt = ""
        if name.startswith(("f.failed", "f.dev_fail", "f.mins_since_fail")):
            filt = " where login failed (success=false)"
        elif name == "f.mins_since_login":
            filt = " where login succeeded"
        elif name == "f.dev_big_60m":
            filt = " where amount >= 10000"
        elif name == "f.small_card_10m":
            filt = " where amount <= 100"
        elif name == "f.out_new_sum_90m":
            filt = " where the payee was new (first_seen null)"
        if s["agg"] in ("latest", "mins_since"):
            cur = ""
        lines.append(f"- {name}: {what} {types} of the {_KEY_WORDS[s['key']]}{filt}, {win}"
                     + (f"; {cur}" if cur and s["window"] else ""))
    return "\n".join(lines)


SYSTEM_PROMPT = f"""You compile one fraud rule, spoken in English by a bank's risk desk, into an exact JSON rule.

OUTPUT: only one JSON object, no prose, no code fences:
{{"when": <condition>, "then": {{"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false}}, "stop": true|false}}
condition = {{"fact": <keyword>, "op": <op>, "value": <json value>}} | {{"all": [condition,...]}} | {{"any": [condition,...]}} | {{"not": condition}}
ops: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing (value ignored; use null)
reasons: ACCOUNT_TAKEOVER ("account takeover"), MULE_ACTIVITY ("mule activity"), SOCIAL_ENGINEERING_SCAM ("social engineering scam"), CARD_TESTING ("card testing"), DORMANT_REACTIVATION ("dormant reactivation"), NONE ("no fraud reason")
freeze: true only when the text says "freeze the account". stop: true for "don't check any further rules", false for "keep checking the rest".

HOW THE DESK SPEAKS (always true):
- Numbers are exact digits; copy them exactly (including negatives). Never round.
- Boundaries: "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt; "less than X" = lt.
- "is not equal to"/"is something other than" = neq. "it is not the case that ..." = not over that whole group. "is missing or null" = is_missing.
- "is one of" = in, "is none of" = not_in (also for one element; keep the list order). "contains any of these, ignoring case: ..." = contains_any.
- An empty list or group is said explicitly: "one of an empty list of values, which is never true" -> in with []; "all of an empty list of conditions are met, which is always true" -> {{"all": []}}; an empty any -> {{"any": []}}.
- Quoted text values ("Cash", "GROCERY") are copied exactly, case and spacing kept.
- Enum values may be said in plain words; map to the exact value: rails NPSB, BEFTN, RTGS, INTERNAL; segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL; age bands "18-25","26-35","36-45","46-59","60+"; entry modes ONLINE, POS; verdicts FRAUD, LEGIT; event types (keyword event.type) LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT.
- Types: booleans true/false, null is null. If the text names a different type ("the number 1", "the string \\"7000\\""), use exactly that JSON type even if it can never match.
- Grouping is always explicit ("both ... and", "either ... or", "all of these", "any one of these", "three things: ..."). Mirror it exactly with all/any; do not flatten or reorder in ways that change meaning.
- "it's a transfer to a payee they have never paid before" = counterparty.is_new eq true (do not add an event.type condition unless the text separately says what kind of event it is).
- Outgoing payments are always said with their four kinds (transfers, MFS cash-outs, card payments or bill payments).
- Every part of the condition is said and nothing else. Never add conditions that are not said.
- If the text mentions something no keyword below defines (a risk score, a window the table lacks, a field that is not listed), still emit a leaf for it with an invented fact name starting with "undefined." (e.g. "undefined.risk_score") so it reads as missing. Never substitute a near-match keyword with a different window, key, or filter.

KEYWORDS (use exactly one per phrase):
Event fields of the current event: {", ".join(sorted(["event.type","event.amount","event.account_id","event.customer.id","event.customer.segment","event.customer.age_band","event.customer.account_age_days","event.customer.last_active_days","event.customer.avg_monthly_out","event.customer.home_geo","event.geo","event.device_id","event.rail","event.memo","event.counterparty.account_id","event.counterparty.bank","event.counterparty.name","event.counterparty.first_seen","event.agent_id","event.card_id","event.merchant.id","event.merchant.category","event.merchant.country","event.entry_mode","event.biller_category","event.source","event.source_country","event.success","event.old_device_id","event.new_device_id","event.method","event.beneficiary.account_id","event.beneficiary.bank","event.beneficiary.name","event.ref_seq","event.verdict"]))}
  (account_age_days = days since account opened; last_active_days = days since last active before tonight; avg_monthly_out = average monthly outgoing Taka; home_geo = usual city; geo = where this event was made; memo = free text the customer wrote)
Built-in facts:
- account.balance: what the customer could still spend from the account just before this event
- txn.hour: hour on a Dhaka clock when the event happened, 0-23
- txn.geo_is_home: whether the event's place is exactly the customer's usual city (boolean)
- txn.amount_pct_of_monthly_avg: amount as a whole percentage of the customer's average monthly outgoing amount
- counterparty.is_new: whether this is a transfer to a payee this customer has never paid before (boolean)
- counterparty.first_seen_days: how many days ago (Dhaka calendar) the customer first paid this payee
- counterparty.confirmed_fraud: whether analysts have confirmed this payee as a fraudster (boolean)
- counterparty.mins_since_beneficiary_add: full minutes since this customer last added this payee as a beneficiary
Features (computed from tonight's history; "both ends of the window included"):
{_feature_lines()}

EXAMPLE
Text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
Output: {{"when": {{"all": [{{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, {{"fact": "counterparty.is_new", "op": "eq", "value": true}}, {{"any": [{{"fact": "event.amount", "op": "gte", "value": 50000}}, {{"fact": "f.out_count_10m", "op": "gte", "value": 1}}]}}]}}, "then": {{"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true}}, "stop": true}}
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {{"when": {{"all": [{{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}}, {{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}]}}, "then": {{"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false}}, "stop": false}}
"""


# --------------------------------------------------------------------------- compiler
class RuleCompiler:
    def __init__(self):
        self.cache: dict[str, dict] = {}
        self._inflight: dict[str, asyncio.Future] = {}
        self._client = None
        path = os.environ.get("NW_RULE_CACHE")
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                self.cache.update(json.load(fh))
            log.info("loaded %d precompiled rules", len(self.cache))

    def _get_client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic(timeout=BUDGET_S - 0.5, max_retries=0)
        return self._client

    async def _call_model(self, text: str) -> dict:
        client = self._get_client()
        resp = await client.beta.messages.create(
            model=MODEL,
            max_tokens=8000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": EFFORT},
            system=[{"type": "text", "text": SYSTEM_PROMPT,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}"}],
        )
        if resp.stop_reason == "refusal":
            raise CompilationFailed("model refused")
        raw = "".join(b.text for b in resp.content if b.type == "text").strip()
        raw = raw[raw.find("{"): raw.rfind("}") + 1]
        rule = json.loads(raw)
        check_compiled(rule)
        return rule

    @staticmethod
    def _have_api_key() -> bool:
        return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))

    async def compile_text(self, text: str) -> dict:
        if text in self.cache:
            return self.cache[text]
        # 1. deterministic parser (no network, milliseconds)
        parsed = None
        try:
            parsed, uncertain = parse_rule(text)
            check_compiled(parsed)
            if not uncertain or not self._have_api_key():
                if uncertain:
                    log.warning("parser unsure, no API key; using parser result for: %s", text[:80])
                self.cache[text] = parsed
                return parsed
        except (ParseError, ValueError, KeyError) as exc:
            log.warning("parser failed (%s) for: %s", exc, text[:80])
            if not self._have_api_key():
                raise CompilationFailed(str(exc)) from exc
        # 2. Claude fallback, only when a key is configured
        try:
            return await self._compile_with_model(text)
        except CompilationFailed:
            if parsed is not None:
                self.cache[text] = parsed
                return parsed
            raise

    async def _compile_with_model(self, text: str) -> dict:
        if text in self._inflight:
            return await asyncio.shield(self._inflight[text])
        fut = asyncio.get_running_loop().create_future()
        self._inflight[text] = fut
        try:
            rule = await self._call_model(text)
            self.cache[text] = rule
            fut.set_result(rule)
            return rule
        except Exception as exc:  # noqa: BLE001
            fut.set_exception(CompilationFailed(str(exc)))
            fut.exception()  # mark retrieved
            raise CompilationFailed(str(exc)) from exc
        finally:
            self._inflight.pop(text, None)

    async def compile_ruleset(self, ruleset: dict) -> dict:
        """Returns {"default":..., "rules":[compiled, sorted by (priority, id)]}."""
        rules = ruleset.get("rules") or []
        try:
            compiled = await asyncio.wait_for(
                asyncio.gather(*(self.compile_text(r["text"]) for r in rules)), BUDGET_S)
        except Exception as exc:  # noqa: BLE001
            log.warning("ruleset %s failed to compile: %s", ruleset.get("version"), exc)
            raise CompilationFailed(str(exc)) from exc
        out = []
        for src, body in zip(rules, compiled):
            out.append({"id": src["id"], "priority": src["priority"],
                        "enabled": src["enabled"], **body})
        out.sort(key=lambda r: (r["priority"], r["id"]))  # str sort = codepoint order
        return {"version": ruleset.get("version"), "default": ruleset["default"], "rules": out}


compiler = RuleCompiler()
