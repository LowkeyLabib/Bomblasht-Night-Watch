"""In-process tests for the service (no server, no LLM). Exits non-zero on any failure.
Usage: python tests/test_fixes.py
"""
import asyncio
import json
import os
import sys
import time
import traceback
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _k in ("GEMINI_API_KEY", "CEREBRAS_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "TOKENSBD_API_KEY"):
    os.environ.pop(_k, None)  # never reach a real provider from these tests

import httpx  # noqa: E402

from app import compiler  # noqa: E402
from app import engine as eng  # noqa: E402
from app import main as main_mod  # noqa: E402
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


# ---------------------------------------------------------------- fix 3: event.* facts
@test
async def event_facts_limited_to_keyword_table(c):
    s = sid()
    T = ts(2)
    leafs = [  # (id, condition, should it match?)
        ("E01", {"fact": "event.amount", "op": "eq", "value": 10}, True),
        ("E02", {"fact": "event.customer.segment", "op": "eq", "value": "SALARIED"}, True),
        ("E03", {"fact": "event.biller_category", "op": "eq", "value": "GAS"}, True),
        ("E04", {"fact": "event.received_at", "op": "is_missing", "value": None}, True),
        ("E05", {"fact": "event.session_id", "op": "is_missing", "value": None}, True),
        ("E06", {"fact": "event.seq", "op": "gte", "value": 1}, False),
        ("E07", {"fact": "event.ts", "op": "eq", "value": T}, False),
        ("E08", {"not": {"fact": "event.ts", "op": "eq", "value": T}}, True),
        ("E09", {"fact": "event.promo", "op": "eq", "value": "x"}, False),
        ("E10", {"fact": "event.customer.nickname", "op": "eq", "value": "x"}, False),
        ("E11", {"fact": "event.merchant.category", "op": "is_missing", "value": None}, True),
    ]
    rules = [rule(rid, cond, decision="APPROVE", reason="NONE", priority=i) for i, (rid, cond, _) in enumerate(leafs)]
    check(await post(c, start(s, ruleset(*rules))) == (200, eng.ACK), "start")
    ev = bill(s, 2, amount=10, minute=2, promo="x")
    ev["customer"] = dict(CUST, nickname="x")
    code, body = await post(c, ev)
    check(code == 200, f"{code} {body}")
    want = [rid for rid, _, m in leafs if m]
    check(body["matched_rules"] == want, f"matched {body['matched_rules']} want {want}")
    check(body["facts"] == {}, f"event.* must not be echoed in facts: {body['facts']}")


@test
async def event_fields_match_spec_table(c):
    from app.features import EVENT_FIELDS
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs",
                        "Night_Watch_Rule_Language.txt")
    if not os.path.exists(path):
        print("     (docs/ not present, spec comparison skipped)")
        return
    import re
    text = open(path, encoding="utf-8").read()
    table = text[text.index("Event fields\nRead from the current event"):text.index("Built-in facts\n\n Keyword")]
    spec = set(re.findall(r"^ event\.([a-z_.]+)\s", table, re.M))
    check(len(spec) == 36 and spec == set(EVENT_FIELDS), f"spec-only {spec - EVENT_FIELDS}, code-only {EVENT_FIELDS - spec}")


# ---------------------------------------------------------------- fix 4: internal errors
@test
async def engine_error_stores_decline_and_keeps_history(c):
    s = sid()
    cnt = rule("R-CNT", {"fact": "f.out_count_10m", "op": "gte", "value": 0}, decision="APPROVE", reason="NONE")
    check(await post(c, start(s, ruleset(cnt), balance=1000)) == (200, eng.ACK), "start")
    real = eng.run_rules

    def boom(*a, **k):
        raise RuntimeError("injected failure")
    eng.run_rules = boom
    try:
        code, body = await post(c, bill(s, 2, amount=100))
    finally:
        eng.run_rules = real
    check(code == 200, f"status {code}")
    check(body["decision"] == "DECLINE" and body["reason_codes"] == ["NONE"] and body["matched_rules"] == []
          and body["actions"] == [] and body["facts"] == {} and body["balance_after"] == 1000
          and isinstance(body.get("explanation"), str), f"bad error body {body}")
    check(await post(c, bill(s, 2, amount=100)) == (200, body), "duplicate must repeat the stored error answer")
    code, body3 = await post(c, bill(s, 3, amount=10))
    check(body3["decision"] == "APPROVE" and body3["balance_after"] == 990, f"seq 3 {body3}")
    check(body3["facts"].get("f.out_count_10m") == 1, f"failed event missing from history: {body3['facts']}")


@test
async def engine_error_after_partial_decision_moves_no_money(c):
    s = sid()
    hold = rule("R-HOLD", {"all": []}, decision="HOLD", reason="NONE")
    check(await post(c, start(s, ruleset(hold), balance=500)) == (200, eng.ACK), "start")
    real = eng.Engine._resp

    def boom(*a, **k):
        raise RuntimeError("injected failure after the decision")
    eng.Engine._resp = staticmethod(boom)
    try:
        code, body = await post(c, bill(s, 2, amount=100))
    finally:
        eng.Engine._resp = staticmethod(real)
    check(code == 200 and body["decision"] == "DECLINE" and body["balance_after"] == 500, f"{code} {body}")
    sess = eng.SESSIONS[s]
    check(sess.balances["A-1"] == 500 and not sess.holds and not sess.hold_count, "state changed despite failure")


@test
async def http_layer_error_never_bare_ack_for_money(c):
    s = sid()
    check(await post(c, start(s, balance=700)) == (200, eng.ACK), "start")

    async def boom(ev, arrival=None):
        raise RuntimeError("injected failure in handle")
    eng.ENGINE.handle = boom
    try:
        code, body = await post(c, bill(s, 2, amount=5))
        code2, body2 = await post(c, {"session_id": s, "seq": 3, "type": "SIM_SWAP", "ts": ts(3),
                                      "received_at": ts(3), "customer": CUST})
    finally:
        del eng.ENGINE.handle
    check(code == 200 and body["decision"] == "DECLINE" and body["balance_after"] == 700 and body["facts"] == {}
          and isinstance(body.get("explanation"), str), f"money error body {code} {body}")
    check((code2, body2) == (200, eng.ACK), f"non-money error body {code2} {body2}")


# ---------------------------------------------------------------- fix 1: compile budget from arrival
class FakeLLM:
    """Stands in for compiler._call (no network). One behaviour per attempt: 'ok', 'hang', 'fail' (raises at
    once) or a number (answers after that many seconds). Records starts, providers and cancellations."""

    def __init__(self, *behaviours):
        self.behaviours = list(behaviours)
        self.calls = []      # (attempt start time, time it was given)
        self.providers = []
        self.cancelled = []  # attempt numbers that were cancelled

    async def __call__(self, provider, todo, deadline, cap):
        self.calls.append((time.monotonic(), cap))
        self.providers.append(provider)
        n = len(self.calls)
        b = self.behaviours[min(n, len(self.behaviours)) - 1]
        try:
            if b == "hang":
                await asyncio.sleep(100)
            elif b == "fail":
                raise compiler.CompileError("injected provider error")
            elif isinstance(b, (int, float)):
                await asyncio.sleep(b)
        except asyncio.CancelledError:
            self.cancelled.append(n)
            raise
        return {r["id"]: {"when": {"all": []}, "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                          "stop": False, "_attempt": n} for r in todo}

    def __enter__(self):
        self._saved = (compiler._call, eng.COMPILE_BUDGET_S, os.environ.get("LLM_PROVIDERS"))
        compiler._call = self
        os.environ["LLM_PROVIDERS"] = "gemini"
        os.environ["GEMINI_API_KEY"] = "placeholder-for-tests"  # only makes the provider eligible
        return self

    def __exit__(self, *exc):
        compiler._call, eng.COMPILE_BUDGET_S, prov = self._saved
        os.environ.pop("GEMINI_API_KEY", None)
        if prov is None:
            os.environ.pop("LLM_PROVIDERS", None)
        else:
            os.environ["LLM_PROVIDERS"] = prov


def llm_rules():
    """A ruleset whose text is in neither fixtures nor cache, so it must go to the (fake) LLM."""
    return ruleset({"id": "R-LLM", "priority": 1, "enabled": True, "text": f"needs llm {uuid.uuid4().hex}"})


@test
async def compile_budget_counts_from_arrival(c):
    with FakeLLM("hang") as llm:
        eng.COMPILE_BUDGET_S = 2.0
        s = sid()
        check(await post(c, start(s, gap_ms=5000)) == (200, eng.ACK), "start")
        t0 = time.monotonic()
        ru = asyncio.create_task(post(c, update(s, 3, llm_rules())))  # seq 3 waits for seq 2
        await asyncio.sleep(0.8)
        check((await post(c, bill(s, 2)))[0] == 200, "seq 2")
        code, body = await ru
        took = time.monotonic() - t0
        check((code, body) == (422, {"error": "COMPILATION_FAILED"}), f"{code} {body}")
        check(1.8 <= took <= 2.3, f"RULES_UPDATE answered after {took:.2f}s, budget must count from arrival")
        check(len(llm.calls) == 1, f"calls {llm.calls}")
    check(await post(c, update(s, 3, llm_rules())) == (409, {"error": "PAYLOAD_MISMATCH"}), "seq 3 stored")
    code, body = await post(c, bill(s, 4))
    check(code == 200 and body["matched_rules"] == [] and body["decision"] == "APPROVE",
          f"previous (empty) ruleset must stay in force: {body}")


@test
async def compile_with_no_time_left_fails_fast_without_llm(c):
    with FakeLLM("ok") as llm:
        eng.COMPILE_BUDGET_S = 2.0
        s = sid()
        check(await post(c, start(s, gap_ms=5000)) == (200, eng.ACK), "start")
        t0 = time.monotonic()
        ru = asyncio.create_task(post(c, update(s, 3, llm_rules())))
        await asyncio.sleep(1.7)  # leaves 0.3 s < 0.5 s
        await post(c, bill(s, 2))
        code, body = await ru
        took = time.monotonic() - t0
        check((code, body) == (422, {"error": "COMPILATION_FAILED"}), f"{code} {body}")
        check(took < 1.95, f"took {took:.2f}s")
        check(llm.calls == [], f"LLM must not be called with no time left: {llm.calls}")


@test
async def cached_rules_compile_even_with_no_time_left(c):
    with FakeLLM("hang") as llm:
        eng.COMPILE_BUDGET_S = 2.0
        s = sid()
        check(await post(c, start(s, gap_ms=5000)) == (200, eng.ACK), "start")
        fixture_rules = ruleset(rule("R-FX", {"all": []}, decision="HOLD", reason="NONE"))
        ru = asyncio.create_task(post(c, update(s, 3, fixture_rules)))
        await asyncio.sleep(1.8)
        await post(c, bill(s, 2))
        check(await ru == (200, eng.ACK), "fixture/cached rules need no LLM time")
        check(llm.calls == [], "no LLM call expected")


def hedge_compile(*behaviours, providers="gemini", budget=7.0):
    """Run _compile_llm on one rule with a FakeLLM; returns (llm, result or exception, seconds)."""
    async def run():
        with FakeLLM(*behaviours) as llm:
            os.environ["LLM_PROVIDERS"] = providers
            for p in providers.split(","):
                os.environ[compiler.PROVIDERS[p][1]] = "placeholder-for-tests"
            t0 = time.monotonic()
            try:
                res = await compiler._compile_llm([{"id": "R-H", "text": "x"}], t0 + budget)
            except Exception as e:  # noqa
                res = e
            took = time.monotonic() - t0
            await asyncio.sleep(0.05)  # let cancellations land
            for p in providers.split(","):
                os.environ.pop(compiler.PROVIDERS[p][1], None)
            return llm, res, took
    return run()


@test
async def slow_first_attempt_gets_a_parallel_hedge(c):
    with FakeLLM("hang", "ok") as llm:  # through the HTTP layer: a RULES_UPDATE still answers well in time
        eng.COMPILE_BUDGET_S = 7.0
        s = sid()
        check(await post(c, start(s)) == (200, eng.ACK), "start")
        t0 = time.monotonic()
        code, body = await post(c, update(s, 2, llm_rules()))
        took = time.monotonic() - t0
        check((code, body) == (200, eng.ACK), f"hedge should have succeeded: {code} {body}")
        check(len(llm.calls) == 2, f"calls {llm.calls}")
        gap = llm.calls[1][0] - llm.calls[0][0]
        check(3.3 <= gap <= 3.8, f"hedge started {gap:.2f}s after the first attempt, want about 3.5s")
        check(llm.calls[1][1] >= 3.0, f"hedge was given only {llm.calls[1][1]:.2f}s")
        check(took < 4.2, f"took {took:.2f}s")
        await asyncio.sleep(0.05)
        check(llm.cancelled == [1], f"the slow first attempt must be cancelled once the hedge wins: {llm.cancelled}")
        code, body = await post(c, bill(s, 3))
        check(body["decision"] == "HOLD" and body["matched_rules"] == ["R-LLM"], f"compiled rule not live: {body}")


@test
async def hedge_goes_to_next_provider_and_first_can_still_win(c):
    llm, res, took = await hedge_compile(4.2, "hang", providers="tokensbd,gemini")
    check(not isinstance(res, Exception), f"{res}")
    check(llm.providers == ["tokensbd", "gemini"], f"hedge should use the next provider: {llm.providers}")
    check(res["R-H"]["_attempt"] == 1 and 4.1 <= took <= 4.5, f"first attempt answered at 4.2s: {res} {took:.2f}")
    check(llm.cancelled == [2], f"the hedge must be cancelled: {llm.cancelled}")


@test
async def failed_attempt_is_replaced_at_once(c):
    llm, res, took = await hedge_compile("fail", "ok", providers="tokensbd,gemini")
    check(not isinstance(res, Exception) and res["R-H"]["_attempt"] == 2, f"{res}")
    check(took < 0.5, f"a fast failure must not wait for the hedge point: {took:.2f}s")
    check(llm.providers == ["tokensbd", "gemini"], llm.providers)
    llm, res, took = await hedge_compile("hang", "fail", "ok", providers="tokensbd,gemini")
    check(not isinstance(res, Exception) and res["R-H"]["_attempt"] == 3, f"after the hedge failed: {res}")
    check(3.4 <= took <= 3.9, f"{took:.2f}s")
    check(llm.providers == ["tokensbd", "gemini", "tokensbd"] and llm.cancelled == [1], f"{llm.providers} {llm.cancelled}")


@test
async def hedging_never_passes_the_deadline(c):
    llm, res, took = await hedge_compile("hang", providers="tokensbd,gemini", budget=5.0)
    check(isinstance(res, compiler.CompileError), f"{res}")
    check(4.95 <= took <= 5.2, f"gave up after {took:.2f}s, budget 5.0s")
    check(len(llm.calls) == 2 and max(len(llm.calls) - len(llm.cancelled), 0) == 0, f"{llm.calls} {llm.cancelled}")
    llm, res, took = await hedge_compile("fail", providers="tokensbd,gemini")
    check(isinstance(res, compiler.CompileError) and took < 0.5 and len(llm.calls) == 4,
          f"all 4 attempts fail fast: {res} {took:.2f}s {len(llm.calls)}")


# ---------------------------------------------------------------- LLM reply parsing
@test
async def llm_reply_json_extracted_despite_extra_text(c):
    rules = {"rules": [{"id": "R-1", "when": {"all": []}}]}
    cases = [
        json.dumps(rules),
        "```json\n" + json.dumps(rules) + "\n```",
        json.dumps(rules) + "\n\n{\"note\": \"done\"}",          # second object after it
        "Here you go: " + json.dumps(rules) + " Hope this helps {x}",  # prose and a stray brace
        "{\"thinking\": \"ok\"} " + json.dumps(rules),                # other object first
        json.dumps(rules["rules"]),                                    # bare list of rules
        "Result:\n" + json.dumps(rules["rules"]) + "\n",
        json.dumps(rules["rules"][0]),                                 # one bare rule object
    ]
    for i, text in enumerate(cases):
        check(compiler._first_json(text) == rules, f"case {i}: {compiler._first_json(text)}")
    check(compiler._first_json("no json here") is None, "no json")


# ---------------------------------------------------------------- reasoning_effort fallback
class FakeResp:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class EffortRefusingClient:
    """Answers 400 to any body with reasoning_effort, else a valid compile of every rule."""

    def __init__(self):
        self.bodies = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.bodies.append(dict(json))
        if "reasoning_effort" in json:
            return FakeResp(400, {"error": {"message": "Unrecognized request argument: reasoning_effort"}})
        ids = [r["id"] for r in __import__("json").loads(json["messages"][1]["content"].split("\n", 1)[1])]
        rules = [{"id": i, "when": {"all": []}, "then": {"decision": "HOLD", "reason": "NONE", "freeze": False},
                  "stop": False} for i in ids]
        return FakeResp(200, {"choices": [{"message": {"content": __import__("json").dumps({"rules": rules})}}]})


@test
async def reasoning_effort_dropped_after_400(c):
    fake = EffortRefusingClient()
    saved = compiler._client
    compiler._client = fake
    os.environ["TOKENSBD_API_KEY"] = "placeholder-for-tests"
    os.environ["REASONING_EFFORT"] = "low"
    os.environ["TOKENSBD_MODEL"] = "google/gemini-3.8-flash"  # a model we send reasoning_effort to
    compiler._NO_EFFORT.discard(("tokensbd", "google/gemini-3.8-flash"))
    try:
        rules_in = [{"id": "R-X", "text": "hold everything"}]
        got = await compiler._call("tokensbd", rules_in, time.monotonic() + 5, 5)
        check(set(got) == {"R-X"}, f"compiled {got}")
        check(len(fake.bodies) == 2 and "reasoning_effort" in fake.bodies[0]
              and "reasoning_effort" not in fake.bodies[1], f"want one retry without effort: {fake.bodies}")
        check(fake.bodies[0]["model"] == "google/gemini-3.8-flash", fake.bodies[0]["model"])
        fake.bodies.clear()
        await compiler._call("tokensbd", rules_in, time.monotonic() + 5, 5)
        check(len(fake.bodies) == 1 and "reasoning_effort" not in fake.bodies[0], "effort must not be resent")
    finally:
        compiler._client = saved
        compiler._NO_EFFORT.discard(("tokensbd", "google/gemini-3.8-flash"))
        os.environ.pop("TOKENSBD_API_KEY", None)
        os.environ.pop("REASONING_EFFORT", None)
        os.environ.pop("TOKENSBD_MODEL", None)


@test
async def tokensbd_defaults_to_deepseek(c):
    check(compiler.PROVIDERS["tokensbd"][3] == "deepseek-ai/deepseek-v4.1-flash-1017", compiler.PROVIDERS["tokensbd"])
    fake = EffortRefusingClient()
    saved = compiler._client
    compiler._client = fake
    os.environ["TOKENSBD_API_KEY"] = "placeholder-for-tests"
    os.environ.pop("TOKENSBD_MODEL", None)
    try:
        await compiler._call("tokensbd", [{"id": "R-X", "text": "hold everything"}], time.monotonic() + 5, 5)
        check(fake.bodies[0]["model"] == "deepseek-ai/deepseek-v4.1-flash-1017", fake.bodies[0]["model"])
    finally:
        compiler._client = saved
        os.environ.pop("TOKENSBD_API_KEY", None)


# ---------------------------------------------------------------- fix 5: idle session eviction
@test
async def idle_sessions_evicted_after_two_hours(c):
    old, recent = sid(), sid()
    for s in (old, recent):
        check(await post(c, start(s)) == (200, eng.ACK), "start")
    now = time.monotonic()
    eng.SESSIONS[old].last_touch = now - 2 * 3600 - 1
    eng.SESSIONS[recent].last_touch = now - 2 * 3600 + 60
    dead = eng.ENGINE.evict_idle(now)
    check(old in dead and recent not in dead, f"evicted {dead}")
    check(old not in eng.SESSIONS and recent in eng.SESSIONS, "wrong sessions left")
    check(await post(c, bill(old, 2)) == (400, {"error": "UNKNOWN_SESSION"}), "evicted session still answers")
    code, body = await post(c, bill(recent, 2))
    check(code == 200 and body["decision"] == "APPROVE", f"recent session broken: {body}")
    check(time.monotonic() - eng.SESSIONS[recent].last_touch < 5, "activity must refresh last_touch")


@test
async def janitor_runs_periodically_and_starts_with_app(c):
    s = sid()
    check(await post(c, start(s)) == (200, eng.ACK), "start")
    eng.SESSIONS[s].last_touch = time.monotonic() - 3 * 3600
    task = asyncio.create_task(eng.ENGINE.janitor(interval=0.05))
    await asyncio.sleep(0.2)
    task.cancel()
    check(s not in eng.SESSIONS, "janitor did not evict")
    check(eng.JANITOR_INTERVAL_S == 600 and eng.SESSION_IDLE_S == 7200, "wrong defaults")
    started = asyncio.Event()

    async def fake_janitor(interval=None):
        started.set()
        await asyncio.sleep(100)
    eng.ENGINE.janitor = fake_janitor
    try:
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(started.wait(), 1)
    finally:
        del eng.ENGINE.janitor


# ---------------------------------------------------------------- keep-alive on Render's free plan
@test
async def keep_awake_pings_health_and_survives_errors(c):
    hits = []

    def handler(request):
        hits.append(str(request.url))
        if len(hits) == 2:
            raise httpx.ConnectError("down for a moment")
        return httpx.Response(200, json={"status": "ok"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(main_mod.keep_awake("https://nw.example.onrender.com/", 0.03, client))
    await asyncio.sleep(0.2)
    task.cancel()
    await client.aclose()
    check(len(hits) >= 4, f"only {len(hits)} pings, a failed ping must not stop the loop")
    check(all(h == "https://nw.example.onrender.com/health" for h in hits), hits)


@test
async def keepalive_target_from_env(c):
    saved = {k: os.environ.pop(k, None) for k in ("KEEPALIVE_URL", "RENDER_EXTERNAL_URL", "KEEPALIVE_INTERVAL_S")}
    try:
        check(main_mod.keepalive_target() is None, "must not ping when not on Render")
        os.environ["RENDER_EXTERNAL_URL"] = "https://nw.onrender.com"
        check(main_mod.keepalive_target() == ("https://nw.onrender.com", 600.0), "default every 10 minutes")
        os.environ["KEEPALIVE_URL"] = "https://other.example"
        os.environ["KEEPALIVE_INTERVAL_S"] = "300"
        check(main_mod.keepalive_target() == ("https://other.example", 300.0), "override")
        os.environ["KEEPALIVE_INTERVAL_S"] = "0"
        check(main_mod.keepalive_target() is None, "0 turns it off")
        os.environ["KEEPALIVE_INTERVAL_S"] = "600"
        started = asyncio.Event()

        async def fake_keep_awake(url, interval, client=None):
            started.set()
            await asyncio.sleep(100)
        real = main_mod.keep_awake
        main_mod.keep_awake = fake_keep_awake
        try:
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(started.wait(), 1)
        finally:
            main_mod.keep_awake = real
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


# ---------------------------------------------------------------- compile test set (tests/compile_cases.json)
@test
async def compile_cases_pass_the_compilers_own_checks(c):
    import copy
    import compile_eval as ce
    ids, n = set(), 0
    for rs in ce.load_cases():
        for r in rs["rules"]:
            n += 1
            rid, text, want = r["id"], r["text"], r["expect"]
            check(rid not in ids, f"duplicate id {rid}")
            ids.add(rid)
            checked = compiler._check_rule(copy.deepcopy(want))
            check(ce.plain(checked) == ce.plain(want), f"{rid}: expected rule not in checked form: {checked}")
            after = compiler._apply_outcome(text, copy.deepcopy(checked))
            check(after == checked, f"{rid}: outcome words in the text give {after['then']} stop={after['stop']}")
            check(compiler._sanity(text, checked) == [], f"{rid}: numbers not in text")
            check(compiler._quoted_missing(text, checked) == [], f"{rid}: quoted values unused")
            for f in compiler.facts_read([{"when": want["when"]}]) + _leaf_facts(want["when"]):
                check(ce.known(f) or f.startswith("undefined."), f"{rid}: unknown fact {f}")
    for rs in ce.load_cases():
        for r in rs["rules"]:
            check(all(i not in r["text"] for i in ids), f"{r['id']}: a rule id is mentioned in a text")
    check(n >= 50, f"only {n} cases")


def _leaf_facts(cond):
    from app.rules import leaf_facts
    out = []
    leaf_facts(cond, out)
    return out


@test
async def dropped_event_prefix_is_restored(c):
    leaf = lambda f: compiler._check_cond({"fact": f, "op": "is_missing", "value": None})["fact"]
    check(leaf("counterparty.first_seen") == "event.counterparty.first_seen", "first_seen")
    check(leaf("customer.segment") == "event.customer.segment", "segment")
    check(leaf("amount") == "event.amount", "amount")
    check(leaf("counterparty.is_new") == "counterparty.is_new", "built-in must stay")
    check(leaf("f.out_count_10m") == "f.out_count_10m", "feature must stay")
    check(leaf("event.rail") == "event.rail", "already prefixed")
    check(leaf("undefined.risk_score") == "undefined.risk_score", "undefined must stay")
    check(leaf("received_at") == "received_at", "not an event field of the table: stays missing")
    check(leaf("f.failed_logins_25m") == "f.failed_25m", "same count, other keyword")
    check(leaf("f.out_count_60m") == "f.out_cnt_60m", "same count, other keyword")
    check(leaf("f.failed_logins_50m") == "f.failed_logins_50m", "a window the table lacks stays missing")
    from app.features import FEATURES
    check(all(v in FEATURES and k not in FEATURES for k, v in compiler.SAME_FEATURE.items()), "aliases")


@test
async def compile_eval_grading_rules(c):
    import compile_eval as ce
    a = {"fact": "event.amount", "op": "gt", "value": 5}
    b = {"fact": "f.out_count_10m", "op": "gte", "value": 1}
    rule = lambda when, **t: {"when": when, "then": {"decision": "HOLD", "reason": "NONE", **t}, "stop": False}
    check(ce.grade(rule({"all": [a, b]}), rule({"all": [a, b]})) == "exact", "same")
    check(ce.grade(rule({"all": [b, a]}), rule({"all": [a, b]})) == "equivalent", "order")
    check(ce.grade(rule({"all": [a, {"all": [b]}]}), rule({"all": [a, b]})) == "equivalent", "nesting")
    check(ce.grade(rule(dict(a, op="gte", value=6)), rule(a)) == "equivalent", "gt 5 == gte 6")
    check(ce.grade(rule({"fact": "undefined.x", "op": "gte", "value": 2}),
                   rule({"fact": "f.failed_logins_50m", "op": "gte", "value": 2})) == "equivalent", "undefined")
    check(ce.grade(rule({"fact": "f.failed_logins_45m", "op": "gte", "value": 2}),
                   rule({"fact": "undefined.y", "op": "gte", "value": 2})) == "wrong", "real keyword is not undefined")
    check(ce.grade(rule({"not": {"fact": "event.rail", "op": "eq", "value": "RTGS"}}),
                   rule({"fact": "event.rail", "op": "neq", "value": "RTGS"})) == "wrong", "not eq differs from neq")
    check(ce.grade(rule(dict(a, value=6)), rule(a)) == "wrong", "gt 6 != gt 5")
    check(ce.grade(rule(a, freeze=True), rule(a)) == "equivalent", "freeze only counts on DECLINE")
    check(ce.grade(rule({"all": [a, b]}), rule({"any": [a, b]})) == "wrong", "all != any")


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
