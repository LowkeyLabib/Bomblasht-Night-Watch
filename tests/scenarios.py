import asyncio, json, time, httpx, copy
B="http://localhost:8000"
CUST={"id":"C-1","segment":"SALARIED","age_band":"26-35","account_age_days":100,"last_active_days":1,"avg_monthly_out":1000,"home_geo":"Dhaka"}
def start(sid):
    return {"session_id":sid,"seq":1,"type":"SESSION_START","ts":"2026-12-10T22:00:00+06:00","received_at":"2026-12-10T22:00:00+06:00",
      "config":{"night_start":"2026-12-10T22:00:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":1,"gap_timeout_ms":1500,
      "accounts":[{"account_id":"A-1","customer_id":"C-1","balance":1000},{"account_id":"A-2","customer_id":"C-2","balance":0}],
      "rules":{"version":"x","default":{"decision":"APPROVE","reason":"NONE"},"rules":[]}}}
def bill(sid,seq,amt,minute):
    return {"session_id":sid,"seq":seq,"type":"BILL_PAY","ts":f"2026-12-10T22:{minute:02d}:00+06:00","received_at":f"2026-12-10T22:{minute:02d}:01+06:00",
            "customer":CUST,"account_id":"A-1","amount":amt,"biller_category":"GAS"}
async def main():
    async with httpx.AsyncClient(timeout=10) as c:
        P=lambda e: c.post(B+"/decide",json=e)
        sid="T1"
        r=await P(start(sid)); print("start",r.status_code,r.json())
        # rush: 30 bills of 100 concurrently in random order; only 10 should approve
        import random
        evs=[bill(sid,s,100,min(59,s)) for s in range(2,32)]
        random.shuffle(evs)
        t=time.time()
        rs=await asyncio.gather(*[P(e) for e in evs])
        print("rush took",round(time.time()-t,2))
        res=sorted([(e["seq"],r.json()["decision"],r.json()["balance_after"]) for e,r in zip(evs,rs)])
        print(res[:3],res[9:12],res[-1])
        # duplicate
        r=await P(bill(sid,5,100,5)); print("dup",r.status_code,r.json()["balance_after"])
        e=bill(sid,5,200,5); r=await P(e); print("mismatch",r.status_code,r.json())
        # lost seq 32, send 33 -> should wait ~1.5s
        t=time.time(); r=await P(bill(sid,33,1,59)); print("after gap",r.status_code,r.json()["decision"],round(time.time()-t,2))
        r=await P(bill(sid,32,1,59)); print("late",r.status_code,r.json())
        # validation
        r=await c.post(B+"/decide",content=b"{bad"); print(r.status_code,r.json())
        r=await c.post(B+"/decide",content=b"[1]"); print(r.status_code,r.json())
        e=bill(sid,34,1,59); del e["biller_category"]; r=await P(e); print(r.status_code,r.json())
        e=bill(sid,34,-5,59); r=await P(e); print(r.status_code,r.json())
        e=bill(sid,34,5,59); e["type"]="FOO"; r=await P(e); print(r.status_code,r.json())
        e=bill("nope",34,5,59); r=await P(e); print(r.status_code,r.json())
        e=bill(sid,34,5,59); e["account_id"]="A-9"; r=await P(e); print(r.status_code,r.json())
        e=bill(sid,34,5,59); e["ts"]="2026-12-10 22:00"; r=await P(e); print(r.status_code,r.json())
        e=bill(sid,34,5,59); e["amount"]=5.0; r=await P(e); print(r.status_code,r.json())
        r=await P(bill(sid,34,1,59)); print("34",r.status_code,r.json()["decision"])
asyncio.run(main())
