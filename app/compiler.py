"""Compile spoken English rules into exact rules with an LLM (OpenAI-compatible APIs).

Providers are tried in order (env LLM_PROVIDERS, default "gemini,cerebras,groq,openrouter"; tokensbd
is used only when listed); those without an API key are skipped. After one round, the same order is
tried once more as the retry.
Compiled rules are cached by their exact text.
"""
import asyncio
import json
import logging
import os
import re
import time

import httpx

from .features import EVENT_FIELDS, KEYWORDS

log = logging.getLogger("compiler")

PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "GROQ_MODEL", "openai/gpt-oss-120b"),
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", "CEREBRAS_MODEL", "gpt-oss-120b"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY",
               "GEMINI_MODEL", "gemini-3.5-flash-lite"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "OPENROUTER_MODEL",
                   "openai/gpt-oss-120b:free"),
    "tokensbd": ("https://tokens.bd/v1", "TOKENSBD_API_KEY", "TOKENSBD_MODEL",
                 "deepseek-ai/deepseek-v4.1-flash-1017"),
}

# (provider, model) pairs that answered 400 to a request carrying reasoning_effort; never sent to them again.
_NO_EFFORT = set()


def _wants_effort(provider, model):
    """Models known to take reasoning_effort (gpt-oss, Gemini under any provider prefix), unless this
    provider has already refused it."""
    return ("gpt-oss" in model or "gemini" in model) and (provider, model) not in _NO_EFFORT

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

SYSTEM_PROMPT = r"""You translate a bank risk desk's spoken fraud rules (English) into an exact JSON rule language. Output ONLY JSON.

OUTPUT: {"rules":[{"id":<given id>,"when":<condition>,"then":{"decision":D,"reason":R,"freeze":bool},"stop":bool}, ...]} one entry per input rule, same ids.
condition := {"fact":KEYWORD,"op":OP,"value":V} | {"all":[condition,...]} | {"any":[condition,...]} | {"not":condition}
OP: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing (value null for is_missing).
D: APPROVE ("approve it") | HOLD ("hold it", "hold it for the analysts") | DECLINE ("decline it").
R: ACCOUNT_TAKEOVER ("as an account takeover"), MULE_ACTIVITY ("as mule activity"), SOCIAL_ENGINEERING_SCAM ("as a social engineering scam"), CARD_TESTING ("as card testing"), DORMANT_REACTIVATION ("as a dormant reactivation"), NONE ("with no fraud reason").
freeze: true only if it says "freeze the account". stop: true if "don't check any further rules"; false if "keep checking the rest".

WORDING CONVENTIONS (always followed by the desk):
- "X or more"/"at least X" -> gte. "X or less"/"no more than X" -> lte. "more than X" -> gt. "less than X" -> lt.
- "N minutes ago or less" for a minutes-since fact -> lte N.
- "is not equal to"/"is something other than" -> neq. "it is not the case that ..." -> {"not": ...} over the whole group it covers. "is missing or null" -> is_missing.
- "is one of" -> in (list, keep order). "is none of" -> not_in. "contains any of these, ignoring case: ..." -> contains_any.
- "both A and B", "all of these", "three things: ..." -> all. "either A or B", "any one of these" -> any. Nest exactly as spoken.
- An empty list said as "one of an empty list of values, which is never true" -> {"op":"in","value":[]}; "none of an empty list" -> not_in []; "all of an empty list of conditions ... always true" -> {"all":[]}; "any of an empty list of conditions ... never true" -> {"any":[]}.
- Numbers are written in digits exactly; copy them exactly as JSON integers (may be negative or huge).
- Quoted values ("Cash", "GROCERY") are strings: copy exactly, keep case, spaces and Bangla.
- Booleans true/false; null is null. If the type is named ("the number 1", "the string \"7000\"") use that JSON type exactly: {"value":1} or {"value":"7000"}.
- Enum values may be said in plain words mapping to exactly one value: rails NPSB, BEFTN, RTGS, INTERNAL ("sent by RTGS" -> event.rail eq "RTGS"; "internal transfer" -> "INTERNAL"); segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL ("elderly customers" -> event.customer.segment eq "ELDERLY"); age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> event.customer.age_band eq "60+"); entry modes ONLINE, POS; verdicts FRAUD, LEGIT; event types (keyword table names, e.g. "it's a transfer" -> event.type eq "TRANSFER", "an MFS cash-out" -> "MFS_CASHOUT", "a card payment" -> "CARD_TXN", "a bill payment" -> "BILL_PAY").
- "a transfer to a payee they have never paid before" -> {"fact":"counterparty.is_new","op":"eq","value":true}. Note this is ONE condition (is_new is only defined on transfers), do NOT add a separate event.type check unless the text separately states the type.
- Event fields ALWAYS keep the "event." prefix (event.counterparty.first_seen, event.counterparty.bank, event.customer.segment), never bare "counterparty.first_seen". event.counterparty.first_seen is a date; counterparty.first_seen_days is the built-in day count.
- Every part of the condition is said and nothing else. Do not add conditions. Do not drop conditions.
- If the text mentions something the keyword table does not define (e.g. a risk score, a count over a window the table doesn't have like failed logins in 50 minutes), use the fact name "undefined.<short_name>" so it reads as missing. Never substitute a nearby keyword with a different window or definition.

KEYWORDS (use these exact names):
Event fields (current event): event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days, event.customer.last_active_days (days since last active before tonight), event.customer.avg_monthly_out, event.customer.home_geo, event.geo, event.device_id, event.rail, event.memo (free text on transfer/MFS cash-out), event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source (who paid salary), event.source_country, event.success, event.old_device_id, event.new_device_id, event.method, event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.
Built-in facts:
- account.balance: what the customer could still spend from the account just before this event.
- txn.hour: the hour a Dhaka clock showed, 0-23.
- txn.geo_is_home: whether the event's place is exactly the customer's home city/district.
- txn.amount_pct_of_monthly_avg: amount as a whole percentage of the customer's average monthly outgoing amount.
- counterparty.is_new: transfer to a payee this customer has never paid before.
- counterparty.first_seen_days: how many days ago the customer first paid this payee.
- counterparty.confirmed_fraud: analysts have confirmed this payee as a fraudster.
- counterparty.mins_since_beneficiary_add: full minutes since this customer last added this payee as a beneficiary.
Features ("outgoing payments" = transfers, MFS cash-outs, card payments or bill payments; "earlier"/"before this one" = current event NOT counted unless marked INC = current event also counts):
- f.agents_90m: number of different MFS agents among MFS cash-outs of the same account in the 90 minutes before this event, INC.
- f.bills_20m: number of earlier bill payments of the same account in the 20 min before.
- f.card_30m / f.card_txn_15m / f.card_count_10m / f.card_cnt_5m: number of earlier card payments of the same card in the 30 / 15 / 10 / 5 min before.
- f.card_max_120m: largest amount among card payments of the same card in the 120 min before, INC.
- f.card_max_30m: largest amount among earlier card payments of the same card in the 30 min before.
- f.small_card_10m: number of earlier card payments of the same card with amount at most 100 in the 10 min before.
- f.cash_count_60m: number of earlier MFS cash-outs of the same CUSTOMER in the 60 min before.
- f.cash_max_45m: largest amount among earlier MFS cash-outs of the same account in the 45 min before.
- f.cashouts_10m: number of earlier MFS cash-outs of the same ACCOUNT in the 10 min before.
- f.cp_senders_30m: number of different sending accounts among transfers to the same payee account in the 30 min before, INC.
- f.senders_15m: number of different sending accounts among transfers to the same payee account in the 15 min before, INC.
- f.senders_to_cp_60m: number of different sending accounts among transfers to the same payee account in the 60 min before, INC.
- f.payers_60m: number of different sending accounts among earlier transfers to the same payee account in the 60 min before (current NOT counted).
- f.cust_amt_60m: sum of amounts over earlier transfers or logins of the same customer in the 60 min before.
- f.dev_big_60m: number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 min before.
- f.dev_fail_30m: number of earlier failed logins on the same DEVICE in the 30 min before.
- f.dev_people_60m: number of different customers among earlier logins or transfers on the same device in the 60 min before.
- f.devices_60m: number of different devices among earlier logins of the same customer in the 60 min before.
- f.failed_25m, f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m: number of earlier failed logins of the same CUSTOMER in the 25/20/30/45/60 min before (no other window exists; the 25-minute one is f.failed_25m, there is no f.failed_logins_25m).
- f.last_memo: memo of the latest earlier transfer of the same account.
- f.last_out_memo: memo of the latest earlier transfer or MFS cash-out of the same account.
- f.last_reset_method: method of the customer's latest earlier password reset.
- f.mins_since_device_change: minutes since the customer's latest device change.
- f.mins_since_fail: minutes since the customer's latest failed login.
- f.mins_since_login: minutes since the customer's latest successful login.
- f.mins_since_out: minutes since the account's latest outgoing payment.
- f.mins_since_reset: minutes since the customer's latest password reset.
- f.mins_since_sim_swap: minutes since the customer's latest SIM swap ("SIM was swapped N minutes ago or less" -> lte N).
- f.new_device: the new device of the customer's latest device change.
- f.out_cnt_60m, f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m: number of earlier outgoing payments from the same account in the 60/10/15/20/25/30 min before (the 60-minute one is f.out_cnt_60m, there is no f.out_count_60m).
- f.out_new_sum_90m: sum of amounts of earlier transfers of the same account to never-paid-before payees in the 90 min before.
- f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m: sum of amounts of earlier outgoing payments from the same account in the 15/30/60/90 min before.
- f.out_sum_30m_inc: sum of amounts of outgoing payments from the same account in the 30 min before, INC (including this one).
- f.tr_max_60m: largest amount among earlier transfers of the same account in the 60 min before.
Pick the keyword whose definition fits EXACTLY (type of event counted, key: same account vs customer vs card vs device vs payee, window, whether the current one counts, count vs distinct vs sum vs max).

EXAMPLE input rule R-ATO-02: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
-> {"id":"R-ATO-02","when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}
EXAMPLE: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
-> {"id":"R-ATO-03","when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}
"""

_cache = {}  # text -> compiled (without id)
_fixtures = {}
_fx_path = os.environ.get("COMPILE_FIXTURES")
if _fx_path and os.path.exists(_fx_path):
    _fixtures = json.load(open(_fx_path))

_client = None
_rot = {}
_inflight = {}


def client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0))
    return _client


class CompileError(Exception):
    pass


def _norm_value(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_norm_value(x) for x in v]
    return v


def _known_fact(f):
    return f in KEYWORDS or (f.startswith("event.") and f[6:] in EVENT_FIELDS)


# Names a model builds from a {N} family for a window the family does not list, where the table defines that
# exact count under another keyword (identical definition: what is counted, key, window, current excluded).
SAME_FEATURE = {
    "f.failed_logins_25m": "f.failed_25m",
    "f.out_count_60m": "f.out_cnt_60m",
}


def _event_prefix(f):
    """Models sometimes drop the "event." prefix ("counterparty.first_seen"). A name that is not a keyword
    but is an event field once prefixed can only mean that event field. Also maps SAME_FEATURE names."""
    if f in SAME_FEATURE:
        log.info("fact %s read as %s", f, SAME_FEATURE[f])
        return SAME_FEATURE[f]
    if not _known_fact(f) and f in EVENT_FIELDS:
        log.info("fact %s read as event.%s", f, f)
        return "event." + f
    return f


def _check_cond(c, depth=0):
    if depth > 8 or not isinstance(c, dict):
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("bad group")
        return {k: [_check_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _check_cond(c["not"], depth + 1)}
    if "fact" in c:
        f, op = c.get("fact"), c.get("op")
        if not isinstance(f, str) or op not in OPS:
            raise CompileError(f"bad leaf {c}")
        f = _event_prefix(f)
        v = _norm_value(c.get("value"))
        if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
            v = [v] if v is not None else []
        return {"fact": f, "op": op, "value": v}
    raise CompileError("unknown node")


def _check_rule(r):
    then = r.get("then") or {}
    d, reason = then.get("decision"), then.get("reason") or "NONE"
    if isinstance(d, str):
        d = d.upper()
    if isinstance(reason, str):
        reason = reason.upper()
    if d not in DECISIONS or reason not in REASONS:
        raise CompileError(f"bad outcome {then}")
    return {
        "when": _check_cond(r.get("when")),
        "then": {"decision": d, "reason": reason, "freeze": bool(then.get("freeze")) and d == "DECLINE"},
        "stop": bool(r.get("stop")),
    }


def _sanity(text, compiled):
    """Light guard: numbers used in the rule should appear in the text."""
    nums = set(re.findall(r"-?\d+", text))
    bad = []

    def walk(c):
        if "fact" in c:
            vals = c["value"] if isinstance(c["value"], list) else [c["value"]]
            for v in vals:
                if isinstance(v, int) and not isinstance(v, bool) and str(v) not in nums:
                    bad.append(v)
        for k in ("all", "any"):
            for x in c.get(k, []) or []:
                walk(x)
        if "not" in c:
            walk(c["not"])
    walk(compiled["when"])
    return bad



_REASON_PHRASES = [
    ("ACCOUNT_TAKEOVER", r"as an? account takeover"),
    ("MULE_ACTIVITY", r"as mule activity"),
    ("SOCIAL_ENGINEERING_SCAM", r"as an? social engineering scam"),
    ("CARD_TESTING", r"as card testing"),
    ("DORMANT_REACTIVATION", r"as an? dormant reactivation"),
    ("NONE", r"with no fraud reason"),
]


def _strip_quotes(text):
    return re.sub(r'"[^"]*"', '""', text)


def _apply_outcome(text, c):
    """Outcome words are fixed by the desk's conventions: read them deterministically
    and override the model when the text is unambiguous."""
    t = _strip_quotes(text).lower().replace("’", "'")
    reasons = {code for code, pat in _REASON_PHRASES if re.search(pat, t)}
    if len(reasons) == 1:
        c["then"]["reason"] = reasons.pop()
    decs = set()
    if re.search(r"\bdecline\b", t):
        decs.add("DECLINE")
    if re.search(r"\bhold\b", t):
        decs.add("HOLD")
    if re.search(r"\bapprove\b", t):
        decs.add("APPROVE")
    if len(decs) == 1:
        c["then"]["decision"] = decs.pop()
    stop_yes = bool(re.search(r"(don't|do not) check any further rules", t))
    stop_no = "keep checking the rest" in t
    if stop_yes != stop_no:
        c["stop"] = stop_yes
    c["then"]["freeze"] = c["then"]["decision"] == "DECLINE" and "freeze the account" in t
    return c


def _quoted_missing(text, c):
    quoted = re.findall(r'"([^"]*)"', text.replace("“", '"').replace("”", '"'))
    vals = set()

    def walk(n):
        if "fact" in n:
            v = n["value"]
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, str):
                    vals.add(x)
        for k in ("all", "any"):
            for x in n.get(k, []) or []:
                walk(x)
        if "not" in n:
            walk(n["not"])
    walk(c["when"])
    return [q for q in quoted if q not in vals]


def _first_json(content):
    """The first JSON value in the reply that holds the rules: an object with "rules", or a bare list of rule
    objects (wrapped as {"rules": [...]}). Models sometimes add text or a second object after it. Else the
    first JSON object at all, else None."""
    dec = json.JSONDecoder()
    first = None
    for m in re.finditer(r"[{\[]", content):
        try:
            obj, _ = dec.raw_decode(content, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and "rules" in obj:
            return obj
        if isinstance(obj, list) and obj and all(isinstance(x, dict) and "id" in x for x in obj):
            return {"rules": obj}
        if first is None and isinstance(obj, dict):
            first = obj
    if isinstance(first, dict) and "id" in first and "when" in first:  # one bare rule object
        return {"rules": [first]}
    return first


async def _call(provider, rules_in, deadline, per_call_cap=99.0):
    base, key_env, model_env, default_model = PROVIDERS[provider]
    keys = [k.strip() for k in os.environ.get(key_env, "").split(",") if k.strip()]
    if not keys:
        raise CompileError(f"{provider}: no key")
    _rot[provider] = _rot.get(provider, -1) + 1
    key = keys[_rot[provider] % len(keys)]
    model = os.environ.get(model_env, default_model)
    user = "Translate these rules:\n" + json.dumps(
        [{"id": r["id"], "text": r["text"]} for r in rules_in], ensure_ascii=False)
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    effort = os.environ.get("REASONING_EFFORT", "low")
    if effort and effort != "none" and _wants_effort(provider, model):
        body["reasoning_effort"] = effort
    end = min(deadline, time.monotonic() + per_call_cap)
    remaining = end - time.monotonic()
    if remaining < 0.5:
        raise CompileError("no time")
    resp = await client().post(f"{base}/chat/completions", json=body,
                               headers={"Authorization": f"Bearer {key}"}, timeout=remaining)
    if resp.status_code == 400 and "reasoning_effort" in body:
        # this provider/model may not take reasoning_effort: retry once without it, and stop sending it
        log.warning("%s %s: 400 with reasoning_effort, retrying without it: %s", provider, model, resp.text[:200])
        _NO_EFFORT.add((provider, model))
        del body["reasoning_effort"]
        remaining = end - time.monotonic()
        if remaining < 0.5:
            raise CompileError(f"{provider}: no time to retry without reasoning_effort")
        resp = await client().post(f"{base}/chat/completions", json=body,
                                   headers={"Authorization": f"Bearer {key}"}, timeout=remaining)
    if resp.status_code != 200:
        raise CompileError(f"{provider} http {resp.status_code}: {resp.text[:300]}")
    content = resp.json()["choices"][0]["message"]["content"] or ""
    data = _first_json(content)
    if data is None:
        raise CompileError(f"{provider}: no json in reply: {content[:200]!r}")
    out = data.get("rules") if isinstance(data, dict) else data
    if not isinstance(out, list):
        raise CompileError(f"no rules list in reply: {content[:200]!r}")
    by_id = {}
    for r in out:
        if isinstance(r, dict) and r.get("id") is not None:
            by_id[str(r["id"])] = r
    result = {}
    for r in rules_in:
        if r["id"] not in by_id:
            raise CompileError(f"missing rule {r['id']}")
        c = _check_rule(by_id[r["id"]])
        c = _apply_outcome(r["text"], c)
        bad = _sanity(r["text"], c)
        if bad:
            raise CompileError(f"rule {r['id']} uses numbers not in text: {bad}")
        miss = _quoted_missing(r["text"], c)
        if miss:
            raise CompileError(f"rule {r['id']} lost quoted values: {miss}")
        result[r["id"]] = c
    return result


MIN_CALL_S = 0.5  # never start an LLM call with less time than this left


MAX_PARALLEL = 2   # LLM requests in flight at once for one compile


async def _compile_llm(todo, deadline):
    """Hedged attempts over the providers (each provider twice, in LLM_PROVIDERS order). The first attempt
    starts at once. If it has not answered after HEDGE_AFTER_S, the next attempt starts beside it (the first
    keeps running); an attempt that fails is replaced at once. The first valid answer wins and the rest are
    cancelled. Nothing runs past the deadline. Slow tails of one provider no longer eat the whole budget."""
    providers = [p.strip() for p in os.environ.get("LLM_PROVIDERS", "gemini,cerebras,groq,openrouter").split(",")
                 if p.strip() in PROVIDERS]
    providers = [p for p in providers if os.environ.get(PROVIDERS[p][1])]
    attempts = providers + providers
    if not attempts:
        raise CompileError("no provider configured")
    hedge_at = time.monotonic() + float(os.environ.get("HEDGE_AFTER_S", "3.5"))
    errors, running = [], {}  # task -> (attempt number, provider, start time)
    nxt = 0

    def launch(why):
        nonlocal nxt
        remaining = deadline - time.monotonic()
        if nxt >= len(attempts) or remaining < MIN_CALL_S:
            return False
        p = attempts[nxt]
        nxt += 1
        task = asyncio.ensure_future(asyncio.wait_for(_call(p, todo, deadline, remaining), timeout=remaining))
        running[task] = (nxt, p, time.monotonic())
        if nxt > 1:
            log.info("compile attempt %d (%s) started: %s, %.2fs left", nxt, p, why, remaining)
        return True

    launch("first")
    try:
        while running:
            now = time.monotonic()
            if now >= deadline:
                break
            can_hedge = hedge_at is not None and len(running) < MAX_PARALLEL and nxt < len(attempts)
            wait_s = deadline - now
            if can_hedge:
                wait_s = min(wait_s, max(0.0, hedge_at - now))
            done, _ = await asyncio.wait(set(running), timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                if can_hedge and time.monotonic() >= hedge_at:
                    hedge_at = None  # one timed hedge per compile; failures still get replaced
                    launch("no answer yet")
                continue
            for task in done:
                i, p, t0 = running.pop(task)
                try:
                    result = task.result()
                    if i > 1 or errors:
                        log.info("compile attempt %d (%s) answered after %.2fs", i, p, time.monotonic() - t0)
                    return result
                except Exception as e:  # noqa
                    errors.append(f"{p}: {type(e).__name__} {e}")
                    log.warning("compile attempt %d failed after %.2fs: %s", i, time.monotonic() - t0, errors[-1])
            target = MAX_PARALLEL if hedge_at is None else 1  # before the hedge point, one at a time
            while len(running) < target and launch("previous attempt failed"):
                pass
    finally:
        for task in running:
            task.cancel()
    errors.append("out of time")
    raise CompileError("; ".join(errors))


def _done_inflight(key, fut):
    _inflight.pop(key, None)
    if not fut.cancelled():
        fut.exception()  # mark it retrieved: its waiters may already have given up at their deadline


async def compile_ruleset(ruleset, budget_s=7.0):
    """Return list of compiled enabled rules sorted by priority/id. Raises CompileError.
    budget_s: time this compile may take. Rules found in the fixtures or the cache need no time;
    if anything must go to an LLM and less than MIN_CALL_S is left, fail at once."""
    deadline = time.monotonic() + budget_s
    rules = (ruleset or {}).get("rules") or []
    enabled = [r for r in rules if isinstance(r, dict) and r.get("enabled")]
    todo = []
    compiled = {}
    for r in enabled:
        text = r.get("text") or ""
        if text in _fixtures:
            compiled[str(r["id"])] = _check_rule(_fixtures[text])
        elif text in _cache:
            compiled[str(r["id"])] = _cache[text]
        else:
            todo.append({"id": str(r["id"]), "text": text})
    if todo:
        if budget_s < MIN_CALL_S:
            raise CompileError(f"no time left to compile ({budget_s:.2f}s of budget)")
        ikey = json.dumps(todo, sort_keys=True)
        fut = _inflight.get(ikey)
        if fut is None:
            fut = asyncio.ensure_future(_compile_llm(todo, deadline))
            _inflight[ikey] = fut
            fut.add_done_callback(lambda f, k=ikey: _done_inflight(k, f))
        try:  # a compile started by another request may run on its own, later deadline
            got = await asyncio.wait_for(asyncio.shield(fut), timeout=max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            raise CompileError("compile did not finish within this request's budget")
        for r in todo:
            compiled[r["id"]] = got[r["id"]]
            _cache[r["text"]] = got[r["id"]]
            log.info("compiled %s: %s", r["id"], json.dumps(got[r["id"]]))
    out = []
    for r in enabled:
        c = compiled[str(r["id"])]
        out.append({"id": r["id"], "priority": r.get("priority", 0), **c})
    out.sort(key=lambda x: (x["priority"], x["id"]))
    return out


def facts_read(compiled_rules):
    """Graded fact names read by enabled rules: built-ins and features only."""
    from .rules import leaf_facts
    names = []
    for r in compiled_rules:
        leaf_facts(r["when"], names)
    return [n for n in names if n in KEYWORDS]
