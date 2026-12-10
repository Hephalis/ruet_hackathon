"""Pick worked examples for the model prompt from the verified parser test cases.

    python -m scripts.build_llm_examples      # writes app/llm_examples.json

Greedy cover: each pick adds the most (fact, op) pairs, structures and outcomes not yet shown.
"""
import json
import os

from tests import test_parser as T

CASES = [c for name in ("CASES", "CASES2", "CASES3", "CASES4", "CASES5") for c in getattr(T, name, [])]

N = 16


def features(rule):
    out = set()

    def walk(c, depth):
        if "fact" in c:
            out.add(("leaf", c["fact"], c["op"], type(c.get("value")).__name__))
            out.add(("fact", c["fact"]))
            return
        key = "not" if "not" in c else ("all" if "all" in c else "any")
        out.add(("node", key, depth))
        kids = [c["not"]] if key == "not" else c[key]
        if not kids:
            out.add(("empty", key))
        for k in kids:
            walk(k, depth + 1)
    walk(rule["when"], 0)
    t = rule["then"]
    out |= {("decision", t["decision"]), ("reason", t["reason"]), ("freeze", t.get("freeze")),
            ("stop", rule["stop"])}
    return out


pool = [(t, r) for t, r in CASES if isinstance(r, dict) and "when" in r]
seen, picked = set(), []
while pool and len(picked) < N:
    best = max(pool, key=lambda c: len(features(c[1]) - seen))
    if not features(best[1]) - seen:
        break
    picked.append(best)
    seen |= features(best[1])
    pool.remove(best)

dst = os.path.join(os.path.dirname(__file__), "..", "app", "llm_examples.json")
with open(dst, "w", encoding="utf-8") as fh:
    json.dump([{"text": t, "rule": r} for t, r in picked], fh, ensure_ascii=False, indent=1)
print(f"{len(picked)} examples from {len([1 for t, r in CASES if isinstance(r, dict)])} cases")
