"""The real-model providers, exercised against a local stand-in that speaks
the same wire format. No key and no internet needed; this checks our side of
the conversation (headers, body, parsing, retries, accounting), not the model."""
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from droidhive.agent import llm as L
from droidhive.simcluster import SimCluster


class MockModel:
    """Answers /v1/messages (Anthropic style) and /chat/completions (OpenAI style)."""

    def __init__(self, answer=lambda body: "ok", fail=(), delay=0.0):
        self.requests, self.fail, self.lock = [], list(fail), threading.Lock()
        self.now = self.peak = 0
        mock = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with mock.lock:
                    mock.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                    code = mock.fail.pop(0) if mock.fail else 200
                    mock.now += 1
                    mock.peak = max(mock.peak, mock.now)
                if delay:
                    time.sleep(delay)
                with mock.lock:
                    mock.now -= 1
                if code != 200:
                    out = {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
                else:
                    text = answer(body)
                    tin = len(json.dumps(body)) // 4
                    if self.path.endswith("/v1/messages"):
                        out = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                               "content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": text}],
                               "stop_reason": "end_turn", "usage": {"input_tokens": tin, "output_tokens": len(text) // 4 + 1}}
                    else:
                        out = {"id": "c1", "object": "chat.completion",
                               "choices": [{"index": 0, "message": {"role": "assistant", "content": text}}],
                               "usage": {"prompt_tokens": tin, "completion_tokens": len(text) // 4 + 1}}
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestProviders(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        self.retry, L.RETRY_BASE = L.RETRY_BASE, 0.01
        self.mocks = []

    def tearDown(self):
        L.RETRY_BASE = self.retry
        os.environ.clear()
        os.environ.update(self.env)
        for m in self.mocks:
            m.close()

    def mock(self, **kw):
        m = MockModel(**kw)
        self.mocks.append(m)
        return m

    def test_anthropic_request_and_response(self):
        m = self.mock(answer=lambda b: "你好")
        p = L.Anthropic("some-model", api_key="k-123", base=m.url)
        msgs = [{"role": "user", "content": "hi"}]
        r = p.complete("be brief", msgs, max_tokens=77, temperature=0.0)
        path, headers, body = m.requests[0]
        self.assertEqual(path, "/v1/messages")
        self.assertEqual((headers["x-api-key"], headers["anthropic-version"], headers["content-type"]),
                         ("k-123", "2023-06-01", "application/json"))
        self.assertEqual(body, {"model": "some-model", "max_tokens": 77, "system": "be brief", "messages": msgs})
        self.assertEqual(r["text"], "你好")                         # text blocks only; other block types skipped
        self.assertEqual((r["tokens_in"], r["tokens_out"]), (len(json.dumps(body)) // 4, 1))
        p.complete("s", msgs, temperature=0.7)
        self.assertEqual(m.requests[1][2]["temperature"], 0.7)

    def test_anthropic_needs_a_key(self):
        os.environ.pop("ANTHROPIC_API_KEY", None)
        with self.assertRaises(RuntimeError):
            L.Anthropic("m")
        os.environ["ANTHROPIC_API_KEY"] = "from-env"
        self.assertEqual(L.Anthropic("m").key, "from-env")

    def test_overload_is_retried_then_succeeds(self):
        m = self.mock(fail=[529, 429, 503])
        r = L.Anthropic("m", api_key="k", base=m.url).complete("s", [{"role": "user", "content": "x"}])
        self.assertEqual((r["text"], len(m.requests)), ("ok", 4))

    def test_gives_up_after_four_tries_and_does_not_retry_a_bad_request(self):
        m = self.mock(fail=[529] * 10)
        with self.assertRaises(RuntimeError) as e:
            L.Anthropic("m", api_key="k", base=m.url).complete("s", [{"role": "user", "content": "x"}])
        self.assertIn("529", str(e.exception))
        self.assertEqual(len(m.requests), 4)
        m2 = self.mock(fail=[400])
        with self.assertRaises(RuntimeError):
            L.Anthropic("m", api_key="k", base=m2.url).complete("s", [{"role": "user", "content": "x"}])
        self.assertEqual(len(m2.requests), 1)

    def test_unreachable_model_is_a_clean_error(self):
        with self.assertRaises(RuntimeError) as e:
            L._post_json("http://127.0.0.1:9/v1/messages", {}, {}, timeout=1, tries=2)
        self.assertIn("network", str(e.exception))

    def test_openai_compatible_request_and_response(self):
        m = self.mock(answer=lambda b: "pong")
        p = L.OpenAICompat("local-model", base=m.url + "/v1", api_key="sk-x")
        r = p.complete("sys", [{"role": "user", "content": "ping"}], max_tokens=5, temperature=0.2)
        path, headers, body = m.requests[0]
        self.assertEqual((path, headers["authorization"]), ("/v1/chat/completions", "Bearer sk-x"))
        self.assertEqual(body["messages"], [{"role": "system", "content": "sys"}, {"role": "user", "content": "ping"}])
        self.assertEqual((body["model"], body["max_tokens"], body["temperature"]), ("local-model", 5, 0.2))
        self.assertEqual((r["text"], r["tokens_out"]), ("pong", 2))
        nokey = L.OpenAICompat("m", base=m.url + "/v1", api_key="")           # a model server on the phone
        nokey.complete("s", [{"role": "user", "content": "x"}])
        self.assertNotIn("authorization", m.requests[1][1])

    def test_provider_from_environment(self):
        for k in ("DROIDHIVE_LLM", "DROIDHIVE_MODEL"):
            os.environ.pop(k, None)
        self.assertIsNone(L.from_env())
        os.environ["DROIDHIVE_LLM"] = "sim"
        self.assertIsInstance(L.from_env(), L.Sim)
        os.environ["DROIDHIVE_LLM"] = "anthropic"
        with self.assertRaises(SystemExit):                # no model named
            L.from_env()
        os.environ.update(DROIDHIVE_MODEL="m", ANTHROPIC_API_KEY="k")
        self.assertIsInstance(L.from_env(), L.Anthropic)
        os.environ["DROIDHIVE_LLM"] = "openai"
        self.assertIsInstance(L.from_env(), L.OpenAICompat)
        os.environ["DROIDHIVE_LLM"] = "gpt"
        with self.assertRaises(SystemExit):
            L.from_env()

    def test_agents_on_phones_reach_the_model_only_through_the_coordinator(self):
        def answer(body):          # first a tool call, then the final answer built from the tool result
            last = body["messages"][-1]["content"]
            return '{"final": "%s"}' % last.split(": ")[1] if last.startswith("TOOL_RESULT") else \
                '{"tool": "calc", "args": {"expr": "6*7"}}'
        m = self.mock(answer=answer, delay=0.05)
        provider = L.Anthropic("m", api_key="secret-key", base=m.url)
        with SimCluster(workers=3, llm=provider, policy={"llm_concurrency": 2}) as c:
            jid = c.client.agents([f"what is 6*7? ({i})" for i in range(8)], llm="proxy")
            job = c.client.wait(jid, timeout=120)
        self.assertEqual(job["state"], "done", job.get("errors"))
        self.assertEqual({o["answer"] for o in job["outputs"].values()}, {"42"})
        self.assertEqual(len(m.requests), 16)                                   # two calls per agent
        self.assertLessEqual(m.peak, 2)                                         # the cluster-wide cap held
        self.assertEqual(job["tokens_in"] + job["tokens_out"],                  # every token was accounted
                         sum(len(json.dumps(b)) // 4 + len(answer(b)) // 4 + 1 for _, _, b in m.requests))
        self.assertTrue(all(h["x-api-key"] == "secret-key" for _, h, _ in m.requests))


if __name__ == "__main__":
    unittest.main()
