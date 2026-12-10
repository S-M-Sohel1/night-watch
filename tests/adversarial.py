"""Grader-style adversarial tests (in-process, rules primed, no API key needed).

  python -m tests.adversarial              # all scenarios
  python -m tests.adversarial --nights 200 # more random nights for the order-invariance property

1. Order invariance: random nights played in order vs. shuffled waves (<=100 ms stagger)
   with duplicates and concurrent rushes must give identical answers for every seq.
2. Targeted attacks: runs of dropped seqs, late copies, invalid-then-valid seqs, rules
   updates overtaken by later events, hold capacity across midnight, freeze + credit,
   reserved holds vs funds, verdict edge cases, window boundaries, huge numbers,
   malformed input, many isolated nights at once.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import time

import httpx

from app import compiler
from app.main import app

# ---------------------------------------------------------------- primed rules
RULES = {
    "ATO": ("TEST ato", {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
            "HOLD", "ACCOUNT_TAKEOVER", False, False),
    "BIG": ("TEST big new payee", {"all": [{"fact": "counterparty.is_new", "op": "eq", "value": True},
                                           {"fact": "event.amount", "op": "gte", "value": 40000}]},
            "DECLINE", "ACCOUNT_TAKEOVER", True, True),
    "CONF": ("TEST confirmed", {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
             "DECLINE", "MULE_ACTIVITY", False, True),
    "VEL": ("TEST velocity", {"fact": "f.out_count_10m", "op": "gte", "value": 2},
            "HOLD", "MULE_ACTIVITY", False, False),
    "CASH": ("TEST cash", {"all": [{"fact": "f.cash_count_60m", "op": "gte", "value": 2},
                                   {"fact": "event.memo", "op": "is_missing", "value": None}]},
             "DECLINE", "MULE_ACTIVITY", False, False),
    "CARD": ("TEST card", {"fact": "f.small_card_10m", "op": "gte", "value": 2},
             "DECLINE", "CARD_TESTING", True, False),
    "NIGHT": ("TEST night", {"not": {"fact": "txn.hour", "op": "gte", "value": 6}},
              "APPROVE", "NONE", False, False),
}
for _id, (text, when, dec, reason, freeze, stop) in RULES.items():
    compiler.prime(text, {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": stop})


def ruleset(version: str, ids: list[str]) -> dict:
    return {"version": version, "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": i, "priority": 10 * (k + 1), "enabled": True, "text": RULES[i][0]}
                      for k, i in enumerate(ids)]}


RS_A = ruleset("A", ["BIG", "CONF", "ATO", "VEL", "CASH", "CARD"])
RS_B = ruleset("B", ["CONF", "CARD", "VEL", "NIGHT"])

CUSTS = {
    "A-1": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"},
    "A-2": {"id": "C-2", "segment": "ELDERLY", "age_band": "60+", "account_age_days": 5000,
            "last_active_days": 400, "avg_monthly_out": 0, "home_geo": "Sylhet"},
}


def ts_at(minute: int, day: int = 10) -> str:
    h, m = divmod(minute, 60)
    d = day + h // 24
    return f"2026-12-{d:02d}T{h % 24:02d}:{m:02d}:00+06:00"


def ev_base(sid, seq, typ, minute, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": ts_at(minute), "received_at": ts_at(minute)}
    e.update(kw)
    return e


def start_ev(sid, minute=22 * 60, cap=2, gap=1500, balances=(100000, 50000), rs=RS_A):
    return ev_base(sid, 1, "SESSION_START", minute, config={
        "night_start": ts_at(minute), "night_end": ts_at(minute + 360),
        "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balances[0]},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": balances[1]}],
        "rules": rs})


def money(sid, seq, typ, minute, acct, amount, **kw):
    e = ev_base(sid, seq, typ, minute, customer=CUSTS[acct], account_id=acct, amount=amount)
    if typ == "TRANSFER":
        e.update(rail="NPSB", device_id="D-" + acct, geo="Dhaka",
                 counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None})
    elif typ == "MFS_CASHOUT":
        e.update(agent_id="AG-1", geo="Dhaka")
    elif typ == "CARD_TXN":
        e.update(card_id="K-" + acct, entry_mode="ONLINE",
                 merchant={"id": "M-1", "category": "GAMES", "country": "US"})
    elif typ == "BILL_PAY":
        e.update(biller_category="ELECTRICITY")
    elif typ == "SALARY_CREDIT":
        e.update(source="ACME")
    elif typ == "REMITTANCE_IN":
        e.update(source_country="AE")
    e.update(kw)
    return e


# ---------------------------------------------------------------- random nights
def random_night(sid: str, rnd: random.Random) -> list[dict]:
    evs = [start_ev(sid, cap=rnd.choice([1, 2, 5]), rs=rnd.choice([RS_A, RS_B]))]
    minute = 22 * 60
    for seq in range(2, rnd.randint(15, 45)):
        minute += rnd.choice([0, 1, 1, 2, 3, 7])
        acct = rnd.choice(["A-1", "A-1", "A-2"])
        c = CUSTS[acct]
        k = rnd.random()
        if k < 0.12:
            e = ev_base(sid, seq, "LOGIN", minute, customer=c, device_id="D-x", geo="Dhaka",
                        success=rnd.random() < 0.4)
        elif k < 0.17:
            e = ev_base(sid, seq, "SIM_SWAP", minute, customer=c)
        elif k < 0.20:
            e = ev_base(sid, seq, "RULES_UPDATE", minute, rules=rnd.choice([RS_A, RS_B]))
        elif k < 0.27 and seq > 3:
            e = ev_base(sid, seq, "ANALYST_VERDICT", minute, ref_seq=rnd.randint(2, seq + 2),
                        verdict=rnd.choice(["FRAUD", "LEGIT"]))
        elif k < 0.33:
            e = money(sid, seq, rnd.choice(["SALARY_CREDIT", "REMITTANCE_IN"]), minute, acct,
                      rnd.randint(1, 30000))
        else:
            typ = rnd.choice(["TRANSFER", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"])
            amt = rnd.choice([50, 90, 500, 5000, 15000, 45000, 90000])
            e = money(sid, seq, typ, minute, acct, amt)
            if typ == "TRANSFER":
                e["counterparty"]["account_id"] = rnd.choice(["X-1", "X-2", "A-2" if acct == "A-1" else "A-1"])
                if e["counterparty"]["account_id"].startswith("A-"):
                    e["rail"] = "INTERNAL"
                e["counterparty"]["first_seen"] = rnd.choice([None, "2026-01-05"])
            if typ in ("TRANSFER", "MFS_CASHOUT") and rnd.random() < 0.5:
                e["memo"] = rnd.choice(["rent", "invest bonus", "", None])
        evs.append(e)
    evs.append(ev_base(sid, len(evs) + 1, "SESSION_END", minute + 1))
    return evs


def resid(evs, sid):
    return [dict(json.loads(json.dumps(e)), session_id=sid) for e in evs]


async def post(c, ev):
    body = ev if isinstance(ev, (bytes, str)) else json.dumps(ev)
    r = await c.post("/decide", content=body)
    return r.status_code, r.json()


async def play_in_order(c, evs):
    out = {}
    for e in evs:
        out[e["seq"]] = await post(c, e)
    return out


async def play_chaos(c, evs, rnd: random.Random):
    out = {}
    first = await post(c, evs[0])
    out[1] = first
    rest = evs[1:]
    i = 0
    while i < len(rest):
        n = rnd.choice([1, 2, 3, 5, 8, 30])
        wave = rest[i:i + n]
        i += n
        sends = list(wave) + [rnd.choice(wave) for _ in range(rnd.randint(0, 2))]  # duplicates
        rnd.shuffle(sends)

        async def one(k, e):
            await asyncio.sleep(rnd.uniform(0, 0.08) if k else 0)
            return e["seq"], await post(c, e)
        for seq, res in await asyncio.gather(*(one(k, e) for k, e in enumerate(sends))):
            if seq in out and out[seq] != res:
                out[seq] = ("DUPLICATE DIFFERS", out[seq], res)
            else:
                out.setdefault(seq, res)
    return out


# ---------------------------------------------------------------- assertions
FAILS: list[str] = []


def check(name, cond, detail=""):
    if not cond:
        FAILS.append(f"{name}: {detail}")
        print(f"FAIL {name}: {detail}")


async def order_invariance(c, nights: int, seed: int):
    rnd = random.Random(seed)
    bad = 0
    t0 = time.time()

    async def one_night(k):
        nonlocal bad
        evs = random_night(f"R{k}-ord", random.Random(seed * 1000 + k))
        a = await play_in_order(c, evs)
        b = await play_chaos(c, resid(evs, f"R{k}-chaos"), random.Random(rnd.random()))
        for seq in a:
            if a[seq] != b.get(seq):
                bad += 1
                if bad <= 3:
                    print(f"  night {k} seq {seq}\n    in-order {a[seq]}\n    chaos    {b.get(seq)}")
                return
    # several nights at once, like the grader
    for chunk in range(0, nights, 10):
        await asyncio.gather(*(one_night(k) for k in range(chunk, min(nights, chunk + 10))))
    check("order invariance", bad == 0, f"{bad}/{nights} nights differ")
    print(f"order invariance: {nights - bad}/{nights} random nights identical "
          f"(in-order vs shuffled waves + duplicates + rushes) in {time.time() - t0:.1f}s")


async def targeted(c):
    # --- a run of dropped seqs must be given up together, quickly
    sid = "T-drop"
    await post(c, start_ev(sid))
    t0 = time.time()
    s, b = await post(c, money(sid, 6, "TRANSFER", 22 * 60 + 6, "A-1", 100))
    dt = time.time() - t0
    check("drop run: seq 6 answered", s == 200 and b["balance_after"] == 99900, b)
    check("drop run: one gap timeout, not four", dt < 2.5, f"{dt:.2f}s")
    for late in (2, 3, 4, 5):
        check(f"late copy seq {late}", await post(c, money(sid, late, "BILL_PAY", 22 * 60 + late, "A-1", 1))
              == (409, {"error": "STALE_SEQ"}))
    check("after drops, next seq normal", (await post(c, money(sid, 7, "BILL_PAY", 22 * 60 + 7, "A-1", 100)))[1]
          ["balance_after"] == 99800)

    # --- a missing seq that arrives inside the window is used, not dropped
    sid = "T-late-ok"
    await post(c, start_ev(sid))
    t3 = asyncio.create_task(post(c, money(sid, 3, "BILL_PAY", 22 * 60 + 3, "A-1", 100)))
    await asyncio.sleep(1.2)
    s2, b2 = await post(c, money(sid, 2, "BILL_PAY", 22 * 60 + 2, "A-1", 200))
    s3, b3 = await t3
    check("inside window", (b2["balance_after"], b3["balance_after"]) == (99800, 99700), (b2, b3))

    # --- invalid event takes no turn; valid one with the same seq later is processed
    sid = "T-invalid"
    await post(c, start_ev(sid))
    bad = money(sid, 2, "TRANSFER", 22 * 60 + 2, "A-1", 100)
    bad["rail"] = "SWIFT"
    check("invalid rail", await post(c, bad) == (400, {"error": "INVALID_FIELD"}))
    bad3 = money(sid, 3, "TRANSFER", 22 * 60 + 3, "A-1", 100)
    del bad3["counterparty"]
    check("invalid future seq", await post(c, bad3) == (400, {"error": "MISSING_FIELD"}))
    s, b = await post(c, money(sid, 2, "TRANSFER", 22 * 60 + 2, "A-1", 100))
    check("valid after invalid", s == 200 and b["balance_after"] == 99900, b)
    s, b = await post(c, money(sid, 3, "TRANSFER", 22 * 60 + 3, "A-1", 100))
    check("valid future after invalid", s == 200 and b["balance_after"] == 99800, b)

    # --- a RULES_UPDATE overtaken by the event after it: the event must use the new rules
    sid = "T-rules-ooo"
    await post(c, start_ev(sid, rs=ruleset("empty", [])))
    t3 = asyncio.create_task(post(c, money(sid, 3, "TRANSFER", 22 * 60 + 3, "A-1", 45000)))
    await asyncio.sleep(0.05)
    await post(c, ev_base(sid, 2, "RULES_UPDATE", 22 * 60 + 2, rules=RS_A))
    s, b = await t3
    check("overtaken rules update applies", b["matched_rules"] == ["BIG"] and b["actions"], b)
    await post(c, ev_base(sid, 4, "RULES_UPDATE", 22 * 60 + 4, rules=ruleset("empty", [])))
    check("duplicate after rules change returns first answer",
          await post(c, money(sid, 3, "TRANSFER", 22 * 60 + 3, "A-1", 45000)) == (s, b))

    # --- hold capacity per Dhaka hour, across midnight
    sid = "T-cap"
    await post(c, start_ev(sid, cap=1, rs=ruleset("vel", ["VEL"])))
    m = 23 * 60 + 50
    res = []
    for k, mm in enumerate([m, m + 1, m + 2, m + 5, m + 11, m + 12, m + 13]):
        res.append((await post(c, money(sid, k + 2, "BILL_PAY", mm, "A-1", 10)))[1])
    decs = [(r["decision"], r["reason_codes"][0]) for r in res]
    # 23:52 uses hour 23's only slot; 23:55 finds it used. 00:01 is a new Dhaka hour (and a new
    # date), so it gets hour 00's slot; 00:02 and 00:03 find that used. Held events still count
    # towards f.out_count_10m ("whatever decision it got").
    HCE = ("APPROVE", "HOLD_CAPACITY_EXCEEDED")
    check("capacity", decs == [("APPROVE", "NONE"), ("APPROVE", "NONE"), ("HOLD", "MULE_ACTIVITY"), HCE,
                               ("HOLD", "MULE_ACTIVITY"), HCE, HCE], decs)

    # --- frozen account: credit still lands; money-out declined as frozen before funds
    sid = "T-freeze"
    await post(c, start_ev(sid, rs=ruleset("big", ["BIG"])))
    s, b = await post(c, money(sid, 2, "TRANSFER", 22 * 60 + 2, "A-1", 45000))
    check("freeze", b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}], b)
    s, b = await post(c, money(sid, 3, "SALARY_CREDIT", 22 * 60 + 3, "A-1", 5))
    check("credit into frozen", b["decision"] == "APPROVE" and b["balance_after"] == 100005, b)
    s, b = await post(c, money(sid, 4, "BILL_PAY", 22 * 60 + 4, "A-1", 10 ** 9))
    check("frozen beats funds", b["reason_codes"] == ["ACCOUNT_FROZEN"], b)

    # --- holds reserve funds; FRAUD releases; LEGIT on INTERNAL credits payee; repeats do nothing
    sid = "T-holds"
    await post(c, start_ev(sid, rs=ruleset("vel", ["VEL"])))
    await post(c, money(sid, 2, "BILL_PAY", 22 * 60, "A-1", 1))
    await post(c, money(sid, 3, "BILL_PAY", 22 * 60, "A-1", 1))
    held = money(sid, 4, "TRANSFER", 22 * 60 + 1, "A-1", 60000, rail="INTERNAL")
    held["counterparty"]["account_id"] = "A-2"
    s, b = await post(c, held)
    check("held internal", b["decision"] == "HOLD" and b["balance_after"] == 39998, b)
    s, b = await post(c, money(sid, 5, "BILL_PAY", 22 * 60 + 30, "A-1", 50000))
    check("reserved hold counts against funds", b["reason_codes"] == ["INSUFFICIENT_FUNDS"], b)
    await post(c, ev_base(sid, 6, "ANALYST_VERDICT", 22 * 60 + 31, ref_seq=4, verdict="LEGIT"))
    await post(c, ev_base(sid, 7, "ANALYST_VERDICT", 22 * 60 + 32, ref_seq=4, verdict="FRAUD"))
    await post(c, ev_base(sid, 8, "ANALYST_VERDICT", 22 * 60 + 33, ref_seq=2, verdict="FRAUD"))
    await post(c, ev_base(sid, 9, "ANALYST_VERDICT", 22 * 60 + 34, ref_seq=99, verdict="LEGIT"))
    s, b = await post(c, money(sid, 10, "SALARY_CREDIT", 22 * 60 + 35, "A-2", 1))
    check("LEGIT internal credited once", b["balance_after"] == 110001, b)
    s, b = await post(c, money(sid, 11, "SALARY_CREDIT", 22 * 60 + 36, "A-1", 1))
    check("repeat/other verdicts no effect", b["balance_after"] == 39999, b)

    # --- window boundaries: exactly 45 min counts, 46 does not
    sid = "T-window"
    await post(c, start_ev(sid, rs=ruleset("ato", ["ATO"])))
    base = 22 * 60
    cust = CUSTS["A-1"]
    await post(c, ev_base(sid, 2, "LOGIN", base, customer=cust, device_id="D", geo="X", success=False))
    await post(c, ev_base(sid, 3, "LOGIN", base + 1, customer=cust, device_id="D", geo="X", success=False))
    await post(c, ev_base(sid, 4, "SIM_SWAP", base + 2, customer=cust))
    s, b = await post(c, money(sid, 5, "BILL_PAY", base + 45, "A-1", 10))
    check("window inclusive at 45", b["facts"].get("f.failed_logins_45m") == 2 and b["decision"] == "HOLD", b)
    s, b = await post(c, money(sid, 6, "BILL_PAY", base + 46, "A-1", 10))
    check("window excludes 46", b["facts"].get("f.failed_logins_45m") == 1, b)

    # --- huge numbers
    sid = "T-big"
    await post(c, start_ev(sid, balances=(10 ** 15, 1), rs=ruleset("empty", [])))
    s, b = await post(c, money(sid, 2, "BILL_PAY", 22 * 60, "A-1", 10 ** 13))
    check("64-bit amounts", b["balance_after"] == 10 ** 15 - 10 ** 13, b)

    # --- duplicate SESSION_START
    check("dup start same", (await post(c, start_ev("T-big", balances=(10 ** 15, 1), rs=ruleset("empty", []))))[0] == 200)
    check("dup start different", await post(c, start_ev("T-big")) == (409, {"error": "PAYLOAD_MISMATCH"}))

    # --- malformed and type-strict input
    sid = "T-bad"
    await post(c, start_ev(sid))
    def m2(**kw):
        e = money(sid, 2, "TRANSFER", 22 * 60, "A-1", 10)
        e.update(kw)
        return e
    cases = [
        (b"", "MALFORMED_JSON"), (b"null", "MALFORMED_JSON"), (b'"x"', "MALFORMED_JSON"),
        (b"[]", "MALFORMED_JSON"), (b"\xff\xfe", "MALFORMED_JSON"),
        (m2(amount=True), "INVALID_FIELD"), (m2(amount=10.0), "INVALID_FIELD"), (m2(amount=0), "INVALID_FIELD"),
        (m2(seq="2"), "INVALID_FIELD"), (m2(seq=0), "INVALID_FIELD"), (m2(type="transfer"), "UNKNOWN_TYPE"),
        (m2(ts="2026-02-30T22:00:00+06:00"), "INVALID_FIELD"), (m2(ts="2026-12-10T22:00:00Z"), "INVALID_FIELD"),
        (m2(memo=5), "INVALID_FIELD"), (m2(customer=None), "MISSING_FIELD"), (m2(account_id="A-404"), "UNKNOWN_ACCOUNT"),
    ]
    for body, code in cases:
        s, b = await post(c, body)
        check(f"bad input -> {code}", s == 400 and b == {"error": code}, (body if isinstance(body, bytes) else
                                                                          {k: body[k] for k in ("seq", "type")}, s, b))
    s, b = await post(c, m2(extra_field={"x": 1}))
    check("unknown fields ignored", s == 200 and b["balance_after"] == 99990, b)


async def isolation_load(c, nights=40):
    """Many nights at once, each with a 30-request rush on one account."""
    async def night(k):
        sid = f"L{k}"
        await post(c, start_ev(sid, rs=ruleset("empty", [])))
        rush = [money(sid, s, "BILL_PAY", 22 * 60 + 1, "A-1", 7000) for s in range(2, 32)]
        res = await asyncio.gather(*(post(c, e) for e in random.sample(rush, len(rush))))
        ok = sum(b["decision"] == "APPROVE" for _, b in res)
        return ok == 14 and min(b["balance_after"] for _, b in res) == 100000 - 14 * 7000
    t0 = time.time()
    results = await asyncio.gather(*(night(k) for k in range(nights)))
    check("isolation under load", all(results), f"{results.count(False)} nights wrong")
    print(f"isolation/load: {sum(results)}/{nights} nights x 30-request rushes correct in {time.time() - t0:.1f}s")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--nights", type=int, default=60)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=20) as c:
        await targeted(c)
        await isolation_load(c)
        await order_invariance(c, args.nights, args.seed)
    print("\nALL ADVERSARIAL CHECKS PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
