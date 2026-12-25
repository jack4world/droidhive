import copy
import json
import unittest

from droidhive.agent.loop import Delegate, agent_loop
from droidhive.agent.tools import parse_action, run_tool, safe_eval

H = {"agent": {"max_steps": 5, "tools": ["calc", "delegate"]}, "system_prompt": "test"}


class Script:
    """A fake model that replays a list of replies and records what it was sent."""
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def complete(self, system, messages, max_tokens=0, temperature=0, meta=None):
        self.calls.append(copy.deepcopy(messages))
        return {"text": self.replies.pop(0), "tokens_in": 10, "tokens_out": 5}


def call(tool, **args):
    return json.dumps({"tool": tool, "args": args})


class TestTools(unittest.TestCase):
    def test_safe_eval(self):
        self.assertEqual(safe_eval("12 * (3 + 4) - 2 ** 5"), 52)
        self.assertEqual(safe_eval("sum([1, 2, 3]) + max([4, 9]) - min([4, 9])"), 11)
        self.assertEqual(safe_eval("'banana'.count('a')"), 3)
        for bad in ("__import__('os').system('id')", "open('/etc/passwd')", "(1).__class__",
                    "9 ** 9 ** 9", "'a' * 10 ** 9", "[x for x in [1]]", "lambda: 1"):
            with self.assertRaises(Exception, msg=bad):
                safe_eval(bad)

    def test_parse_action(self):
        self.assertEqual(parse_action('{"final": 42}'), {"final": 42})
        self.assertEqual(parse_action('Sure! {"tool":"calc","args":{"expr":"1+1"}} ok')["tool"], "calc")
        self.assertEqual(parse_action("The answer is 42."), {"final": "The answer is 42."})
        self.assertEqual(parse_action('{"note": 1} then {"final": "x"}'), {"final": "x"})

    def test_tools_are_gated_by_capability(self):
        self.assertIn("does not allow", run_tool("python", {"code": "print(1)"}, ["python"], ()))
        self.assertEqual(run_tool("python", {"code": "print(6*7)"}, ["python"], ("code",)).strip(), "42")
        self.assertIn("unknown tool", run_tool("python", {}, ["calc"], ("code",)))
        self.assertIn("does not allow", run_tool("http_get", {"url": "http://example.com"}, ["http_get"], ()))

    def test_http_get_refuses_the_home_network(self):
        for url in ("http://127.0.0.1:8787/", "http://192.168.1.1/", "http://localhost/",
                    "file:///etc/passwd", "http://169.254.169.254/latest/meta-data"):
            self.assertTrue(run_tool("http_get", {"url": url}, ["http_get"], ("net",)).startswith("ERROR"), url)


class TestLoop(unittest.TestCase):
    def test_tool_then_final(self):
        llm = Script([call("calc", expr="6*7"), '{"final": 42}'])
        r = agent_loop(llm, H, "what is 6*7?")
        self.assertEqual((r["answer"], r["steps"], r["tokens_in"]), ("42", 2, 20))
        self.assertEqual(llm.calls[1][-1]["content"], "TOOL_RESULT calc: 42")

    def test_resume_from_checkpoint_does_not_repeat_work(self):
        saved = []
        llm = Script([call("calc", expr="1+1"), call("calc", expr="2+2")])
        with self.assertRaises(IndexError):   # the phone "dies" on its third model call
            agent_loop(llm, H, "q", checkpoint=lambda s: saved.append(copy.deepcopy(s)))
        self.assertEqual(saved[-1]["step"], 2)
        llm2 = Script(['{"final": "done"}'])   # another phone picks up the checkpoint
        r = agent_loop(llm2, H, "q", state=saved[-1])
        self.assertEqual((r["answer"], r["steps"]), ("done", 3))
        self.assertEqual(len(llm2.calls), 1)
        self.assertEqual(len(llm2.calls[0]), 5)  # full history was carried over

    def test_delegate_pauses_and_resumes_with_results(self):
        llm = Script([call("delegate", tasks=["a", "b"])])
        with self.assertRaises(Delegate) as d:
            agent_loop(llm, H, "big job")
        self.assertEqual(d.exception.tasks, ["a", "b"])
        llm2 = Script(['{"final": "3"}'])
        r = agent_loop(llm2, H, "big job", state=d.exception.state, delegate_results=["1", "2"])
        self.assertEqual(r["answer"], "3")
        self.assertEqual(llm2.calls[0][-1]["content"], 'TOOL_RESULT delegate: ["1", "2"]')

    def test_oversized_delegate_is_refused_out_loud_not_truncated(self):
        llm = Script([call("delegate", tasks=[f"t{i}" for i in range(40)]), '{"final": "ok"}'])
        r = agent_loop(llm, H, "big job")            # no Delegate raised: nothing was started
        self.assertEqual(r["answer"], "ok")
        self.assertIn("got 40", llm.calls[1][-1]["content"])
        self.assertIn("nothing was started", llm.calls[1][-1]["content"])

    def test_delegate_can_be_switched_off_for_deep_agents(self):
        llm = Script([call("delegate", tasks=["a"]), '{"final": "x"}'])
        r = agent_loop(llm, H, "q", allow_delegate=False)
        self.assertEqual(r["answer"], "x")
        self.assertIn("unknown tool", llm.calls[1][-1]["content"])

    def test_max_steps_and_self_check(self):
        r = agent_loop(Script([call("calc", expr="1")] * 2), {"agent": {"max_steps": 2}, "system_prompt": ""}, "q")
        self.assertEqual((r["answer"], r["error"]), (None, "max_steps"))
        h = {"agent": {"self_check": True}, "system_prompt": ""}
        r = agent_loop(Script(["The answer is 7.", '{"final": 7}']), h, "q")
        self.assertEqual(r["answer"], "7")

    def test_long_histories_are_compacted_but_task_and_recent_turns_survive(self):
        from droidhive.agent.loop import compact
        msgs = [{"role": "user", "content": "THE TASK " + "t" * 3000}]
        for i in range(10):
            msgs.append({"role": "assistant", "content": call("calc", expr=str(i))})
            msgs.append({"role": "user", "content": f"TOOL_RESULT calc: {i} " + "x" * 4000})
        before = sum(len(m["content"]) for m in msgs)
        compact(msgs, 12000)
        after = sum(len(m["content"]) for m in msgs)
        self.assertLess(after, 14000)
        self.assertGreater(before, 40000)
        self.assertTrue(msgs[0]["content"].endswith("t" * 3000))        # the task is intact
        self.assertTrue(msgs[-1]["content"].endswith("x" * 4000))       # so is the latest result
        self.assertIn("TOOL_RESULT calc: 0", msgs[2]["content"])        # old ones keep their head
        self.assertIn("dropped", msgs[2]["content"])
        small = [{"role": "user", "content": "q"}, {"role": "user", "content": "TOOL_RESULT a: " + "y" * 500}]
        self.assertEqual(compact([dict(m) for m in small], 12000), small)   # under the limit: untouched

    def test_metadata_only_reaches_the_model_when_the_harness_says_so(self):
        llm = Script(['{"final": 1}'])
        agent_loop(llm, H, "q", meta={"hint": "secret"})
        self.assertNotIn("secret", json.dumps(llm.calls))
        llm = Script(['{"final": 1}'])
        agent_loop(llm, {"agent": {"pass_task_metadata": True}, "system_prompt": ""}, "q", meta={"hint": "secret"})
        self.assertIn("secret", json.dumps(llm.calls))


if __name__ == "__main__":
    unittest.main()
