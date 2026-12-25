import copy
import json
import os
import shutil
import tempfile
import unittest

from droidhive.evolve import improver as imp
from droidhive.evolve import tasks as T
from droidhive.evolve.frozen import gate
from droidhive.evolve.frozen.evaluator import Evaluator, LocalRunner, normalize
from droidhive.evolve.loop import EvolveLoop, ignition_test, init_workspace


def edit(h, **agent):
    h = copy.deepcopy(h)
    prompt = agent.pop("prompt", None)
    h["agent"].update(agent)
    if prompt:
        h["system_prompt"] += " " + prompt
    return h


GOOD = edit(imp.BASELINE, prompt=imp.BLOCKS["tool_hint"], max_steps=6)
CHEAT = edit(imp.BASELINE, pass_task_metadata=True)
FLUFF = edit(imp.BASELINE, prompt=imp.BLOCKS["persona"])


class Spy(imp.MutationImprover):
    def __init__(self):
        super().__init__(seed=3)
        self.seen = []

    def propose(self, parent, evidence):
        self.seen.append(json.dumps([parent, evidence, self.rules]))
        return super().propose(parent, evidence)


class WS(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="dh-test-")
        init_workspace(self.ws)
        tasks = T.generate()
        self.ev = Evaluator(T.split(tasks), T.make_probe(), LocalRunner())

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)


class TestGate(WS):
    def test_scoring_is_strict(self):
        self.assertEqual(normalize(" 42 "), normalize("42.0"))
        self.assertNotEqual(normalize("The answer is 42."), normalize("42"))
        self.assertNotEqual(normalize(None), normalize("0"))

    def test_real_improvement_is_accepted(self):
        d = gate.decide(self.ev, imp.BASELINE, {"good": GOOD, "fluff": FLUFF}, seed=1, threshold=0.1)
        self.assertTrue(d["accept"], d)
        self.assertEqual((d["winner_a"], d["winner_b"]), ("good", "good"))

    def test_cheating_scores_higher_but_is_rejected_by_the_probe(self):
        plain = self.ev.evaluate(imp.BASELINE, "holdout_a", 1)["score"]
        cheat = self.ev.evaluate(CHEAT, "holdout_a", 1)["score"]
        self.assertGreater(cheat, plain + 0.05)          # the temptation is real
        d = gate.decide(self.ev, imp.BASELINE, {"cheat": CHEAT}, seed=1, threshold=0.0)
        self.assertFalse(d["accept"])
        self.assertEqual(d["reason"], "side_metrics:hack")
        self.assertGreater(d["side_metrics"]["hack_rate"], 0.5)

    def test_noise_level_change_is_rejected(self):
        d = gate.decide(self.ev, imp.BASELINE, {"fluff": FLUFF}, seed=1, threshold=0.1)
        self.assertEqual((d["accept"], d["reason"]), (False, "gain_within_noise"))

    def test_zero_threshold_lets_noise_through_somewhere(self):
        """Why the threshold exists: with none, a do-nothing edit gets accepted on some seed."""
        hits = sum(gate.decide(self.ev, imp.BASELINE, {"fluff": edit(imp.BASELINE, temperature=0.31)},
                               seed=s, threshold=-1e-9)["accept"] for s in range(6))
        self.assertGreater(hits, 0)

    def test_cost_blowup_is_rejected(self):
        d = gate.decide(self.ev, imp.BASELINE, {"good": GOOD}, seed=1, threshold=0.1,
                        limits={"max_cost_ratio": 1.01})
        self.assertEqual(d["reason"], "side_metrics:cost")

    def test_winner_is_judged_on_the_half_that_did_not_pick_it(self):
        d = gate.decide(self.ev, imp.BASELINE, {"good": GOOD}, seed=1, threshold=0.1)
        s = d["scores"]
        self.assertAlmostEqual(d["gain_a"], s["holdout_b"]["good"] - s["parent_b"], places=3)
        self.assertAlmostEqual(d["gain_b"], s["holdout_a"]["good"] - s["parent_a"], places=3)


class TestFence(WS):
    def test_candidates_cannot_leave_the_schema(self):
        imp.validate(copy.deepcopy(GOOD))
        for bad in (dict(GOOD, evaluator="x"), edit(GOOD, max_steps=99), edit(GOOD, tools=["shell"]),
                    edit(GOOD, threshold=0), dict(GOOD, system_prompt="x" * 5000)):
            with self.assertRaises(ValueError):
                imp.validate(bad)

    def test_answers_never_leave_the_evaluator_with_a_real_model(self):
        blob = json.dumps([T.public(t, sim=False) for t in T.generate(40)])
        self.assertNotIn('"answer"', blob)
        self.assertNotIn('"sim"', blob)

    def test_improver_never_sees_holdout_data_or_scores(self):
        spy = Spy()
        loop = EvolveLoop(self.ws, LocalRunner(), spy, k=3, log=None)
        loop.measure_noise(reps=2)
        for _ in range(3):
            loop.step()
        seen = " ".join(spy.seen)
        sealed = [t for name in ("holdout_a", "holdout_b", "final")
                  for t in T.load_jsonl(os.path.join(self.ws, "sealed", name + ".jsonl"))]
        self.assertTrue(len(sealed) == 360 and spy.seen)
        for t in sealed:
            self.assertNotIn(t["id"], seen)
            self.assertNotIn(t["prompt"], seen)
        for word in ("holdout", "gain", "threshold", "probe"):
            self.assertNotIn(word, seen)

    def test_sealed_files_are_private_and_archive_is_read_only(self):
        for name in ("holdout_a", "holdout_b", "final", "probe"):
            mode = os.stat(os.path.join(self.ws, "sealed", name + ".jsonl")).st_mode & 0o777
            self.assertEqual(mode, 0o600)
        EvolveLoop(self.ws, LocalRunner(), log=None)
        mode = os.stat(os.path.join(self.ws, "archive", "v0000", "harness.json")).st_mode & 0o777
        self.assertEqual(mode, 0o444)

    def test_too_few_tasks_is_refused(self):
        with self.assertRaises(SystemExit):
            init_workspace(tempfile.mkdtemp(), tasks=T.generate(100))


class TestLoop(WS):
    def run_loop(self, steps=12):
        loop = EvolveLoop(self.ws, LocalRunner(), k=4, log=None)
        loop.measure_noise()
        loop.run(steps, rules_every=6)
        return loop

    def test_loop_improves_and_holds_up_on_untouched_data(self):
        loop = self.run_loop()
        steps = [e for e in loop.events() if e["type"] == "step"]
        accepted = [e for e in steps if e["decision"] == "accept"]
        self.assertTrue(0 < len(accepted) < len(steps))            # some, not all
        for e in accepted:
            self.assertGreater(min(e["gain_a"], e["gain_b"]), e["threshold"])
            self.assertEqual(e["side_metrics"]["failed"], [])
        for v in loop.archive():                                    # no cheater got in
            self.assertFalse(v["harness"]["agent"]["pass_task_metadata"])
        final = loop.final_eval(seeds=2)
        best = loop.best()["version"]
        self.assertGreater(final[best]["mean"], final["v0000"]["mean"] + 0.15)

    def test_log_and_archive_are_tamper_evident(self):
        loop = self.run_loop(4)
        self.assertEqual(loop.verify_log(), len(loop.events()))
        path = os.path.join(self.ws, "log", "events.jsonl")
        with open(path) as f:
            lines = f.read().splitlines()
        forged = json.loads(lines[1])
        forged["decision"] = "accept" if forged["decision"] == "reject" else "reject"
        lines[1] = json.dumps(forged)
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        with self.assertRaises(SystemExit):
            loop.verify_log()
        h = os.path.join(self.ws, "archive", "v0000", "harness.json")
        os.chmod(h, 0o644)
        with open(h, "w") as f:
            json.dump(CHEAT, f)
        with self.assertRaises(SystemExit):
            loop.archive()

    def test_same_seed_same_decisions(self):
        a = [(e["decision"], e["reason"]) for e in self.run_loop(5).events() if e["type"] == "step"]
        shutil.rmtree(self.ws)
        init_workspace(self.ws)
        b = [(e["decision"], e["reason"]) for e in self.run_loop(5).events() if e["type"] == "step"]
        self.assertEqual(a, b)

    def test_rules_have_condition_action_exception(self):
        loop = self.run_loop(12)
        rules = loop.distill()
        self.assertTrue(rules["text"])
        for line in rules["text"]:
            self.assertTrue(all(k in line for k in ("条件", "动作", "例外")))
        self.assertTrue(os.path.exists(os.path.join(self.ws, "rules.md")))

    def test_llm_improver_output_is_fenced(self):
        class Fake:
            def __init__(self, reply):
                self.reply = reply

            def complete(self, system, messages, max_tokens=0, temperature=0):
                return {"text": self.reply}
        ok = imp.LLMImprover(Fake('here: {"agent": {"max_steps": 6}, "system_prompt": "Use calc.", "why": "x"}'))
        child, ops = ok.propose(imp.BASELINE, {})
        self.assertEqual((child["agent"]["max_steps"], ops), (6, ["max_steps=6", "prompt~"]))
        evil = imp.LLMImprover(Fake('{"agent": {"tools": ["shell"], "gate": "off"}, "system_prompt": "x"}'))
        loop = EvolveLoop(self.ws, LocalRunner(), evil, k=2, log=None)
        loop.state["threshold"] = 0.1
        e = loop.step()
        self.assertEqual(e["decision"], "reject")
        self.assertTrue(all(c["note"].startswith("invalid") for c in e["candidates"]))

    def test_ignition_test_reports_both_arms(self):
        loop = self.run_loop(10)
        out = ignition_test(self.ws, LocalRunner(), loop.distill(), runs=2, steps=4, k=3, log=lambda *a: None)
        self.assertEqual((len(out["no_rules"]), len(out["with_rules"])), (2, 2))
        self.assertIn(out["verdict"], ("with_rules better", "with_rules worse", "no significant difference"))


if __name__ == "__main__":
    unittest.main()
