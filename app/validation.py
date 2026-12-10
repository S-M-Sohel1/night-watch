"""Request validation (Problem Statement §7, §8.4).

Returns an error code (MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE) or None.
Session- and account-level checks happen in session.py.
"""
from __future__ import annotations

from typing import Any

from .util import parse_ts

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}


class Invalid(Exception):
    def __init__(self, code: str):
        self.code = code


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _str(v: Any) -> bool:
    return isinstance(v, str)


def _bool(v: Any) -> bool:
    return isinstance(v, bool)


def _pos_int(v: Any) -> bool:
    return _int(v) and v > 0


def _nonneg_int(v: Any) -> bool:
    return _int(v) and v >= 0


def _ts(v: Any) -> bool:
    return parse_ts(v) is not None


def _enum(values: set):
    return lambda v: isinstance(v, str) and v in values


def _date_or_none(v: Any) -> bool:
    from datetime import date
    if v is None:
        return True
    if not isinstance(v, str) or len(v) != 10:
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def need(obj: dict, key: str, check, nullable: bool = False) -> Any:
    if key not in obj:
        raise Invalid("MISSING_FIELD")
    v = obj[key]
    if v is None:
        if nullable:
            return None
        raise Invalid("MISSING_FIELD")
    if not check(v):
        raise Invalid("INVALID_FIELD")
    return v


def optional(obj: dict, key: str, check) -> None:
    v = obj.get(key)
    if v is not None and not check(v):
        raise Invalid("INVALID_FIELD")


def _obj(v: Any) -> bool:
    return isinstance(v, dict)


def check_customer(ev: dict) -> None:
    c = need(ev, "customer", _obj)
    need(c, "id", _str)
    need(c, "segment", _enum(SEGMENTS))
    need(c, "age_band", _enum(AGE_BANDS))
    need(c, "account_age_days", _nonneg_int)
    need(c, "last_active_days", _nonneg_int)
    need(c, "avg_monthly_out", _nonneg_int)
    need(c, "home_geo", _str)


def check_ruleset(rs: Any) -> None:
    if not isinstance(rs, dict):
        raise Invalid("INVALID_FIELD")
    need(rs, "version", _str)
    d = need(rs, "default", _obj)
    need(d, "decision", _enum(DECISIONS))
    need(d, "reason", _enum(REASONS))
    rules = need(rs, "rules", lambda v: isinstance(v, list))
    for r in rules:
        if not isinstance(r, dict):
            raise Invalid("INVALID_FIELD")
        need(r, "id", _str)
        need(r, "priority", _int)
        need(r, "enabled", _bool)
        need(r, "text", _str)


def validate(ev: dict) -> None:
    """Raise Invalid(code) for the first problem found."""
    if "type" not in ev or ev["type"] is None:
        raise Invalid("MISSING_FIELD")
    if not isinstance(ev["type"], str):
        raise Invalid("INVALID_FIELD")
    if ev["type"] not in EVENT_TYPES:
        raise Invalid("UNKNOWN_TYPE")
    need(ev, "session_id", _str)
    need(ev, "seq", lambda v: _int(v) and v >= 1)
    need(ev, "ts", _ts)
    need(ev, "received_at", _ts)

    t = ev["type"]
    if t == "SESSION_START":
        cfg = need(ev, "config", _obj)
        need(cfg, "night_start", _ts)
        need(cfg, "night_end", _ts)
        need(cfg, "hold_capacity_per_hour", _nonneg_int)
        need(cfg, "gap_timeout_ms", _nonneg_int)
        accts = need(cfg, "accounts", lambda v: isinstance(v, list))
        for a in accts:
            if not isinstance(a, dict):
                raise Invalid("INVALID_FIELD")
            need(a, "account_id", _str)
            need(a, "customer_id", _str)
            need(a, "balance", _int)
        if "rules" not in cfg or cfg["rules"] is None:
            raise Invalid("MISSING_FIELD")
        check_ruleset(cfg["rules"])
    elif t == "RULES_UPDATE":
        if "rules" not in ev or ev["rules"] is None:
            raise Invalid("MISSING_FIELD")
        check_ruleset(ev["rules"])
    elif t == "SESSION_END":
        pass
    elif t == "ANALYST_VERDICT":
        need(ev, "ref_seq", lambda v: _int(v) and v >= 1)
        need(ev, "verdict", _enum(VERDICTS))
    else:
        check_customer(ev)
        if t == "BENEFICIARY_ADD":
            b = need(ev, "beneficiary", _obj)
            need(b, "account_id", _str)
            need(b, "bank", _str)
            need(b, "name", _str)
        elif t == "DEVICE_CHANGE":
            need(ev, "old_device_id", _str)
            need(ev, "new_device_id", _str)
        elif t == "LOGIN":
            need(ev, "device_id", _str)
            need(ev, "geo", _str)
            need(ev, "success", _bool)
        elif t == "PASSWORD_RESET":
            need(ev, "device_id", _str)
            need(ev, "method", _str)
        elif t == "SIM_SWAP":
            pass
        else:  # money events
            need(ev, "account_id", _str)
            need(ev, "amount", _pos_int)
            if t == "BILL_PAY":
                need(ev, "biller_category", _str)
            elif t == "CARD_TXN":
                need(ev, "card_id", _str)
                m = need(ev, "merchant", _obj)
                need(m, "id", _str)
                need(m, "category", _str)
                need(m, "country", _str)
                need(ev, "entry_mode", _enum(ENTRY_MODES))
            elif t == "MFS_CASHOUT":
                need(ev, "agent_id", _str)
                need(ev, "geo", _str)
                optional(ev, "memo", _str)
            elif t == "REMITTANCE_IN":
                need(ev, "source_country", _str)
            elif t == "SALARY_CREDIT":
                need(ev, "source", _str)
            elif t == "TRANSFER":
                need(ev, "rail", _enum(RAILS))
                need(ev, "device_id", _str)
                need(ev, "geo", _str)
                cp = need(ev, "counterparty", _obj)
                need(cp, "account_id", _str)
                need(cp, "bank", _str)
                need(cp, "name", _str)
                need(cp, "first_seen", _date_or_none, nullable=True)
                optional(ev, "memo", _str)
