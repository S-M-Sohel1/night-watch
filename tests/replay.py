"""Replay a Night file (e.g. Night_Watch_Night_0.json) and diff against the expected answers.

Usage:
  python -m tests.replay                       # in-process, rules primed from the spec (no API key needed)
  python -m tests.replay --live                # in-process, compile rules with Claude (needs ANTHROPIC_API_KEY)
  python -m tests.replay --url https://x.up.railway.app   # against a deployed service
  python -m tests.replay --file path/to/night.json --session-suffix -2   # fresh session id
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

FIXTURE = Path(__file__).parent / "fixtures" / "Night_Watch_Night_0.json"

# The compiled form of the Night 0 rules, as published in Rule Language §1.7.
# Used only to test the engine without an API key.
SPEC_COMPILED = {
    "R-ATO-02": {
        "when": {"all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                     {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True},
    "R-ATO-03": {
        "when": {"all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False},
}

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")


def rulesets(night: dict):
    for d in night["deliveries"]:
        ev = d["event"]
        if ev.get("type") == "SESSION_START":
            yield ev["config"]["rules"]
        elif ev.get("type") == "RULES_UPDATE":
            yield ev["rules"]


def compare(exp_status: int, exp: dict, status: int, got: dict) -> list[str]:
    diffs = []
    if status != exp_status:
        diffs.append(f"status {status} != {exp_status}")
    if "error" in exp:
        if got.get("error") != exp["error"]:
            diffs.append(f"error {got.get('error')} != {exp['error']}")
        return diffs
    for k in GRADED:
        if k == "facts":
            for fk, fv in (exp.get("facts") or {}).items():
                gv = (got.get("facts") or {}).get(fk)
                if gv != fv or type(gv) is not type(fv):
                    diffs.append(f"facts.{fk} {gv!r} != {fv!r}")
            continue
        if k in exp and got.get(k) != exp[k]:
            diffs.append(f"{k} {got.get(k)!r} != {exp[k]!r}")
    return diffs


async def run(night: dict, client: httpx.AsyncClient, suffix: str) -> int:
    deliveries = night["deliveries"]
    for d in deliveries:
        d["event"]["session_id"] = d["event"]["session_id"] + suffix

    async def send(d):
        r = await client.post("/decide", json=d["event"], timeout=10)
        return d, r.status_code, r.json()

    results = []
    i = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "seq":
            results.append(await send(d))
            i += 1
            continue
        # a wave of concurrent deliveries (out of order, duplicates, rush)
        wave, block = d["wave"], d.get("block")
        group = []
        while i < len(deliveries) and deliveries[i].get("wave") == wave and deliveries[i].get("block") == block:
            group.append(deliveries[i])
            i += 1
        seqs = {g["event"]["seq"] for g in group}
        for w in night.get("waves", []):
            if set(w.get("order", [])) == seqs:  # send in the grader's order
                pos = {s: k for k, s in enumerate(w["order"])}
                group.sort(key=lambda g: pos[g["event"]["seq"]])
                break

        async def staggered(k, dd):
            await asyncio.sleep(0.03 * k)
            return await send(dd)
        results.extend(await asyncio.gather(*(staggered(k, dd) for k, dd in enumerate(group))))

    failures = 0
    for d, status, body in sorted(results, key=lambda x: x[0]["event"]["seq"]):
        diffs = compare(d["status"], d["body"], status, body)
        mark = "OK  " if not diffs else "FAIL"
        failures += bool(diffs)
        print(f"{mark} seq {d['event']['seq']:>3} {d['event']['type']:<15} {'; '.join(diffs)}")
        if diffs:
            print("     got:", json.dumps(body))
    print(f"\n{len(results) - failures}/{len(results)} deliveries match")
    return failures


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=str(FIXTURE))
    ap.add_argument("--url")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--session-suffix", default="")
    args = ap.parse_args()
    night = json.loads(Path(args.file).read_text(encoding="utf-8"))

    if args.url:
        async with httpx.AsyncClient(base_url=args.url.rstrip("/")) as c:
            return await run(night, c, args.session_suffix)

    from app import compiler
    from app.main import app
    if not args.live:
        for rs in rulesets(night):
            for r in rs["rules"]:
                if r["id"] in SPEC_COMPILED:
                    compiler.prime(r["text"], SPEC_COMPILED[r["id"]])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await run(night, c, args.session_suffix)


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
