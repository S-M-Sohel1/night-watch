"""Turn the desk's spoken English rules into exact compiled rules with Claude.

Each rule text is compiled once and cached by its exact text, so a ruleset
that repeats a text (or a duplicate delivery) costs nothing. All rules of a
ruleset are compiled in parallel. Compilation may start as soon as a
RULES_UPDATE arrives, before its turn in the night (see session.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re

import anthropic

from .features import BUILTINS, FEATURES
from .rules import DECISIONS, REASONS, validate_condition

log = logging.getLogger("nightwatch.compiler")

# TokenHarbor serves Claude through the Anthropic Messages API format, so the
# official SDK is used with a different base URL.
BASE_URL = os.environ.get("NW_BASE_URL", "https://tokenharbor.ai")
API_KEY = os.environ.get("NW_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")
MODEL = os.environ.get("NW_MODEL", "claude-haiku-5.5")
EFFORT = os.environ.get("NW_EFFORT", "")  # "", low, medium, high; "" = model default
COMPILE_TIMEOUT_S = float(os.environ.get("NW_COMPILE_TIMEOUT", "6.5"))

_client: anthropic.AsyncAnthropic | None = None
_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Task] = {}


def client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic(api_key=API_KEY, base_url=BASE_URL or None,
                                           max_retries=1, timeout=COMPILE_TIMEOUT_S)
    return _client


FEATURE_DOCS = """
Features (history of tonight; "earlier" = already-processed events of the night; window [t-W, t] both ends included):
OUT4 below means "outgoing payments: transfers, MFS cash-outs, card payments or bill payments".
f.agents_90m: number of different agent ids among MFS cash-outs of the same account in the 90 minutes before; current event also counts.
f.bills_20m: number of earlier bill payments of the same account in the 20 minutes before; current not counted.
f.card_30m: number of earlier card payments of the same card in the 30 minutes before.
f.card_cnt_5m: number of earlier card payments of the same card in the 5 minutes before.
f.card_count_10m: number of earlier card payments of the same card in the 10 minutes before.
f.card_txn_15m: number of earlier card payments of the same card in the 15 minutes before.
f.card_max_120m: largest amount among card payments of the same card in the 120 minutes before; current also counts.
f.card_max_30m: largest amount among earlier card payments of the same card in the 30 minutes before; current not counted.
f.cash_count_60m: number of earlier MFS cash-outs of the same CUSTOMER in the 60 minutes before.
f.cash_max_45m: largest amount among earlier MFS cash-outs of the same account in the 45 minutes before.
f.cashouts_10m: number of earlier MFS cash-outs of the same ACCOUNT in the 10 minutes before.
f.cp_senders_30m: number of different sending accounts among transfers to the same payee account in the 30 minutes before; current also counts.
f.cust_amt_60m: sum of amounts over earlier transfers or logins of the same customer in the 60 minutes before.
f.dev_big_60m: number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 minutes before.
f.dev_fail_30m: number of earlier failed logins on the same DEVICE in the 30 minutes before.
f.dev_people_60m: number of different customers among earlier logins or transfers on the same device in the 60 minutes before.
f.devices_60m: number of different devices among earlier logins of the same customer in the 60 minutes before.
f.failed_25m: number of earlier failed logins of the same customer in the 25 minutes before.
f.failed_logins_{N}m with N in 20, 30, 45, 60: number of earlier failed logins of the same customer in the N minutes before.
f.last_memo: memo of the latest earlier TRANSFER of the same account.
f.last_out_memo: memo of the latest earlier transfer or MFS cash-out of the same account.
f.last_reset_method: method of the latest earlier password reset of the same customer.
f.mins_since_device_change: whole minutes since the customer's latest device change.
f.mins_since_fail: whole minutes since the customer's latest failed login.
f.mins_since_login: whole minutes since the customer's latest successful login.
f.mins_since_out: whole minutes since the account's latest OUT4 payment.
f.mins_since_reset: whole minutes since the customer's latest password reset.
f.mins_since_sim_swap: whole minutes since the customer's latest SIM swap.
f.new_device: the new device id of the customer's latest device change.
f.out_cnt_60m: number of earlier OUT4 payments of the same account in the 60 minutes before.
f.out_count_{N}m with N in 10, 15, 20, 25, 30: number of earlier OUT4 payments of the same account in the N minutes before.
f.out_new_sum_90m: sum of amounts over earlier transfers of the same account to payees never paid before, in the 90 minutes before.
f.out_sum_30m_inc: sum of amounts over OUT4 payments of the same account in the 30 minutes before; current ALSO counts.
f.out_sum_{N}m with N in 15, 30, 60, 90: sum of amounts over earlier OUT4 payments of the same account in the N minutes before; current not counted.
f.payers_60m: number of different sending accounts among EARLIER transfers to the same payee in the 60 minutes before; current NOT counted.
f.senders_15m: number of different sending accounts among transfers to the same payee in the 15 minutes before; current also counts.
f.senders_to_cp_60m: number of different sending accounts among transfers to the same payee in the 60 minutes before; current ALSO counts.
f.small_card_10m: number of earlier card payments of the same card with amount at most 100 in the 10 minutes before.
f.tr_max_60m: largest amount among earlier TRANSFERS of the same account in the 60 minutes before.
"""

BUILTIN_DOCS = """
Built-in facts:
account.balance: what the customer could still spend from the account just before this event.
txn.hour: hour on a Dhaka clock when the event happened, 0-23.
txn.geo_is_home: boolean, the event's place is exactly the customer's home city.
txn.amount_pct_of_monthly_avg: floor(amount*100/max(1, average monthly outgoing)).
counterparty.is_new: boolean, a transfer to a payee this customer has never paid before.
counterparty.first_seen_days: days ago the customer first paid this payee.
counterparty.confirmed_fraud: boolean, analysts confirmed this payee as a fraudster.
counterparty.mins_since_beneficiary_add: whole minutes since this customer last added this payee as a beneficiary.
"""

EVENT_DOCS = """
Event fields (current event): event.type (LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD,
TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT), event.amount,
event.account_id, event.customer.id, event.customer.segment (STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL),
event.customer.age_band ("18-25","26-35","36-45","46-59","60+"), event.customer.account_age_days,
event.customer.last_active_days, event.customer.avg_monthly_out, event.customer.home_geo, event.geo,
event.device_id, event.rail (NPSB, BEFTN, RTGS, INTERNAL), event.memo, event.counterparty.account_id,
event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id,
event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode (ONLINE, POS),
event.biller_category, event.source, event.source_country, event.success, event.old_device_id,
event.new_device_id, event.method, event.beneficiary.account_id, event.beneficiary.bank,
event.beneficiary.name, event.ref_seq, event.verdict (FRAUD, LEGIT).
"""

SYSTEM = f"""You translate one bank fraud rule, spoken in English by a risk desk, into an exact JSON rule.

Output ONLY a JSON object, no prose, no code fence:
{{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE",
  "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE",
  "freeze": true|false, "stop": true|false}}
condition = {{"fact": <keyword>, "op": <op>, "value": <value>}} | {{"all": [conditions]}} | {{"any": [conditions]}} | {{"not": condition}}
ops: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing (value null for is_missing).

Keyword table (use exactly these names):
{EVENT_DOCS}
{BUILTIN_DOCS}
{FEATURE_DOCS}

How the desk speaks (follow exactly):
- "X or more"/"at least X" = gte. "X or less"/"no more than X" = lte. "more than X" = gt. "less than X" = lt.
- "is not equal to"/"is something other than" = neq. "it is not the case that ..." = not over that whole group.
- "is missing or null" = is_missing. "is one of" = in. "is none of" = not_in. "contains any of these, ignoring case" = contains_any.
- "the customer's SIM was swapped N minutes ago or less" = f.mins_since_sim_swap lte N.
- "a transfer to a payee they have never paid before" = counterparty.is_new eq true.
- Booleans are true/false; when the desk names a type ("the number 1", "the string \\"7000\\"") keep that exact JSON type.
  Numbers are integers exactly as written (may be negative). Quoted text values are kept exactly (case, spaces, Bangla).
- Plain-word enum values map to the exact enum: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+".
- Event types said in words map to event.type values (e.g. "it's an MFS cash-out" -> event.type eq "MFS_CASHOUT").
- Empty lists/groups: "one of an empty list of values" -> in []; "all of an empty list of conditions" -> {{"all": []}}; "any of an empty list" -> {{"any": []}}.
- Fields of the CURRENT event always carry the "event." prefix: "the payee's account" -> event.counterparty.account_id,
  "the memo" / "the memo on this payment" -> event.memo, "the amount" -> event.amount. The only counterparty.* keywords
  without the prefix are the four built-ins (is_new, first_seen_days, confirmed_fraud, mins_since_beneficiary_add).
- f.last_memo / f.last_out_memo / f.last_reset_method / f.new_device are ONLY for text that explicitly speaks of an
  EARLIER event ("the memo of the latest earlier transfer"); a plain "the memo" is event.memo.
- Match each described quantity to the ONE keyword whose definition fits exactly (event types, key such as account vs customer vs card vs device vs payee, window, whether the current event counts).
- If the text describes something the keyword table does NOT define (a risk score, a window that does not exist such as failed logins in 50 minutes), still emit a leaf using a made-up name: use the pattern name with that window (e.g. "f.failed_logins_50m") or "undefined.<short_name>". Never substitute a near match.
- Outcome: decline/hold/approve; "as an account takeover" etc.; "with no fraud reason" = NONE; "and freeze the account" = freeze true (otherwise false);
  "don't check any further rules" = stop true; "keep checking the rest" = stop false.
- Do not add anything that is not said. Do not drop anything that is said.

Example:
TEXT: If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.
JSON: {{"when": {{"all": [{{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, {{"fact": "counterparty.is_new", "op": "eq", "value": true}}, {{"any": [{{"fact": "event.amount", "op": "gte", "value": 50000}}, {{"fact": "f.out_count_10m", "op": "gte", "value": 1}}]}}]}}, "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true, "stop": true}}
"""


def _extract_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON in model output")
    return json.loads(m.group(0))


EVENT_FIELDS = set(re.findall(r"event\.([a-z_.]+[a-z_])", EVENT_DOCS))


def _fix_prefixes(cond: dict) -> None:
    """A bare event field ("counterparty.account_id", "amount") is never a keyword
    and no built-in shares its name, so it can only mean event.<field>."""
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                _fix_prefixes(c)
            return
    if "not" in cond:
        _fix_prefixes(cond["not"])
        return
    f = cond.get("fact")
    if isinstance(f, str) and f not in KNOWN_FACTS and not f.startswith(("event.", "f.")) \
            and f in EVENT_FIELDS:
        cond["fact"] = "event." + f


def _check(obj: dict) -> dict:
    validate_condition(obj["when"])
    _fix_prefixes(obj["when"])
    if obj["decision"] not in DECISIONS or obj["reason"] not in REASONS:
        raise ValueError("bad outcome")
    obj["freeze"] = bool(obj.get("freeze")) and obj["decision"] == "DECLINE"
    obj["stop"] = bool(obj["stop"])
    return obj


async def _compile_text(text: str) -> dict:
    last_err: Exception | None = None
    for _ in range(2):
        extra = {"output_config": {"effort": EFFORT}} if EFFORT else {}
        resp = await client().messages.create(
            model=MODEL,
            max_tokens=4000,
            **extra,
            system=SYSTEM,
            messages=[{"role": "user", "content": f"TEXT: {text}\nJSON:"}],
        )
        if resp.stop_reason == "refusal":
            raise ValueError("model refused")
        out = "".join(b.text for b in resp.content if b.type == "text")
        try:
            return _check(_extract_json(out))
        except (ValueError, KeyError, TypeError) as e:
            last_err = e
            log.warning("bad compile output for %r: %s", text[:80], e)
    raise ValueError(f"compile failed: {last_err}")


def prime(text: str, compiled: dict) -> None:
    """Seed the cache (used by tests)."""
    _cache[text] = _check(dict(compiled))


def start(text: str) -> asyncio.Task:
    """Start (or join) compilation of one rule text in the background."""
    if text in _cache:
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(_cache[text])
        return fut  # type: ignore[return-value]
    task = _inflight.get(text)
    if task is None:
        async def run() -> dict:
            try:
                res = await _compile_text(text)
                _cache[text] = res
                return res
            finally:
                _inflight.pop(text, None)
        task = asyncio.get_running_loop().create_task(run())
        _inflight[text] = task
    return task


async def compile_texts(texts: list[str], timeout: float = COMPILE_TIMEOUT_S) -> list[dict]:
    """Compile all texts in parallel; raise on any failure or timeout.

    A timeout does not cancel the background tasks, so a duplicate delivery or
    a later ruleset with the same text can still use the finished result.
    """
    tasks = [start(t) for t in texts]
    done = await asyncio.wait_for(asyncio.gather(*[asyncio.shield(t) for t in tasks]), timeout)
    return list(done)


KNOWN_FACTS = set(FEATURES) | BUILTINS
