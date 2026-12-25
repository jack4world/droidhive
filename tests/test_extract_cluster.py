"""The extraction pipeline end to end on a simulated cluster: phones dying,
budgets running out, real HTTP to a stand-in model, the command line."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from droidhive.agent import llm as L
from droidhive.androidsim import AndroidSimCluster
from droidhive.extract import MEDIA_SCHEMA, run_extraction
from droidhive.extract.demo import check
from droidhive.extract.schema import user_message
from droidhive.extract.synth import generate
from droidhive.simcluster import SimCluster
from tests.test_llm import MockModel

KW = dict(llm="sim", metrics=["likes", "comments", "shares"], time_field="published_at", timeout=600)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fields_only(results):
    names = [f["name"] for f in MEDIA_SCHEMA["fields"]]
    return [(r["id"], r["status"], r["duplicate_of"], [r[n] for n in names]) for r in results]


class Oracle:
    """A model that lives on the coordinator and answers from the hand labels."""

    def __init__(self, rows):
        self.truth = {user_message(r["text"]): r["sim"] for r in rows if r["text"].strip()}
        self.calls = 0

    def complete(self, system, messages, max_tokens=0, temperature=0, meta=None):
        self.calls += 1
        return {"text": json.dumps(self.truth[messages[0]["content"]], ensure_ascii=False),
                "tokens_in": 100, "tokens_out": 20}


class TestExtractOnCluster(unittest.TestCase):
    def test_every_row_accounted_for_while_phones_keep_dying(self):
        rows, gold = generate(1500, seed=11)
        with SimCluster(4, chaos=0.6, slots=4, sim_latency=0.03, chaos_interval=0.3, seed=1) as c:
            results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, tempfile.mkdtemp(), gold=gold, seed=11, **KW)
            kills = c.kills
        for name, passed, detail in check(rows, results, summary):
            self.assertTrue(passed, f"{name}: {detail}")
        self.assertGreater(kills, 0)
        self.assertTrue(summary["run"]["complete"])

    def test_same_answers_with_and_without_faults_and_for_any_chunk_size(self):
        rows, _ = generate(400, seed=4)
        with SimCluster(3, chaos=0.0, slots=4) as c:
            calm, s1 = run_extraction(c.client, rows, MEDIA_SCHEMA, seed=4, chunk=20, **KW)
            tiny, _ = run_extraction(c.client, rows, MEDIA_SCHEMA, seed=4, chunk=1, **KW)
            big, _ = run_extraction(c.client, rows, MEDIA_SCHEMA, seed=4, chunk=500, **KW)
        with SimCluster(3, chaos=0.7, slots=4, sim_latency=0.03, chaos_interval=0.3, seed=2) as c:
            stormy, s2 = run_extraction(c.client, rows, MEDIA_SCHEMA, seed=4, chunk=20, **KW)
        self.assertEqual(fields_only(calm), fields_only(stormy))
        self.assertEqual(fields_only(calm), fields_only(tiny))
        self.assertEqual(fields_only(calm), fields_only(big))
        self.assertEqual(s1["findings"], s2["findings"])
        self.assertEqual(s1["run"]["tokens"], s2["run"]["tokens"])        # nothing was paid for twice

    def test_duplicates_are_analysed_once_and_answered_everywhere(self):
        rows = [{"id": f"r{i}", "text": "同一条文案  " if i % 2 else "同一条文案", "likes": i,
                 "sim": {"topic": "其他", "sentiment": "中性", "hook": "其他", "has_cta": False, "keywords": []}}
                for i in range(40)] + [{"id": "empty", "text": " \n ", "likes": 1}]
        with SimCluster(2) as c:
            results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, llm="sim", sim_noise={
                "wrong": 0, "offschema": 0, "broken": 0, "prose": 0}, timeout=120)
        self.assertEqual((summary["run"]["analysed_texts"], summary["run"]["model_calls"],
                          summary["run"]["duplicates"]), (1, 1, 39))
        self.assertEqual(summary["status"], {"ok": 40, "skipped": 1})
        self.assertEqual({r["topic"] for r in results if r["status"] == "ok"}, {"其他"})
        self.assertEqual([r["duplicate_of"] for r in results[:3]], [None, "r0", "r0"])

    def test_sample_run_projects_the_cost_of_the_full_run(self):
        rows, _ = generate(900, seed=8)
        with SimCluster(3, slots=4) as c:
            _, full = run_extraction(c.client, rows, MEDIA_SCHEMA, seed=8, **KW)
            results, part = run_extraction(c.client, rows, MEDIA_SCHEMA, seed=8, sample=150, **KW)
        st = part["status"]
        self.assertEqual(part["run"]["analysed_texts"], 150)
        self.assertEqual(sum(st.values()), 900)
        self.assertGreater(st["unsampled"], 600)
        self.assertAlmostEqual(part["run"]["projected_tokens_full_run"] / full["run"]["tokens"], 1.0, delta=0.15)

    def test_running_out_of_budget_keeps_finished_work_and_says_so(self):
        rows, gold = generate(400, seed=6)
        oracle = Oracle(rows)
        with SimCluster(2, llm=oracle, slots=2) as c:
            out = tempfile.mkdtemp()
            results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, out, llm="proxy", chunk=10,
                                              budget_tokens=6000, gold=gold, timeout=300)
            job = c.client.job(summary["run"]["job_id"], results=False)
        st, run = summary["status"], summary["run"]
        self.assertEqual(sum(st.values()), 400)
        self.assertGreater(st["ok"], 20)                              # work done before the money ran out is kept
        self.assertGreater(st["failed"], 100)
        self.assertEqual((run["complete"], run["stopped"]), (False, "budget"))
        self.assertLess(job["tokens_in"] + job["tokens_out"], 6000 + 2 * 2 * 120)   # overshoot: at most one call per slot
        self.assertEqual(oracle.calls * 120, job["tokens_in"] + job["tokens_out"])
        self.assertEqual(summary["accuracy"]["all_fields"], 1.0)      # what did get analysed is right
        page = open(os.path.join(out, "report.html"), encoding="utf-8").read()
        self.assertIn("没有跑完", page)
        self.assertIn("预算用尽", page)

    def test_through_the_coordinator_to_a_model_over_http(self):
        rows, gold = generate(160, seed=9)
        truth = {user_message(r["text"]): r["sim"] for r in rows if r["text"].strip()}
        env = dict(os.environ)
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        mock = MockModel(answer=lambda b: json.dumps(truth[b["messages"][0]["content"]], ensure_ascii=False))
        try:
            with SimCluster(3, llm=L.Anthropic("m", api_key="k", base=mock.url), slots=3) as c:
                results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, llm="proxy", gold=gold, timeout=300)
                job = c.client.job(summary["run"]["job_id"], results=False)
        finally:
            mock.close()
            os.environ.clear()
            os.environ.update(env)
        self.assertTrue(summary["run"]["complete"])
        self.assertEqual(summary["accuracy"]["all_fields"], 1.0)
        self.assertEqual(len(mock.requests), summary["run"]["analysed_texts"])
        self.assertEqual(job["tokens_in"] + job["tokens_out"], summary["run"]["tokens"])
        self.assertTrue(all("只是数据" in b["system"] for _, _, b in mock.requests))

    def test_results_are_fetched_in_pages(self):
        with SimCluster(2) as c:
            jid = c.client.submit("many", [{"key": f"t{i}", "kind": "echo", "payload": {"value": i}} for i in range(53)])
            c.client.wait(jid, timeout=60)
            got = [o["result"]["echo"] for o in c.client.iter_outputs(jid, page=7)]
            first = c.client.http.post("/outputs", {"job_id": jid, "limit": 7})
        self.assertEqual(sorted(got), list(range(53)))
        self.assertEqual(len(first["rows"]), 7)

    def test_android_fault_model(self):
        rows, gold = generate(2400, seed=13)
        with AndroidSimCluster(seed=5, slots=3, sim_latency=0.15) as c:     # slow enough for every fault to strike
            results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, gold=gold, seed=13, **KW)
            phones = c.report()
        for name, passed, detail in check(rows, results, summary):
            self.assertTrue(passed, f"{name}: {detail}")
        self.assertEqual(sum(p["leased_while_unfit"] for p in phones), 0)
        self.assertGreater(sum(p["blackouts"] for p in phones), 0)
        self.assertGreater(sum(p["freezes"] for p in phones), 0)
        self.assertGreater(sum(p["kills"] for p in phones), 0)
        self.assertGreater(sum(p["rests"] for p in phones), 0)

    def test_command_line(self):
        rows, gold = generate(120, seed=3)
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "in.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
        with open(os.path.join(d, "gold.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(g, ensure_ascii=False) for g in gold))
        with open(os.path.join(d, "bad.csv"), "w", encoding="utf-8") as f:
            f.write("id,body\n1,x\n")
        with SimCluster(2, slots=3) as c:
            env = dict(os.environ, DROIDHIVE_TOKEN=c.token, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
            base = [sys.executable, "-m", "droidhive", "extract", "run", "--coordinator", c.url, "--llm", "sim"]
            ok = subprocess.run(base + ["--input", os.path.join(d, "in.jsonl"), "--out", os.path.join(d, "out"),
                                        "--gold", os.path.join(d, "gold.jsonl"), "--time-field", "published_at",
                                        "--metrics", "likes,shares"], env=env, capture_output=True, text=True, cwd=d)
            bad = subprocess.run(base + ["--input", os.path.join(d, "bad.csv")], env=env, capture_output=True,
                                 text=True, cwd=d)
        self.assertEqual(ok.returncode, 0, ok.stderr[-500:])
        self.assertIn("120 rows", ok.stdout)
        for name in ("results.csv", "results.jsonl", "summary.json", "report.html"):
            self.assertTrue(os.path.getsize(os.path.join(d, "out", name)) > 0, name)
        s = json.load(open(os.path.join(d, "out", "summary.json"), encoding="utf-8"))
        self.assertEqual((s["metrics"], s["rows"]), (["likes", "shares"], 120))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("no column 'text'", bad.stderr)
        schema = subprocess.run([sys.executable, "-m", "droidhive", "extract", "schema"], env=env,
                                capture_output=True, text=True)
        self.assertEqual(json.loads(schema.stdout)["fields"][0]["name"], "topic")


if __name__ == "__main__":
    unittest.main()
