"""In-process tests for the service (no server, no LLM). Exits non-zero on any failure.
Usage: python tests/test_fixes.py
"""
import asyncio
import os
import sys
import time
import traceback
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _k in ("GEMINI_API_KEY", "CEREBRAS_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
    os.environ.pop(_k, None)  # never reach a real provider from these tests

import httpx  # noqa: E402

from app import compiler  # noqa: E402
from app import engine as eng  # noqa: E402
from app.main import app  # noqa: E402

TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


class Fail(Exception):
    pass


def check(cond, msg):
    if not cond:
        raise Fail(msg)


CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka"}


def ts(minute, second=0):
    return f"2026-12-10T22:{minute:02d}:{second:02d}+06:00"


def sid():
    return f"U-{uuid.uuid4().hex[:8]}"


def rule(rid, when, decision="DECLINE", reason="MULE_ACTIVITY", priority=10, freeze=False, stop=False):
    """Register an exact compiled rule under a unique text and return the rule as the grader sends it."""
    text = f"test rule {rid} {uuid.uuid4().hex}"
    compiler._fixtures[text] = {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze},
                                "stop": stop}
    return {"id": rid, "priority": priority, "enabled": True, "text": text}


def ruleset(*rules):
    return {"version": "t", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": list(rules)}


def start(s, rules=None, balance=1000, gap_ms=1500):
    return {"session_id": s, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": 5, "gap_timeout_ms": gap_ms,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
                       "rules": rules or ruleset()}}


def bill(s, seq, amount=10, minute=None, **extra):
    m = seq if minute is None else minute
    ev = {"session_id": s, "seq": seq, "type": "BILL_PAY", "ts": ts(m), "received_at": ts(m, 1),
          "customer": CUST, "account_id": "A-1", "amount": amount, "biller_category": "GAS"}
    ev.update(extra)
    return ev


def update(s, seq, rules, minute=None):
    m = seq if minute is None else minute
    return {"session_id": s, "seq": seq, "type": "RULES_UPDATE", "ts": ts(m), "received_at": ts(m), "rules": rules}


async def post(c, ev):
    r = await c.post("/decide", json=ev)
    return r.status_code, r.json()


# ---------------------------------------------------------------- fix 2: timestamps
@test
async def timestamps_only_exact_dhaka_format(c):
    s = sid()
    check(await post(c, start(s)) == (200, eng.ACK), "start")
    bad = ["2026-12-10T16:05:00Z", "2026-12-10T21:05:00+05:00", "2026-12-10T22:05:00-06:00",
           "2026-12-10T22:05:00+0600", "2026-12-10T22:05:00.5+06:00", "2026-12-10T22:05+06:00",
           "2026-12-10 22:05:00+06:00", "2026-12-10t22:05:00+06:00", "2026-12-10T22:05:00",
           "2026-12-10T22:05:00+06:00\n", " 2026-12-10T22:05:00+06:00", "２026-12-10T22:05:00+06:00",
           "2026-02-30T22:05:00+06:00", "2026-13-01T22:05:00+06:00", "2026-12-10T24:00:00+06:00",
           "2026-12-10T22:60:00+06:00", "2026-12-10T22:05:60+06:00", "0000-12-10T22:05:00+06:00",
           "", 20261210, True]
    for v in bad:
        got = await post(c, bill(s, 2, ts=v, received_at="2026-12-31T23:59:59+06:00"))
        check(got == (400, {"error": "INVALID_FIELD"}), f"ts={v!r} gave {got}")
        got = await post(c, bill(s, 2, received_at=v))
        check(got == (400, {"error": "INVALID_FIELD"}), f"received_at={v!r} gave {got}")
    ev = start(sid())
    ev["config"]["night_end"] = "2026-12-11T04:00:00Z"
    check(await post(c, ev) == (400, {"error": "INVALID_FIELD"}), "config timestamp not checked")
    for v in ["2024-02-29T23:59:59+06:00", "2026-12-10T00:00:00+06:00"]:
        code, body = await post(c, bill(s, 2, ts=v, received_at=v))
        check(code == 200 and body["decision"] == "APPROVE", f"valid ts {v} gave {code} {body}")
        s = sid()
        await post(c, start(s))


# ---------------------------------------------------------------- runner
async def main():
    failures = 0
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        for fn in TESTS:
            t0 = time.monotonic()
            try:
                await fn(c)
                print(f"ok   {fn.__name__} ({time.monotonic() - t0:.2f}s)")
            except Exception as e:  # noqa
                failures += 1
                print(f"FAIL {fn.__name__}: {e}")
                if not isinstance(e, Fail):
                    traceback.print_exc()
    print(f"\n{len(TESTS) - failures} ok, {failures} failed")
    return failures


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
