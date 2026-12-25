"""Wire protocol: JSON over HTTP, every request HMAC-signed with a shared token.

There is no TLS here. Run the cluster on a LAN you trust or inside a
WireGuard/Tailscale network.
"""
import hashlib
import hmac
import json
import os
import time
import http.client
import threading
import urllib.parse

MAX_SKEW = 300  # seconds. Phones with a wrong clock are told the right time and resync.


class HiveError(Exception):
    def __init__(self, code, msg="", extra=None):
        super().__init__(f"{code}: {msg}" if msg else code)
        self.code = code
        self.msg = msg
        self.extra = extra or {}


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sign(token, ts, path, body):
    mac = hmac.new(token.encode(), f"{ts}.{path}.".encode() + body, hashlib.sha256)
    return mac.hexdigest()


def check(token, ts, path, body, sig, now=None):
    """'ok', 'bad' (wrong token or tampered), or 'skew' (right token, wrong clock)."""
    try:
        skew = abs((now or time.time()) - float(ts))
    except (TypeError, ValueError):
        return "bad"
    if not hmac.compare_digest(sign(token, ts, path, body), sig or ""):
        return "bad"
    return "ok" if skew <= MAX_SKEW else "skew"


def verify(token, ts, path, body, sig, now=None):
    return check(token, ts, path, body, sig, now) == "ok"


def clock_proof(token, client_ts, server_time):
    """Lets a phone trust the time correction: only the token holder can make it,
    and it is bound to the phone's own request, so it cannot be replayed."""
    return sign(token, client_ts, "/clock", str(server_time).encode())


class Http:
    """Signed JSON POSTs over a keep-alive connection (one per thread), straight
    to the coordinator: cluster traffic never goes through an HTTP proxy.
    Reusing the connection matters on phones: no TCP handshake per request."""

    def __init__(self, base, token, timeout=30):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout
        u = urllib.parse.urlsplit(self.base)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise HiveError("bad_url", base)
        self._cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        self._host, self._port, self._prefix = u.hostname, u.port, u.path.rstrip("/")
        self._local = threading.local()
        # Second-hand phones often have a wrong clock. DROIDHIVE_CLOCK_SKEW is a
        # test hook that makes this client's clock wrong by that many seconds.
        self._skew = float(os.environ.get("DROIDHIVE_CLOCK_SKEW", 0))
        self.clock_offset = 0.0

    def _conn(self, timeout):
        c = getattr(self._local, "conn", None)
        fresh = c is None
        if fresh:
            c = self._local.conn = self._cls(self._host, self._port, timeout=timeout)
        elif c.sock is not None:
            try:
                c.sock.settimeout(timeout)
            except OSError:               # the socket died under us: start over
                c.close()
                c, fresh = self._cls(self._host, self._port, timeout=timeout), True
                self._local.conn = c
        c.timeout = timeout
        return c, fresh

    def close(self):
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    def post(self, path, obj=None, timeout=None):
        body = dumps(obj or {})
        for resync in (0, 1):
            ts = str(int(time.time() + self._skew + self.clock_offset))
            try:
                return self._send(path, body, ts, timeout)
            except HiveError as e:
                if e.code != "clock_skew" or resync:
                    raise
                st = e.extra.get("server_time")
                if not isinstance(st, int) or not hmac.compare_digest(
                        clock_proof(self.token, ts, st), str(e.extra.get("proof"))):
                    raise HiveError("unauthorized", "clock correction could not be verified")
                self.clock_offset = st - (time.time() + self._skew)   # adopt the coordinator's clock

    def _send(self, path, body, ts, timeout):
        headers = {"Content-Type": "application/json", "X-DH-Ts": ts,
                   "X-DH-Sig": sign(self.token, ts, path, body)}
        for attempt in (0, 1):
            c, fresh = self._conn(timeout or self.timeout)
            try:
                c.request("POST", self._prefix + path, body=body, headers=headers)
                r = c.getresponse()
                data = r.read()
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError) as e:
                self.close()
                if fresh or attempt:      # a reused connection may simply have gone stale:
                    raise HiveError("network", repr(e))   # retry those once, nothing else
                continue
            except (http.client.HTTPException, OSError) as e:
                self.close()
                raise HiveError("network", repr(e))
            try:
                d = json.loads(data or b"{}")
            except ValueError:
                d = {}
            if r.status != 200:
                raise HiveError(d.get("error", f"http_{r.status}"), d.get("message", ""), d)
            return d
