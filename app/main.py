"""Night Watch: real-time fraud rule engine (Byte City AI Hackathon, Mission 01)."""
from __future__ import annotations

import asyncio
import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .features import MONEY_IN, MONEY_OUT
from .session import Registry, Reply, err
from .validation import Invalid, validate

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch")
registry = Registry()


def respond(reply: Reply) -> JSONResponse:
    return JSONResponse(reply.body, status_code=reply.status)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.on_event("startup")
async def _start_gc() -> None:
    async def loop() -> None:
        while True:
            await asyncio.sleep(600)
            registry.gc(max_idle_s=12 * 3600)
    asyncio.get_running_loop().create_task(loop())


async def decide_event(raw: bytes) -> Reply:
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    try:
        validate(ev)
    except Invalid as e:
        return err(400, e.code)

    if ev["type"] == "SESSION_START":
        return await registry.start(ev)

    session = registry.sessions.get(ev["session_id"])
    if session is None:
        return err(400, "UNKNOWN_SESSION")
    t = ev["type"]
    if t in MONEY_IN or t in MONEY_OUT:
        accounts = session.balances
        if ev["account_id"] not in accounts:
            return err(400, "UNKNOWN_ACCOUNT")
        if t == "TRANSFER" and ev["rail"] == "INTERNAL" \
                and ev["counterparty"]["account_id"] not in accounts:
            return err(400, "UNKNOWN_ACCOUNT")
    return await session.submit(ev)


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    raw = await request.body()
    try:
        reply = await decide_event(raw)
    except Exception:
        log.exception("unhandled error")
        reply = Reply(200, {"decision": "ACK", "reason_codes": ["NONE"],
                            "matched_rules": [], "actions": []})
    return respond(reply)
