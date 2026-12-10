"""
Simulated llama-server for testing the fleet without real models or hardware.

Same command-line flags as llama-server (-hf, -c, -ngl, --host, --port, --api-key),
same OpenAI-style API, and llama.cpp-style "timings" in every answer. It sleeps
instead of computing, so dozens can run on one laptop.

Speed comes from the simulated hardware of the agent that starts it:
  FLEET_SIM_DECODE_K   decode tokens/s = K / model size in GB   (apple ~45, nvidia ~140, cpu ~17)
  FLEET_SIM_PREFILL_X  prefill speed = decode speed x this       (apple ~12, nvidia ~25, cpu ~6)
Behaviour:
  * a prompt-cache: a prompt that extends one it has seen recently skips that prefix
  * each extra request running at once slows every request by FLEET_SIM_SLOWDOWN (default 0.25)
  * FLEET_SIM_STALL_EVERY=N  : every Nth fresh streamed answer stops sending tokens halfway (stall test)
Text is deterministic: words w0 w1 w2 ... continuing from any partial answer given as
the last assistant message, so continuity after a failover can be checked exactly.
"""

import argparse
import asyncio
import json
import os
import re
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

p = argparse.ArgumentParser()
p.add_argument("-hf", default="model")
p.add_argument("-c", type=int, default=4096)
p.add_argument("-ngl", type=int, default=0)
p.add_argument("--host", default="127.0.0.1")
p.add_argument("--port", type=int, required=True)
p.add_argument("--api-key", default="")
a = p.parse_args()


def model_gb(name):
    n = name.lower()
    m = re.search(r"(\d+(?:\.\d+)?)b", n)
    params = float(m.group(1)) if m else 1.0
    return max(0.25, params * 0.62)          # Q4_K_M is roughly 0.6 GB per billion parameters


GB = model_gb(a.hf)
DECODE_TPS = float(os.environ.get("FLEET_SIM_DECODE_K", "45")) / GB
PREFILL_TPS = DECODE_TPS * float(os.environ.get("FLEET_SIM_PREFILL_X", "12"))
SLOWDOWN = float(os.environ.get("FLEET_SIM_SLOWDOWN", "0.25"))
STALL_EVERY = int(os.environ.get("FLEET_SIM_STALL_EVERY", "0"))
START = time.time()
app = FastAPI()
state = {"running": 0, "answers": 0, "cache": []}       # cache: recent prompt texts (one per slot)


def tokens(text):
    return max(1, len(text) // 4)


def prompt_text(msgs):
    return "".join(f"<{m.get('role')}>{m.get('content') or ''}" for m in msgs)


def cached_prefix(text):
    best = 0
    for old in state["cache"]:
        k = 0
        lim = min(len(old), len(text))
        while k < lim and old[k] == text[k]:
            k += 1
        best = max(best, k)
    return best


def remember(text):
    state["cache"] = ([text] + [t for t in state["cache"] if t != text])[:4]


@app.get("/health")
async def health():
    if time.time() - START < 1.0:
        return JSONResponse({"status": "loading model"}, status_code=503)
    return {"status": "ok"}


@app.post("/tokenize")
async def tokenize(request: Request):
    if a.api_key and request.headers.get("authorization") != f"Bearer {a.api_key}":
        return JSONResponse({"error": {"message": "Invalid API Key"}}, status_code=401)
    words = (await request.json()).get("content", "").split()
    return {"tokens": list(range(len(words)))}             # the simulated model: one token per word


@app.post("/v1/chat/completions")
async def chat(r: Request):
    if a.api_key and r.headers.get("authorization") != f"Bearer {a.api_key}":
        return JSONResponse({"error": {"message": "Invalid API Key"}}, status_code=401)
    b = await r.json()
    msgs = b.get("messages", [])
    n_out = int(b.get("max_tokens") or 64)
    partial = msgs[-1]["content"] if msgs and msgs[-1].get("role") == "assistant" else ""
    if os.environ.get("FLEET_SIM_STOP_EARLY") and not partial:   # real answers often end before max_tokens
        import random
        n_out = random.randint(max(1, n_out // 5), n_out)
    first_word = len(partial.split())
    if partial and os.environ.get("FLEET_SIM_SEAM_REPEAT"):      # imitate a model that repeats the last word
        first_word = max(0, first_word - 1)
    if partial and os.environ.get("FLEET_SIM_SEAM_SKIP"):        # imitate a continuation that loses words
        first_word += int(os.environ["FLEET_SIM_SEAM_SKIP"])
    text = prompt_text(msgs)
    cache_chars = cached_prefix(text) if b.get("cache_prompt", True) else 0
    remember(text)
    prompt_total = tokens(text)
    cached = min(prompt_total, cache_chars // 4)
    processed = prompt_total - cached
    stall = False
    if b.get("stream") and not partial:                 # only fresh streamed answers count (not continuations)
        state["answers"] += 1
        stall = STALL_EVERY and state["answers"] % STALL_EVERY == 0

    async def produce():
        state["running"] += 1
        try:
            slow = 1 + SLOWDOWN * (state["running"] - 1)
            t0 = time.time()
            await asyncio.sleep(0.03 + processed / PREFILL_TPS * slow)
            t1 = time.time()
            for i in range(n_out):
                if stall and i == n_out // 2:
                    await asyncio.sleep(3600)
                slow = 1 + SLOWDOWN * (state["running"] - 1)
                await asyncio.sleep(slow / DECODE_TPS)
                yield f"w{first_word + i} "
            t2 = time.time()
            produce.timings = {"cache_n": cached, "prompt_n": processed, "prompt_ms": (t1 - t0) * 1000,
                               "predicted_n": n_out, "predicted_ms": (t2 - t1) * 1000}
        finally:
            state["running"] -= 1

    produce.timings = None
    if b.get("stream"):
        async def sse():
            k = 0
            async for t in produce():
                k += 1
                yield "data: " + json.dumps({"id": "sim", "object": "chat.completion.chunk",
                                             "choices": [{"index": 0, "delta": {"content": t},
                                                          "finish_reason": None}]}) + "\n\n"
            yield "data: " + json.dumps({"id": "sim", "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                                         "timings": produce.timings}) + "\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(sse(), media_type="text/event-stream")
    out = "".join([t async for t in produce()])
    return {"id": "sim", "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": out}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": prompt_total, "completion_tokens": n_out,
                      "total_tokens": prompt_total + n_out}, "timings": produce.timings}


if __name__ == "__main__":
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
