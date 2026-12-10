"""Harder rule texts in the desk's conventions (Rule Language §1.7), with the
expected compiled rule. Written by us to stress the compiler; not from the grader.

Run: python -m tests.rule_cases            (needs NW_API_KEY / ANTHROPIC_API_KEY)
     python -m tests.rule_cases --repeat 2 (run each case twice to catch flakiness)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time

from app import compiler
from app.compiler import KNOWN_FACTS

U = "<undefined>"


def L(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def R(when, decision, reason, freeze=False, stop=False):
    return {"when": when, "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


CASES = [
    ("outcome first, nested either/or, freeze",
     "Decline it as mule activity and freeze the account, and don't check any further rules, when all of these hold: "
     "the number of different accounts that sent transfers to this same payee account in the 60 minutes before this one, "
     "this one included, is 3 or more; the payee's account is something other than \"X-000\"; and either it's sent by RTGS "
     "or the amount is more than 20000 Taka.",
     R({"all": [L("f.senders_to_cp_60m", "gte", 3),
                L("event.counterparty.account_id", "neq", "X-000"),
                {"any": [L("event.rail", "eq", "RTGS"), L("event.amount", "gt", 20000)]}]},
       "DECLINE", "MULE_ACTIVITY", True, True)),

    ("not over a group, approve with no fraud reason",
     "If it is not the case that both the customer is an elderly customer and the hour on a Dhaka clock when it happened is 0 or more "
     "and less than 6, approve it with no fraud reason and keep checking the rest.",
     R({"not": {"all": [L("event.customer.segment", "eq", "ELDERLY"),
                        L("txn.hour", "gte", 0), L("txn.hour", "lt", 6)]}},
       "APPROVE", "NONE")),

    ("memo contains_any with Bangla, age band",
     "Hold it for the analysts as a social engineering scam, and keep checking the rest, if the memo contains any of "
     "these, ignoring case: \"lottery\", \"পুরস্কার\", \"bonus\", and the customer is aged 60 or more.",
     R({"all": [L("event.memo", "contains_any", ["lottery", "পুরস্কার", "bonus"]),
                L("event.customer.age_band", "eq", "60+")]},
       "HOLD", "SOCIAL_ENGINEERING_SCAM")),

    ("typed values: the number 1, the string",
     "If whether the payee is new equals the number 1, or the amount equals the string \"7000\", decline it as an "
     "account takeover and don't check any further rules.",
     R({"any": [L("counterparty.is_new", "eq", 1), L("event.amount", "eq", "7000")]},
       "DECLINE", "ACCOUNT_TAKEOVER", False, True)),

    ("empty list and empty group",
     "When the merchant's country is one of an empty list of values, which is never true, or all of an empty list of "
     "conditions are met, which is always true, approve it with no fraud reason and keep checking the rest.",
     R({"any": [L("event.merchant.country", "in", []), {"all": []}]}, "APPROVE", "NONE")),

    ("undefined fact: risk score",
     "If the customer's device risk score is 80 or more, decline it as an account takeover, freeze the account, and "
     "don't check any further rules.",
     R(L(U, "gte", 80), "DECLINE", "ACCOUNT_TAKEOVER", True, True)),

    ("undefined window: failed logins in 50 minutes",
     "Hold it for the analysts as an account takeover and keep checking the rest if the customer has failed to log in "
     "3 or more times in the 50 minutes before this event.",
     R(L(U, "gte", 3), "HOLD", "ACCOUNT_TAKEOVER")),

    ("is none of with one element, card features",
     "If the merchant's country is none of these: \"BD\", and the same card already made 3 or more card payments of "
     "100 Taka or less in the 10 minutes before this one, decline it as card testing and keep checking the rest.",
     R({"all": [L("event.merchant.country", "not_in", ["BD"]), L("f.small_card_10m", "gte", 3)]},
       "DECLINE", "CARD_TESTING")),

    ("customer vs account cash-outs, is missing or null",
     "Decline it as mule activity and keep checking the rest when the customer made at least 2 MFS cash-outs in the "
     "60 minutes before this one and the memo is missing or null.",
     R({"all": [L("f.cash_count_60m", "gte", 2), L("event.memo", "is_missing")]}, "DECLINE", "MULE_ACTIVITY")),

    ("dormant: last active, balance share, inclusive sum",
     "Three things together: the customer was last active 365 days or more before tonight, the amount is at least "
     "90 percent of the customer's average monthly outgoing amount, and the outgoing payments (transfers, MFS "
     "cash-outs, card payments or bill payments) from this account in the 30 minutes before this one, this one "
     "included, add up to more than 50000 Taka. Then decline it as a dormant reactivation and don't check any further rules.",
     R({"all": [L("event.customer.last_active_days", "gte", 365),
                L("txn.amount_pct_of_monthly_avg", "gte", 90),
                L("f.out_sum_30m_inc", "gt", 50000)]},
       "DECLINE", "DORMANT_REACTIVATION", False, True)),

    ("booleans false, geo, negative number",
     "If whether the payment is made from the customer's home city equals false, "
     "and the account balance before it is -5 or more, hold it for the analysts as an account takeover and keep checking the rest.",
     R({"all": [L("txn.geo_is_home", "eq", False), L("account.balance", "gte", -5)]}, "HOLD", "ACCOUNT_TAKEOVER")),

    ("new device, password reset method, beneficiary minutes",
     "Decline it as an account takeover, freeze the account and don't check any further rules if any one of these: "
     "the customer's latest password reset was done by \"CALL_CENTER\"; the payee was added as a beneficiary 10 minutes "
     "ago or less; or both the device used is equal to \"D-77\" and the customer's latest device "
     "change was less than 30 minutes ago.",
     R({"any": [L("f.last_reset_method", "eq", "CALL_CENTER"),
                L("counterparty.mins_since_beneficiary_add", "lte", 10),
                {"all": [L("event.device_id", "eq", "D-77"), L("f.mins_since_device_change", "lt", 30)]}]},
       "DECLINE", "ACCOUNT_TAKEOVER", True, True)),

    ("confirmed fraud payee, payers excluding current",
     "If whether the analysts have confirmed this payee as a fraudster is true, or the number of different accounts that sent "
     "earlier transfers to the same payee in the 60 minutes before this one, not counting this one, is more than 4, "
     "decline it as mule activity and don't check any further rules.",
     R({"any": [L("counterparty.confirmed_fraud", "eq", True), L("f.payers_60m", "gt", 4)]},
       "DECLINE", "MULE_ACTIVITY", False, True)),

    ("event type in list, entry mode, largest card amount",
     "When it's a card payment made online, and the largest card payment on the same card in the 120 minutes before "
     "this one, this one included, is 5000 or more, hold it for the analysts as card testing and keep checking the rest.",
     R({"all": [L("event.type", "eq", "CARD_TXN"), L("event.entry_mode", "eq", "ONLINE"),
                L("f.card_max_120m", "gte", 5000)]},
       "HOLD", "CARD_TESTING")),
]

LOOSE_VALUE: set = set()


def normalize(c, name=""):
    if isinstance(c, dict) and ("all" in c or "any" in c):
        k = "all" if "all" in c else "any"
        return {k: [normalize(x, name) for x in c[k]]}
    if isinstance(c, dict) and "not" in c:
        return {"not": normalize(c["not"], name)}
    fact = c["fact"]
    known = fact in KNOWN_FACTS or fact.startswith("event.")
    out = {"fact": fact if known else U, "op": c["op"],
           "value": None if c["op"] == "is_missing" else c.get("value")}
    if (name, fact) in LOOSE_VALUE:
        out["value"] = U
    return out


def same(a, b) -> bool:
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False)


async def run_case(name, text, exp):
    t0 = time.time()
    try:
        got = await compiler._compile_text(text)
    except Exception as e:
        return name, time.time() - t0, False, f"ERROR {e}"
    dt = time.time() - t0
    g = dict(got, when=normalize(got["when"], name))
    e = dict(exp, when=normalize(exp["when"], name))
    ok = same(g, e)
    return name, dt, ok, None if ok else json.dumps(got, ensure_ascii=False)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()
    print(f"model={compiler.MODEL} effort={compiler.EFFORT or 'default'} base={compiler.BASE_URL}")
    jobs = [run_case(n, t, e) for _ in range(args.repeat) for n, t, e in CASES]
    results = await asyncio.gather(*jobs)
    passed = 0
    for name, dt, ok, detail in results:
        passed += ok
        print(f"{'OK  ' if ok else 'FAIL'} {dt:5.1f}s  {name}")
        if detail:
            print("      got:", detail)
    times = sorted(r[1] for r in results)
    print(f"\n{passed}/{len(results)} correct; latency median {times[len(times)//2]:.1f}s, max {times[-1]:.1f}s")


if __name__ == "__main__":
    asyncio.run(main())
