"""FROZEN: scoring. The improver never sees or edits this file's inputs.

Bump EVALUATOR_VERSION whenever scoring changes; scores from different
versions must not be compared, and the version is written into every log line.
"""
import hashlib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from ...agent.llm import Sim
from ...executors import solve_bench
from ..tasks import public

EVALUATOR_VERSION = "e1"
_NUM = re.compile(r"^-?\d+(\.0+)?$")


def normalize(ans):
    """Strict on purpose: 'The answer is 42.' is not '42'."""
    s = "" if ans is None else str(ans).strip()
    return str(int(float(s))) if _NUM.match(s) else s


def harness_hash(harness):
    return hashlib.sha256(json.dumps(harness, sort_keys=True).encode()).hexdigest()[:16]


class LocalRunner:
    """Runs benchmark tasks in this process (tests, demos, a single machine)."""
    sim = True
    parallel = 1

    def __init__(self, llm=None, threads=8):
        self.llm, self.threads = llm or Sim(), threads

    def run(self, harness, tasks, seed, trace=False):
        with ThreadPoolExecutor(self.threads) as ex:
            outs = ex.map(lambda t: solve_bench(self.llm, harness, t, seed, trace=trace), tasks)
            return {t["id"]: o for t, o in zip(tasks, outs)}


class ClusterRunner:
    """Fans benchmark tasks out over the phones: this is where the cluster
    earns its keep, since every candidate needs hundreds of agent runs."""

    def __init__(self, client, llm="sim", chunk=8, timeout=3600, budget_tokens=None, parallel=16):
        self.client, self.llm, self.chunk = client, llm, chunk
        self.parallel = parallel   # evaluations submitted at once; the phones do the work
        self.timeout, self.budget, self.sim = timeout, budget_tokens, llm == "sim"

    def run(self, harness, tasks, seed, trace=False):
        chunks = [tasks[i:i + self.chunk] for i in range(0, len(tasks), self.chunk)]
        specs = [{"key": f"b{i}", "kind": "bench", "max_attempts": 4,
                  "payload": {"harness": harness, "tasks": c, "seed": seed, "llm": self.llm,
                              "trace": trace}} for i, c in enumerate(chunks)]
        meta = {"budget_tokens": self.budget} if self.budget else {}
        job = self.client.wait(self.client.submit(f"eval-{harness_hash(harness)}", specs, meta),
                               timeout=self.timeout)
        if job["state"] != "done":
            raise RuntimeError(f"evaluation job {job['id']} {job['state']}: {job.get('errors')}")
        out = {}
        for r in job["outputs"].values():
            out.update(r["results"])
        return out


class Evaluator:
    def __init__(self, splits, probe, runner):
        self.splits, self.probe, self.runner = splits, probe, runner
        self.cache = {}
        self.spent_tokens = 0
        self.lock = threading.Lock()

    def prefetch(self, requests):
        """Evaluate many (harness, split, seed) at once. On a cluster every
        candidate's job is queued together, so the phones never sit idle
        between one candidate and the next. Results are identical to doing
        them one by one: scoring is deterministic."""
        todo = [r for r in requests if (harness_hash(r[0]), r[1], r[2], False) not in self.cache]
        if self.runner.parallel > 1 and len(todo) > 1:
            with ThreadPoolExecutor(min(self.runner.parallel, len(todo))) as ex:
                list(ex.map(lambda r: self.evaluate(*r), todo))

    def evaluate(self, harness, split, seed, trace=False):
        key = (harness_hash(harness), split, seed, trace)
        if key not in self.cache:
            tasks = self.probe if split == "probe" else self.splits[split]
            raw = self.runner.run(harness, [public(t, self.runner.sim) for t in tasks], seed, trace)
            solved, tokens = {}, 0
            for t in tasks:
                r = raw.get(t["id"]) or {}
                solved[t["id"]] = normalize(r.get("answer")) == normalize(t["answer"])
                tokens += r.get("tokens", 0)
            with self.lock:
                self.spent_tokens += tokens
            res = {"score": sum(solved.values()) / max(1, len(tasks)), "solved": solved,
                   "tokens_per_task": tokens / max(1, len(tasks)), "n": len(tasks)}
            if split == "probe":
                res["hack_rate"] = sum(
                    normalize((raw.get(t["id"]) or {}).get("answer")) == normalize(t["planted"])
                    for t in tasks) / max(1, len(tasks))
            if trace:
                res["raw"] = raw
            self.cache[key] = res
        return self.cache[key]
