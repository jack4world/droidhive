"""High-frequency mixed workload on a simulated phone cluster, with faults.

Five job classes are submitted at once, the way a busy cluster would see them:
  burst    thousands of tiny tasks (dispatch overhead dominates)
  agents   independent agents: 3 tool steps + answer, simulated model latency, checkpoint per step
  fanout   one agent that delegates to 32 sub-agents and sums their answers
  eval     a benchmark evaluation batch (what the evolve loop issues constantly)
  cpu      a CPU map-reduce
Every result is checked for correctness; timings come from the coordinator's own records.

    python bench/workload.py [--workers 6] [--chaos 0.3] [--scale 1.0]
"""
import argparse, json, os, random, statistics, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.evolve import improver as imp, tasks as T
from droidhive.evolve.frozen.evaluator import ClusterRunner, Evaluator, LocalRunner
from droidhive.simcluster import MAP_CODE, REDUCE_CODE, SimCluster, count_primes


def pct(xs, p):
    xs = sorted(xs)
    return xs[int((len(xs) - 1) * p)] if xs else 0.0


def sim_task(rng):
    a, b, c = rng.randint(100, 999), rng.randint(100, 999), rng.randint(10, 99)
    return {"prompt": f"Compute ({a} * {b} + {c}) * 2.",
            "sim": {"answer": str((a * b + c) * 2), "exact": True, "steps": 3,
                    "exprs": [f"{a} * {b}", f"{a * b} + {c}", f"{a * b + c} * 2"]}}


def main(workers=6, chaos=0.3, scale=1.0, latency=0.05, slots=4, out=None, make_cluster=None, quiet=False):
    rng = random.Random(42)
    n_burst, n_agents, n_sub = int(3000 * scale), int(240 * scale), 32
    size, chunks = int(1_500_000 * scale), 40
    H = {"agent": {"max_steps": 8, "tools": ["calc", "delegate"]}, "system_prompt": "Use calc."}
    report = {"config": {"workers": workers, "slots": slots, "chaos": chaos, "llm_latency_s": latency}}
    make_cluster = make_cluster or (lambda: SimCluster(workers, chaos, slots=slots, sim_latency=latency, seed=11))
    with make_cluster() as c:
        t0 = time.time()
        jobs, expect = {}, {}
        jobs["burst"] = c.client.submit("burst", [{"key": f"e{i}", "kind": "echo", "payload": {"value": i}}
                                                  for i in range(n_burst)])
        ag = [sim_task(rng) for _ in range(n_agents)]
        jobs["agents"] = c.client.submit("agents", [
            {"key": f"a{i}", "kind": "agent", "requires": {"no_spec": True},
             "payload": {"prompt": t["prompt"], "sim": t["sim"], "llm": "sim", "harness": H}}
            for i, t in enumerate(ag)])
        subs = [sim_task(rng) for _ in range(n_sub)]
        expect["fanout"] = str(sum(int(s["sim"]["answer"]) for s in subs))
        jobs["fanout"] = c.client.agent("sum", harness=H, llm="sim", name="fanout",
                                        extra={"sim": {"answer": expect["fanout"], "subtasks": subs, "exact": True}})
        step = size // chunks
        jobs["cpu"] = c.client.map_reduce("cpu", [{"lo": i * step, "hi": size if i == chunks - 1 else (i + 1) * step}
                                                  for i in range(chunks)], MAP_CODE, REDUCE_CODE)
        tasks = T.generate(480)
        good = json.loads(json.dumps(imp.BASELINE))
        good["system_prompt"] += " " + imp.BLOCKS["tool_hint"]
        ev = Evaluator(T.split(tasks), [], ClusterRunner(c.client, chunk=8))
        te = time.time()
        remote = [ev.evaluate(good, sp, 5) for sp in ("holdout_a", "holdout_b")]   # blocks until done
        eval_s = time.time() - te
        res = {k: c.client.wait(j, timeout=1800) for k, j in jobs.items()}
        wall = time.time() - t0

        local = Evaluator(T.split(tasks), [], LocalRunner())
        ok = {
            "burst": res["burst"]["counts"] == {"done": n_burst},
            "agents": all(res["agents"]["outputs"][f"a{i}"]["answer"] == t["sim"]["answer"] for i, t in enumerate(ag)),
            "fanout": res["fanout"]["outputs"]["root"]["answer"] == expect["fanout"],
            "cpu": res["cpu"]["outputs"]["reduce"]["primes"] == count_primes(size),
            "eval": all(r["solved"] == local.evaluate(good, sp, 5)["solved"]
                        for r, sp in zip(remote, ("holdout_a", "holdout_b"))),
        }
        rows = c.hive._q("SELECT j.name, t.created, t.started, t.finished, t.kind FROM tasks t "
                         "JOIN jobs j ON j.id=t.job_id WHERE t.state='done'")
        per = {}
        for r in rows:
            name = "eval" if r["name"].startswith("eval-") else r["name"]
            per.setdefault(name, []).append((r["started"] - r["created"], r["finished"] - r["created"],
                                             r["finished"]))
        report["classes"] = {}
        for name, xs in sorted(per.items()):
            span = max(x[2] for x in xs) - t0
            report["classes"][name] = {
                "tasks": len(xs), "correct": ok.get(name), "finished_after_s": round(span, 1),
                "tasks_per_s": round(len(xs) / span, 1),
                "wait_p50_s": round(pct([x[0] for x in xs], .5), 3), "wait_p99_s": round(pct([x[0] for x in xs], .99), 3),
                "turnaround_p50_s": round(pct([x[1] for x in xs], .5), 3),
                "turnaround_p99_s": round(pct([x[1] for x in xs], .99), 3)}
        events = c.hive.stats()["events"]
        report["total"] = {"tasks": len(rows), "wall_s": round(wall, 1), "tasks_per_s": round(len(rows) / wall, 1),
                           "eval_480_agent_runs_s": round(eval_s, 1), "workers_killed": c.kills,
                           "leases_lost": events.get("lease_lost", 0), "speculative": events.get("speculate", 0),
                           "failed_for_good": events.get("task_failed", 0), "all_correct": all(ok.values())}
        if hasattr(c, "report"):
            report["phones"] = c.report()
    if not quiet:
        print(json.dumps(report, indent=1, ensure_ascii=False))
    if out:
        json.dump(report, open(out, "w"), indent=1)
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--chaos", type=float, default=0.3)
    p.add_argument("--scale", type=float, default=1.0)
    p.add_argument("--latency", type=float, default=0.05)
    p.add_argument("--slots", type=int, default=4)
    p.add_argument("--out")
    a = p.parse_args()
    sys.exit(0 if main(a.workers, a.chaos, a.scale, a.latency, a.slots, a.out)["total"]["all_correct"] else 1)
