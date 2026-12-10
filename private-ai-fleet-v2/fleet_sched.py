"""
Predictive scheduling: for every candidate node, predict when a request would
finish (mean and 90th percentile), then pick the best.

    finish = queue wait + time to first token + output tokens x time per token
           + owner-return risk (bonus machines)

  * time to first token  = overhead + uncached prompt tokens / prefill speed
  * time per token       = learned per node AND per machine-wide concurrency
                           (models on one machine compete for the same chip)
  * uncached tokens      = prompt minus what this node already holds in its
                           KV cache for this conversation (prefix index)
  * heat / memory        = slow-down factors from the agent's reports
  * owner-return risk    = survival model of each machine's past idle periods

Before a node has been measured, its speed comes from a hardware prior,
calibrated on the first real fleet (MacBook Air M-series, Windows CPU PC).
"""

import hashlib
import json
import math
import time
from collections import OrderedDict, deque

Z90 = 1.2816                     # one-sided 90% normal quantile (used until there is enough history)
CALIB_MIN = 20                   # outcomes per (node, load bucket) before empirical calibration takes over


def load_bucket(level):
    return "1" if level <= 1 else "2-3" if level <= 3 else "4+"


def quantile(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    pos = q * (len(xs) - 1)
    lo, hi = int(pos), min(int(pos) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)

# decode tokens/s ~= K / model size in GB   (fit on measured runs:
#   Apple M-series 3B (2.6 GB): 16-18 tok/s  -> K ~ 45
#   Windows CPU    3B (2.6 GB):  6.4 tok/s   -> K ~ 17)
HW_PRIOR = {
    "apple":  {"decode_k": 45.0,  "prefill_mult": 12.0},
    "nvidia": {"decode_k": 140.0, "prefill_mult": 25.0},
    "cpu":    {"decode_k": 17.0,  "prefill_mult": 6.0},
}


class Stat:
    """Exponentially weighted mean and variance."""

    def __init__(self, alpha=0.25, mean=None, var=0.0, n=0):
        self.alpha, self.mean, self.var, self.n = alpha, mean, var, n

    def add(self, x):
        self.n += 1
        if self.mean is None:
            self.mean, self.var = x, (0.25 * x) ** 2      # wide until more samples arrive
            return
        d = x - self.mean
        self.mean += self.alpha * d
        self.var = (1 - self.alpha) * (self.var + self.alpha * d * d)

    def to(self):
        return {"mean": self.mean, "var": self.var, "n": self.n}

    @classmethod
    def frm(cls, d):
        return cls(mean=d.get("mean"), var=d.get("var", 0.0), n=d.get("n", 0))


class NodeModel:
    """Learned performance of one model on one machine."""

    def __init__(self, accel="cpu", model_gb=2.0):
        prior = HW_PRIOR.get(accel, HW_PRIOR["cpu"])
        self.prior_decode_tps = prior["decode_k"] / max(model_gb, 0.3)
        self.prior_prefill_tps = self.prior_decode_tps * prior["prefill_mult"]
        self.prefill = Stat()          # prompt tokens per second
        self.overhead = Stat()         # seconds before prefill really starts
        self.tpot = {}                 # machine concurrency level -> Stat(seconds per token)
        self.best_tpot = {}            # level -> best (lowest) mean seen
        self.service = Stat()          # whole request seconds (for queue waits)
        self.cache_hits = Stat(alpha=0.1)
        self.calib = {}                # load bucket -> recent actual/raw-predicted ratios

    # ---- learning -------------------------------------------------------
    def observe(self, *, prompt_tokens_processed, prompt_s, out_tokens, decode_s, level, service_s,
                cached_tokens=0, prompt_tokens_total=0):
        if prompt_tokens_processed >= 16 and prompt_s > 0:
            self.prefill.add(prompt_tokens_processed / prompt_s)
        if out_tokens >= 4 and decode_s > 0:
            st = self.tpot.setdefault(min(level, 8), Stat())
            st.add(decode_s / out_tokens)
            lvl = min(level, 8)
            self.best_tpot[lvl] = min(self.best_tpot.get(lvl, 1e9), st.mean)
        if service_s > 0:
            self.service.add(service_s)
        if prompt_tokens_total > 0:
            self.cache_hits.add(min(1.0, cached_tokens / prompt_tokens_total))

    def observe_ttft(self, ttft_s, uncached_tokens):
        pf = self.prefill_tps()
        self.overhead.add(max(0.0, ttft_s - uncached_tokens / pf))

    # ---- estimates ------------------------------------------------------
    def prefill_tps(self):
        return self.prefill.mean or self.prior_prefill_tps

    def tpot_at(self, level):
        """(mean, variance) seconds per token at a machine concurrency level."""
        level = max(1, min(level, 8))
        known = {k: v for k, v in self.tpot.items() if v.mean}
        if level in known and known[level].n >= 2:
            s = known[level]
            return s.mean, s.var
        if len(known) >= 2:            # fit tpot = a + b*(level-1) by least squares
            xs, ys = zip(*[(k - 1, v.mean) for k, v in known.items()])
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            sxx = sum((x - mx) ** 2 for x in xs) or 1e-9
            b = max(0.0, sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx)
            a = max(1e-4, my - b * mx)
            mean = a + b * (level - 1)
            var = max(v.var for v in known.values())
            return mean, var
        if known:
            k, s = next(iter(known.items()))
            mean = s.mean * (1 + 0.3 * (level - 1)) / (1 + 0.3 * (k - 1))
            return mean, s.var + (0.3 * mean) ** 2
        mean = (1 / self.prior_decode_tps) * (1 + 0.3 * (level - 1))
        return mean, (0.5 * mean) ** 2                       # unmeasured: wide interval

    def health(self):
        """Recent speed / best speed at the most-used level (1.0 = full speed)."""
        if not self.tpot:
            return None
        lvl = max(self.tpot, key=lambda k: self.tpot[k].n)
        cur, best = self.tpot[lvl].mean, self.best_tpot.get(lvl)
        return round(min(1.0, best / cur), 2) if cur and best else None

    def predict(self, *, prompt_tokens, cached_tokens, out_tokens, queue_ahead, slots,
                machine_level, slow_factor=1.0, risk_p=0.0):
        uncached = max(0, prompt_tokens - cached_tokens)
        pf = self.prefill_tps()
        pf_rel_var = (self.prefill.var / self.prefill.mean ** 2) if self.prefill.mean else 0.25
        ov = self.overhead.mean if self.overhead.mean is not None else 0.15
        ttft = (ov + uncached / pf) * slow_factor
        ttft_var = (uncached / pf) ** 2 * pf_rel_var + (self.overhead.var or 0.01)

        tp_mean, tp_var = self.tpot_at(machine_level)
        decode = out_tokens * tp_mean * slow_factor
        decode_var = (out_tokens * slow_factor) ** 2 * tp_var

        waits = queue_ahead // max(slots, 1)
        svc = self.service.mean if self.service.mean else ttft + decode
        queue = waits * svc
        queue_var = waits * (self.service.var or (0.3 * svc) ** 2)

        mean = queue + ttft + decode
        std = math.sqrt(max(0.0, ttft_var + decode_var + queue_var))
        risk = risk_p * mean            # if the owner returns, the remainder is redone elsewhere
        raw = mean + risk
        out = {"mean": raw, "p90": raw + Z90 * std, "model_mean": raw, "calibrated": False,
               "ttft": queue + ttft, "decode": decode, "queue": queue, "std": std, "risk": risk,
               "uncached_tokens": uncached, "level": machine_level}
        # Empirical calibration (split-conformal style): how did REAL answers on this node, at this
        # load, compare with the model's raw prediction? Use the median ratio to correct bias and
        # the 90th-percentile ratio as p90, instead of assuming a normal distribution.
        hist = self.calib.get(load_bucket(machine_level))
        if hist and len(hist) >= CALIB_MIN:
            med, q90 = quantile(hist, 0.5), quantile(hist, 0.9)
            out.update(mean=raw * med, p90=max(raw * q90, raw * med), calibrated=True,
                       ttft=(queue + ttft) * med, decode=decode * med)
        return out

    def record_outcome(self, raw_mean, actual_s, level):
        """Remember actual / raw-predicted time (raw, so calibration never feeds on itself)."""
        if raw_mean and raw_mean > 0 and actual_s > 0:
            self.calib.setdefault(load_bucket(level), deque(maxlen=200)).append(actual_s / raw_mean)

    # ---- persistence ----------------------------------------------------
    def to(self):
        return {"prefill": self.prefill.to(), "overhead": self.overhead.to(), "service": self.service.to(),
                "tpot": {str(k): v.to() for k, v in self.tpot.items()},
                "best_tpot": {str(k): v for k, v in self.best_tpot.items()},
                "cache_hits": self.cache_hits.to(), "calib": {k: list(v) for k, v in self.calib.items()}}

    def load(self, d):
        self.prefill, self.overhead = Stat.frm(d.get("prefill", {})), Stat.frm(d.get("overhead", {}))
        self.service, self.cache_hits = Stat.frm(d.get("service", {})), Stat.frm(d.get("cache_hits", {}))
        self.tpot = {int(k): Stat.frm(v) for k, v in d.get("tpot", {}).items()}
        self.best_tpot = {int(k): v for k, v in d.get("best_tpot", {}).items()}
        self.calib = {k: deque(v, maxlen=200) for k, v in d.get("calib", {}).items()}


class OwnerModel:
    """How long does this machine's owner usually stay away?  Survival model of idle periods."""

    PRIOR_MEAN_S = 20 * 60

    def __init__(self):
        self.sessions = deque(maxlen=300)     # completed idle period lengths (seconds)

    def add_session(self, seconds):
        if seconds > 0:
            self.sessions.append(seconds)

    def p_return_within(self, idle_so_far, horizon):
        """P(owner comes back within `horizon` seconds | away for `idle_so_far` seconds)."""
        if len(self.sessions) < 5:           # not enough history: memoryless prior
            return 1 - math.exp(-horizon / self.PRIOR_MEAN_S)
        alive_now = sum(1 for s in self.sessions if s > idle_so_far) + 1
        alive_later = sum(1 for s in self.sessions if s > idle_so_far + horizon) + 0.5
        return max(0.0, min(1.0, 1 - alive_later / alive_now))

    def to(self):
        return list(self.sessions)

    def load(self, d):
        self.sessions = deque(d or [], maxlen=300)


BLOCK_CHARS = 256                # about 64 tokens: the granularity of the prefix index


def message_chain_hashes(messages, block=BLOCK_CHARS):
    """Cumulative hashes of the prompt text every `block` characters and at the end of each message,
    with the approximate tokens covered so far. Two prompts that share their first N characters
    share their first N // block hashes even inside one message, which is how engines' prefix
    caches behave (llama.cpp reuses the longest common token prefix)."""
    out, h, pos = [], hashlib.sha1(), 0
    for m in messages:
        content = m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
        piece = f"<{m.get('role')}>{content or ''}"
        i = 0
        while i < len(piece):
            take = min(len(piece) - i, block - pos % block)
            h.update(piece[i:i + take].encode())
            i, pos = i + take, pos + take
            if pos % block == 0:
                out.append((h.copy().hexdigest(), pos // 4))
        if pos % block:
            out.append((h.copy().hexdigest(), pos // 4))
    return out


class PrefixIndex:
    """Router-side map of which node holds which conversation prefix in its KV cache.

    llama-server keeps the prompt of each of its slots cached; a follow-up turn
    sent to the same node skips re-processing the shared prefix. Each node holds
    only a few conversations, so every node keeps a bounded LRU of prefix-block hashes.
    This is an ESTIMATE; the engine's measured reuse (timings.cache_n) is logged next to it
    for every request, and /admin/calibration compares the two."""

    def __init__(self, prompts_per_node=4, ttl_s=900):
        # llama-server keeps the last prompt of each of its slots (4 by default), so remember
        # that many prompts per node, not every prompt ever seen.
        self.per_node, self.ttl_s = prompts_per_node, ttl_s
        self.nodes = {}                      # node name -> deque of (set of block hashes, {hash: tokens}, time)

    def cached_tokens(self, node, chain):
        best, now = 0, time.time()
        for hashes, tokens_at, t in self.nodes.get(node, ()):
            if now - t > self.ttl_s:
                continue
            for h, tokens in reversed(chain):
                if h in hashes:
                    best = max(best, tokens)
                    break
        return best

    def remember(self, node, chain):
        if not chain:
            return
        q = self.nodes.setdefault(node, deque(maxlen=self.per_node))
        hs = {h for h, _ in chain}
        for i, (old, _, _) in enumerate(q):          # this prompt extends a remembered one: replace it
            if old <= hs:
                del q[i]
                break
        q.append((hs, dict(chain), time.time()))

    def forget(self, node):
        self.nodes.pop(node, None)
