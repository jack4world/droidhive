"""Put the results of all shards together: python bench/androidworld/report.py <folder with results-*.json files>"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent as A

rows, model = [], None
for path in sorted(glob.glob(os.path.join(sys.argv[1], "**", "results-*.json"), recursive=True)):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    rows += data["rows"]
    model = data.get("model")
s = A.summarize(rows)
print(f"AndroidWorld, DroidHive's agent as shipped, model {model}: {s['passed']} of {s['tasks']} tasks"
      + (f" = {s['rate']:.1%}" if s["tasks"] else ""))
print(f"how the runs ended: {s['by_status']}")
print(f"failed with a button refused by the framework's limits: {s['failed_where_a_limit_refused_a_button']}; "
      f"errors in the harness: {s['errors_in_the_harness']}")
print(f"{s['steps']} steps, {s['tokens']:,} tokens, {s['seconds'] / 60:.0f} minutes in the agent\n")
print("| task | result | how the run ended | steps | tokens |\n|---|---|---|---|---|")
for r in sorted(rows, key=lambda r: r["task"]):
    print(f"| {r['task']} | {'pass' if r['success'] else 'fail'} | {r['status']}{' (limit)' if r['refused'] else ''}"
          f"{' (harness error)' if r['error'] else ''} | {r['steps']} | {r['tokens']:,} |")
