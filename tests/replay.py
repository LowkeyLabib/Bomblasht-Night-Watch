"""Replay a Night file against a running service and diff the answers.
Usage: python tests/replay.py http://localhost:8000 tests/Night_Watch_Night_0.json [--session-suffix X]
"""
import asyncio, json, sys, time, uuid
import httpx

async def main(base, path, suffix):
    d = json.load(open(path))
    deliveries = d["deliveries"]
    sid_map = {}
    def fix(ev):
        ev = json.loads(json.dumps(ev))
        sid = ev.get("session_id")
        if sid is not None:
            ev["session_id"] = sid_map.setdefault(sid, f"{sid}-{suffix}")
        return ev
    ok = bad = 0
    async with httpx.AsyncClient(timeout=10) as c:
        i = 0
        while i < len(deliveries):
            dl = deliveries[i]
            if dl.get("wave") == "seq":
                group = [dl]; i += 1
            else:
                block = dl.get("block"); group = []
                while i < len(deliveries) and deliveries[i].get("wave") == dl.get("wave") and deliveries[i].get("block") == block:
                    group.append(deliveries[i]); i += 1
            async def send(x, delay):
                await asyncio.sleep(delay)
                t0 = time.monotonic()
                if "raw" in x:
                    r = await c.post(base + "/decide", content=x["raw"], headers={"content-type": "application/json"})
                else:
                    r = await c.post(base + "/decide", json=fix(x["event"]))
                return x, r, time.monotonic() - t0
            res = await asyncio.gather(*[send(x, k * 0.03) for k, x in enumerate(group)])
            for x, r, took in res:
                exp_s, exp_b = x.get("status"), x.get("body")
                got = r.json()
                diffs = []
                if r.status_code != exp_s: diffs.append(f"status {r.status_code} != {exp_s}")
                for k, v in (exp_b or {}).items():
                    if k == "explanation": continue
                    if k == "facts":
                        for fk, fv in v.items():
                            if (got.get("facts") or {}).get(fk, "<absent>") != fv:
                                diffs.append(f"facts.{fk}: {(got.get('facts') or {}).get(fk, '<absent>')} != {fv}")
                    elif got.get(k) != v:
                        diffs.append(f"{k}: {got.get(k)} != {v}")
                seq = x.get("event", {}).get("seq")
                typ = x.get("event", {}).get("type", "raw")
                if diffs:
                    bad += 1; print(f"FAIL seq {seq} {typ} ({took:.2f}s): {diffs}")
                else:
                    ok += 1; print(f"ok   seq {seq} {typ} ({took:.2f}s): {got.get('decision', got.get('error'))}")
    print(f"\n{ok} ok, {bad} failed")
    return bad

if __name__ == "__main__":
    base, path = sys.argv[1], sys.argv[2]
    suffix = sys.argv[3] if len(sys.argv) > 3 else uuid.uuid4().hex[:6]
    sys.exit(1 if asyncio.run(main(base, path, suffix)) else 0)
