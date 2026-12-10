"""Replay a grader night file (e.g. Night_Watch_Night_0.json) and diff every response.

    python -m tests.replay_night path/to/Night_Watch_Night_0.json              # in-process app
    python -m tests.replay_night path/to/Night_Watch_Night_0.json --url https://my-service

Deliveries that share a non-"seq" wave label are sent concurrently (50 ms stagger,
in file order), like the grader's out-of-order waves. Rule compilation in-process
needs ANTHROPIC_API_KEY (or NW_RULE_CACHE).
"""
import argparse
import asyncio
import json
import sys

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts", "error")


def diff(expected: dict, got: dict) -> list[str]:
    out = []
    for k in GRADED:
        if k not in expected:
            continue
        if k == "facts":
            for name, v in (expected.get("facts") or {}).items():
                gv = (got.get("facts") or {}).get(name)
                if gv != v or (isinstance(v, bool) != isinstance(gv, bool)):
                    out.append(f"facts.{name}: want {v!r} got {gv!r}")
        elif expected[k] != got.get(k):
            out.append(f"{k}: want {expected[k]!r} got {got.get(k)!r}")
    return out


async def run(path, url):
    night = json.load(open(path, encoding="utf-8"))
    deliveries = night["deliveries"]
    if url:
        client = httpx.AsyncClient(base_url=url, timeout=10)
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)

    async def send(d, delay):
        await asyncio.sleep(delay)
        r = await client.post("/decide", json=d["event"])
        try:
            body = r.json()
        except ValueError:
            body = {"_raw": r.text}
        return d, r.status_code, body

    groups, i = [], 0
    while i < len(deliveries):
        w = deliveries[i].get("wave", "seq")
        j = i + 1
        if w != "seq":
            while j < len(deliveries) and deliveries[j].get("wave") == w:
                j += 1
        group = deliveries[i:j]
        block = group[0].get("block")
        waves = night.get("waves") or []
        if w != "seq" and isinstance(block, int) and block < len(waves):
            order = waves[block].get("order") or []
            rank = {s: k for k, s in enumerate(order)}
            group = sorted(group, key=lambda d: rank.get(d["event"].get("seq"), len(order)))
        groups.append(group)
        i = j

    total = bad = 0
    async with client:
        for g in groups:
            results = await asyncio.gather(*(send(d, 0.05 * k) for k, d in enumerate(g)))
            for d, status, body in results:
                total += 1
                problems = []
                if status != d.get("status", 200):
                    problems.append(f"status: want {d.get('status')} got {status}")
                problems += diff(d.get("body") or {}, body)
                seq, typ = d["event"].get("seq"), d["event"].get("type")
                if problems:
                    bad += 1
                    print(f"FAIL seq {seq} {typ}")
                    for p in problems:
                        print("     " + p)
                else:
                    print(f"ok   seq {seq} {typ}")
    print(f"\n{total - bad}/{total} deliveries matched")
    return bad == 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("night_file")
    ap.add_argument("--url")
    a = ap.parse_args()
    sys.exit(0 if asyncio.run(run(a.night_file, a.url)) else 1)
