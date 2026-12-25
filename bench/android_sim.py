"""The mixed workload on six simulated second-hand phones, each misbehaving in its own way.

    python bench/android_sim.py [--scale 3] [--seed 0]
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import workload
from droidhive.androidsim import AndroidSimCluster

p = argparse.ArgumentParser()
p.add_argument("--scale", type=float, default=3.0)
p.add_argument("--seed", type=int, default=0)
p.add_argument("--out")
a = p.parse_args()
r = workload.main(scale=a.scale, out=a.out, quiet=True,
                  make_cluster=lambda: AndroidSimCluster(seed=a.seed, slots=4, sim_latency=0.05))
for k, v in r["classes"].items():
    print("%-7s n=%-5d correct=%-5s done@%5.1fs  wait p50/p99 %.2f/%.2f s" % (
        k, v["tasks"], v["correct"], v["finished_after_s"], v["wait_p50_s"], v["wait_p99_s"]))
print(json.dumps(r["total"]))
for ph in r["phones"]:
    print("%-20s Android %-4s %-30s done=%-5d lost=%-3d rests=%d (%.0fs) max %.1f°C min %d%% blackouts=%d freezes=%d kills=%d leased-while-unfit=%d" % (
        ph["phone"], ph["android"], ph["trouble"], ph["done"], ph["lost"], ph["rests"], ph["rest_s"], ph["max_temp"],
        ph["min_battery"], ph["blackouts"], ph["freezes"], ph["kills"], ph["leased_while_unfit"]))
sys.exit(0 if r["total"]["all_correct"] else 1)
