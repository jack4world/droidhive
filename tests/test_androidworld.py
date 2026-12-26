"""The AndroidWorld adapter (bench/androidworld/agent.py) without AndroidWorld: its own logic,
against the pretend phone and a stand-in for the benchmark's agent base class."""
import dataclasses
import importlib.util
import os
import sys
import types
import unittest

from droidhive import ui
from droidhive.uisim import SHOP, FakePhone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load():
    spec = importlib.util.spec_from_file_location("aw_agent", os.path.join(ROOT, "bench", "androidworld", "agent.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_benchmark():
    """What agent.py imports from android_world, reduced to what it uses."""
    @dataclasses.dataclass
    class AgentInteractionResult:
        done: bool
        data: dict

    class EnvironmentInteractingAgent:
        def __init__(self, env, name="", transition_pause=1.0):
            self._env, self.name = env, name

        @property
        def env(self):
            return self._env

        def reset(self, go_home=False):
            self._env.resets += 1

    base = types.ModuleType("android_world.agents.base_agent")
    base.AgentInteractionResult, base.EnvironmentInteractingAgent = AgentInteractionResult, EnvironmentInteractingAgent
    agents = types.ModuleType("android_world.agents")
    agents.base_agent = base
    top = types.ModuleType("android_world")
    top.agents = agents
    return {"android_world": top, "android_world.agents": agents, "android_world.agents.base_agent": base}


class Env:
    def __init__(self):
        self.resets, self.interaction_cache = 0, ""


class TestAdapter(unittest.TestCase):
    def setUp(self):
        self.A = load()
        self.saved = {k: sys.modules.get(k) for k in fake_benchmark()}
        sys.modules.update(fake_benchmark())

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def test_choosing_tasks(self):
        names = [f"T{i:02d}" for i in range(20)]
        self.assertEqual(self.A.pick_tasks(names, "every:8"), ["T00", "T08", "T16"])
        self.assertEqual(self.A.pick_tasks(names, "first:2"), ["T00", "T01"])
        self.assertEqual(self.A.pick_tasks(names, "T03,T01"), ["T01", "T03"])
        self.assertEqual(sorted(self.A.pick_tasks(names, "all", 0, 3) + self.A.pick_tasks(names, "all", 1, 3)
                                + self.A.pick_tasks(names, "all", 2, 3)), names)   # shards cover everything once
        with self.assertRaises(ValueError):
            self.A.pick_tasks(names, "NoSuchTask")

    def test_the_goal_names_the_packages_and_answers_go_out_as_text(self):
        goal = self.A.goal_text("Turn bluetooth on.", {"settings": "com.android.settings", "markor": "net.gsantner.markor"})
        self.assertTrue(goal.startswith("Turn bluetooth on."))
        self.assertIn("- markor：net.gsantner.markor", goal)
        self.assertEqual(self.A.answer_text(None), "")
        self.assertEqual(self.A.answer_text("42"), "42")
        self.assertEqual(self.A.answer_text({"a": 1}), '{"a": 1}')

    def test_the_report_counts_what_the_limits_cost(self):
        refused = "没有执行：不点这个按钮：它的文字里有“delete”，付款、下单、转账、注销、删除、重置这类操作不自动执行"
        rows = [{"task": "a", "success": True, "status": "done", "steps": 3, "seconds": 9, "tokens": 100, "refused": [], "error": None},
                {"task": "b", "success": False, "status": "out_of_steps", "steps": 60, "seconds": 90, "tokens": 900, "refused": [refused], "error": None},
                {"task": "c", "success": False, "status": "not_run", "steps": 0, "seconds": 0, "tokens": 0, "refused": [], "error": "Traceback"}]
        s = self.A.summarize(rows)
        self.assertEqual((s["tasks"], s["passed"], s["rate"]), (3, 1, 0.3333))
        self.assertEqual(s["failed_where_a_limit_refused_a_button"], 1)
        self.assertEqual(s["errors_in_the_harness"], 1)
        self.assertEqual(s["by_status"], {"done": 1, "not_run": 1, "out_of_steps": 1})

    def test_one_step_per_call_and_only_done_counts_as_done(self):
        script = [{"action": "open", "app": SHOP}, {"action": "tap", "find": "我的订单"}, {"action": "done", "result": "A1001 已发货"}]
        with FakePhone() as phone:
            env = Env()
            agent = self.A.make_agent(env, ui.Script(script), "fake-phone", {"shop": SHOP}, gap=0.3, log=lambda line: None, adb=phone.adb)
            agent.reset(go_home=True)
            results = [agent.step("Read the status of the first order.") for _ in range(3)]
            self.assertEqual([r.done for r in results], [False, False, True])        # the benchmark counts the steps
            self.assertEqual(env.interaction_cache, "A1001 已发货")                    # the answer reaches the checker
            self.assertEqual(phone.state()["screen"], "shop/orders")
            first = agent.close_episode()
            self.assertEqual((first["status"], len(first["steps"])), ("done", 3))
            self.assertIsNone(agent.close_episode())                                   # claimed once

            # a run the agent gave up on never reports done, however often it is asked
            agent.reset(go_home=True)
            quitter = self.A.make_agent(env, ui.Script([{"action": "give_up", "reason": "cannot"}]), "fake-phone", {"shop": SHOP},
                                        gap=0.3, log=lambda line: None, adb=phone.adb)
            self.assertEqual([quitter.step("x").done for _ in range(4)], [False] * 4)
            self.assertEqual(quitter.close_episode()["status"], "gave_up")

    def test_a_delete_button_is_refused_inside_the_benchmark_too(self):
        script = [{"action": "open", "app": "com.example.other"}, {"action": "tap", "find": "清空全部数据"}, {"action": "done", "result": ""}]
        with FakePhone() as phone:
            agent = self.A.make_agent(Env(), ui.Script(script), "fake-phone", {"other": "com.example.other"}, gap=0.3,
                                      log=lambda line: None, adb=phone.adb)
            for _ in range(3):
                agent.step("Delete everything.")
            episode = agent.close_episode()
            self.assertNotIn("other/wiped", phone.state()["visited"])
        self.assertEqual(len(self.A.refusals(episode["steps"])), 1)


if __name__ == "__main__":
    unittest.main()
