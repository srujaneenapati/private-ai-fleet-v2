"""
Fleet test - fires several requests at the router at the same time
and shows which machine answered each one and how long it took.

Run on the Mac (router must be running):
    python test_fleet.py          # 6 parallel requests
    python test_fleet.py 10       # 10 parallel requests
"""

import asyncio
import os
import sys
import time

import httpx

ROUTER = os.environ.get("ROUTER", "http://127.0.0.1:9000")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 6
KEY = os.environ.get("FLEET_KEY", "")
MODEL = os.environ.get("TEST_MODEL", "qwen3b")
if not KEY:
    sys.exit("Set your key first:  export FLEET_KEY=sk-fleet-...")
AUTH = {"Authorization": f"Bearer {KEY}"}


async def one(client: httpx.AsyncClient, i: int):
    body = {
        "model": MODEL,
        "messages": [{"role": "user", "content": f"Give me one fun fact about the number {i}."}],
        "max_tokens": 60,
    }
    t0 = time.time()
    try:
        r = await client.post(ROUTER + "/v1/chat/completions", json=body, headers=AUTH)
        who = r.headers.get("x-served-by", "-")
        ok = r.status_code == 200
        toks = (r.json().get("usage") or {}).get("completion_tokens", 0) if ok else 0
        if not ok:
            who = r.json().get("error", {}).get("code", "-")
        return i, who, r.status_code, toks, time.time() - t0
    except Exception as e:
        return i, f"error: {e}", 0, 0, time.time() - t0


async def main():
    async with httpx.AsyncClient(timeout=300) as client:
        print("fleet before:")
        r = await client.get(ROUTER + "/fleet", headers=AUTH)
        for n in (r.json() if r.status_code == 200 else []):      # needs a viewer/admin key in v2
            print(f"  {n['name']:<10} {n['status']:<12} speed curve={n['speed_curve']}  health={n['health']}")
        print(f"\nsending {N} requests at once...\n")
        t0 = time.time()
        results = await asyncio.gather(*(one(client, i) for i in range(1, N + 1)))
        for i, who, code, toks, secs in results:
            print(f"  req {i:>2}  ->  {who:<10}  HTTP {code}  {toks:>3} tokens  {secs:5.1f}s")
        print(f"\nall done in {time.time() - t0:.1f}s")
        counts = {}
        for _, who, *_ in results:
            counts[who] = counts.get(who, 0) + 1
        print("served per node:", counts)
        u = (await client.get(ROUTER + "/usage", headers=AUTH)).json()
        for row in u.get("rows", []):
            if row["name"] == u["you"]:
                limit = f"{row['daily_limit']:,}" if row["daily_limit"] else "no limit"
                print(f"your usage today: {row['tokens']:,} tokens in {row['requests']} requests ({limit})")


asyncio.run(main())
