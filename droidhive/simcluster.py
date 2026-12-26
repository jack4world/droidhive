"""A cluster of pretend phones on one machine, with fault injection.

Real worker processes talk to a real coordinator over real HTTP; the chaos
thread SIGKILLs workers at random and brings them back, which is a fair
imitation of Android killing Termux or a battery giving up.
"""
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .client import Client
from .coordinator import serve
from .hive import Hive

FAST_POLICY = {"lease_seconds": 4, "worker_dead_seconds": 8, "spec_min_seconds": 3,
               "retry_backoff_cap": 2, "heavy_patience": 3}


class SimCluster:
    def __init__(self, workers=6, chaos=0.0, llm=None, policy=None, slots=2,
                 sim_latency=0.0, handicap=None, seed=0, chaos_interval=1.0, worker_args=None):
        self.worker_args = worker_args or {}  # {worker index: [extra command-line flags]}
        self.n, self.chaos, self.slots, self.latency = workers, chaos, slots, sim_latency
        self.chaos_interval = chaos_interval
        self.handicap = handicap or {}        # {worker index: slowdown factor}
        self.token = "sim-" + os.urandom(6).hex()
        self.dir = tempfile.mkdtemp(prefix="droidhive-sim-")
        self.hive = Hive(os.path.join(self.dir, "hive.db"),
                         policy=dict(FAST_POLICY, **(policy or {})), llm=llm)
        self.procs, self.kills = {}, 0
        self.rng = random.Random(seed)
        self.stopping = threading.Event()

    def __enter__(self):
        self.server = serve(self.hive, "127.0.0.1", 0, self.token, block=False)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.client = Client(self.url, self.token)
        for i in range(self.n):
            self._spawn(i)
        deadline = time.time() + 30
        while time.time() < deadline and sum(w["alive"] for w in self.hive.workers()) < self.n:
            time.sleep(0.1)
        if self.chaos:
            threading.Thread(target=self._chaos, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        for p in self.procs.values():
            if p.poll() is None:
                p.kill()
            p.wait()
        self.server.shutdown()
        self.server.server_close()
        self.hive.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _worker_cmd(self, i):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, DROIDHIVE_TOKEN=self.token,
                   PYTHONPATH=root + os.pathsep + os.environ.get("PYTHONPATH", ""))
        for secret in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):   # phones never hold the model key,
            env.pop(secret, None)                                 # pretend ones included
        argv = [sys.executable, "-m", "droidhive", "worker", "--coordinator", self.url,
                "--name", f"phone{i:02d}", "--state-dir", os.path.join(self.dir, f"w{i}"),
                "--slots", str(self.slots), "--allow-code", "--quiet",
                "--sim-latency", str(self.latency), "--handicap", str(self.handicap.get(i, 1))]
        argv += list(self.worker_args.get(i, []))
        return argv, env

    def _spawn(self, i):
        argv, env = self._worker_cmd(i)
        self.procs[i] = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)

    def _chaos(self):
        while not self.stopping.wait(self.chaos_interval):
            live = [i for i, p in self.procs.items() if p.poll() is None]
            if len(live) > 1 and self.rng.random() < self.chaos:
                i = self.rng.choice(live)
                self.procs[i].send_signal(signal.SIGKILL)
                self.procs[i].wait()
                self.kills += 1
                threading.Timer(self.rng.uniform(1.0, 3.0), self._revive, args=(i,)).start()

    def _revive(self, i):
        if not self.stopping.is_set():
            self._spawn(i)


MAP_CODE = '''
def main(args, inputs):
    lo, hi = args["lo"], args["hi"]
    small = [p for p in range(2, int(hi ** 0.5) + 2)
             if all(p % q for q in range(2, int(p ** 0.5) + 1))]
    count = 0
    for n in range(max(lo, 2), hi):
        for p in small:
            if p * p > n:
                count += 1
                break
            if n % p == 0:
                break
        else:
            count += 1
    return {"count": count}
'''
REDUCE_CODE = '''
def main(args, inputs):
    return {"primes": sum(v["count"] for k, v in inputs.items()), "chunks": len(inputs)}
'''


def count_primes(limit):
    sieve = bytearray([1]) * limit
    sieve[0:2] = b"\x00\x00"
    for i in range(2, int(limit ** 0.5) + 1):
        if sieve[i]:
            sieve[i * i::i] = bytearray(len(sieve[i * i::i]))
    return sum(sieve)


def run_jobs(c, size, chunks, subtasks, log=print):
    """Two heavy jobs on the cluster `c`: a CPU map-reduce and a self-splitting agent.
    -> True only if both come back exactly right."""
    ok = True
    t0 = time.time()
    step = size // chunks
    ranges = [{"lo": i * step, "hi": size if i == chunks - 1 else (i + 1) * step}
              for i in range(chunks)]
    job = c.client.wait(c.client.map_reduce("primes", ranges, MAP_CODE, REDUCE_CODE), timeout=900)
    got = (job["outputs"].get("reduce") or {}).get("primes")
    want = count_primes(size)
    ok &= got == want
    log(f"[map-reduce] primes below {size}: got {got}, expected {want}  "
        f"{'OK' if got == want else 'WRONG'}  ({time.time() - t0:.1f}s, {chunks} chunks)")

    t0 = time.time()
    rng = random.Random(1)
    subs, total = [], 0
    for i in range(subtasks):
        a, b, d = rng.randint(100, 999), rng.randint(100, 999), rng.randint(10, 99)
        exprs = [f"{a} * {b}", f"{a * b} + {d}", f"{a * b + d} - {a}", f"{a * b + d - a} * 2"]
        ans = (a * b + d - a) * 2
        total += ans
        subs.append({"prompt": f"Compute (({a} * {b} + {d}) - {a}) * 2.",
                     "sim": {"answer": str(ans), "exprs": exprs, "steps": 4, "exact": True}})
    harness = {"agent": {"max_steps": 8, "tools": ["calc", "delegate"]},
               "system_prompt": "Split big jobs with delegate. Use calc. Output only the final answer."}
    jid = c.client.agent("Add up the results of the sub-computations.", harness=harness, llm="sim",
                         extra={"sim": {"answer": str(total), "subtasks": subs, "exact": True}})
    job = c.client.wait(jid, timeout=900)
    got = (job["outputs"].get("root") or {}).get("answer")
    ok &= got == str(total)
    log(f"[agent fan-out] {subtasks} sub-agents x 5 steps each: got {got}, expected {total}  "
        f"{'OK' if got == str(total) else 'WRONG'}  ({time.time() - t0:.1f}s)")
    ev = c.hive.stats()["events"]
    log(f"faults survived: {c.kills} workers killed, {ev.get('lease_lost', 0)} leases lost and "
        f"re-issued, {ev.get('speculate', 0)} speculative backups, "
        f"{ev.get('task_failed', 0)} tasks failed for good")
    return ok


def demo(workers=6, chaos=0.5, size=2_000_000, chunks=60, subtasks=16, log=print, android=False):
    """The two heavy jobs of run_jobs, under fire. Returns True only if both come back exactly
    right. With android=True the phones overheat, lose Wi-Fi, get frozen and killed (see
    androidsim.py)."""
    if android:    # a longer run, so that every phone gets to misbehave at least once
        from .androidsim import AndroidSimCluster
        size, chunks, subtasks = size * 4, chunks * 3, min(32, subtasks * 2)
        cluster = AndroidSimCluster(sim_latency=0.25)
    else:
        cluster = SimCluster(workers, chaos, sim_latency=0.25, handicap={0: 6})
    with cluster as c:
        log(f"cluster up: {c.n} simulated phones, " + ("Android fault model" if android else
            f"chaos={chaos} (random SIGKILL + restart)"))
        ok = run_jobs(c, size, chunks, subtasks, log)
        for ph in (c.report() if android else []):
            log("  %-20s %-30s done=%-4d rests=%d max %.1f°C min %d%% blackouts=%d freezes=%d kills=%d" % (
                ph["phone"], ph["trouble"], ph["done"], ph["rests"], ph["max_temp"], ph["min_battery"],
                ph["blackouts"], ph["freezes"], ph["kills"]))
    return ok
