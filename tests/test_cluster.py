"""End to end: real worker processes, real HTTP, workers killed at random."""
import copy
import unittest

from droidhive.evolve import improver as imp
from droidhive.evolve import tasks as T
from droidhive.evolve.frozen.evaluator import ClusterRunner, Evaluator, LocalRunner
from droidhive.protocol import HiveError, Http
from droidhive.simcluster import MAP_CODE, REDUCE_CODE, SimCluster, count_primes


class TestCluster(unittest.TestCase):
    def test_map_reduce_survives_killed_workers(self):
        with SimCluster(workers=4, chaos=0.7, seed=5, chaos_interval=0.3) as c:
            size, n = 1_500_000, 60
            ranges = [{"lo": i * size // n, "hi": (i + 1) * size // n} for i in range(n)]
            job = c.client.wait(c.client.map_reduce("primes", ranges, MAP_CODE, REDUCE_CODE), timeout=300)
            self.assertEqual(job["state"], "done", job.get("errors"))
            self.assertEqual(job["outputs"]["reduce"], {"primes": count_primes(size), "chunks": n})
            self.assertGreater(c.kills, 0)

    def test_agent_fans_out_and_resumes(self):
        with SimCluster(workers=3, chaos=0.5, sim_latency=0.1, seed=2) as c:
            subs = [{"prompt": f"compute {i}", "sim": {"answer": str(i * i), "exact": True, "steps": 3,
                                                       "exprs": [f"{i}*{i}", f"{i}*{i}+0", f"{i}*{i}-0"]}}
                    for i in range(1, 11)]
            harness = {"agent": {"tools": ["calc", "delegate"]}, "system_prompt": "x"}
            jid = c.client.agent("sum of squares", harness=harness, llm="sim",
                                 extra={"sim": {"answer": "385", "subtasks": subs, "exact": True}})
            job = c.client.wait(jid, timeout=300)
            self.assertEqual(job["state"], "done", job.get("errors"))
            self.assertEqual(job["outputs"]["root"]["answer"], "385")
            self.assertEqual(job["counts"], {"done": 11})

    def test_unsigned_and_wrong_token_requests_are_refused(self):
        with SimCluster(workers=1) as c:
            with self.assertRaises(HiveError) as e:
                Http(c.url, "wrong-token").post("/workers")
            self.assertEqual(e.exception.code, "unauthorized")

    def test_budget_stops_a_job_through_the_proxy(self):
        class Chatty:   # lives on the coordinator; phones reach it only via /llm
            def complete(self, system, messages, max_tokens=0, temperature=0):
                return {"text": '{"tool":"calc","args":{"expr":"1+1"}}', "tokens_in": 40, "tokens_out": 20}
        with SimCluster(workers=2, llm=Chatty()) as c:
            h = {"agent": {"tools": ["calc"], "max_steps": 8}, "system_prompt": "x"}
            jid = c.client.agent("keep going", harness=h, llm="proxy", budget_tokens=150)
            job = c.client.wait(jid, timeout=60)
            self.assertEqual(job["state"], "failed")
            self.assertIn("budget", job["errors"][0]["error"])
            self.assertGreaterEqual(job["tokens_in"] + job["tokens_out"], 150)

    def test_cluster_evaluation_matches_local_evaluation_exactly(self):
        tasks = T.generate(240)
        good = copy.deepcopy(imp.BASELINE)
        good["system_prompt"] += " " + imp.BLOCKS["tool_hint"]
        local = Evaluator(T.split(tasks), [], LocalRunner())
        with SimCluster(workers=4, chaos=0.5, seed=9) as c:
            remote = Evaluator(T.split(tasks), [], ClusterRunner(c.client, chunk=6))
            for h in (imp.BASELINE, good):
                a, b = local.evaluate(h, "holdout_a", 11), remote.evaluate(h, "holdout_a", 11)
                self.assertEqual(a["solved"], b["solved"])
                self.assertEqual(a["tokens_per_task"], b["tokens_per_task"])


if __name__ == "__main__":
    unittest.main()
