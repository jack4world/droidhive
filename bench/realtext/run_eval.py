"""Real review texts through the real pipeline. The 'model' is a replay of answers that
Claude wrote in this session while reading only the texts (no labels), each answer
following the pipeline's own system prompt. Scored against the dataset's labels."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from collections import Counter
from droidhive.extract import load_schema, run_extraction
from droidhive.extract.schema import user_message
from droidhive.simcluster import SimCluster

here = os.path.dirname(os.path.abspath(__file__))
rows = [json.loads(l) for l in open(os.path.join(here, "blind.jsonl"), encoding="utf-8")]
gold = [json.loads(l) for l in open(os.path.join(here, "gold.jsonl"), encoding="utf-8")]
answers = {json.loads(l)["id"]: json.loads(l)["answer"] for l in open(os.path.join(here, "answers.jsonl"), encoding="utf-8")}
schema = load_schema(os.path.join(here, "review_schema.json"))
assert set(answers) == {r["id"] for r in rows}


class Replay:
    def __init__(self):
        self.by_text = {user_message(r["text"]): answers[r["id"]] for r in rows}
        self.calls = 0

    def complete(self, system, messages, max_tokens=0, temperature=0, meta=None):
        self.calls += 1
        text = json.dumps(self.by_text[messages[0]["content"]], ensure_ascii=False)
        return {"text": text, "tokens_in": (len(system) + len(messages[0]["content"])) // 2, "tokens_out": len(text) // 2}


replay = Replay()
with SimCluster(4, chaos=0.5, slots=3, chaos_interval=0.3, llm=replay) as c:
    results, s = run_extraction(c.client, rows, schema, os.path.join(here, "out"), llm="proxy", chunk=5,
                                gold=gold, timeout=600)
    kills = c.kills
truth = {g["id"]: g["fields"] for g in gold}
print("status", s["status"], "| complete", s["run"]["complete"], "| model calls", s["run"]["model_calls"], "| kills", kills)
print("agreement with the dataset labels:", s["accuracy"])
for field in ("category", "sentiment"):
    miss = [(r["id"], r[field], truth[r["id"]][field]) for r in results if r[field] != truth[r["id"]][field]]
    print(f"{field}: {len(results) - len(miss)}/{len(results)} agree; disagreements (ours -> label):")
    print("   ", Counter(f"{a}->{b}" for _, a, b in miss).most_common())
    print("    ids:", " ".join(i for i, _, _ in miss))
