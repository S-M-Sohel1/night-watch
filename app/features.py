"""Built-in facts and history features (Rule Language §1.5, §1.6, §2).

Every feature is described by one row of FEATURES. A row says what kind of
aggregate it is, which event types count, the key shared with the current
event, the window, whether the current event counts, and an optional filter.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Optional

from .util import MISSING, get_path, minutes_between

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_OUT = set(OUT4)
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}

# key name -> dotted path in the event
KEYS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


@dataclass(frozen=True)
class Feature:
    kind: str                      # count | sum | max | distinct | last | mins_since
    types: tuple
    key: str
    window: Optional[int] = None   # minutes; None = whole night
    include_current: bool = False
    filter: Optional[Callable[[dict], bool]] = None
    field: Optional[str] = None    # for distinct / last


def _failed(e: dict) -> bool:
    return e.get("success") is False


def _succeeded(e: dict) -> bool:
    return e.get("success") is True


def _amount_at_least(n: int) -> Callable[[dict], bool]:
    return lambda e: _is_int(e.get("amount")) and e["amount"] >= n


def _amount_at_most(n: int) -> Callable[[dict], bool]:
    return lambda e: _is_int(e.get("amount")) and e["amount"] <= n


def _new_payee(e: dict) -> bool:
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


FEATURES: dict[str, Feature] = {
    "f.agents_90m": Feature("distinct", ("MFS_CASHOUT",), "account", 90, True, field="agent_id"),
    "f.bills_20m": Feature("count", ("BILL_PAY",), "account", 20),
    "f.card_30m": Feature("count", ("CARD_TXN",), "card", 30),
    "f.card_cnt_5m": Feature("count", ("CARD_TXN",), "card", 5),
    "f.card_count_10m": Feature("count", ("CARD_TXN",), "card", 10),
    "f.card_max_120m": Feature("max", ("CARD_TXN",), "card", 120, True),
    "f.card_max_30m": Feature("max", ("CARD_TXN",), "card", 30),
    "f.card_txn_15m": Feature("count", ("CARD_TXN",), "card", 15),
    "f.cash_count_60m": Feature("count", ("MFS_CASHOUT",), "customer", 60),
    "f.cash_max_45m": Feature("max", ("MFS_CASHOUT",), "account", 45),
    "f.cashouts_10m": Feature("count", ("MFS_CASHOUT",), "account", 10),
    "f.cp_senders_30m": Feature("distinct", ("TRANSFER",), "payee", 30, True, field="account_id"),
    "f.cust_amt_60m": Feature("sum", ("TRANSFER", "LOGIN"), "customer", 60),
    "f.dev_big_60m": Feature("count", ("TRANSFER", "MFS_CASHOUT"), "device", 60, filter=_amount_at_least(10000)),
    "f.dev_fail_30m": Feature("count", ("LOGIN",), "device", 30, filter=_failed),
    "f.dev_people_60m": Feature("distinct", ("LOGIN", "TRANSFER"), "device", 60, field="customer.id"),
    "f.devices_60m": Feature("distinct", ("LOGIN",), "customer", 60, field="device_id"),
    "f.failed_25m": Feature("count", ("LOGIN",), "customer", 25, filter=_failed),
    "f.last_memo": Feature("last", ("TRANSFER",), "account", field="memo"),
    "f.last_out_memo": Feature("last", ("TRANSFER", "MFS_CASHOUT"), "account", field="memo"),
    "f.last_reset_method": Feature("last", ("PASSWORD_RESET",), "customer", field="method"),
    "f.mins_since_device_change": Feature("mins_since", ("DEVICE_CHANGE",), "customer"),
    "f.mins_since_fail": Feature("mins_since", ("LOGIN",), "customer", filter=_failed),
    "f.mins_since_login": Feature("mins_since", ("LOGIN",), "customer", filter=_succeeded),
    "f.mins_since_out": Feature("mins_since", OUT4, "account"),
    "f.mins_since_reset": Feature("mins_since", ("PASSWORD_RESET",), "customer"),
    "f.mins_since_sim_swap": Feature("mins_since", ("SIM_SWAP",), "customer"),
    "f.new_device": Feature("last", ("DEVICE_CHANGE",), "customer", field="new_device_id"),
    "f.out_cnt_60m": Feature("count", OUT4, "account", 60),
    "f.out_new_sum_90m": Feature("sum", ("TRANSFER",), "account", 90, filter=_new_payee),
    "f.out_sum_30m_inc": Feature("sum", OUT4, "account", 30, True),
    "f.payers_60m": Feature("distinct", ("TRANSFER",), "payee", 60, field="account_id"),
    "f.senders_15m": Feature("distinct", ("TRANSFER",), "payee", 15, True, field="account_id"),
    "f.senders_to_cp_60m": Feature("distinct", ("TRANSFER",), "payee", 60, True, field="account_id"),
    "f.small_card_10m": Feature("count", ("CARD_TXN",), "card", 10, filter=_amount_at_most(100)),
    "f.tr_max_60m": Feature("max", ("TRANSFER",), "account", 60),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = Feature("count", ("LOGIN",), "customer", _n, filter=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = Feature("count", OUT4, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = Feature("sum", OUT4, "account", _n)

BUILTINS = {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def is_reportable(name: str) -> bool:
    """Facts that go into the response `facts` object (features + built-ins)."""
    return name in FEATURES or name in BUILTINS


def _typed(v: Any) -> tuple:
    # "values of different types differ": 1 and "1" and True are distinct
    return (type(v).__name__, v)


def compute_feature(name: str, ev: dict, history: list[dict]) -> Any:
    spec = FEATURES.get(name)
    if spec is None:
        return MISSING
    key_path = KEYS[spec.key]
    key_val = get_path(ev, key_path)
    if key_val is MISSING or key_val is None:
        return MISSING
    t = ev["_t"]

    def qualifies(e: dict) -> bool:
        if e["type"] not in spec.types:
            return False
        kv = get_path(e, key_path)
        if kv is MISSING or kv is None or _typed(kv) != _typed(key_val):
            return False
        if spec.window is not None:
            dt = t - e["_t"]
            if dt < 0 or dt > spec.window * 60:
                return False
        if spec.filter is not None and not spec.filter(e):
            return False
        return True

    rows = [e for e in history if qualifies(e)]
    if spec.include_current and qualifies(ev):
        rows.append(ev)

    if spec.kind == "count":
        return len(rows)
    if spec.kind == "sum":
        return sum(e["amount"] for e in rows if _is_int(e.get("amount")))
    if spec.kind == "max":
        amts = [e["amount"] for e in rows if _is_int(e.get("amount"))]
        return max(amts) if amts else MISSING
    if spec.kind == "distinct":
        vals = set()
        for e in rows:
            v = get_path(e, spec.field)
            if v is not MISSING and v is not None:
                vals.add(_typed(v))
        return len(vals)
    if spec.kind == "last":
        if not rows:
            return MISSING
        v = get_path(rows[-1], spec.field)
        return MISSING if v is None else v
    if spec.kind == "mins_since":
        if not rows:
            return MISSING
        return minutes_between(rows[-1]["_t"], t)
    raise ValueError(spec.kind)


def compute_builtin(name: str, ev: dict, ctx: "BuiltinContext") -> Any:
    etype = ev["type"]
    if name == "account.balance":
        return ctx.balance_before if etype in MONEY_OUT else MISSING
    if name == "txn.hour":
        return ev["_dt"].hour if etype in MONEY_OUT else MISSING
    if name == "txn.geo_is_home":
        if etype not in MONEY_OUT or ev.get("geo") is None:
            return MISSING
        return ev["geo"] == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if etype not in MONEY_OUT:
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if isinstance(avg, int) and not isinstance(avg, bool) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if etype != "TRANSFER":
        return MISSING
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        try:
            return (ev["_dt"].date() - date.fromisoformat(fs)).days
        except (TypeError, ValueError):
            return MISSING
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx.confirmed_fraud
    if name == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        for e in reversed(ctx.history):
            if (e["type"] == "BENEFICIARY_ADD"
                    and get_path(e, "customer.id") == cust
                    and get_path(e, "beneficiary.account_id") == payee):
                return minutes_between(e["_t"], ev["_t"])
        return MISSING
    return MISSING


@dataclass
class BuiltinContext:
    balance_before: int
    confirmed_fraud: set
    history: list = field(default_factory=list)


def lookup_fact(name: str, ev: dict, ctx: BuiltinContext) -> Any:
    """Resolve any fact keyword; anything undefined is MISSING (§1.5)."""
    if name.startswith("event."):
        return get_path(ev, name[len("event."):], public_only=True)
    if name.startswith("f."):
        return compute_feature(name, ev, ctx.history)
    if name in BUILTINS:
        return compute_builtin(name, ev, ctx)
    return MISSING
