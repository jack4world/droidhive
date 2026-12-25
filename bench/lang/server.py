"""Minimal in-memory dispatch server (same wire protocol), Python stdlib."""
import hashlib, hmac, json, sys, threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
TOKEN = sys.argv[2].encode(); Q = deque(); LOCK = threading.Lock(); N = [0, 0]
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"; wbufsize = 65536; disable_nagle_algorithm = True
    def log_message(self, *a): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        mac = hmac.new(TOKEN, f"{self.headers.get('X-DH-Ts')}.{self.path}.".encode() + body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac, self.headers.get("X-DH-Sig") or ""):
            out, code = {"error": "unauthorized"}, 401
        else:
            b, out, code = json.loads(body), {}, 200
            with LOCK:
                if self.path == "/submit":
                    for t in b["tasks"]:
                        N[0] += 1; Q.append({"id": "j." + str(N[0]), "kind": t["kind"], "payload": t.get("payload")})
                elif self.path == "/lease":
                    out = {"tasks": [Q.popleft()] if Q else []}
                elif self.path == "/complete":
                    N[1] += 1; out = {"accepted": True}
        data = json.dumps(out).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
class S(ThreadingHTTPServer): daemon_threads = True; request_queue_size = 256
S(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
