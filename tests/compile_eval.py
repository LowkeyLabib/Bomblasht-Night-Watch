"""Measure how well an LLM provider compiles rule texts, against tests/compile_cases.json.

Each ruleset is compiled the way a live SESSION_START would compile it: one compile_ruleset call with the
request's 7 s budget, fixtures and cache cleared first. A rule counts as correct when its compiled form means
exactly what the spec says (see canon below); a ruleset that fails to compile (a live 422) fails all its rules.

Needs network and an API key. Not part of the offline suite.

  python tests/compile_eval.py [--env-file .env] [--providers tokensbd] [--repeat 2] [--only CS-03] [--show]

--env-file loads KEY=VALUE lines into this process only; values are never printed.
Exit code 1 if any rule is wrong or failed.
"""
import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
CASES = os.path.join(ROOT, "tests", "compile_cases.json")

from app.features import EVENT_FIELDS, KEYWORDS  # noqa: E402

UNDEFINED = "<not in keyword table>"


def known(fact):
    return fact in KEYWORDS or (fact.startswith("event.") and fact[6:] in EVENT_FIELDS)


def _num(v):
    return isinstance(v, int) and not isinstance(v, bool)


def canon(c):
    """A form of a condition that is equal for conditions that always give the same answer."""
    if "fact" in c:
        f, op, v = c["fact"], c["op"], c.get("value")
        f = f if known(f) else UNDEFINED  # every undefined name reads as missing, and none is graded
        if op == "is_missing":
            v = None
        elif op == "gt" and _num(v):  # every number is whole (Rule Language 1.4)
            op, v = "gte", v + 1
        elif op == "lt" and _num(v):
            op, v = "lte", v - 1
        return {"fact": f, "op": op, "value": v}
    if "not" in c:
        inner = canon(c["not"])
        return inner["not"] if "not" in inner else {"not": inner}
    k = "all" if "all" in c else "any"
    kids = []
    for x in c[k]:
        x = canon(x)
        kids.extend(x[k] if k in x else [x])  # all inside all (any inside any) is the same group
    if len(kids) == 1:
        return kids[0]
    return {k: sorted(kids, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))}


def canon_rule(r):
    then = dict(r["then"])
    then["freeze"] = bool(then.get("freeze")) and then.get("decision") == "DECLINE"
    return {"when": canon(r["when"]), "then": then, "stop": bool(r.get("stop"))}


def plain(r):
    then = dict(r["then"])
    then.setdefault("freeze", False)
    return {"when": r["when"], "then": then, "stop": bool(r.get("stop"))}


def grade(got, expect):
    """'exact', 'equivalent' or 'wrong'."""
    if json.dumps(plain(got), sort_keys=True) == json.dumps(plain(expect), sort_keys=True):
        return "exact"
    if json.dumps(canon_rule(got), sort_keys=True) == json.dumps(canon_rule(expect), sort_keys=True):
        return "equivalent"
    return "wrong"


def load_cases():
    return json.load(open(CASES, encoding="utf-8"))["rulesets"]


def load_env_file(path):
    secrets = []
    for line in open(path, encoding="utf-8-sig").read().splitlines():
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if m and not line.strip().startswith("#"):
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            os.environ.setdefault(m.group(1), v)
            if len(v) >= 8:
                secrets.append(v)
    return secrets


async def main(args):
    secrets = load_env_file(args.env_file) if args.env_file else []
    if args.providers:
        os.environ["LLM_PROVIDERS"] = args.providers
    from app import compiler

    def redact(s):
        for v in secrets:
            s = s.replace(v, "<redacted>")
        return s

    print(f"providers: {os.environ.get('LLM_PROVIDERS', '(default)')}, budget {args.budget:.1f}s, "
          f"repeat {args.repeat}")
    counts = {"exact": 0, "equivalent": 0, "wrong": 0, "failed": 0}
    times, full_ok, total_sets = [], 0, 0
    wrong_ids = {}
    for rep in range(args.repeat):
        for rs in load_cases():
            if args.only and args.only not in rs["name"]:
                continue
            compiler._cache.clear()
            compiler._fixtures.clear()
            payload = {"version": rs["name"], "default": {"decision": "APPROVE", "reason": "NONE"},
                       "rules": [{"id": r["id"], "priority": i * 10, "enabled": True, "text": r["text"]}
                                 for i, r in enumerate(rs["rules"])]}
            t0 = time.monotonic()
            try:
                got = {r["id"]: r for r in await compiler.compile_ruleset(payload, budget_s=args.budget)}
                err = None
            except Exception as e:  # what a live request would answer with 422
                got, err = {}, redact(f"{type(e).__name__}: {e}")[:300]
            took = time.monotonic() - t0
            times.append(took)
            total_sets += 1
            results = []
            for r in rs["rules"]:
                g = "failed" if err else grade(got[r["id"]], r["expect"])
                counts[g] += 1
                results.append((r, g))
                if g in ("wrong", "failed"):
                    wrong_ids[r["id"]] = wrong_ids.get(r["id"], 0) + 1
            ok = sum(g in ("exact", "equivalent") for _, g in results)
            full_ok += ok == len(results)
            print(f"[{rep + 1}] {rs['name']:58s} {took:5.2f}s  {ok}/{len(results)} correct"
                  + (f"  COMPILE FAILED: {err}" if err else ""))
            for r, g in results:
                if g == "wrong":
                    print(f"      {r['id']} WRONG")
                    if args.show:
                        print(f"        text: {r['text']}")
                        print(f"        want: {json.dumps(plain(r['expect']), ensure_ascii=False)}")
                        print(f"        got:  {json.dumps(plain(got[r['id']]), ensure_ascii=False)}")
                elif g == "equivalent" and args.show:
                    print(f"      {r['id']} equivalent (not word-for-word): "
                          f"{json.dumps(plain(got[r['id']]), ensure_ascii=False)}")
    n = sum(counts.values())
    if not n:
        print("no rulesets selected")
        return 1
    print(f"\nrules: {counts['exact'] + counts['equivalent']}/{n} correct "
          f"({counts['exact']} exact, {counts['equivalent']} equivalent), {counts['wrong']} wrong, "
          f"{counts['failed']} in rulesets that failed to compile")
    print(f"rulesets fully correct: {full_ok}/{total_sets}")
    print(f"compile time per ruleset: min {min(times):.2f}s  median {statistics.median(times):.2f}s  "
          f"max {max(times):.2f}s  (over 3.5 s, where a hedge starts: {sum(t > 3.5 for t in times)})")
    if wrong_ids:
        print("rules wrong or failed (times): " + ", ".join(f"{k} x{v}" for k, v in sorted(wrong_ids.items())))
    return 1 if counts["wrong"] or counts["failed"] else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env-file")
    ap.add_argument("--providers")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--budget", type=float, default=7.0)
    ap.add_argument("--only")
    ap.add_argument("--show", action="store_true")
    sys.exit(asyncio.run(main(ap.parse_args())))
