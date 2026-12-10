"""Per-night state, ordering, and the decision pipeline."""
import asyncio
import json
import logging
import time
from datetime import datetime, timezone, timedelta, date

from .compiler import compile_ruleset, facts_read, CompileError
from .features import EVENT_FIELDS, FEATURES, KEYWORDS, MONEY_IN, MONEY_OUT, MONEY, compute_feature, get_path
from .rules import run_rules
from .validate import Invalid, parse_ts

log = logging.getLogger("engine")
DHAKA = timezone(timedelta(hours=6))
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}

# The grader allows 8 s per request, compiling included (Rule Language 1.8). A SESSION_START or
# RULES_UPDATE may compile for COMPILE_BUDGET_S minus the time it already spent since it arrived
# (waiting for a missing seq, or behind earlier events of its night).
COMPILE_BUDGET_S = 7.0

# Sessions with no activity for SESSION_IDLE_S are dropped by a janitor every JANITOR_INTERVAL_S.
SESSION_IDLE_S = 2 * 3600
JANITOR_INTERVAL_S = 600


def payload_key(ev):
    d = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(d, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class Session:
    def __init__(self, sid):
        self.sid = sid
        self.lock = asyncio.Lock()
        self.next_seq = 1
        self.pending = {}      # seq -> (event, key, future, arrival monotonic time)
        self.stored = {}       # seq -> (key, status, body)
        self.given_up = set()
        self.config = None
        self.balances = {}     # account -> available balance
        self.default = {"decision": "APPROVE", "reason": "NONE"}
        self.rules = []        # compiled, enabled, sorted
        self.history = []      # (ts, event)
        self.events = {}       # seq -> event (processed)
        self.holds = {}        # seq -> dict(account, amount, to, open)
        self.hold_count = {}   # hour key -> int
        self.frozen = set()
        self.fraud_payees = set()
        self.gap_ms = 1500
        self.gap_gen = 0
        self.gap_task = None
        self.last_touch = time.monotonic()


SESSIONS = {}


class Engine:
    async def handle(self, ev, arrival=None):
        """ev already shape-validated; arrival = time.monotonic() when the request arrived.
        Returns (status, body)."""
        if arrival is None:
            arrival = time.monotonic()
        sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]
        s = SESSIONS.get(sid)
        if typ == "SESSION_START" and s is None:
            s = Session(sid)
            SESSIONS[sid] = s
        if s is None:
            raise Invalid("UNKNOWN_SESSION")
        s.last_touch = time.monotonic()
        key = payload_key(ev)

        # duplicates / stale
        if seq in s.stored:
            k, status, body = s.stored[seq]
            if k != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return status, body
        if seq in s.pending:
            ev0, k, fut, _ = s.pending[seq]
            if k != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        if seq < s.next_seq or seq in s.given_up:
            return 409, {"error": "STALE_SEQ"}

        # needs config for account checks (SESSION_START has none)
        if typ != "SESSION_START":
            self._check_accounts(s, ev)

        fut = asyncio.get_running_loop().create_future()
        s.pending[seq] = (ev, key, fut, arrival)
        asyncio.create_task(self._drain(s))
        return await asyncio.shield(fut)

    @staticmethod
    def evict_idle(now=None, max_idle=None):
        """Drop sessions idle for more than max_idle seconds. Returns the evicted session ids."""
        now = time.monotonic() if now is None else now
        max_idle = SESSION_IDLE_S if max_idle is None else max_idle
        dead = [sid for sid, s in SESSIONS.items()
                if now - s.last_touch > max_idle and not s.pending and not s.lock.locked()]
        for sid in dead:
            del SESSIONS[sid]
        if dead:
            log.info("evicted %d idle sessions, %d left", len(dead), len(SESSIONS))
        return dead

    async def janitor(self, interval=None):
        while True:
            await asyncio.sleep(JANITOR_INTERVAL_S if interval is None else interval)
            try:
                self.evict_idle()
            except Exception:
                log.exception("session eviction failed")

    def _check_accounts(self, s, ev):
        if s.config is None:
            return
        if ev["type"] in MONEY:
            if ev["account_id"] not in s.balances:
                raise Invalid("UNKNOWN_ACCOUNT")
            if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
                if ev["counterparty"]["account_id"] not in s.balances:
                    raise Invalid("UNKNOWN_ACCOUNT")

    async def _drain(self, s):
        async with s.lock:
            progressed = False
            while s.next_seq in s.pending:
                ev, key, fut, arrival = s.pending[s.next_seq]
                try:
                    status, body = await self._process(s, ev, arrival)
                except Exception:
                    log.exception("process failed")
                    status, body = self._fallback(s, ev)
                s.stored[s.next_seq] = (key, status, body)
                del s.pending[s.next_seq]
                if not fut.done():
                    fut.set_result((status, body))
                s.next_seq += 1
                progressed = True
            if progressed:
                s.gap_gen += 1  # invalidate any timer for an old gap
                s.gap_task = None
                s.last_touch = time.monotonic()
            if s.pending and (s.gap_task is None or s.gap_task.done()):
                s.gap_gen += 1
                gen = s.gap_gen
                s.gap_task = asyncio.create_task(self._gap_timer(s, gen))

    async def _gap_timer(self, s, gen):
        await asyncio.sleep(s.gap_ms / 1000.0)
        async with s.lock:
            if gen != s.gap_gen or not s.pending or s.next_seq in s.pending:
                return
            lowest = min(s.pending)
            for q in range(s.next_seq, lowest):
                s.given_up.add(q)
            log.info("session %s gave up seqs %s..%s", s.sid, s.next_seq, lowest - 1)
            s.next_seq = lowest
            s.gap_task = None
        await self._drain(s)

    def _fallback(self, s, ev):
        """An event whose processing raised: keep it in the night's history (it was processed, so later
        features must see it) and give it a well-formed response."""
        if ev["seq"] not in s.events:
            try:
                t = parse_ts(ev["ts"])
            except Exception:
                t = s.history[-1][0] if s.history else 0.0
            s.history.append((t, ev))
            s.events[ev["seq"]] = ev
        return 200, self.error_body(s, ev)

    @staticmethod
    def error_body(s, ev):
        """Response for an event we failed to process: a DECLINE that moved no money for money events
        (balance_after is the current balance), the plain ACK otherwise."""
        if ev.get("type") in MONEY:
            bal = s.balances.get(ev.get("account_id"), 0) if s is not None else 0
            return {"decision": "DECLINE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                    "balance_after": bal, "facts": {},
                    "explanation": "DECLINE: internal error while processing this event; no money moved."}
        return dict(ACK)

    def error_response(self, ev):
        """Used by the HTTP layer when something outside the per-night pipeline raised."""
        return self.error_body(SESSIONS.get(ev.get("session_id")), ev)

    # ------------------------------------------------------------------ processing
    async def _process(self, s, ev, arrival):
        typ = ev["type"]
        t = parse_ts(ev["ts"])
        if typ == "SESSION_START":
            return await self._session_start(s, ev, t, arrival)
        if typ == "RULES_UPDATE":
            return await self._rules_update(s, ev, t, arrival)
        if typ in MONEY:
            resp = self._money(s, ev, t)
        else:
            if typ == "ANALYST_VERDICT":
                self._verdict(s, ev)
            resp = dict(ACK)
        s.history.append((t, ev))
        s.events[ev["seq"]] = ev
        return 200, resp

    @staticmethod
    async def _compile(s, ev, rs, arrival):
        """Compile within what is left of this request's budget. Raises on failure or no time left."""
        budget = COMPILE_BUDGET_S - (time.monotonic() - arrival)
        t0 = time.monotonic()
        try:
            return await compile_ruleset(rs, budget_s=budget)
        finally:
            log.info("session %s seq %s %s: compile budget %.2fs, took %.2fs", s.sid, ev["seq"], ev["type"],
                     budget, time.monotonic() - t0)

    async def _session_start(self, s, ev, t, arrival):
        cfg = ev["config"]
        s.config = cfg
        s.gap_ms = cfg.get("gap_timeout_ms", 1500)
        s.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        rs = cfg.get("rules") or {}
        s.default = rs.get("default") or s.default
        s.history.append((t, ev))
        s.events[ev["seq"]] = ev
        try:
            s.rules = await self._compile(s, ev, rs, arrival)
        except Exception as e:
            log.error("SESSION_START compile failed: %s", e)
            s.rules = []
            return 422, {"error": "COMPILATION_FAILED"}
        return 200, dict(ACK)

    async def _rules_update(self, s, ev, t, arrival):
        rs = ev["rules"]
        s.history.append((t, ev))
        s.events[ev["seq"]] = ev
        try:
            compiled = await self._compile(s, ev, rs, arrival)
        except Exception as e:
            log.error("RULES_UPDATE compile failed: %s", e)
            return 422, {"error": "COMPILATION_FAILED"}
        s.rules = compiled
        s.default = rs.get("default") or s.default
        return 200, dict(ACK)

    def _verdict(self, s, ev):
        ref = ev["ref_seq"]
        target = s.events.get(ref)
        if target is None:
            return
        h = s.holds.get(ref)
        if h and h["open"]:
            h["open"] = False
            if ev["verdict"] == "FRAUD":
                s.balances[h["account"]] = s.balances.get(h["account"], 0) + h["amount"]
            else:  # LEGIT: capture; credit internal receiver
                if h["to"] is not None:
                    s.balances[h["to"]] = s.balances.get(h["to"], 0) + h["amount"]
        if ev["verdict"] == "FRAUD" and target.get("type") == "TRANSFER":
            payee = get_path(target, "counterparty.account_id")
            if payee is not None:
                s.fraud_payees.add(payee)

    # ------------------------------------------------------------------ money
    def _money(self, s, ev, t):
        typ, acct, amount = ev["type"], ev["account_id"], ev["amount"]
        if typ in MONEY_IN:
            s.balances[acct] = s.balances.get(acct, 0) + amount
            return self._resp("APPROVE", ["NONE"], [], [], s.balances[acct], {},
                              f"APPROVE: incoming {typ} of {amount} credited.")
        avail = s.balances.get(acct, 0)
        if acct in s.frozen:
            return self._resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], avail, {},
                              f"DECLINE: account {acct} is frozen.")
        if avail < amount:
            return self._resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], avail, {},
                              f"DECLINE: available balance {avail} is lower than amount {amount}.")

        cache = {}

        def get_fact(name):
            if name in cache:
                return cache[name]
            v = self._fact(s, ev, t, avail, name)
            cache[name] = v
            return v

        decision, reasons, matched, freeze = run_rules(s.rules, s.default, get_fact)
        facts = {n: get_fact(n) for n in facts_read(s.rules)}

        # Decide everything first; state is only changed in the final block, so an error anywhere above
        # leaves the night untouched (the fallback then answers DECLINE with no money moved).
        hk = None
        if decision == "HOLD":
            hk = datetime.fromtimestamp(t, DHAKA).strftime("%Y-%m-%dT%H")
            cap = (s.config or {}).get("hold_capacity_per_hour", 0)
            if s.hold_count.get(hk, 0) >= cap:
                decision, reasons, hk = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], None
        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acct}]
        internal_to = None
        if typ == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        bal_after = avail - amount if decision in ("APPROVE", "HOLD") else avail

        fact_str = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        if matched:
            expl = f"{decision} by {', '.join(matched)} ({', '.join(reasons)}); facts: {fact_str}."
        else:
            expl = f"{decision}: no rule matched, default applied ({', '.join(reasons)}); facts: {fact_str}."
        resp = self._resp(decision, reasons, matched, actions, bal_after, facts, expl)

        # apply
        if hk is not None:
            s.hold_count[hk] = s.hold_count.get(hk, 0) + 1
        if actions:
            s.frozen.add(acct)
        if decision == "APPROVE":
            s.balances[acct] = bal_after
            if internal_to is not None:
                s.balances[internal_to] = s.balances.get(internal_to, 0) + amount
        elif decision == "HOLD":
            s.balances[acct] = bal_after
            s.holds[ev["seq"]] = {"account": acct, "amount": amount, "to": internal_to, "open": True}
        return resp

    @staticmethod
    def _resp(decision, reasons, matched, actions, bal, facts, expl):
        return {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                "actions": actions, "balance_after": bal, "facts": facts, "explanation": expl}

    # ------------------------------------------------------------------ facts
    def _fact(self, s, ev, t, avail, name):
        if not isinstance(name, str):
            return None
        if name.startswith("event."):
            path = name[6:]
            return get_path(ev, path) if path in EVENT_FIELDS else None
        if name not in KEYWORDS:
            return None
        if name in FEATURES:
            return compute_feature(name, ev, t, s.history)
        typ = ev["type"]
        if name == "account.balance":
            return avail
        if name == "txn.hour":
            return datetime.fromtimestamp(t, DHAKA).hour
        if name == "txn.geo_is_home":
            geo = ev.get("geo")
            if geo is None:
                return None
            return geo == get_path(ev, "customer.home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            avg = get_path(ev, "customer.avg_monthly_out") or 0
            return (ev["amount"] * 100) // max(1, avg)
        if typ != "TRANSFER":
            return None
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            today = datetime.fromtimestamp(t, DHAKA).date()
            return (today - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cid = get_path(ev, "customer.id")
            payee = cp.get("account_id")
            for (pt, pe) in reversed(s.history):
                if (pe.get("type") == "BENEFICIARY_ADD" and get_path(pe, "customer.id") == cid
                        and get_path(pe, "beneficiary.account_id") == payee):
                    return int((t - pt) // 60)
            return None
        return None


ENGINE = Engine()
