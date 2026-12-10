import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .engine import ENGINE
from .features import MONEY
from .validate import Invalid, validate_shape

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

@asynccontextmanager
async def lifespan(_app):
    janitor = asyncio.create_task(ENGINE.janitor())  # drops idle sessions so memory stays bounded
    try:
        yield
    finally:
        janitor.cancel()


app = FastAPI(title="Night Watch", lifespan=lifespan)


def _reject_constant(c):
    raise ValueError(c)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"service": "night-watch", "status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    arrival = time.monotonic()  # the 8 s limit counts from here, so compiling gets only what is left
    raw = await request.body()
    try:
        ev = json.loads(raw, parse_constant=_reject_constant)
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    if not isinstance(ev, dict):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    try:
        validate_shape(ev)
        status, body = await ENGINE.handle(ev, arrival)
    except Invalid as e:
        return JSONResponse({"error": e.code}, status_code=e.status)
    except Exception:
        log.exception("unexpected error")
        try:  # money events get a well-formed DECLINE with the current balance, never a bare ACK
            return JSONResponse(ENGINE.error_response(ev))
        except Exception:
            log.exception("error response failed")
            if ev.get("type") in MONEY:
                return JSONResponse({"decision": "DECLINE", "reason_codes": ["NONE"], "matched_rules": [],
                                     "actions": [], "balance_after": 0, "facts": {},
                                     "explanation": "DECLINE: internal error."})
            return JSONResponse({"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    return JSONResponse(body, status_code=status)


@app.post("/debug/compile")
async def debug_compile(request: Request):
    """Test the rule compiler: POST a ruleset {"default":..., "rules":[...]} and see what it compiles to."""
    from .compiler import compile_ruleset
    rs = await request.json()
    try:
        return {"compiled": await compile_ruleset(rs, budget_s=20.0)}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=422)
