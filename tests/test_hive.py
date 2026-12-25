import time
import unittest

from droidhive.hive import Hive
from droidhive.protocol import HiveError, sign, verify

PHONE = {"name": "p", "kinds": ["echo", "agent", "python"], "cores": 4, "ram_mb": 3000, "perf": 1.0}


def hive(**policy):
    h = Hive(policy=dict({"lease_seconds": 30, "retry_backoff_base": 0.0}, **policy))
    h.register("w1", dict(PHONE, name="w1"))
    h.register("w2", dict(PHONE, name="w2"))
    return h


class TestHive(unittest.TestCase):
    def test_dag_passes_results_downstream(self):
        h = hive()
        j = h.submit_job("j", [{"key": "a", "kind": "echo"}, {"key": "b", "kind": "echo"},
                               {"key": "c", "kind": "echo", "deps": ["a", "b"], "output": True}])
        first = h.lease("w1", {}, 5)
        self.assertEqual([t["key"] for t in first], ["a", "b"])
        for t in first:
            h.complete("w1", t["id"], "ok", result=t["key"].upper())
        (c,) = h.lease("w2", {}, 5)
        self.assertEqual(c["inputs"], {"a": "A", "b": "B"})
        h.complete("w2", c["id"], "ok", result="C")
        job = h.job(j)
        self.assertEqual((job["state"], job["outputs"]), ("done", {"c": "C"}))

    def test_retry_then_permanent_failure_cancels_dependents(self):
        h = hive()
        j = h.submit_job("j", [{"key": "a", "kind": "echo", "max_attempts": 2},
                               {"key": "b", "kind": "echo", "deps": ["a"]},
                               {"key": "x", "kind": "echo"}])
        for _ in range(2):
            for t in h.lease("w1", {}, 5):
                if t["key"] == "a":
                    h.complete("w1", t["id"], "error", error="boom")
                else:
                    h.complete("w1", t["id"], "ok", result=1)
        job = h.job(j)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["counts"], {"failed": 1, "cancelled": 1, "done": 1})
        self.assertEqual(job["errors"][0]["error"], "boom")

    def test_fatal_is_not_retried(self):
        h = hive()
        j = h.submit_job("j", [{"key": "a", "kind": "echo", "max_attempts": 5}])
        (t,) = h.lease("w1", {}, 1)
        h.complete("w1", t["id"], "fatal", error="budget")
        self.assertEqual(h.job(j)["state"], "failed")

    def test_lost_phone_task_resumes_from_checkpoint_elsewhere(self):
        h = hive(lease_seconds=0.2)
        h.submit_job("j", [{"key": "a", "kind": "agent"}])
        (t,) = h.lease("w1", {}, 1)
        self.assertTrue(h.checkpoint("w1", t["id"], {"step": 3})["ok"])
        time.sleep(0.3)                       # w1 dies silently
        (t2,) = h.lease("w2", {}, 1)
        self.assertEqual((t2["id"], t2["checkpoint"]), (t["id"], {"step": 3}))
        self.assertEqual(h.stats()["events"]["lease_lost"], 1)
        self.assertFalse(h.checkpoint("w1", t["id"], {"step": 9})["ok"])  # stale writer ignored

    def test_restarted_phone_frees_its_old_tasks_immediately(self):
        h = hive()
        h.submit_job("j", [{"key": "a", "kind": "echo"}])
        (t,) = h.lease("w1", {}, 1)
        self.assertEqual(h.lease("w2", {}, 1), [])
        h.register("w1", dict(PHONE, name="w1"))   # Termux was killed and came back
        self.assertEqual(h.lease("w2", {}, 1)[0]["id"], t["id"])

    def test_late_result_from_presumed_dead_phone_is_still_used(self):
        h = hive(lease_seconds=0.2)
        j = h.submit_job("j", [{"key": "a", "kind": "echo"}])
        (t,) = h.lease("w1", {}, 1)
        time.sleep(0.3)
        h.reap()
        self.assertTrue(h.complete("w1", t["id"], "ok", result="late")["accepted"])
        self.assertEqual(h.job(j)["outputs"], {"a": "late"})
        self.assertEqual(h.lease("w2", {}, 1), [])

    def test_trouble_from_a_phone_that_lost_the_task_does_not_count_against_the_task(self):
        h = hive(lease_seconds=0.2)
        j = h.submit_job("j", [{"key": "a", "kind": "echo", "max_attempts": 1}])
        (t,) = h.lease("w1", {}, 1)
        time.sleep(0.3)
        h.reap()                                             # w1 froze; the task goes to w2
        (again,) = h.lease("w2", {}, 1)
        self.assertEqual(again["id"], t["id"])
        with self.assertRaises(HiveError):                   # w1 thaws: its model call is refused...
            h.llm_call("w1", t["id"], {"messages": []})
        for status in ("error", "fatal"):                    # ...and it reports that as a failure
            self.assertFalse(h.complete("w1", t["id"], status, error="no lease on this task")["accepted"])
        task = h.db.execute("SELECT state, attempts FROM tasks WHERE id=?", (t["id"],)).fetchone()
        self.assertEqual((task["state"], task["attempts"]), ("running", 0))
        self.assertEqual([(w["failed"], w["quarantined"]) for w in h.workers() if w["id"] == "w1"], [(0, False)])
        self.assertTrue(h.complete("w2", t["id"], "ok", result="fine")["accepted"])
        self.assertEqual(h.job(j)["outputs"], {"a": "fine"})
        # the phone that does hold it is still taken at its word
        j2 = h.submit_job("j2", [{"key": "b", "kind": "echo", "max_attempts": 1}])
        (b,) = h.lease("w2", {}, 1)
        self.assertTrue(h.complete("w2", b["id"], "error", error="boom")["accepted"])
        self.assertEqual(h.job(j2)["state"], "failed")

    def test_a_task_that_keeps_making_progress_is_not_given_up_on(self):
        def lose(h, checkpoint=None):
            (t,) = h.lease("w1", {}, 1)
            if checkpoint is not None:
                h.checkpoint("w1", t["id"], checkpoint)
            time.sleep(0.08)
            h.reap()                                         # the phone vanished
            return h.db.execute("SELECT state, losses FROM tasks WHERE id=?", (t["id"],)).fetchone()

        h = hive(lease_seconds=0.05, max_losses=2)
        h.submit_job("long", [{"key": "a", "kind": "echo"}])
        for step in range(1, 9):                             # dropped eight times, one item further each time
            row = lose(h, {"done": step})
            self.assertEqual((row["state"], row["losses"]), ("ready", 1), step)
        self.assertEqual(lose(h, {"done": 8})["losses"], 2)  # the same state again is not progress
        self.assertEqual(lose(h)["state"], "failed")         # three in a row without any
        h = hive(lease_seconds=0.05, max_losses=2)
        h.submit_job("poison", [{"key": "a", "kind": "echo"}])
        self.assertEqual([lose(h)["state"] for _ in range(3)], ["ready", "ready", "failed"])

    def test_yield_spawns_subtasks_and_resumes(self):
        h = hive()
        j = h.submit_job("j", [{"key": "root", "kind": "agent"}])
        (t,) = h.lease("w1", {}, 1)
        h.complete("w1", t["id"], "yield", checkpoint={"at": 1},
                   spawn=[{"key": "s0", "kind": "echo"}, {"key": "s1", "kind": "echo"}])
        subs = h.lease("w2", {}, 5)
        self.assertEqual([s["key"] for s in subs], ["root/s0", "root/s1"])
        for s in subs:
            h.complete("w2", s["id"], "ok", result=s["key"])
        (again,) = h.lease("w2", {}, 5)
        self.assertEqual(again["checkpoint"], {"at": 1})
        self.assertEqual(again["inputs"], {"root/s0": "root/s0", "root/s1": "root/s1"})
        h.complete("w2", again["id"], "ok", result="sum")
        self.assertEqual(h.job(j)["outputs"], {"root": "sum"})

    def test_speculation_first_result_wins(self):
        h = hive(spec_min_seconds=0.1, spec_factor=1.0, spec_min_samples=1)
        h.submit_job("j", [{"key": f"t{i}", "kind": "echo"} for i in range(2)])
        a, b = h.lease("w1", {}, 2)
        h.complete("w1", a["id"], "ok", result=1, runtime=0.01)
        time.sleep(0.2)
        (backup,) = h.lease("w2", {}, 1)
        self.assertEqual(backup["id"], b["id"])
        self.assertTrue(h.complete("w2", b["id"], "ok", result="fast")["accepted"])
        self.assertFalse(h.complete("w1", b["id"], "ok", result="slow")["accepted"])
        self.assertEqual(h.heartbeat("w1", {}, [b["id"]])["cancel"], [b["id"]])

    def test_no_spec_flag_is_respected(self):
        h = hive(spec_min_seconds=0.0, spec_factor=0.0, spec_min_samples=1)
        h.submit_job("j", [{"key": f"t{i}", "kind": "echo", "requires": {"no_spec": True}}
                           for i in range(2)])
        a, b = h.lease("w1", {}, 2)
        h.complete("w1", a["id"], "ok", result=1, runtime=0.01)
        time.sleep(0.05)
        self.assertEqual(h.lease("w2", {}, 1), [])

    def test_heavy_tasks_wait_for_a_strong_phone(self):
        h = Hive(policy={"heavy_patience": 0.3})
        h.register("weak", dict(PHONE, perf=0.5))
        h.register("mid", dict(PHONE, perf=1.0))
        h.register("strong", dict(PHONE, perf=4.0))
        h.submit_job("j", [{"key": "big", "kind": "echo", "weight": 9}])
        self.assertEqual(h.lease("weak", {}, 1), [])
        time.sleep(0.35)                      # nobody stronger came: stop being picky
        self.assertEqual(len(h.lease("weak", {}, 1)), 1)

    def test_a_huge_batch_does_not_starve_the_next_job(self):
        h = hive()
        h.submit_job("big", [{"key": f"t{i}", "kind": "echo"} for i in range(500)])
        h.submit_job("small", [{"key": "s0", "kind": "echo"}, {"key": "s1", "kind": "echo"}])
        h.submit_job("urgent", [{"key": "u", "kind": "echo", "priority": 9}])
        got = [t["id"].split(".")[0] for t in h.lease("w1", {}, 5)]
        names = {j["id"]: j["name"] for j in h.jobs()}
        self.assertEqual([names[g] for g in got], ["urgent", "big", "small", "big", "small"])

    def test_requirements_and_kinds_filter(self):
        h = Hive()
        h.register("small", {"kinds": ["echo"], "ram_mb": 2000, "cores": 4})
        h.register("big", {"kinds": ["echo", "python"], "ram_mb": 8000, "cores": 8, "tags": ["gpu"]})
        h.submit_job("j", [{"key": "a", "kind": "python"},
                           {"key": "b", "kind": "echo", "requires": {"min_ram_mb": 4000}},
                           {"key": "c", "kind": "echo", "requires": {"tags": ["gpu"]}},
                           {"key": "d", "kind": "echo", "requires": {"min_battery": 50}}])
        self.assertEqual(h.lease("small", {"battery": 20}, 9), [])
        self.assertEqual(len(h.lease("big", {"battery": 90}, 9)), 4)

    def test_flaky_phone_is_quarantined(self):
        h = hive(quarantine_streak=2)
        h.submit_job("j", [{"key": f"t{i}", "kind": "echo", "max_attempts": 9} for i in range(3)])
        for t in h.lease("w1", {}, 2):
            h.complete("w1", t["id"], "error", error="x")
        self.assertEqual(h.lease("w1", {}, 5), [])
        self.assertTrue(next(w for w in h.workers() if w["id"] == "w1")["quarantined"])

    def test_llm_proxy_needs_a_lease_and_respects_budget(self):
        class Fake:
            def complete(self, system, messages, max_tokens=0, temperature=0):
                return {"text": "hi", "tokens_in": 60, "tokens_out": 50}
        h = hive()
        h.llm = Fake()
        j = h.submit_job("j", [{"key": "a", "kind": "agent"}], {"budget_tokens": 100})
        (t,) = h.lease("w1", {}, 1)
        with self.assertRaises(HiveError) as e:
            h.llm_call("w2", t["id"], {})
        self.assertEqual(e.exception.code, "forbidden")
        self.assertEqual(h.llm_call("w1", t["id"], {})["text"], "hi")
        with self.assertRaises(HiveError) as e:
            h.llm_call("w1", t["id"], {})
        self.assertEqual(e.exception.code, "budget_exceeded")
        self.assertEqual(h.job(j)["tokens_in"], 60)

    def test_complete_hands_back_the_next_task(self):
        h = hive()
        j = h.submit_job("j", [{"key": f"t{i}", "kind": "echo"} for i in range(3)])
        (t,) = h.lease("w1", {}, 1)
        seen = [t["key"]]
        while True:
            r = h.complete("w1", t["id"], "ok", result=1, want=1)
            if not r["tasks"]:
                break
            (t,) = r["tasks"]
            seen.append(t["key"])
        self.assertEqual(seen, ["t0", "t1", "t2"])
        self.assertEqual(h.job(j)["state"], "done")

    def test_wait_job_returns_as_soon_as_the_job_ends(self):
        import threading
        h = hive()
        j = h.submit_job("j", [{"key": "a", "kind": "echo"}])
        (t,) = h.lease("w1", {}, 1)
        threading.Timer(0.2, lambda: h.complete("w1", t["id"], "ok", result="x")).start()
        t0 = time.time()
        job = h.wait_job(j, wait=10)
        self.assertEqual(job["state"], "done")
        self.assertLess(time.time() - t0, 2.0)
        self.assertEqual(h.wait_job(j, wait=10)["outputs"], {"a": "x"})   # already done: no wait

    def test_llm_calls_are_capped_cluster_wide(self):
        import threading

        class Slow:
            now = peak = 0
            lock = threading.Lock()

            def complete(self, system, messages, max_tokens=0, temperature=0):
                with self.lock:
                    Slow.now += 1
                    Slow.peak = max(Slow.peak, Slow.now)
                time.sleep(0.05)
                with self.lock:
                    Slow.now -= 1
                return {"text": "ok", "tokens_in": 1, "tokens_out": 1}
        h = Hive(policy={"llm_concurrency": 2})
        h.llm = Slow()
        h.register("w1", dict(PHONE))
        h.submit_job("j", [{"key": f"t{i}", "kind": "agent"} for i in range(8)])
        tasks = h.lease("w1", {}, 8)
        threads = [threading.Thread(target=h.llm_call, args=("w1", t["id"], {})) for t in tasks]
        [x.start() for x in threads]
        [x.join() for x in threads]
        self.assertEqual(Slow.peak, 2)

    def test_prune_removes_only_old_finished_jobs(self):
        h = hive()
        old = h.submit_job("old", [{"key": "a", "kind": "echo"}])
        (t,) = h.lease("w1", {}, 1)
        h.complete("w1", t["id"], "ok", result=1)
        live = h.submit_job("live", [{"key": "a", "kind": "echo"}])
        self.assertEqual(h.prune(-1), 1)
        self.assertEqual([j["id"] for j in h.jobs()], [live])
        self.assertEqual(len(h.lease("w1", {}, 1)), 1)

    def test_keepalive_client_survives_a_coordinator_restart(self):
        from droidhive.coordinator import serve
        from droidhive.protocol import Http
        h = hive()
        srv = serve(h, "127.0.0.1", 0, "tok", block=False)
        port = srv.server_address[1]
        c = Http(f"http://127.0.0.1:{port}", "tok")
        self.assertIn("tasks", c.post("/stats"))
        self.assertIsNotNone(c._local.conn.sock)            # connection is being reused
        sock = c._local.conn.sock
        c.post("/stats")
        self.assertIs(c._local.conn.sock, sock)
        sock.close()                                        # the socket dies under the client
        self.assertIn("tasks", c.post("/stats"))            # ... and it quietly reconnects
        srv.shutdown(); srv.server_close()

    def test_stale_keepalive_connection_is_retried_once(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from droidhive.protocol import Http
        hits = []

        class Rude(BaseHTTPRequestHandler):       # answers, then hangs up without saying so
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                self.close_connection = True
        srv = HTTPServer(("127.0.0.1", 0), Rude)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        c = Http(f"http://127.0.0.1:{srv.server_address[1]}", "tok")
        for _ in range(3):
            self.assertEqual(c.post("/x"), {})
        self.assertEqual(len(hits), 3)             # each request delivered exactly once
        srv.shutdown(); srv.server_close()
        with self.assertRaises(HiveError) as e:    # nobody home: a clean network error
            c.post("/x")
        self.assertEqual(e.exception.code, "network")

    def test_unknown_worker_and_bad_jobs(self):
        h = Hive()
        with self.assertRaises(HiveError):
            h.lease("ghost", {}, 1)
        with self.assertRaises(HiveError):
            h.submit_job("j", [{"key": "a", "kind": "echo", "deps": ["nope"]}])
        with self.assertRaises(HiveError):
            h.submit_job("j", [{"key": "a", "kind": "echo"}, {"key": "a", "kind": "echo"}])
        self.assertEqual(h.stats()["jobs"], {})  # failed submits leave nothing behind

    def test_signature(self):
        sig = sign("secret", "1000", "/lease", b"{}")
        self.assertTrue(verify("secret", "1000", "/lease", b"{}", sig, now=1100))
        self.assertFalse(verify("other", "1000", "/lease", b"{}", sig, now=1100))
        self.assertFalse(verify("secret", "1000", "/submit", b"{}", sig, now=1100))
        self.assertFalse(verify("secret", "1000", "/lease", b"{}", sig, now=99999))


if __name__ == "__main__":
    unittest.main()
