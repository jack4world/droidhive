"""Coordinator core without HTTP: how many lease+complete cycles per second?"""
import cProfile, os, pstats, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.hive import Hive

def run(n=3000, workers=16, profile=False, shape="flat"):
    d = tempfile.mkdtemp()
    h = Hive(os.path.join(d, "h.db"))
    for w in range(workers):
        h.register(f"w{w}", {"name": f"w{w}", "kinds": ["echo"], "cores": 8, "ram_mb": 4000, "perf": 1})
    tasks = [{"key": f"t{i}", "kind": "echo", "payload": {"prompt": "x" * 200}} for i in range(n)]
    if shape == "mapreduce":
        tasks.append({"key": "reduce", "kind": "echo", "deps": [t["key"] for t in tasks], "output": True})
    t0 = time.perf_counter(); h.submit_job("load", tasks); ts = time.perf_counter() - t0
    pr = cProfile.Profile() if profile else None
    if pr: pr.enable()
    t0 = time.perf_counter(); done = 0; w = 0
    while True:
        got = h.lease(f"w{w % workers}", {"battery": 80}, 1); w += 1
        if not got: break
        for t in got:
            h.complete(f"w{(w - 1) % workers}", t["id"], "ok", result={"answer": "42"}, runtime=0.001); done += 1
    el = time.perf_counter() - t0
    if pr:
        pr.disable(); pstats.Stats(pr).sort_stats("cumulative").print_stats(14)
    assert h.job(h.jobs()[0]["id"], False)["state"] == "done"
    return {"shape": shape, "tasks": done, "submit_s": round(ts, 2), "tasks_per_s": round(done / el)}

if __name__ == "__main__":
    print(run(profile="-p" in sys.argv))
    print(run(shape="mapreduce"))
