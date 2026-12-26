"""HTTP front end for the Hive. Standard library only."""
import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .hive import Hive
from .protocol import HiveError, check, clock_proof, dumps

MAX_BODY = 32 * 1024 * 1024


def _routes(h: Hive):
    return {
        "/register": lambda b: h.register(b["worker_id"], b.get("info", {})),
        "/lease": lambda b: {"tasks": h.lease(b["worker_id"], b.get("health"),
                                              b.get("free", 1), b.get("wait", 0))},
        "/heartbeat": lambda b: h.heartbeat(b["worker_id"], b.get("health"),
                                            b.get("running", [])),
        "/checkpoint": lambda b: h.checkpoint(b["worker_id"], b["task_id"], b.get("state")),
        "/complete": lambda b: h.complete(
            b["worker_id"], b["task_id"], b["status"], result=b.get("result"),
            error=b.get("error"), spawn=b.get("spawn"), checkpoint=b.get("checkpoint"),
            runtime=b.get("runtime"), want=b.get("want", 0), health=b.get("health")),
        "/llm": lambda b: h.llm_call(b["worker_id"], b["task_id"], b),
        "/submit": lambda b: {"job_id": h.submit_job(b.get("name", "job"), b["tasks"],
                                                     b.get("meta"))},
        "/job": lambda b: (h.wait_job(b["job_id"], b["wait"], b.get("results", True))
                           if b.get("wait") else h.job(b["job_id"], b.get("results", True))),
        "/outputs": lambda b: h.outputs(b["job_id"], b.get("after", 0), b.get("limit", 200)),
        "/jobs": lambda b: {"jobs": h.jobs(b.get("limit", 50))},
        "/cancel": lambda b: h.cancel_job(b["job_id"]) or {"ok": True},
        "/forget": lambda b: h.forget(b["job_id"]),
        "/rest": lambda b: h.rest(b["name"], b.get("reason")),
        "/blob": lambda b: h.blob(b["path"], b.get("offset", 0), b.get("length", 2 * 1024 * 1024)),
        "/workers": lambda b: {"workers": h.workers()},
        "/stats": lambda b: h.stats(),
        "/events": lambda b: {"events": h.events(b.get("limit", 100), b.get("type"))},
    }


def _dashboard(h: Hive):
    """Read-only overview. Shows counts and phone health, never task contents."""
    rows = []
    for w in h.workers():
        hl, info = w["health"], w["info"]
        state = "quarantined" if w["quarantined"] else ("up" if w["alive"] else "gone")
        if hl.get("throttled"):
            state += " (resting: %s)" % hl["throttled"]
        cells = [w["name"], info.get("model", ""), state, w["running"], w["done"],
                 w["failed"] + w["lost"], hl.get("battery", ""), hl.get("temp", ""), w["score"]]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in cells) + "</tr>")
    jobs = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            html.escape(j["id"]), html.escape(j["name"] or ""), j["state"],
            html.escape(json.dumps(j["counts"])))
        for j in h.jobs(20))
    return ("""<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5>
<meta name=viewport content="width=device-width,initial-scale=1"><title>DroidHive</title>
<style>body{font:14px system-ui;margin:1.2rem}table{border-collapse:collapse;margin:0 0 1.5rem}
td,th{border-bottom:1px solid #ccc;padding:.3rem .6rem;text-align:left}</style>
<h2>DroidHive</h2><p>%s</p><h3>Phones</h3><table><tr><th>name<th>model<th>state<th>running
<th>done<th>failed/lost<th>battery %%<th>temp &deg;C<th>score</tr>%s</table>
<h3>Jobs</h3><table><tr><th>id<th>name<th>state<th>tasks</tr>%s</table>""" % (
        html.escape(json.dumps(h.stats()["tasks"])), "".join(rows), jobs)).encode()


def make_server(hive: Hive, host, port, token):
    routes = _routes(hive)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # Send each response as one packet. Without these two lines a keep-alive
        # client waits ~40 ms per request (Nagle + delayed ACK): measured 11 -> 1000+ tasks/s.
        wbufsize = 64 * 1024
        disable_nagle_algorithm = True

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, b'{"ok":true}')
            elif self.path == "/":
                self._send(200, _dashboard(hive), "text/html; charset=utf-8")
            else:
                self._send(404, b'{"error":"not_found"}')

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    raise HiveError("too_large")
                body = self.rfile.read(n)
                ts = self.headers.get("X-DH-Ts")
                verdict = check(token, ts, self.path, body, self.headers.get("X-DH-Sig"))
                if verdict == "skew":      # right token, wrong clock: tell the phone the time
                    now = int(time.time())
                    return self._send(401, dumps({"error": "clock_skew", "server_time": now,
                                                  "proof": clock_proof(token, ts, now)}))
                if verdict != "ok":
                    return self._send(401, dumps({"error": "unauthorized"}))
                fn = routes.get(self.path)
                if not fn:
                    return self._send(404, dumps({"error": "not_found"}))
                self._send(200, dumps(fn(json.loads(body or b"{}")) or {}))
            except HiveError as e:
                self._send(400, dumps({"error": e.code, "message": e.msg}))
            except (KeyError, TypeError, ValueError) as e:
                self._send(400, dumps({"error": "bad_request", "message": repr(e)}))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:  # never let one bad request kill the thread
                try:
                    self._send(500, dumps({"error": "internal", "message": repr(e)}))
                except OSError:
                    pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128

        def handle_error(self, request, client_address):
            pass  # a phone hanging up mid-request is routine, not news

    return Server((host, port), Handler)


def serve(hive, host="0.0.0.0", port=8787, token="", block=True):
    if not token:
        raise SystemExit("refusing to start without a token (set DROIDHIVE_TOKEN)")
    srv = make_server(hive, host, port, token)

    def reaper():
        while True:
            time.sleep(5)
            try:
                hive.reap()
            except Exception:
                pass

    threading.Thread(target=reaper, daemon=True).start()
    if block:
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
    else:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
