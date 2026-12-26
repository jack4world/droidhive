"""The extraction pipeline end to end on a simulated cluster: phones dying,
budgets running out, real HTTP to a stand-in model, the command line."""
import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest

from droidhive.agent import llm as L
from droidhive.androidsim import AndroidSimCluster
from droidhive.extract import MEDIA_SCHEMA, InputError, run_extraction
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


class BatchOracle:
    """Answers from the labels, one text per call or several. `worse` makes its batch answers
    wrong that often in one field (a valid value, but not the right one), to see whether a
    comparison notices."""

    def __init__(self, truth_by_text, field=None, worse=0.0, flip=None):
        self.truth, self.field, self.worse, self.flip = truth_by_text, field, worse, flip or {}
        self.calls = self.batches = 0

    def complete(self, system, messages, max_tokens=0, temperature=0, meta=None):
        import hashlib
        import re
        self.calls += 1
        content = messages[0]["content"]
        parts = re.findall(r'<content n="(\d+)">\n(.*?)\n</content>', content, re.S)
        tin = (len(system) + len(content)) // 2
        # like a real model left to itself: indented, in a code block, with a remark after it,
        # unless the prompt asks for compact output
        dress = (lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"))) if "紧凑" in system else \
                (lambda o: "```json\n" + json.dumps(o, ensure_ascii=False, indent=2) + "\n```\n说明：以上是逐条分析的结果。")
        self.systems = getattr(self, "systems", set()) | {system}
        if not parts:
            text = content.split("<content>\n", 1)[1].rsplit("\n</content>", 1)[0]
            out = dress(self.truth[text])
            return {"text": out, "tokens_in": tin, "tokens_out": len(out) // 2}
        self.batches += 1
        answers = []
        for n, text in parts:
            a = dict(self.truth[text], n=int(n))
            if self.worse and int(hashlib.sha256(text.encode()).hexdigest(), 16) % 1000 < self.worse * 1000:
                a[self.field] = self.flip[a[self.field]]
            answers.append(a)
        out = dress(answers)
        return {"text": out, "tokens_in": tin, "tokens_out": len(out) // 2}


class TestExtractOnCluster(unittest.TestCase):
    def test_compact_output_and_raw_replies_through_the_cluster(self):
        rows, gold = generate(120, seed=9)
        boxed = lambda text: text[:2000].replace("</content", "<\\/content")
        oracle = BatchOracle({boxed(r["text"]): r["sim"] for r in rows if r["text"].strip()})
        a, b = tempfile.mkdtemp(), tempfile.mkdtemp()
        with SimCluster(2, llm=oracle, slots=2) as c:
            kw = dict(llm="proxy", gold=gold, batch=8, timeout=300)
            _, wordy = run_extraction(c.client, rows, MEDIA_SCHEMA, a, keep_raw=True, **kw)
            _, terse = run_extraction(c.client, rows, MEDIA_SCHEMA, b, terse=True, **kw)
            with self.assertRaises(InputError):                    # a differently worded request is a different experiment
                run_extraction(c.client, rows, MEDIA_SCHEMA, a, terse=True, **kw)
        self.assertEqual((wordy["accuracy"]["all_fields"], terse["accuracy"]["all_fields"]), (1.0, 1.0))
        self.assertLess(terse["run"]["tokens_out"], 0.6 * wordy["run"]["tokens_out"])
        self.assertEqual((wordy["run"]["terse"], terse["run"]["terse"]), (False, True))
        raw = [json.loads(line) for line in open(os.path.join(a, "raw_replies.jsonl"), encoding="utf-8")]
        self.assertGreater(len(raw), 10)                           # one whole reply per batch
        self.assertTrue(all(r["batch_reply"].startswith("```json") for r in raw))
        self.assertFalse(os.path.exists(os.path.join(b, "raw_replies.jsonl")))     # not kept unless asked

    def test_several_texts_per_call_same_answers_fewer_tokens(self):
        rows, gold = generate(900, seed=21)
        with SimCluster(3, chaos=0.4, slots=3, chaos_interval=0.4, seed=2) as c:
            one, s1 = run_extraction(c.client, rows, MEDIA_SCHEMA, gold=gold, seed=21, **KW)
            eight, s8 = run_extraction(c.client, rows, MEDIA_SCHEMA, gold=gold, seed=21, batch=8, **KW)
            out = tempfile.mkdtemp()
            run_extraction(c.client, rows[:50], MEDIA_SCHEMA, out, seed=21, **KW)
            with self.assertRaises(InputError):                        # batched answers are not mixed into a one-at-a-time folder
                run_extraction(c.client, rows[:50], MEDIA_SCHEMA, out, seed=21, batch=8, **KW)
        self.assertEqual(fields_only(one), fields_only(eight))         # the stand-in answers each text as it would alone
        self.assertLess(s8["run"]["tokens"], 0.75 * s1["run"]["tokens"])
        self.assertLess(s8["run"]["model_calls"], 0.5 * s1["run"]["model_calls"])
        self.assertGreater(s8["run"]["asked_again_alone"], 0)          # some answers were dropped or cut, and were asked again
        self.assertEqual((s1["run"]["batch"], s8["run"]["batch"]), (1, 8))
        self.assertEqual(s8["run"]["tokens_in"] + s8["run"]["tokens_out"], s8["run"]["tokens"])
        for name, passed, detail in check(rows, eight, s8):
            self.assertTrue(passed, f"{name}: {detail}")

    def test_batches_through_the_coordinator_are_billed_exactly(self):
        rows, gold = generate(330, seed=4)
        boxed = lambda text: text[:2000].replace("</content", "<\\/content")      # as the text appears inside its box
        oracle = BatchOracle({boxed(r["text"]): r["sim"] for r in rows if r["text"].strip()})
        with SimCluster(2, llm=oracle, slots=2) as c:
            results, s = run_extraction(c.client, rows, MEDIA_SCHEMA, llm="proxy", gold=gold, batch=8, parallel=3, timeout=300)
        run = s["run"]
        self.assertTrue(run["complete"])
        self.assertEqual(s["accuracy"]["all_fields"], 1.0)
        self.assertEqual(run["tokens"], run["coordinator_tokens_this_run"])      # shares add up to what was really spent
        self.assertEqual(run["model_calls"], oracle.calls)
        self.assertLessEqual(oracle.calls, -(-run["unique_texts"] // 8) + 20)    # about one call per eight texts
        self.assertEqual(run["asked_again_alone"], 0)

    def test_the_comparison_script_notices_when_batching_costs_quality(self):
        cats = ["书籍", "平板", "手机", "水果", "洗发水", "热水器", "蒙牛", "衣服", "计算机", "酒店"]
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "real_sample"))
        truth = {}
        with open(os.path.join(d, "real_sample", "reviews.jsonl"), "w", encoding="utf-8") as t, \
                open(os.path.join(d, "real_sample", "gold.jsonl"), "w", encoding="utf-8") as g:
            for i in range(200):
                text, fields = f"第 {i} 条评价，说的是{cats[i % 10]}", {"category": cats[i % 10], "sentiment": "正面" if i % 2 else "负面"}
                truth[text] = dict(fields, aspects=["质量"], has_complaint=False)
                t.write(json.dumps({"id": f"r{i:04d}", "text": text}, ensure_ascii=False) + "\n")
                g.write(json.dumps({"id": f"r{i:04d}", "fields": fields}, ensure_ascii=False) + "\n")
        script = os.path.join(ROOT, "bench", "realtext", "ab.py")
        outs = []
        for worse in (0.0, 0.3):
            oracle = BatchOracle(truth, field="sentiment", worse=worse, flip={"正面": "负面", "负面": "正面"})
            with SimCluster(2, llm=oracle, slots=2) as c:
                env = dict(os.environ, DROIDHIVE_TOKEN=c.token, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
                outs.append(subprocess.run([sys.executable, script, "--coordinator", c.url, "--out", os.path.join(d, f"w{worse}")],
                                           env=env, capture_output=True, text=True, cwd=d))
        fine, bad = outs
        with SimCluster(2, llm=BatchOracle(truth), slots=2) as c:  # the same script, comparing a request for compact output
            env = dict(os.environ, DROIDHIVE_TOKEN=c.token, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
            terse = subprocess.run([sys.executable, script, "--coordinator", c.url, "--out", os.path.join(d, "t"),
                                    "--base-batch", "8", "--batch", "8", "--terse"], env=env, capture_output=True, text=True, cwd=d)
        self.assertEqual(terse.returncode, 0, terse.stderr[-600:] + terse.stdout[-300:])
        self.assertIn("一次 8 条·紧凑", terse.stdout)
        self.assertIn("输出", terse.stdout.split("token 节省")[1].splitlines()[0])
        self.assertEqual(sorted(os.listdir(os.path.join(d, "t"))), ["real_check_batch8", "real_check_batch8_terse"])
        self.assertEqual(fine.returncode, 0, fine.stderr[-600:] + fine.stdout[-300:])
        self.assertIn("token 节省", fine.stdout)
        self.assertIn("质量没有可以分辨的下降", fine.stdout)
        self.assertIn("差别在偶然范围内", fine.stdout)
        self.assertEqual(bad.returncode, 1, bad.stdout[-600:])
        self.assertIn("后者明显更差", bad.stdout)
        self.assertIn("先不要用“一次 8 条”", bad.stdout)
        self.assertIn("sentiment", bad.stdout.split("先不要用")[1])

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
            left_behind = c.hive.stats()
        st, run = summary["status"], summary["run"]
        used = run["coordinator_tokens_this_run"]
        self.assertEqual(left_behind["jobs"], {})                     # results copied, coordinator cleared
        self.assertEqual(sum(st.values()), 400)
        self.assertGreater(st["ok"], 20)                              # work done before the money ran out is kept
        self.assertGreater(st["failed"], 100)
        self.assertEqual((run["complete"], run["stopped"]), (False, "budget"))
        self.assertLess(used, 6000 + 2 * 2 * 4 * 120)                 # overshoot: at most the calls already in flight
        self.assertEqual(oracle.calls * 120, used)
        self.assertEqual(summary["accuracy"]["all_fields"], 1.0)      # what did get analysed is right
        page = open(os.path.join(out, "report.html"), encoding="utf-8").read()
        self.assertIn("没有跑完", page)
        self.assertIn("预算用尽", page)

    def test_a_run_that_was_cut_off_carries_on_where_it_stopped(self):
        rows, gold = generate(300, seed=8)
        oracle, out = Oracle(rows), tempfile.mkdtemp()
        seen = []

        class LidClosed(Exception):
            pass

        def progress(job):
            seen.append(job["counts"])
            if len(seen) >= 3:               # ...while a window of work is out on the phones
                raise LidClosed()
        kw = dict(llm="proxy", chunk=5, window=4, gold=gold, timeout=300)
        with SimCluster(2, llm=oracle, slots=2) as c:
            with self.assertRaises(LidClosed):
                run_extraction(c.client, rows, MEDIA_SCHEMA, out, progress=progress, **kw)
            self.assertEqual(sum(c.hive.stats()["jobs"].values()), 1)     # that window is still with the phones
            results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, out, **kw)
            left_behind = c.hive.stats()
            fresh, _ = run_extraction(c.client, rows, MEDIA_SCHEMA, tempfile.mkdtemp(), **kw)
        run = summary["run"]
        self.assertTrue(run["complete"])
        self.assertGreater(run["resumed_texts"], 0)
        self.assertLess(run["resumed_texts"], run["unique_texts"])
        self.assertEqual(oracle.calls, 2 * run["unique_texts"])       # this run + the fresh one: nothing paid twice
        self.assertEqual(left_behind["jobs"], {})
        self.assertEqual(fields_only(results), fields_only(fresh))    # same answers as a run that was never cut
        self.assertEqual(summary["accuracy"]["all_fields"], 1.0)
        on_disk = [json.loads(line)["id"] for line in open(os.path.join(out, "results.jsonl"), encoding="utf-8")]
        self.assertEqual(on_disk, [r["id"] for r in rows])

    def test_after_the_budget_ran_out_a_second_run_finishes_the_rest(self):
        rows, gold = generate(300, seed=6)
        oracle, out = Oracle(rows), tempfile.mkdtemp()
        with SimCluster(2, llm=oracle, slots=2) as c:
            kw = dict(llm="proxy", chunk=10, gold=gold, timeout=300)
            _, first = run_extraction(c.client, rows, MEDIA_SCHEMA, out, budget_tokens=6000, **kw)
            results, second = run_extraction(c.client, rows, MEDIA_SCHEMA, out, **kw)
            other = dict(MEDIA_SCHEMA, instructions="换了一种问法")
            with self.assertRaises(InputError) as e:                   # another question must not reuse these answers
                run_extraction(c.client, rows, other, out, **kw)
            _, redone = run_extraction(c.client, rows[:20], other, out, fresh=True, **kw)
        self.assertEqual((first["run"]["complete"], second["run"]["complete"]), (False, True))
        self.assertEqual(second["run"]["resumed_texts"], first["run"]["analysed_texts"])
        self.assertEqual(second["status"].get("failed", 0), 0)
        self.assertEqual(second["run"]["tokens"], 120 * second["run"]["unique_texts"])
        self.assertEqual(second["run"]["tokens_this_run"], second["run"]["tokens"] - first["run"]["tokens"])
        self.assertIn("--fresh", str(e.exception))
        self.assertEqual((redone["run"]["resumed_texts"], redone["rows"]), (0, 20))
        self.assertEqual(oracle.calls, second["run"]["unique_texts"] + redone["run"]["unique_texts"])

    def test_measuring_against_a_hand_labelled_sheet_from_the_command_line(self):
        rows, _ = generate(200, seed=5)
        truth = {r["id"]: r["sim"] for r in rows}
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "posts.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps({k: v for k, v in r.items() if k != "sim"}, ensure_ascii=False) for r in rows))
        with SimCluster(2, llm=Oracle(rows), slots=3) as c:
            env = dict(os.environ, DROIDHIVE_TOKEN=c.token, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
            cli = lambda *a: subprocess.run([sys.executable, "-m", "droidhive", "extract"] + list(a), env=env,
                                            capture_output=True, text=True, cwd=d)
            sheet = cli("label-sheet", "--input", "posts.jsonl", "--sample", "50", "--out", "labels.csv")
            self.assertEqual(sheet.returncode, 0, sheet.stderr[-400:])
            self.assertIn("50 rows to label", sheet.stdout)
            path = os.path.join(d, "labels.csv")
            unfilled = cli("run", "--coordinator", c.url, "--input", "labels.csv", "--gold", "labels.csv")
            table = list(csv.DictReader(open(path, encoding="utf-8-sig", newline="")))
            for i, r in enumerate(table):                              # "a person" fills it in
                t = truth[r["id"]]
                r.update(topic=t["topic"], sentiment=t["sentiment"], hook=t["hook"],
                         has_cta="是" if t["has_cta"] else "否", keywords="、".join(t["keywords"]))
                if i == 7:                                             # and disagrees with the model once
                    r["sentiment"] = next(o for o in ("正面", "中性", "负面") if o != t["sentiment"])
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, list(table[0]))
                w.writeheader()
                w.writerows(table)
            run = cli("run", "--coordinator", c.url, "--input", "labels.csv", "--gold", "labels.csv", "--out", "check")
            est = cli("estimate", "--input", "posts.jsonl", "--price-in", "2", "--price-out", "8")
        self.assertNotEqual(unfilled.returncode, 0)
        self.assertIn("还没有填", unfilled.stderr)
        self.assertEqual(run.returncode, 0, run.stderr[-400:])
        s = json.load(open(os.path.join(d, "check", "summary.json"), encoding="utf-8"))
        a = s["accuracy"]
        self.assertEqual((a["labelled"], a["compared"]), (50, 50))
        self.assertEqual((a["counts"]["sentiment"], a["counts"]["topic"]), ([49, 50], [50, 50]))
        self.assertTrue(a["interval"]["topic"][0] < 0.95 and a["interval"]["topic"][1] == 1.0)
        differ = list(csv.DictReader(open(os.path.join(d, "check", "disagreements.csv"), encoding="utf-8-sig", newline="")))
        self.assertEqual([(x["id"], x["field"]) for x in differ], [(table[7]["id"], "sentiment")])
        self.assertEqual(est.returncode, 0, est.stderr[-400:])
        self.assertIn("200 rows", est.stdout)
        self.assertIn("cost", est.stdout)

    def test_command_line_says_what_is_wrong_in_one_sentence(self):
        d = tempfile.mkdtemp()
        sample = os.path.join(ROOT, "examples", "sample_posts.csv")
        with SimCluster(1) as c:
            def cli(*a, token=c.token, url=c.url):
                env = dict(os.environ, DROIDHIVE_TOKEN=token, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
                return subprocess.run([sys.executable, "-m", "droidhive", "extract"] + list(a) + ["--coordinator", url],
                                      env=env, capture_output=True, text=True, cwd=d)
            cases = [
                (cli("label-sheet", "--input", "posts.csv", "--sample", "200", "--out", "labels.csv"), "找不到文件 'posts.csv'"),
                (cli("estimate", "--input", d), "是一个文件夹"),
                (cli("run", "--input", sample, "--schema", "nope.json"), "找不到文件：nope.json"),
                (cli("run", "--input", sample, "--gold", "nope.csv"), "找不到文件 'nope.csv'"),
                (cli("run", "--input", sample, url="http://127.0.0.1:9"), "连不上协调器 http://127.0.0.1:9"),
                (cli("run", "--input", sample, token="wrong"), "不认这个 token"),
            ]
            no_model = cli("run", "--input", sample, "--out", "o")      # a coordinator started without a model
        for run, part in cases:
            self.assertEqual(run.returncode, 1, run.stderr[-300:])
            self.assertIn(part, run.stderr)
            self.assertNotIn("Traceback", run.stderr)
            self.assertEqual(len(run.stderr.strip().splitlines()), 1, run.stderr)
        self.assertEqual(no_model.returncode, 2)
        self.assertIn("NOT COMPLETE", no_model.stdout)
        self.assertIn("没有配置模型", no_model.stdout)
        self.assertNotIn("Traceback", no_model.stderr)

    def test_through_the_coordinator_to_a_model_over_http(self):
        rows, gold = generate(160, seed=9)
        truth = {user_message(r["text"]): r["sim"] for r in rows if r["text"].strip()}
        env = dict(os.environ)
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        mock = MockModel(answer=lambda b: json.dumps(truth[b["messages"][0]["content"]], ensure_ascii=False))
        try:
            with SimCluster(3, llm=L.Anthropic("m", api_key="k", base=mock.url), slots=3) as c:
                results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, llm="proxy", gold=gold, timeout=300)
        finally:
            mock.close()
            os.environ.clear()
            os.environ.update(env)
        self.assertTrue(summary["run"]["complete"])
        self.assertEqual(summary["accuracy"]["all_fields"], 1.0)
        self.assertEqual(len(mock.requests), summary["run"]["analysed_texts"])
        self.assertEqual(summary["run"]["coordinator_tokens_this_run"], summary["run"]["tokens"])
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
