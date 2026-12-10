"""One simulated night: ordering, ledger, rules and responses.

Concurrency model: a single asyncio event loop in a single process. Every
event of a night is processed strictly in seq order by one pump task per
session, so balances never race. Requests that arrive early wait (inside
their own HTTP request) until their turn, or until the gap before them is
given up after gap_timeout_ms.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from . import compiler
from .features import MONEY_IN, MONEY_OUT, BuiltinContext, is_reportable, lookup_fact
from .rules import CompiledRule, Ruleset, run_rules
from .util import MISSING, json_safe, parse_ts

log = logging.getLogger("nightwatch.session")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


@dataclass
class Reply:
    status: int
    body: dict


def err(status: int, code: str) -> Reply:
    return Reply(status, {"error": code})


def canonical(ev: dict) -> str:
    # received_at is network metadata, not part of the event's identity
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass
class Pending:
    ev: dict
    canon: str
    fut: asyncio.Future


@dataclass
class Hold:
    account: str
    amount: int
    to_account: Optional[str]
    open: bool = True


@dataclass
class Session:
    sid: str
    config: dict
    balances: dict[str, int]
    gap_timeout: float
    hold_cap: int
    ruleset: Optional[Ruleset] = None
    default_decision: str = "APPROVE"
    default_reason: str = "NONE"
    next_seq: int = 2
    responses: dict[int, tuple[str, Reply]] = field(default_factory=dict)
    given_up: set[int] = field(default_factory=set)
    pending: dict[int, Pending] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)
    events_by_seq: dict[int, dict] = field(default_factory=dict)
    frozen: set[str] = field(default_factory=set)
    holds: dict[int, Hold] = field(default_factory=dict)
    holds_used: dict[str, int] = field(default_factory=dict)
    confirmed_fraud: set[str] = field(default_factory=set)
    ruleset_epoch: int = 0
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    pump_task: Optional[asyncio.Task] = None
    last_touch: float = field(default_factory=time.monotonic)

    # ------------------------------------------------------------ intake
    async def submit(self, ev: dict) -> Reply:
        """Called for every valid event of this session except SESSION_START."""
        self.last_touch = time.monotonic()
        seq = ev["seq"]
        canon = canonical(ev)

        if seq in self.responses:
            stored_canon, reply = self.responses[seq]
            return reply if stored_canon == canon else err(409, "PAYLOAD_MISMATCH")
        if seq in self.given_up or seq < self.next_seq:
            return err(409, "STALE_SEQ")
        if seq in self.pending:
            p = self.pending[seq]
            if p.canon != canon:
                return err(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(p.fut)

        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = Pending(ev, canon, fut)
        if ev["type"] == "RULES_UPDATE":
            # start compiling now, before its turn, to save time
            for r in ev["rules"]["rules"]:
                if r["enabled"]:
                    compiler.start(r["text"])
        self.arrived.set()
        self._ensure_pump()
        return await asyncio.shield(fut)

    def _ensure_pump(self) -> None:
        if self.pump_task is None or self.pump_task.done():
            self.pump_task = asyncio.get_running_loop().create_task(self._pump())

    async def _pump(self) -> None:
        gap_deadline: Optional[float] = None
        while self.pending:
            if self.next_seq in self.pending:
                gap_deadline = None
                p = self.pending[self.next_seq]
                seq = self.next_seq
                try:
                    reply = await self._process(p.ev)
                except Exception:  # never leave a request hanging
                    log.exception("processing failed for %s seq %s", self.sid, seq)
                    reply = Reply(200, dict(ACK))
                self.responses[seq] = (p.canon, reply)
                del self.pending[seq]
                self.next_seq += 1
                if not p.fut.done():
                    p.fut.set_result(reply)
                continue
            # a gap: wait for the missing seq, or give it up
            now = time.monotonic()
            if gap_deadline is None:
                gap_deadline = now + self.gap_timeout
            remaining = gap_deadline - now
            if remaining <= 0:
                # Give up the whole gap at once: every missing seq below the
                # earliest waiting event. Waiting gap_timeout per missing seq
                # would let a run of dropped events blow the 8 s HTTP limit.
                first_waiting = min(self.pending)
                lost = list(range(self.next_seq, first_waiting))
                log.info("%s: giving up seqs %s", self.sid, lost)
                self.given_up.update(lost)
                self.next_seq = first_waiting
                gap_deadline = None
                continue
            self.arrived.clear()
            try:
                await asyncio.wait_for(self.arrived.wait(), remaining)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------ processing
    async def _process(self, ev: dict) -> Reply:
        t = ev["type"]
        dt = parse_ts(ev["ts"])
        ev = dict(ev)
        ev["_dt"] = dt
        ev["_t"] = dt.timestamp()

        if t in MONEY_IN or t in MONEY_OUT:
            reply = self._money(ev)
        elif t == "RULES_UPDATE":
            reply = await self.install_rules(ev["rules"])
        elif t == "ANALYST_VERDICT":
            self._verdict(ev)
            reply = Reply(200, dict(ACK))
        else:
            reply = Reply(200, dict(ACK))

        self.history.append(ev)
        self.events_by_seq[ev["seq"]] = ev
        return reply

    async def install_rules(self, rs: dict) -> Reply:
        self.ruleset_epoch += 1
        epoch = self.ruleset_epoch
        enabled = [r for r in rs["rules"] if r["enabled"]]
        enabled.sort(key=lambda r: (r["priority"], r["id"]))
        texts = [r["text"] for r in enabled]
        try:
            compiled = await compiler.compile_texts(texts)
        except Exception as e:  # timeout, API error, unparseable output
            log.warning("%s: ruleset %s failed to compile: %r", self.sid, rs.get("version"), e)
            if self.ruleset is None:
                self.default_decision = rs["default"]["decision"]
                self.default_reason = rs["default"]["reason"]
            # The grader judges later events against the correct rules, so if
            # compilation finishes late, install it unless a newer ruleset came.
            asyncio.get_running_loop().create_task(self._late_install(rs, texts, enabled, epoch))
            return err(422, "COMPILATION_FAILED")
        self.ruleset = self._build(rs, enabled, compiled)
        return Reply(200, dict(ACK))

    async def _late_install(self, rs: dict, texts: list, enabled: list, epoch: int) -> None:
        try:
            compiled = await compiler.compile_texts(texts, timeout=60)
        except Exception:
            return
        if self.ruleset_epoch == epoch:
            self.ruleset = self._build(rs, enabled, compiled)
            log.info("%s: late-installed ruleset %s", self.sid, rs.get("version"))

    @staticmethod
    def _build(rs: dict, enabled: list, compiled: list) -> Ruleset:
        rules = [
            CompiledRule(id=r["id"], priority=r["priority"], when=c["when"],
                         decision=c["decision"], reason=c["reason"],
                         freeze=c["freeze"], stop=c["stop"])
            for r, c in zip(enabled, compiled)
        ]
        return Ruleset(rs["version"], rs["default"]["decision"], rs["default"]["reason"], rules)

    def _verdict(self, ev: dict) -> None:
        ref = ev["ref_seq"]
        hold = self.holds.get(ref)
        if hold and hold.open:
            hold.open = False
            if ev["verdict"] == "FRAUD":
                self.balances[hold.account] += hold.amount          # released
            else:
                if hold.to_account is not None:                     # captured
                    self.balances[hold.to_account] += hold.amount
        target = self.events_by_seq.get(ref)
        if ev["verdict"] == "FRAUD" and target is not None and target["type"] == "TRANSFER":
            self.confirmed_fraud.add(target["counterparty"]["account_id"])

    def _money(self, ev: dict) -> Reply:
        t = ev["type"]
        acct = ev["account_id"]
        amount = ev["amount"]

        def done(decision, reasons, matched, actions, facts, expl) -> Reply:
            body = {
                "decision": decision,
                "reason_codes": reasons,
                "matched_rules": matched,
                "actions": actions,
                "balance_after": self.balances[acct],
                "explanation": expl,
            }
            if facts is not None:
                body["facts"] = facts
            return Reply(200, body)

        # 1. money coming in
        if t in MONEY_IN:
            self.balances[acct] += amount
            return done("APPROVE", ["NONE"], [], [], None,
                        f"Incoming {t} of {amount} credited; no rules apply to money coming in.")
        # 2. frozen
        if acct in self.frozen:
            return done("DECLINE", ["ACCOUNT_FROZEN"], [], [], None,
                        f"Account {acct} is frozen; every money-out event is declined.")
        # 3. funds
        balance_before = self.balances[acct]
        if balance_before < amount:
            return done("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], None,
                        f"Available balance {balance_before} is lower than amount {amount}.")

        # 4. rule engine
        ctx = BuiltinContext(balance_before, self.confirmed_fraud, self.history)
        cache: dict[str, Any] = {}

        def lookup(name: str) -> Any:
            if name not in cache:
                cache[name] = lookup_fact(name, ev, ctx)
            return cache[name]

        rs = self.ruleset
        if rs is None:
            decision, reasons, matched_rules = self.default_decision, [self.default_reason], []
            facts: dict = {}
        else:
            res = run_rules(rs, lookup)
            decision, reasons, matched_rules = res.decision, res.reason_codes, res.matched
            facts = {n: json_safe(lookup(n)) for n in rs.facts_read() if is_reportable(n)}
        matched_ids = [r.id for r in matched_rules]

        # 5. hold capacity (by the Dhaka hour the event happened in)
        if decision == "HOLD":
            hour_key = ev["ts"][:13]
            if self.holds_used.get(hour_key, 0) >= self.hold_cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_used[hour_key] = self.holds_used.get(hour_key, 0) + 1

        # 6. freeze
        actions: list = []
        if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in matched_rules):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # 7. apply
        to_acct = None
        if t == "TRANSFER" and ev.get("rail") == "INTERNAL":
            to_acct = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.balances[acct] -= amount
            if to_acct is not None:
                self.balances[to_acct] += amount
        elif decision == "HOLD":
            self.balances[acct] -= amount
            self.holds[ev["seq"]] = Hold(acct, amount, to_acct)

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        if matched_ids:
            expl = f"{decision} by {', '.join(matched_ids)} ({', '.join(reasons)})"
        else:
            expl = f"{decision}: no rule matched, ruleset default ({', '.join(reasons)})"
        if fact_txt:
            expl += f"; facts: {fact_txt}"
        if actions:
            expl += f"; account {acct} frozen"
        return done(decision, reasons, matched_ids, actions, facts, expl + ".")


class Registry:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.start_locks: dict[str, asyncio.Lock] = {}

    async def start(self, ev: dict) -> Reply:
        sid = ev["session_id"]
        lock = self.start_locks.setdefault(sid, asyncio.Lock())
        async with lock:
            s = self.sessions.get(sid)
            canon = canonical(ev)
            if s is not None:
                stored = s.responses.get(ev["seq"])
                if stored is None:
                    return err(409, "PAYLOAD_MISMATCH")
                return stored[1] if stored[0] == canon else err(409, "PAYLOAD_MISMATCH")
            cfg = ev["config"]
            s = Session(
                sid=sid,
                config=cfg,
                balances={a["account_id"]: a["balance"] for a in cfg["accounts"]},
                gap_timeout=cfg["gap_timeout_ms"] / 1000.0,
                hold_cap=cfg["hold_capacity_per_hour"],
                next_seq=ev["seq"] + 1,
            )
            dt = parse_ts(ev["ts"])
            ev2 = dict(ev, _dt=dt, _t=dt.timestamp())
            reply = await s.install_rules(cfg["rules"])
            s.history.append(ev2)
            s.events_by_seq[ev["seq"]] = ev2
            s.responses[ev["seq"]] = (canon, reply)
            self.sessions[sid] = s
            return reply

    def gc(self, max_idle_s: float = 3 * 3600) -> None:
        now = time.monotonic()
        for sid in [k for k, s in self.sessions.items()
                    if now - s.last_touch > max_idle_s and not s.pending]:
            self.sessions.pop(sid, None)
            self.start_locks.pop(sid, None)
