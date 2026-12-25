"""How does the extraction pipeline behave on a large set?

    python bench/extract_scale.py [--items 1000000] [--chaos 0.0] [--interrupt]

The input is written to a file and read back as a stream, the way a real
export would be. --interrupt cuts the run off part-way (as if the laptop was
closed) and starts it again, to check that it picks up where it stopped.
Peak memory is that of this process, which holds both the client side of the
pipeline and the coordinator.
"""
import argparse, json, os, resource, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.extract import MEDIA_SCHEMA, iter_rows, run_stream
from droidhive.extract.demo import flagged
from droidhive.extract.synth import PLANTED, write_jsonl
from droidhive.simcluster import SimCluster

p = argparse.ArgumentParser()
p.add_argument("--items", type=int, default=1000000)
p.add_argument("--chaos", type=float, default=0.0)
p.add_argument("--interrupt", action="store_true")
p.add_argument("--dir", default=None)
a = p.parse_args()
work = a.dir or tempfile.mkdtemp(prefix="dh-scale-")
src, gold_path, out = os.path.join(work, "posts.jsonl"), os.path.join(work, "gold.jsonl"), os.path.join(work, "out")

t0 = time.time()
write_jsonl(src, a.items, seed=1, gold_path=gold_path, gold_every=max(1, a.items // 20000))
t_gen = time.time() - t0
gold = [json.loads(line) for line in open(gold_path, encoding="utf-8")]
source = lambda: iter_rows(src)


class Cut(Exception):
    pass


def run(client, cut_after=None):
    seen = [0]

    def progress(job):
        seen[0] += 1
        if cut_after and seen[0] >= cut_after:
            raise Cut()
    return run_stream(client, source, MEDIA_SCHEMA, out, llm="sim", gold=gold, seed=1,
                      metrics=["likes", "comments", "shares"], time_field="published_at", timeout=7200,
                      progress=progress if cut_after else None)[1]


with SimCluster(6, a.chaos, slots=4, chaos_interval=0.5) as c:
    t0 = time.time()
    cut = False
    if a.interrupt:
        try:
            run(c.client, cut_after=max(3, a.items // 40000))
        except Cut:
            cut = True
    t_cut = time.time() - t0
    summary = run(c.client)
    wall = time.time() - t0
    kills, st = c.kills, c.hive.stats()

# every input row must have exactly one result row, in the same order
n = same = empty = 0
with open(os.path.join(out, "results.jsonl"), encoding="utf-8") as f:
    for row, line in zip(source(), f):
        n += 1
        same += str(row["id"]) == str(json.loads(line)["id"])
        empty += not str(row["text"]).strip()
    extra = sum(1 for _ in f)
run_, status = summary["run"], summary["status"]
acc = summary["accuracy"] or {"fields": {}}
checks = {
    "one result row per input row, same order": n == same == a.items and extra == 0,
    "statuses add up": sum(status.values()) == a.items,
    "empty rows skipped": status.get("skipped", 0) == empty,
    "no failed rows": status.get("failed", 0) == 0,
    "each distinct text analysed once": run_["analysed_texts"] == run_["unique_texts"],
    "agreement with the labelled sample >= 95%": all(v >= 0.95 for k, v in acc["fields"].items() if k != "keywords"),
    "planted patterns flagged": (PLANTED["top_topic"] in flagged(summary, "topic", "likes")
                                 and PLANTED["top_hook"] in flagged(summary, "hook", "likes")
                                 and PLANTED["most_shared_topic"] in flagged(summary, "topic", "shares")
                                 and flagged(summary, "sentiment", "comments") == [PLANTED["most_commented_sentiment"]]),
    "coordinator left empty": st["jobs"] == {} and st["tasks"] == {},
}
if a.interrupt:
    checks["interrupted run was resumed, not restarted"] = cut and run_["resumed_texts"] > 0
size = lambda path: round(os.path.getsize(path) / 1e6, 1)
print(json.dumps({
    "rows": a.items, "input_mb": size(src), "unique_texts": run_["unique_texts"], "model_calls": run_["model_calls"],
    "windows": run_["jobs"], "resumed_texts": run_["resumed_texts"], "generate_s": round(t_gen, 1),
    "wall_s": round(wall, 1), "rows_per_s": round(a.items / wall),
    "peak_memory_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
    "work_db_mb": size(os.path.join(out, "work.db")), "results_csv_mb": size(os.path.join(out, "results.csv")),
    "kills": kills, "leases_lost": st["events"].get("lease_lost", 0), "status": status,
    "labelled_sample": len(gold), "agreement": acc.get("fields"), "comparisons": summary["comparisons"],
    "checks_failed": [k for k, v in checks.items() if not v]}, ensure_ascii=False, indent=1))
sys.exit(0 if all(checks.values()) else 1)
