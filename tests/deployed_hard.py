"""End-to-end checks of the harder rules against a running service.

1. One SESSION_START carrying all 14 harder rules: must ACK (all compiled) within 8 s.
2. A night with three of those rules, triggered event by event, with exact expected answers.

Usage: python -m tests.deployed_hard --url https://<app>.up.railway.app
"""
from __future__ import annotations

import argparse
import json
import time
import uuid

import httpx

from tests.rule_cases import CASES

TEXT = {name: text for name, text, _ in CASES}
CUST = {"id": "C-9", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 3000,
        "last_active_days": 2, "avg_monthly_out": 15000, "home_geo": "Khulna"}


def ts(m: int) -> str:
    return f"2026-12-10T23:{m:02d}:00+06:00"


def start(sid: str, rules: list[tuple[str, str]]) -> dict:
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-9", "customer_id": "C-9", "balance": 100000}],
                       "rules": {"version": "HARD", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": [{"id": rid, "priority": k + 1, "enabled": True, "text": t}
                                           for k, (rid, t) in enumerate(rules)]}}}


def transfer(sid, seq, m, amount, payee, memo=None):
    ev = {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m),
          "customer": CUST, "account_id": "A-9", "amount": amount, "rail": "NPSB",
          "device_id": "D-9", "geo": "Khulna",
          "counterparty": {"account_id": payee, "bank": "B", "name": "N", "first_seen": None}}
    if memo is not None:
        ev["memo"] = memo
    return ev


def cashout(sid, seq, m, amount):
    return {"session_id": sid, "seq": seq, "type": "MFS_CASHOUT", "ts": ts(m), "received_at": ts(m),
            "customer": CUST, "account_id": "A-9", "amount": amount, "agent_id": "AG-1", "geo": "Khulna"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    args = ap.parse_args()
    c = httpx.Client(base_url=args.url.rstrip("/"), timeout=15)
    tag = uuid.uuid4().hex[:6]
    fails = 0

    # 1. all 14 rules in one ruleset
    sid = f"HARD-ALL-{tag}"
    t0 = time.time()
    r = c.post("/decide", json=start(sid, [(f"R{k:02d}", t) for k, (_, t, _) in enumerate(CASES)]))
    dt = time.time() - t0
    ok = r.status_code == 200 and r.json().get("decision") == "ACK" and dt < 8
    fails += not ok
    print(f"{'OK  ' if ok else 'FAIL'} 14-rule SESSION_START -> {r.status_code} {r.text[:80]} in {dt:.1f}s")

    # 2. end to end with three rules
    sid = f"HARD-E2E-{tag}"
    rules = [("R-CONF", TEXT["confirmed fraud payee, payers excluding current"]),
             ("R-MEMO", TEXT["memo contains_any with Bangla, age band"]),
             ("R-CASH", TEXT["customer vs account cash-outs, is missing or null"])]
    steps = [
        (start(sid, rules), {"decision": "ACK"}),
        (transfer(sid, 2, 1, 1000, "X-5", "big BONUS inside"),
         {"decision": "HOLD", "reason_codes": ["SOCIAL_ENGINEERING_SCAM"], "matched_rules": ["R-MEMO"],
          "balance_after": 99000, "facts": {"counterparty.confirmed_fraud": False, "f.payers_60m": 0,
                                            "f.cash_count_60m": 0}}),
        ({"session_id": sid, "seq": 3, "type": "ANALYST_VERDICT", "ts": ts(2), "received_at": ts(2),
          "ref_seq": 2, "verdict": "FRAUD"}, {"decision": "ACK"}),
        (transfer(sid, 4, 3, 500, "X-5"),
         {"decision": "DECLINE", "reason_codes": ["MULE_ACTIVITY"], "matched_rules": ["R-CONF"],
          "balance_after": 100000, "facts": {"counterparty.confirmed_fraud": True}}),
        (cashout(sid, 5, 4, 100), {"decision": "APPROVE", "matched_rules": [], "balance_after": 99900,
                                   "facts": {"f.cash_count_60m": 0, "counterparty.confirmed_fraud": None}}),
        (cashout(sid, 6, 5, 100), {"decision": "APPROVE", "balance_after": 99800,
                                   "facts": {"f.cash_count_60m": 1}}),
        (cashout(sid, 7, 6, 100), {"decision": "DECLINE", "reason_codes": ["MULE_ACTIVITY"],
                                   "matched_rules": ["R-CASH"], "actions": [], "balance_after": 99800,
                                   "facts": {"f.cash_count_60m": 2}}),
        ({"session_id": sid, "seq": 8, "type": "SESSION_END", "ts": ts(7), "received_at": ts(7)},
         {"decision": "ACK"}),
    ]
    for ev, exp in steps:
        t0 = time.time()
        r = c.post("/decide", json=ev)
        dt = time.time() - t0
        body = r.json()
        diffs = []
        for k, v in exp.items():
            if k == "facts":
                for fk, fv in v.items():
                    gv = body.get("facts", {}).get(fk, "<absent>")
                    if gv != fv or type(gv) is not type(fv):
                        diffs.append(f"facts.{fk}={gv!r} want {fv!r}")
            elif body.get(k) != v:
                diffs.append(f"{k}={body.get(k)!r} want {v!r}")
        fails += bool(diffs)
        print(f"{'OK  ' if not diffs else 'FAIL'} seq {ev['seq']} {ev['type']:<15} {dt:4.1f}s {'; '.join(diffs)}")
        if diffs:
            print("     got:", json.dumps(body, ensure_ascii=False)[:400])
    print("\nall deployed hard-rule checks passed" if not fails else f"\n{fails} check(s) failed")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
