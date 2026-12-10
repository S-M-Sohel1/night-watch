"""Edge-case scenarios for ordering, idempotency, ledger, holds and validation.

Run: python -m tests.test_engine   (no API key needed: rules are primed)
"""
from __future__ import annotations

import asyncio
import json

import httpx

from app import compiler
from app.main import app

C = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
     "last_active_days": 1, "avg_monthly_out": 20000, "home_geo": "Dhaka"}
C2 = dict(C, id="C-2")

HOLD_BIG = "TEST: hold transfers of 10000 or more"
DECL_FREEZE = "TEST: decline 70000 or more and freeze"
compiler.prime(HOLD_BIG, {"when": {"fact": "event.amount", "op": "gte", "value": 10000},
                          "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM",
                          "freeze": False, "stop": False})
compiler.prime(DECL_FREEZE, {"when": {"fact": "event.amount", "op": "gte", "value": 70000},
                             "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER",
                             "freeze": True, "stop": True})


def ts(m: int) -> str:
    return f"2026-12-10T23:{m:02d}:00+06:00"


def start(sid: str, cap: int = 1, gap: int = 300) -> dict:
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
                       "rules": {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": DECL_FREEZE},
                                           {"id": "R2", "priority": 2, "enabled": True, "text": HOLD_BIG}]}}}


def transfer(sid, seq, amount, m, rail="NPSB", to="X-9"):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m),
            "customer": C, "account_id": "A-1", "amount": amount, "rail": rail,
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": to, "bank": "B", "name": "N", "first_seen": None}}


def verdict(sid, seq, ref, v, m):
    return {"session_id": sid, "seq": seq, "type": "ANALYST_VERDICT", "ts": ts(m), "received_at": ts(m),
            "ref_seq": ref, "verdict": v}


async def post(c, ev):
    r = await c.post("/decide", content=ev if isinstance(ev, (bytes, str)) else json.dumps(ev))
    return r.status_code, r.json()


async def main() -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        # --- validation
        assert await post(c, b"{not json") == (400, {"error": "MALFORMED_JSON"})
        assert await post(c, b"[1,2]") == (400, {"error": "MALFORMED_JSON"})
        assert (await post(c, transfer("nope", 2, 5, 1)))[1] == {"error": "UNKNOWN_SESSION"}
        assert (await post(c, start("S1")))[0] == 200
        bad = transfer("S1", 2, 5, 1); bad["amount"] = -5
        assert await post(c, bad) == (400, {"error": "INVALID_FIELD"})
        bad = transfer("S1", 2, 5, 1); bad["rail"] = None
        assert await post(c, bad) == (400, {"error": "MISSING_FIELD"})
        bad = transfer("S1", 2, 5, 1); bad["type"] = "WIRE"
        assert await post(c, bad) == (400, {"error": "UNKNOWN_TYPE"})
        bad = transfer("S1", 2, 5, 1, rail="INTERNAL", to="A-404")
        assert await post(c, bad) == (400, {"error": "UNKNOWN_ACCOUNT"})
        bad = transfer("S1", 2, 5, 1); bad["ts"] = "2026-12-10 23:01:00"
        assert await post(c, bad) == (400, {"error": "INVALID_FIELD"})

        # --- ledger, hold, capacity, verdicts, internal credit, freeze
        s, b = await post(c, transfer("S1", 2, 20000, 1, rail="INTERNAL", to="A-2"))
        assert (b["decision"], b["balance_after"]) == ("HOLD", 80000), b
        s, b = await post(c, transfer("S1", 3, 15000, 2))   # capacity 1/hour used up
        assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"], b
        assert b["matched_rules"] == ["R2"] and b["balance_after"] == 65000
        assert (await post(c, verdict("S1", 4, 2, "LEGIT", 3)))[1]["decision"] == "ACK"
        s, b = await post(c, {"session_id": "S1", "seq": 5, "type": "SALARY_CREDIT", "ts": ts(4),
                              "received_at": ts(4), "customer": C2, "account_id": "A-2",
                              "amount": 1, "source": "ACME"})
        assert b["balance_after"] == 20001, b   # internal hold captured -> credited
        s, b = await post(c, transfer("S1", 6, 70000, 5))
        assert b["balance_after"] == 65000 and b["reason_codes"] == ["INSUFFICIENT_FUNDS"], b
        s, b = await post(c, transfer("S1", 7, 5000, 6))
        assert b["decision"] == "APPROVE" and b["balance_after"] == 60000, b
        # duplicate returns the stored answer; changed payload is a mismatch
        assert (await post(c, transfer("S1", 7, 5000, 6)))[1] == b
        assert (await post(c, transfer("S1", 7, 5001, 6)))[1] == {"error": "PAYLOAD_MISMATCH"}

        # --- out of order + gap give-up + stale
        assert (await post(c, start("S2", gap=300)))[0] == 200
        t3 = asyncio.create_task(post(c, transfer("S2", 3, 1000, 3)))
        await asyncio.sleep(0.05)
        t2 = asyncio.create_task(post(c, transfer("S2", 2, 2000, 2)))
        (s2, b2), (s3, b3) = await t2, await t3
        assert b2["balance_after"] == 98000 and b3["balance_after"] == 97000, (b2, b3)
        # seq 4 is lost: seq 5 must be answered after the gap timeout
        s, b = await post(c, transfer("S2", 5, 1000, 5))
        assert b["balance_after"] == 96000, b
        assert await post(c, transfer("S2", 4, 1000, 4)) == (409, {"error": "STALE_SEQ"})

        # --- rush: 30 concurrent withdrawals, only 10 can be funded
        assert (await post(c, start("S3")))[0] == 200
        rush = [transfer("S3", k, 9999, 1 + k // 10) for k in range(2, 32)]
        res = await asyncio.gather(*(post(c, e) for e in reversed(rush)))
        approved = sum(1 for _, b in res if b["decision"] == "APPROVE")
        assert approved == 10, approved
        assert min(b["balance_after"] for _, b in res) == 100000 - 10 * 9999

        # --- freeze
        s, b = await post(c, transfer("S1", 8, 70000, 7))
        assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"], b
        assert (await post(c, start("S4")))[0] == 200
        s, b = await post(c, transfer("S4", 2, 80000, 1))
        assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["decision"] == "DECLINE", b
        s, b = await post(c, transfer("S4", 3, 10, 2))
        assert b["reason_codes"] == ["ACCOUNT_FROZEN"], b
    print("all engine scenarios passed")


if __name__ == "__main__":
    asyncio.run(main())
