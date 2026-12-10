"""
Mid-stream failover test.

Streams a long answer through the router, and after 40 tokens tells
the router to make the serving machine "crash" mid-answer. The answer should
keep flowing from another machine, with no error and no repeated text.

Run on the Mac (router running, both qwen machines available):
    python test_failover.py                 # start on mac-qwen3b, crash it, continue on pc-qwen3b
    python test_failover.py pc-qwen3b       # start on the PC, crash it, continue on the Mac
    python test_failover.py mac-qwen3b manual
    TEST_MODEL=qwen python test_failover.py  # use another model
        -> no injected crash: stop that machine's llama-server yourself (Ctrl+C) mid-answer
"""

import asyncio
import json
import os
import sys
import time

import httpx

ROUTER = os.environ.get("ROUTER", "http://127.0.0.1:9000")
KEY = os.environ.get("FLEET_KEY", "")
if not KEY:
    sys.exit("Set your ADMIN key first:  export FLEET_KEY=sk-fleet-...  (crash injection is admin-only)")
AUTH = {"Authorization": f"Bearer {KEY}"}
MODEL = os.environ.get("TEST_MODEL", "qwen3b")
START_NODE = sys.argv[1] if len(sys.argv) > 1 else f"mac-{MODEL}"
MANUAL = len(sys.argv) > 2 and sys.argv[2] == "manual"


async def main():
    body = {
        "model": MODEL,
        "stream": True,
        "max_tokens": 300,
        "messages": [{"role": "user",
                      "content": "Write a numbered list of 25 interesting facts about the ocean, one line each."}],
    }
    t0 = time.time()
    tokens = 0
    text = ""
    switches = []
    injected = False
    async with httpx.AsyncClient(timeout=300) as client:
        async with client.stream("POST", ROUTER + "/v1/chat/completions", json=body,
                                 headers={"x-prefer-node": START_NODE, **AUTH}) as resp:
            if resp.status_code != 200:
                print("Router refused the request:", (await resp.aread()).decode())
                print("Check http://localhost:9000/ - are the qwen machines 'ready'?")
                return
            async for line in resp.aiter_lines():
                if line.startswith(":"):
                    note = line[1:].strip()
                    switches.append((round(time.time() - t0, 1), note))
                    print(f"\n\n>>> [{time.time() - t0:4.1f}s] {note}\n", flush=True)
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                obj = json.loads(data)
                if "error" in obj:
                    print("\n\nERROR:", obj["error"]["message"])
                    break
                piece = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
                if piece:
                    tokens += 1
                    text += piece
                    print(piece, end="", flush=True)
                if not injected and not MANUAL and tokens >= 40:   # crash early, at any speed
                    injected = True
                    who = switches[-1][1].split()[-1] if switches else START_NODE
                    r = await client.post(f"{ROUTER}/admin/inject-failure/{who}", headers=AUTH)
                    if r.status_code != 200:
                        print("\n\n>>> crash injection refused:", r.json()["error"]["message"])
                    print(f"\n\n>>> [{time.time() - t0:4.1f}s] injecting a crash into {who}\n", flush=True)

    print("\n\n---- result ----")
    print(f"tokens received : {tokens}")
    print(f"total time      : {time.time() - t0:.1f}s")
    for at, note in switches:
        print(f"at {at:>5}s      : {note}")
    print("failover worked :", "YES" if len(switches) > 1 and tokens > 0 else "no switch happened")


asyncio.run(main())
