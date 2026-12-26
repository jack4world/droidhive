"""The CPU job of the cluster tests, done on ONE machine without DroidHive, two ways:

    python bench/same_job.py procs --procs 8     # no framework: N python processes, each takes its share of the chunks
    python bench/same_job.py dask --procs 8      # Dask distributed: a scheduler and N single-threaded workers on this machine

Both compute exactly what bench/phone_workers.py has the phones compute (the number of primes
below --size, in --chunks pieces, by the same code) and print one line of JSON, so that the
three can be put side by side on the same phone. `procs` is the least that can be done: no
scheduler, no network, no retries; the time it takes is what the hardware allows.

On Android, Python's own multiprocessing.Pool cannot be used (the system has no named
semaphores), which is why `procs` starts plain processes; whether Pool works is reported too.
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.simcluster import MAP_CODE


def ranges(size, chunks):
    step = size // chunks
    return [{"lo": i * step, "hi": size if i == chunks - 1 else (i + 1) * step} for i in range(chunks)]


def count(r):
    scope = {}
    exec(MAP_CODE, scope)
    return scope["main"](r, {})["count"]


def pool_works():
    """Can multiprocessing.Pool be used here at all? -> "ok" or what it said"""
    try:
        import multiprocessing
        with multiprocessing.Pool(2) as pool:
            return "ok" if pool.map(abs, [-1, -2]) == [1, 2] else "wrong answer"
    except Exception as e:
        return f"{type(e).__name__}: {e}"[:200]


def run_procs(a):
    t0 = time.time()
    children = [subprocess.Popen([sys.executable, os.path.abspath(__file__), "child", "--size", str(a.size), "--chunks", str(a.chunks),
                                  "--procs", str(a.procs), "--share", str(k)], stdout=subprocess.PIPE) for k in range(a.procs)]
    total = sum(int(c.communicate()[0]) for c in children)
    return {"how": "procs", "procs": a.procs, "seconds": round(time.time() - t0, 2), "primes": total, "pool": pool_works()}


def run_dask(a):
    try:
        import distributed
    except Exception as e:
        return {"how": "dask", "error": f"cannot import distributed: {type(e).__name__}: {e}"[:300]}
    port = 8786 + os.getpid() % 1000
    address = f"tcp://127.0.0.1:{port}"
    quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    procs = [subprocess.Popen([sys.executable, "-m", "distributed.cli.dask_scheduler", "--host", "127.0.0.1", "--port", str(port),
                               "--no-dashboard"], **quiet)]
    try:
        # --no-nanny: the nanny that restarts workers is built on multiprocessing, which Android lacks
        procs += [subprocess.Popen([sys.executable, "-m", "distributed.cli.dask_worker", address, "--nthreads", "1", "--nworkers", "1",
                                    "--no-nanny", "--no-dashboard", "--host", "127.0.0.1"], **quiet) for _ in range(a.procs)]
        client = distributed.Client(address, timeout=60)
        client.wait_for_workers(a.procs, timeout=120)
        t0 = time.time()
        total = sum(client.gather(client.map(count, ranges(a.size, a.chunks), pure=False)))
        seconds = time.time() - t0
        client.close()
        return {"how": "dask", "procs": a.procs, "seconds": round(seconds, 2), "primes": total, "version": distributed.__version__}
    except Exception as e:
        return {"how": "dask", "error": f"{type(e).__name__}: {e}"[:300], "version": distributed.__version__}
    finally:
        for p in procs:
            p.kill()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("how", choices=["procs", "dask", "child"])
    p.add_argument("--size", type=int, default=40_000_000)
    p.add_argument("--chunks", type=int, default=160)
    p.add_argument("--procs", type=int, default=4)
    p.add_argument("--share", type=int, default=0)
    a = p.parse_args()
    if a.how == "child":                              # one of the N processes: every N-th chunk
        print(sum(count(r) for i, r in enumerate(ranges(a.size, a.chunks)) if i % a.procs == a.share))
        return
    print(json.dumps(run_procs(a) if a.how == "procs" else run_dask(a), ensure_ascii=False))


if __name__ == "__main__":
    main()
