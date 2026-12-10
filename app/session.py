"""One simulated night: sequencing, ledger, decision pipeline.

Concurrency model: a single asyncio event loop owns all state. Processing an
event never awaits except while compiling a ruleset, and events of one night
are processed strictly one at a time under `self.lock`, so balances cannot race.
"""
import asyncio
import json
import logging
import time
from collections import defaultdict

from .compiler import CompilationFailed, compiler
from .keywords import MONEY, MONEY_IN
from .rules import DHAKA, REPORTABLE, FactResolver, MISSING, eval_cond, facts_read, parse_ts
from .validation import validate_accounts

log = logging.getLogger("session")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def err(status: int, code: str):
    return status, {"error": code}


def canonical(ev: dict) -> str:
    # received_at is per-delivery network metadata; everything else must match.
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"},
                      sort_keys=True, ensure_ascii=False)


class Session:
    def __init__(self, start_event: dict):
        cfg = start_event["config"]
        self.id = start_event["session_id"]
        self.gap_s = cfg["gap_timeout_ms"] / 1000.0
        self.hold_cap = cfg["hold_capacity_per_hour"]
        self.accounts = {a["account_id"]: {"balance": a["balance"], "customer": a["customer_id"]}
                         for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}           # seq -> open/closed hold
        self.hold_used = defaultdict(int)          # (date, hour) -> holds taken
        self.history: list[dict] = []              # [{"e": event, "t": datetime}] in seq order
        self.by_seq: dict[int, dict] = {}          # processed events by seq
        self.fraud_payees: set[str] = set()
        self.ruleset = {"default": cfg["rules"].get("default"), "rules": []}
        # sequencing
        self.next_seq = 1
        self.pending: dict[int, tuple] = {}        # seq -> (key, event, future)
        self.done: dict[int, tuple] = {}           # seq -> (key, status, body)
        self.given_up: set[int] = set()
        self.lock = asyncio.Lock()
        self.gap_task = None
        self.gap_seq = None
        self.last_activity = time.monotonic()

    # ------------------------------------------------------------ ledger view
    def balance_of(self, account_id: str) -> int:
        return self.accounts[account_id]["balance"]

    # ------------------------------------------------------------ sequencing
    async def submit(self, ev: dict):
        self.last_activity = time.monotonic()
        validate_accounts(ev, self.accounts)       # may raise Invalid (400, takes no turn)
        key, seq = canonical(ev), ev["seq"]

        if seq in self.done:
            k, status, body = self.done[seq]
            return (status, body) if k == key else err(409, "PAYLOAD_MISMATCH")
        if seq in self.pending:
            k, _, fut = self.pending[seq]
            if k != key:
                return err(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(fut)
        if seq in self.given_up or seq < self.next_seq:
            return err(409, "STALE_SEQ")

        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (key, ev, fut)
        asyncio.create_task(self.drain())          # detached: survives client disconnects
        return await asyncio.shield(fut)

    async def drain(self):
        async with self.lock:
            while self.next_seq in self.pending:
                seq = self.next_seq
                key, ev, fut = self.pending[seq]
                try:
                    status, body = await self.process(ev)
                except Exception:  # noqa: BLE001 - never leave a request hanging
                    log.exception("processing %s seq %s failed", self.id, seq)
                    status, body = err(500, "INTERNAL")
                self.done[seq] = (key, status, body)
                del self.pending[seq]
                if not fut.done():
                    fut.set_result((status, body))
                self.next_seq += 1
            self._schedule_gap()

    def _schedule_gap(self):
        if not self.pending:
            if self.gap_task:
                self.gap_task.cancel()
            self.gap_task = self.gap_seq = None
            return
        if self.gap_seq != self.next_seq:          # a new hole: start its clock now
            if self.gap_task:
                self.gap_task.cancel()
            self.gap_seq = self.next_seq
            self.gap_task = asyncio.create_task(self._give_up_after(self.next_seq))

    async def _give_up_after(self, missing: int):
        await asyncio.sleep(self.gap_s)
        async with self.lock:
            if self.next_seq != missing or missing in self.pending or not self.pending:
                return
            log.info("%s: giving up on seq %s", self.id, missing)
            self.given_up.add(missing)
            self.next_seq += 1
            self.gap_task = self.gap_seq = None
        await self.drain()

    # ------------------------------------------------------------ processing
    async def process(self, ev: dict):
        typ, t = ev["type"], parse_ts(ev["ts"])
        status, body = 200, dict(ACK)

        if typ == "SESSION_START":
            status, body = await self._load_rules(ev["config"]["rules"], keep_previous=False)
        elif typ == "RULES_UPDATE":
            status, body = await self._load_rules(ev["rules"], keep_previous=True)
        elif typ == "ANALYST_VERDICT":
            self._verdict(ev)
        elif typ in MONEY:
            body = self._money(ev, t)

        self.history.append({"e": ev, "t": t})
        self.by_seq[ev["seq"]] = ev
        return status, body

    async def _load_rules(self, ruleset: dict, keep_previous: bool):
        try:
            self.ruleset = await compiler.compile_ruleset(ruleset)
            return 200, dict(ACK)
        except CompilationFailed:
            if not keep_previous:  # failed SESSION_START: no rules, default only
                self.ruleset = {"default": ruleset["default"], "rules": []}
            return err(422, "COMPILATION_FAILED")

    def _verdict(self, ev: dict):
        ref = ev["ref_seq"]
        target = self.by_seq.get(ref)
        if target is None or ref >= ev["seq"]:
            return  # never processed / given up / in the future: no effect
        hold = self.holds.get(ref)
        if hold and hold["open"]:
            hold["open"] = False
            if ev["verdict"] == "FRAUD":
                self.accounts[hold["account"]]["balance"] += hold["amount"]       # released
            elif hold["to"]:
                self.accounts[hold["to"]]["balance"] += hold["amount"]            # captured + credit
        if ev["verdict"] == "FRAUD" and target["type"] == "TRANSFER":
            self.fraud_payees.add(target["counterparty"]["account_id"])

    def _money(self, ev: dict, t):
        aid, amount, typ = ev["account_id"], ev["amount"], ev["type"]
        acct = self.accounts[aid]

        def resp(decision, reasons, matched=(), actions=(), facts=None, why=""):
            return {"decision": decision, "reason_codes": list(reasons),
                    "matched_rules": list(matched), "actions": list(actions),
                    "balance_after": acct["balance"], "facts": facts or {},
                    "explanation": why}

        # 1. money in
        if typ in MONEY_IN:
            acct["balance"] += amount
            return resp("APPROVE", ["NONE"], why=f"Incoming {typ} of {amount} credited.")
        # 2. frozen
        if aid in self.frozen:
            return resp("DECLINE", ["ACCOUNT_FROZEN"], why=f"Account {aid} is frozen.")
        # 3. funds
        if acct["balance"] < amount:
            return resp("DECLINE", ["INSUFFICIENT_FUNDS"],
                        why=f"Available balance {acct['balance']} is less than {amount}.")

        # 4. rule engine
        resolver = FactResolver(ev, t, self)
        enabled = [r for r in self.ruleset["rules"] if r["enabled"]]
        matched = []
        for rule in enabled:
            if eval_cond(rule["when"], resolver):
                matched.append(rule)
                if rule["stop"]:
                    break
        if matched:
            decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
            reasons = []
            for r in matched:
                rc = r["then"]["reason"]
                if rc != "NONE" and rc not in reasons:
                    reasons.append(rc)
            reasons = reasons or ["NONE"]
        else:
            default = self.ruleset["default"]
            decision, reasons = default["decision"], [default["reason"]]

        read = set()
        for r in enabled:
            facts_read(r["when"], read)
        facts = {}
        for name in sorted(read & REPORTABLE):
            v = resolver.get(name)
            facts[name] = None if v is MISSING else v

        # 5. hold capacity (by the Dhaka hour the event happened in)
        if decision == "HOLD":
            local = t.astimezone(DHAKA)
            slot = (local.date().isoformat(), local.hour)
            if self.hold_used[slot] >= self.hold_cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[slot] += 1

        # 6. freeze
        actions = []
        if decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze")
                                         for r in matched):
            actions = [{"type": "FREEZE", "account_id": aid}]
            self.frozen.add(aid)

        # 7. apply money
        internal_to = (ev["counterparty"]["account_id"]
                       if typ == "TRANSFER" and ev["rail"] == "INTERNAL" else None)
        if decision == "APPROVE":
            acct["balance"] -= amount
            if internal_to:
                self.accounts[internal_to]["balance"] += amount
        elif decision == "HOLD":
            acct["balance"] -= amount
            self.holds[ev["seq"]] = {"account": aid, "amount": amount, "to": internal_to, "open": True}

        ids = [r["id"] for r in matched]
        why = (f"{decision}: matched {', '.join(ids)}." if ids
               else f"{decision}: no rule matched, ruleset default applied.")
        if reasons == ["HOLD_CAPACITY_EXCEEDED"]:
            why += " Rules said HOLD but this hour's analyst capacity was used up."
        if actions:
            why += f" Account {aid} frozen."
        return resp(decision, reasons, ids, actions, facts, why)
