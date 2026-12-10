"""Evaluate compiled rules (Rule Language sections 1.3-1.4)."""
import unicodedata

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def jtype(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "arr"
    return "obj"


def _same(a, b):
    return jtype(a) == jtype(b) and a == b


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op, fact, value):
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op == "eq":
        return _same(fact, value)
    if op == "neq":
        return jtype(fact) == jtype(value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if jtype(fact) != "num" or jtype(value) != "num":
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value
    if op == "in":
        if not isinstance(value, list):
            return False
        return any(_same(fact, e) for e in value)
    if op == "not_in":
        if not isinstance(value, list):
            return False
        return not any(_same(fact, e) for e in value)
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(isinstance(e, str) and _norm(e) in f for e in value)
    return False


def eval_cond(cond, get_fact):
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, get_fact) for c in (cond.get("all") or []))
    if "any" in cond:
        return any(eval_cond(c, get_fact) for c in (cond.get("any") or []))
    if "not" in cond:
        return not eval_cond(cond.get("not"), get_fact)
    if "fact" in cond:
        return eval_leaf(cond.get("op"), get_fact(cond.get("fact")), cond.get("value"))
    return False


def leaf_facts(cond, out):
    if not isinstance(cond, dict):
        return
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")) or []:
            leaf_facts(c, out)
    elif "not" in cond:
        leaf_facts(cond.get("not"), out)
    elif "fact" in cond and isinstance(cond.get("fact"), str):
        if cond["fact"] not in out:
            out.append(cond["fact"])


def sort_rules(rules):
    return sorted(rules, key=lambda r: (r["priority"], r["id"]))


def run_rules(compiled, default, get_fact):
    """compiled: list of {id, priority, when, then, stop} already filtered to enabled & sorted.
    Returns (decision, reason_codes, matched_ids, freeze)."""
    matched = []
    for r in compiled:
        if eval_cond(r["when"], get_fact):
            matched.append(r)
            if r.get("stop"):
                break
    if not matched:
        d = (default or {}).get("decision", "APPROVE")
        reason = (default or {}).get("reason", "NONE")
        return d, [reason or "NONE"], [], False
    decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY.get(d, 0))
    reasons = []
    for r in matched:
        rc = r["then"].get("reason") or "NONE"
        if rc != "NONE" and rc not in reasons:
            reasons.append(rc)
    if not reasons:
        reasons = ["NONE"]
    freeze = decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)
    return decision, reasons, [r["id"] for r in matched], freeze
