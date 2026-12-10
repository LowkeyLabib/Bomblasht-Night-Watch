"""End-to-end scenarios against a running service. Exits non-zero on the first failure.
Usage: python tests/scenarios.py [http://localhost:8000]
"""
import asyncio
import random
import sys
import time
import uuid

import httpx

B = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka"}


def start(sid):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START",
            "ts": "2026-12-10T22:00:00+06:00", "received_at": "2026-12-10T22:00:00+06:00",
            "config": {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                       "hold_capacity_per_hour": 1, "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
                       "rules": {"version": "x", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}}


def bill(sid, seq, amt, minute):
    return {"session_id": sid, "seq": seq, "type": "BILL_PAY",
            "ts": f"2026-12-10T22:{minute:02d}:00+06:00", "received_at": f"2026-12-10T22:{minute:02d}:01+06:00",
            "customer": CUST, "account_id": "A-1", "amount": amt, "biller_category": "GAS"}


def expect(label, cond, detail=""):
    if not cond:
        print(f"FAIL {label} {detail}")
        sys.exit(1)
    print(f"ok   {label}")


async def main():
    sid = f"T-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(timeout=10) as c:
        P = lambda e: c.post(B + "/decide", json=e)

        r = await P(start(sid))
        expect("session start ACK", r.status_code == 200 and r.json()["decision"] == "ACK", r.text)

        # rush: 30 bills of 100 against a balance of 1000, sent concurrently in random order
        evs = [bill(sid, s, 100, min(59, s)) for s in range(2, 32)]
        random.shuffle(evs)
        rs = await asyncio.gather(*[P(e) for e in evs])
        res = {e["seq"]: r.json() for e, r in zip(evs, rs)}
        expect("rush all 200", all(r.status_code == 200 for r in rs))
        approved = [q for q in sorted(res) if res[q]["decision"] == "APPROVE"]
        expect("rush approves exactly seq 2..11", approved == list(range(2, 12)), approved)
        expect("rush balances count down 900..0",
               [res[q]["balance_after"] for q in range(2, 12)] == list(range(900, -1, -100)))
        expect("rush declines seq 12..31 as INSUFFICIENT_FUNDS",
               all(res[q]["decision"] == "DECLINE" and res[q]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
                   and res[q]["balance_after"] == 0 for q in range(12, 32)))

        # duplicates
        r = await P(bill(sid, 5, 100, 5))
        expect("duplicate replays first answer", r.status_code == 200 and r.json() == res[5], r.text)
        r = await P(bill(sid, 5, 200, 5))
        expect("changed payload -> 409 PAYLOAD_MISMATCH",
               r.status_code == 409 and r.json() == {"error": "PAYLOAD_MISMATCH"}, r.text)

        # seq 32 is lost: seq 33 waits for the gap timeout, then 32 is given up
        t = time.time()
        r = await P(bill(sid, 33, 1, 59))
        waited = time.time() - t
        expect("after gap: 33 processed", r.status_code == 200 and r.json()["decision"] == "DECLINE", r.text)
        expect("after gap: waited ~1.5 s", 1.4 <= waited <= 2.5, f"waited {waited:.2f}s")
        r = await P(bill(sid, 32, 1, 59))
        expect("late seq 32 -> 409 STALE_SEQ", r.status_code == 409 and r.json() == {"error": "STALE_SEQ"}, r.text)

        # validation
        async def bad(label, status, code, ev=None, raw=None):
            rr = await (c.post(B + "/decide", content=raw) if raw is not None else P(ev))
            expect(label, rr.status_code == status and rr.json() == {"error": code}, f"{rr.status_code} {rr.text}")

        await bad("broken JSON", 400, "MALFORMED_JSON", raw=b"{bad")
        await bad("JSON array", 400, "MALFORMED_JSON", raw=b"[1]")
        e = bill(sid, 34, 1, 59); del e["biller_category"]
        await bad("missing field", 400, "MISSING_FIELD", e)
        e = bill(sid, 34, 1, 59); e["biller_category"] = None
        await bad("null field", 400, "MISSING_FIELD", e)
        await bad("negative amount", 400, "INVALID_FIELD", bill(sid, 34, -5, 59))
        e = bill(sid, 34, 5, 59); e["amount"] = 5.0
        await bad("float amount", 400, "INVALID_FIELD", e)
        e = bill(sid, 34, 5, 59); e["type"] = "FOO"
        await bad("unknown type", 400, "UNKNOWN_TYPE", e)
        await bad("unknown session", 400, "UNKNOWN_SESSION", bill(f"nope-{sid}", 34, 5, 59))
        e = bill(sid, 34, 5, 59); e["account_id"] = "A-9"
        await bad("unknown account", 400, "UNKNOWN_ACCOUNT", e)
        e = bill(sid, 34, 5, 59); e["ts"] = "2026-12-10 22:00"
        await bad("malformed ts", 400, "INVALID_FIELD", e)

        r = await P(bill(sid, 34, 1, 59))
        expect("seq 34 still accepted after invalid attempts", r.status_code == 200 and r.json()["decision"] == "DECLINE", r.text)
    print("\nall scenarios passed")


asyncio.run(main())
