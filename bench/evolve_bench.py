"""How long does the self-improvement loop take when candidates are evaluated on the cluster?
    python bench/evolve_bench.py [--chaos 0.0] [--steps 4]
"""
import argparse, os, shutil, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.evolve.frozen.evaluator import ClusterRunner
from droidhive.evolve.loop import EvolveLoop, init_workspace
from droidhive.simcluster import SimCluster

p = argparse.ArgumentParser()
p.add_argument("--chaos", type=float, default=0.0)
p.add_argument("--steps", type=int, default=4)
p.add_argument("--latency", type=float, default=0.02)
a = p.parse_args()
ws = tempfile.mkdtemp(prefix="dh-evb-")
init_workspace(ws)
with SimCluster(6, a.chaos, slots=4, sim_latency=a.latency, seed=4) as c:
    loop = EvolveLoop(ws, ClusterRunner(c.client, chunk=8), k=4, log=None)
    t0 = time.time(); loop.measure_noise(); t1 = time.time(); loop.run(a.steps, rules_every=0); t2 = time.time()
    ev = [(e["decision"], e["gain_a"], e["gain_b"]) for e in loop.events() if e["type"] == "step"]
    st = c.hive.stats()
    print({"noise_s": round(t1 - t0, 1), "steps_s": round(t2 - t1, 1), "per_step_s": round((t2 - t1) / a.steps, 1),
           "jobs": sum(st["jobs"].values()), "tasks": st["tasks"].get("done"), "kills": c.kills, "decisions": ev})
shutil.rmtree(ws, ignore_errors=True)
