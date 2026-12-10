"""Evaluation of compiled rules (Rule Language §1.1-§1.4)."""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any, Callable

from .util import MISSING

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class CompiledRule:
    id: str
    priority: int
    when: dict
    decision: str
    reason: str
    freeze: bool
    stop: bool


@dataclass
class Ruleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule]  # enabled rules only, in evaluation order

    def facts_read(self) -> list[str]:
        out: list[str] = []
        for r in self.rules:
            for f in collect_facts(r.when):
                if f not in out:
                    out.append(f)
        return out


def collect_facts(cond: dict) -> list[str]:
    if "all" in cond:
        return [f for c in cond["all"] for f in collect_facts(c)]
    if "any" in cond:
        return [f for c in cond["any"] for f in collect_facts(c)]
    if "not" in cond:
        return collect_facts(cond["not"])
    return [cond["fact"]]


def _is_num(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _same_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if _is_num(a) or _is_num(b):
        return _is_num(a) and _is_num(b)
    return type(a) is type(b)


def _eq(a: Any, b: Any) -> bool:
    return _same_type(a, b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op: str, fact: Any, value: Any) -> bool:
    if op == "is_missing":
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    if op == "eq":
        return _eq(fact, value)
    if op == "neq":
        return _same_type(fact, value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_num(fact) and _is_num(value)):
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_eq(fact, v) for v in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(isinstance(v, str) and _norm(v) in f for v in value)
    return False


def eval_cond(cond: dict, lookup: Callable[[str], Any]) -> bool:
    if "all" in cond:
        return all(eval_cond(c, lookup) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, lookup) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], lookup)
    return eval_leaf(cond["op"], lookup(cond["fact"]), cond.get("value"))


@dataclass
class EngineResult:
    decision: str
    reason_codes: list[str]
    matched: list[CompiledRule]


def run_rules(rs: Ruleset, lookup: Callable[[str], Any]) -> EngineResult:
    matched: list[CompiledRule] = []
    for r in rs.rules:
        if eval_cond(r.when, lookup):
            matched.append(r)
            if r.stop:
                break
    if not matched:
        return EngineResult(rs.default_decision, [rs.default_reason], [])
    return EngineResult(*combine(matched), matched)


def combine(matched: list[CompiledRule]) -> tuple[str, list[str]]:
    """How several matched rules become one decision.

    ASSUMPTION (not fully pinned down by the statement we have): the most
    severe decision wins (DECLINE > HOLD > APPROVE), and reason_codes lists
    the reasons of the matched rules in evaluation order, de-duplicated,
    dropping NONE unless nothing else is left. Change this one function if
    the Participant Guidelines say otherwise.
    """
    decision = max((r.decision for r in matched), key=SEVERITY.__getitem__)
    reasons: list[str] = []
    for r in matched:
        if r.reason != "NONE" and r.reason not in reasons:
            reasons.append(r.reason)
    return decision, reasons or ["NONE"]


def validate_condition(cond: Any, depth: int = 0) -> None:
    """Raise ValueError if a compiled condition is not well-formed."""
    if depth > 12 or not isinstance(cond, dict):
        raise ValueError("bad condition")
    if "all" in cond or "any" in cond:
        key = "all" if "all" in cond else "any"
        if len(cond) != 1 or not isinstance(cond[key], list):
            raise ValueError("bad group")
        for c in cond[key]:
            validate_condition(c, depth + 1)
        return
    if "not" in cond:
        if len(cond) != 1:
            raise ValueError("bad not")
        validate_condition(cond["not"], depth + 1)
        return
    if not isinstance(cond.get("fact"), str) or cond.get("op") not in OPS:
        raise ValueError(f"bad leaf: {cond}")
    if cond["op"] in ("in", "not_in", "contains_any") and not isinstance(cond.get("value"), list):
        raise ValueError(f"list op needs list: {cond}")
