"""How does the extraction pipeline behave on a large set?
    python bench/extract_scale.py [--items 50000] [--chaos 0.0]
"""
import argparse, os, resource, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.extract import MEDIA_SCHEMA, run_extraction
from droidhive.extract.demo import check
from droidhive.extract.synth import generate
from droidhive.simcluster import SimCluster

p = argparse.ArgumentParser()
p.add_argument("--items", type=int, default=50000)
p.add_argument("--chaos", type=float, default=0.0)
a = p.parse_args()
t0 = time.time()
rows, gold = generate(a.items, seed=1)
t_gen = time.time() - t0
out = tempfile.mkdtemp(prefix="dh-scale-")
with SimCluster(6, a.chaos, slots=4, chaos_interval=0.5) as c:
    t0 = time.time()
    results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, out, llm="sim", gold=gold, seed=1,
                                      metrics=["likes", "comments", "shares"], time_field="published_at",
                                      timeout=7200)
    wall = time.time() - t0
    kills, ev = c.kills, c.hive.stats()["events"]
t0 = time.time()
from droidhive.extract.report import aggregate
aggregate(results, MEDIA_SCHEMA, metrics=["likes", "comments", "shares"], time_field="published_at", gold=gold)
t_agg = time.time() - t0
failed = [name for name, ok, _ in check(rows, results, summary) if not ok]
run = summary["run"]
print({"rows": len(rows), "unique_texts": run["unique_texts"], "model_calls": run["model_calls"],
       "wall_s": round(wall, 1), "texts_per_s": round(run["analysed_texts"] / wall),
       "report_statistics_s": round(t_agg, 1), "peak_memory_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
       "output_mb": round(sum(os.path.getsize(os.path.join(out, f)) for f in os.listdir(out)) / 1e6, 1),
       "kills": kills, "leases_lost": ev.get("lease_lost", 0), "status": summary["status"],
       "comparisons": summary["comparisons"], "z_min": summary["z_min"], "checks_failed": failed})
sys.exit(1 if failed else 0)
