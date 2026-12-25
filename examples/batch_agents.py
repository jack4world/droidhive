"""Many independent agents, one per line of a text file, with a hard token budget.

    DROIDHIVE_URL=... DROIDHIVE_TOKEN=... python examples/batch_agents.py questions.txt 500000
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.client import Client  # noqa: E402

prompts = [line.strip() for line in open(sys.argv[1], encoding="utf-8") if line.strip()]
budget = int(sys.argv[2]) if len(sys.argv) > 2 else None
c = Client(os.environ.get("DROIDHIVE_URL", "http://127.0.0.1:8787"), os.environ["DROIDHIVE_TOKEN"])
job = c.wait(c.agents(prompts, budget_tokens=budget), on_progress=lambda j: print(j["counts"], file=sys.stderr))
for key, out in job["outputs"].items():
    print(json.dumps({"q": prompts[int(key[1:])], "a": out["answer"]}, ensure_ascii=False))
print(f"{job['state']}: tokens in/out {job['tokens_in']}/{job['tokens_out']}", file=sys.stderr)
