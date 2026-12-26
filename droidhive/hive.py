"""Coordinator core: job/task store, DAG, leases, retries, speculation.

No networking in this file. Everything is one SQLite database guarded by one
lock, which is plenty for a shelf of phones and keeps recovery trivial: kill
the coordinator, start it again, and leases simply expire and get re-issued.

Task life cycle
    waiting -> ready -> running -> done | failed | cancelled
A running task can also *yield*: it hands back a checkpoint plus a list of
new sub-tasks, goes back to `waiting`, and is resumed (on any phone) once the
sub-tasks are done. That is how an agent fans work out across the cluster.
"""
import base64
import json
import os
import sqlite3
import statistics
import threading
import time
import uuid
from contextlib import contextmanager

from .protocol import HiveError

SCHEMA = """
CREATE TABLE IF NOT EXISTS workers(
  id TEXT PRIMARY KEY, name TEXT, info TEXT, health TEXT, registered REAL,
  last_seen REAL, done INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
  lost INTEGER DEFAULT 0, streak INTEGER DEFAULT 0, quarantine_until REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, name TEXT, state TEXT, created REAL, finished REAL,
  meta TEXT, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, job_id TEXT, key TEXT, kind TEXT, payload TEXT,
  requires TEXT, deps TEXT, state TEXT, priority INTEGER DEFAULT 0,
  weight REAL DEFAULT 1, pending INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, losses INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 3, not_before REAL DEFAULT 0, timeout REAL,
  result TEXT, error TEXT, checkpoint TEXT, is_output INTEGER DEFAULT 0,
  created REAL, ready_at REAL, started REAL, finished REAL, runtime REAL,
  winner TEXT);
CREATE INDEX IF NOT EXISTS tasks_ready ON tasks(state, priority DESC, ready_at);
CREATE INDEX IF NOT EXISTS tasks_job ON tasks(job_id, state, priority DESC, ready_at);
CREATE TABLE IF NOT EXISTS deps(task_id TEXT, dep_id TEXT);
CREATE INDEX IF NOT EXISTS deps_dep ON deps(dep_id);
CREATE TABLE IF NOT EXISTS leases(
  task_id TEXT, worker_id TEXT, started REAL, expires REAL,
  PRIMARY KEY(task_id, worker_id));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, type TEXT, data TEXT);
"""

DEFAULT_POLICY = {
    "lease_seconds": 45,         # a phone that stays silent this long loses its task
    "worker_dead_seconds": 60,
    "speculative": True,         # hand a straggler's task to a second phone
    "spec_factor": 2.5,          # ... once it runs this many times the median
    "spec_min_seconds": 15,
    "spec_min_samples": 3,
    "heavy_weight": 5.0,         # tasks at least this heavy prefer strong phones
    "heavy_patience": 20.0,      # ... but only wait this long for one
    "retry_backoff_base": 2.0,
    "retry_backoff_cap": 60.0,
    "quarantine_streak": 4,      # consecutive failures before a phone is benched
    "quarantine_seconds": 120,
    "max_losses": 25,            # lost leases in a row, with no new checkpoint in between, before giving up
    "max_spawn": 64,
    "llm_concurrency": 8,        # model calls in flight at once, cluster-wide (back-pressure)
    "max_result_bytes": 8 * 1024 * 1024,
}
TERMINAL = ("done", "failed", "cancelled")


def _j(x):
    return json.dumps(x, ensure_ascii=False)


def _l(s, default=None):
    return json.loads(s) if s else default


def worker_score(info, row=None):
    """Rough strength of a phone: CPU speed x cores, discounted by flakiness."""
    perf = float(info.get("perf", 1.0)) * max(1, min(int(info.get("cores", 1)), 8)) ** 0.5
    if row is not None:
        good = row["done"]
        bad = row["failed"] + row["lost"]
        perf *= (good + 2.0) / (good + bad + 2.0)
    return perf


def fits(req, info, health):
    if req.get("min_ram_mb", 0) > info.get("ram_mb", 0):
        return False
    if req.get("min_cores", 0) > info.get("cores", 1):
        return False
    if not set(req.get("tags", [])) <= set(info.get("tags", [])):
        return False
    if req.get("name") and req["name"] != info.get("name"):      # this phone and no other
        return False
    if not set(req.get("caps", [])) <= set(info.get("caps", [])):
        return False
    bat = (health or {}).get("battery")
    if req.get("min_battery") and bat is not None and bat < req["min_battery"]:
        return False
    return True


class Hive:
    def __init__(self, db_path=":memory:", policy=None, llm=None, media_root=None):
        self.media_root = media_root
        self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if db_path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.policy = dict(DEFAULT_POLICY, **(policy or {}))
        self.llm = llm
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.held = {}                       # worker name -> why it gets no new work (see rest)
        self._depth = 0
        self._median = (0.0, 0.0)
        self._llm_slots = threading.BoundedSemaphore(max(1, int(self.policy["llm_concurrency"])))
        self._reaped = 0.0
        self._rj, self._rj_dirty = (0.0, {}), True

    def close(self):
        with self.lock:
            self.db.close()

    # ------------------------------------------------------------ plumbing
    @contextmanager
    def _tx(self):
        with self.lock:
            if self._depth == 0:
                self.db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self.db.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if self._depth == 0:
                    self.db.execute("COMMIT")

    def _q(self, sql, args=()):
        return self.db.execute(sql, args).fetchall()

    def _one(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()

    def _event(self, type_, **data):
        self.db.execute("INSERT INTO events(ts,type,data) VALUES(?,?,?)",
                        (time.time(), type_, _j(data)))

    def events(self, limit=100, type_=None):
        with self.lock:
            if type_:
                rows = self._q("SELECT * FROM events WHERE type=? ORDER BY id DESC LIMIT ?",
                               (type_, limit))
            else:
                rows = self._q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [{"ts": r["ts"], "type": r["type"], **_l(r["data"], {})} for r in rows]

    # ---------------------------------------------------------------- jobs
    def submit_job(self, name, tasks, meta=None):
        if not tasks:
            raise HiveError("bad_request", "a job needs at least one task")
        now = time.time()
        job_id = "j" + uuid.uuid4().hex[:10]
        with self._tx():
            self.db.execute("INSERT INTO jobs(id,name,state,created,meta) VALUES(?,?,?,?,?)",
                            (job_id, name, "running", now, _j(meta or {})))
            self._add_tasks(job_id, tasks, "", now)
            if not self._one("SELECT 1 FROM tasks WHERE job_id=? AND is_output=1", (job_id,)):
                self.db.execute("UPDATE tasks SET is_output=1 WHERE job_id=?", (job_id,))
            self.cv.notify_all()
        return job_id

    def _add_tasks(self, job_id, specs, prefix, now):
        rows = self._q("SELECT key,id,state FROM tasks WHERE job_id=?", (job_id,))
        ids = {r["key"]: r["id"] for r in rows}
        states = {r["id"]: r["state"] for r in rows}
        n0 = len(ids)
        new = []
        for i, s in enumerate(specs):
            if not isinstance(s, dict) or not s.get("kind"):
                raise HiveError("bad_request", "every task needs a kind")
            key = prefix + str(s.get("key") or f"t{n0 + i}")
            if key in ids:
                raise HiveError("bad_request", f"duplicate task key {key}")
            ids[key] = f"{job_id}.{n0 + i}"
            new.append((key, s))
        out = []
        for key, s in new:
            deps = []
            for d in s.get("deps", []):
                dk = prefix + d if prefix + d in ids else d
                if dk not in ids:
                    raise HiveError("bad_request", f"unknown dependency {d}")
                deps.append(ids[dk])
            pending = sum(states.get(d) != "done" for d in deps)
            ready = pending == 0
            self.db.executemany("INSERT INTO deps VALUES(?,?)", [(ids[key], d) for d in deps])
            self.db.execute(
                "INSERT INTO tasks(id,job_id,key,kind,payload,requires,deps,state,priority,"
                "weight,pending,max_attempts,timeout,is_output,created,ready_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ids[key], job_id, key, s["kind"], _j(s.get("payload", {})),
                 _j(s.get("requires", {})), _j(deps), "ready" if ready else "waiting",
                 int(s.get("priority", 0)), float(s.get("weight", 1)), pending,
                 int(s.get("max_attempts", 3)), s.get("timeout"),
                 1 if s.get("output") else 0, now, now if ready else None))
            out.append(ids[key])
        self._rj_dirty = True     # new work: look again on the very next lease
        return out

    def cancel_job(self, job_id):
        with self._tx():
            self.db.execute(
                "UPDATE tasks SET state='cancelled', finished=? WHERE job_id=? "
                "AND state NOT IN ('done','failed','cancelled')", (time.time(), job_id))
            self.db.execute("DELETE FROM leases WHERE task_id LIKE ?", (job_id + ".%",))
            self._check_job(job_id)

    def job(self, job_id, results=True):
        with self.lock:
            j = self._one("SELECT * FROM jobs WHERE id=?", (job_id,))
            if not j:
                raise HiveError("not_found", job_id)
            counts = {r["state"]: r["c"] for r in self._q(
                "SELECT state, COUNT(*) c FROM tasks WHERE job_id=? GROUP BY state", (job_id,))}
            out = {"id": j["id"], "name": j["name"], "state": j["state"],
                   "created": j["created"], "finished": j["finished"],
                   "meta": _l(j["meta"], {}), "counts": counts,
                   "tokens_in": j["tokens_in"], "tokens_out": j["tokens_out"]}
            if results:
                out["outputs"] = {r["key"]: _l(r["result"]) for r in self._q(
                    "SELECT key,result FROM tasks WHERE job_id=? AND is_output=1 "
                    "AND state='done' ORDER BY rowid", (job_id,))}
                out["errors"] = [{"key": r["key"], "error": r["error"]} for r in self._q(
                    "SELECT key,error FROM tasks WHERE job_id=? AND state='failed'", (job_id,))]
            return out

    def outputs(self, job_id, after=0, limit=200):
        """Finished output tasks of a job, a page at a time, so that a job with
        100,000 results never has to travel (or sit in memory) as one reply."""
        with self.lock:
            rows = self._q(
                "SELECT rowid, key, state, result, error FROM tasks WHERE job_id=? AND is_output=1 "
                "AND rowid>? AND state IN ('done','failed','cancelled') ORDER BY rowid LIMIT ?",
                (job_id, int(after), max(1, min(int(limit), 1000))))
        return {"rows": [{"key": r["key"], "state": r["state"], "result": _l(r["result"]),
                          "error": r["error"]} for r in rows],
                "next": rows[-1]["rowid"] if rows else None}

    def jobs(self, limit=50):
        with self.lock:
            ids = [r["id"] for r in self._q(
                "SELECT id FROM jobs ORDER BY created DESC LIMIT ?", (limit,))]
            return [self.job(i, results=False) for i in ids]

    # ------------------------------------------------------------- workers
    def register(self, worker_id, info):
        now = time.time()
        with self._tx():
            if self._one("SELECT 1 FROM workers WHERE id=?", (worker_id,)):
                self.db.execute("UPDATE workers SET name=?, info=?, last_seen=? WHERE id=?",
                                (info.get("name"), _j(info), now, worker_id))
                # A worker only registers when its process starts, so whatever it
                # held before is gone: free it now instead of waiting for the lease.
                self.db.execute("UPDATE leases SET expires=0 WHERE worker_id=?", (worker_id,))
                self._reap(now)
                self.cv.notify_all()
            else:
                self.db.execute(
                    "INSERT INTO workers(id,name,info,health,registered,last_seen) "
                    "VALUES(?,?,?,?,?,?)", (worker_id, info.get("name"), _j(info), "{}", now, now))
                self._event("worker_joined", worker=worker_id, name=info.get("name"))
        return {"worker_id": worker_id, "lease_seconds": self.policy["lease_seconds"]}

    def workers(self):
        now = time.time()
        with self.lock:
            rows = self._q("SELECT * FROM workers ORDER BY name")
            busy = {r["worker_id"]: r["c"] for r in self._q(
                "SELECT worker_id, COUNT(*) c FROM leases GROUP BY worker_id")}
        out = []
        for r in rows:
            info = _l(r["info"], {})
            out.append({
                "id": r["id"], "name": r["name"], "info": info, "health": _l(r["health"], {}),
                "alive": now - r["last_seen"] < self.policy["worker_dead_seconds"],
                "quarantined": r["quarantine_until"] > now, "running": busy.get(r["id"], 0),
                "held": self.held.get(r["name"]),
                "done": r["done"], "failed": r["failed"], "lost": r["lost"],
                "score": round(worker_score(info, r), 3)})
        return out

    def _touch(self, worker_id, health, now):
        w = self._one("SELECT * FROM workers WHERE id=?", (worker_id,))
        if not w:
            raise HiveError("unknown_worker", worker_id)
        if now - w["last_seen"] > 1.0:     # a busy phone calls many times a second;
            self.db.execute("UPDATE workers SET last_seen=?, health=? WHERE id=?",   # one write is enough
                            (now, _j(health or {}), worker_id))
        return w

    # --------------------------------------------------------------- lease
    def lease(self, worker_id, health=None, free=1, wait=0.0):
        deadline = time.time() + max(0.0, min(float(wait), 25.0))
        with self.cv:
            while True:
                with self._tx():
                    out = self._lease_once(worker_id, health, int(free))
                left = deadline - time.time()
                if out or left <= 0:
                    return out
                self.cv.wait(timeout=min(1.0, left))

    def _lease_once(self, worker_id, health, free):
        now = time.time()
        if now - self._reaped > 0.25:
            self._reap(now)
        w = self._touch(worker_id, health, now)
        if w["quarantine_until"] > now or free <= 0 or (health or {}).get("throttled") or w["name"] in self.held:
            return []      # benched, full, or resting (too hot / battery low): no new work
        info = _l(w["info"], {})
        kinds = set(info.get("kinds", []))
        my_score = worker_score(info, w)
        median = self._median_score(now)
        heavy, patience = self.policy["heavy_weight"], self.policy["heavy_patience"]

        def candidates(job_id):
            """This job's ready tasks that this phone may take, best first."""
            offset, page = 0, max(8, free)
            while offset < 512:
                rows = self._q(
                    "SELECT id,kind,requires,weight,priority,ready_at FROM tasks WHERE job_id=? "
                    "AND state='ready' AND not_before<=? ORDER BY priority DESC, ready_at, rowid "
                    "LIMIT ? OFFSET ?", (job_id, now, page, offset))
                for t in rows:
                    if t["kind"] not in kinds or not fits(_l(t["requires"], {}), info, health):
                        continue
                    if (t["weight"] >= heavy and my_score < median
                            and now - (t["ready_at"] or now) < patience):
                        continue  # leave heavy work for a stronger phone, for a while
                    yield t
                if len(rows) < page:
                    return
                offset += page

        # Fair share: highest priority first, then the job with the fewest tasks
        # currently running, then the oldest job. A 10,000-task batch therefore
        # cannot starve the job submitted after it. Only the chosen job is queried.
        share = {r["job_id"]: r["c"] for r in self._q(
            "SELECT job_id, COUNT(*) c FROM tasks WHERE state='running' GROUP BY job_id")}
        ready, iters, out = self._ready_jobs(now), {}, []
        while len(out) < free and ready:
            job_id = min(ready, key=lambda j: (-ready[j][0], share.get(j, 0), ready[j][1]))
            if job_id not in iters:
                iters[job_id] = candidates(job_id)
            t = next(iters[job_id], None)
            if t is None:
                del ready[job_id]     # nothing (left) here for this phone
                continue
            self._grant(t["id"], worker_id, now)
            out.append(self._view(self._one("SELECT * FROM tasks WHERE id=?", (t["id"],))))
            share[job_id] = share.get(job_id, 0) + 1
        if len(out) < free and self.policy["speculative"]:
            out += self._speculate(worker_id, info, health, free - len(out), now)
        return out

    def _ready_jobs(self, now):
        """{job_id: (top priority among its ready tasks, age rank)} for jobs that
        have something to hand out. Cached briefly; anything that makes a task
        ready marks it stale. Cost depends on the number of running jobs, not
        on how many tasks are queued."""
        ts, cache = self._rj
        if self._rj_dirty or now - ts > 1.0:
            cache = {}
            for rank, j in enumerate(self._q(
                    "SELECT id FROM jobs WHERE state='running' ORDER BY created LIMIT 512")):
                top = self._one("SELECT priority FROM tasks WHERE job_id=? AND state='ready' "
                                "ORDER BY priority DESC LIMIT 1", (j["id"],))
                if top:
                    cache[j["id"]] = (top["priority"], rank)
            self._rj, self._rj_dirty = (now, cache), False
        return dict(cache)

    def _median_score(self, now):
        if now - self._median[0] > 2.0:
            live = self._q("SELECT * FROM workers WHERE last_seen>?",
                           (now - self.policy["worker_dead_seconds"],))
            self._median = (now, statistics.median(
                [worker_score(_l(r["info"], {}), r) for r in live] or [0]))
        return self._median[1]

    def _grant(self, task_id, worker_id, now):
        self.db.execute("INSERT OR REPLACE INTO leases VALUES(?,?,?,?)",
                        (task_id, worker_id, now, now + self.policy["lease_seconds"]))
        self.db.execute("UPDATE tasks SET state='running', started=COALESCE(started,?) "
                        "WHERE id=?", (now, task_id))

    def _view(self, t):
        deps = _l(t["deps"], [])
        inputs = {}
        if deps:
            marks = ",".join("?" * len(deps))
            for r in self._q(f"SELECT key,result FROM tasks WHERE id IN ({marks})", deps):
                inputs[r["key"]] = _l(r["result"])
        return {"id": t["id"], "job_id": t["job_id"], "key": t["key"], "kind": t["kind"],
                "payload": _l(t["payload"], {}), "inputs": inputs,
                "checkpoint": _l(t["checkpoint"]), "timeout": t["timeout"],
                "attempt": t["attempts"] + t["losses"]}

    def _speculate(self, worker_id, info, health, free, now):
        out = []
        kinds = set(info.get("kinds", []))
        rows = self._q(
            "SELECT t.*, MIN(l.started) ls, MIN(l.worker_id) holder, COUNT(*) c "
            "FROM tasks t JOIN leases l ON l.task_id=t.id WHERE t.state='running' "
            "GROUP BY t.id HAVING c=1 ORDER BY ls")
        for t in rows:
            if len(out) >= free:
                break
            req = _l(t["requires"], {})
            if (t["holder"] == worker_id or t["kind"] not in kinds
                    or req.get("no_spec") or not fits(req, info, health)):
                continue
            done = [r["runtime"] for r in self._q(
                "SELECT runtime FROM tasks WHERE job_id=? AND kind=? AND state='done' "
                "AND runtime IS NOT NULL", (t["job_id"], t["kind"]))]
            if len(done) < self.policy["spec_min_samples"]:
                continue
            limit = max(self.policy["spec_min_seconds"],
                        self.policy["spec_factor"] * statistics.median(done))
            if now - t["ls"] > limit:
                self._grant(t["id"], worker_id, now)
                self._event("speculate", task=t["id"], slow=t["holder"], backup=worker_id)
                out.append(self._view(t))
        return out

    def heartbeat(self, worker_id, health=None, running=()):
        now = time.time()
        cancel = []
        with self._tx():
            self._touch(worker_id, health, now)
            for tid in running:
                t = self._one("SELECT state FROM tasks WHERE id=?", (tid,))
                if not t or t["state"] in TERMINAL or t["state"] == "waiting":
                    cancel.append(tid)
                elif self._one("SELECT 1 FROM leases WHERE task_id=? AND worker_id=?",
                               (tid, worker_id)):
                    self.db.execute("UPDATE leases SET expires=? WHERE task_id=? AND worker_id=?",
                                    (now + self.policy["lease_seconds"], tid, worker_id))
                else:
                    # The lease lapsed during a network blip but the phone is
                    # still working: let it keep the task instead of wasting it.
                    n = self._one("SELECT COUNT(*) c FROM leases WHERE task_id=?", (tid,))["c"]
                    if n < 2:
                        self._grant(tid, worker_id, now)
                    else:
                        cancel.append(tid)
            self._reap(now)
        return {"cancel": cancel}

    def checkpoint(self, worker_id, task_id, state):
        with self._tx():
            if not self._one("SELECT 1 FROM leases WHERE task_id=? AND worker_id=?",
                             (task_id, worker_id)):
                return {"ok": False}
            # A task whose checkpoint moves is getting somewhere, however often phones drop it,
            # so its count of losses starts again. Only losses in a row with no progress add up
            # to "this task kills phones". Re-sending the same state does not count as progress.
            blob = _j(state)
            self.db.execute("UPDATE tasks SET losses=CASE WHEN checkpoint IS ? THEN losses ELSE 0 END, "
                            "checkpoint=? WHERE id=? AND state='running'", (blob, blob, task_id))
        return {"ok": True}

    # ------------------------------------------------------------ complete
    def complete(self, worker_id, task_id, status, result=None, error=None,
                 spawn=None, checkpoint=None, runtime=None, want=0, health=None):
        """Report a finished task. With want>0 the reply also carries the phone's
        next task(s): one round trip per task instead of two."""
        now = time.time()
        with self._tx():
            t = self._one("SELECT * FROM tasks WHERE id=?", (task_id,))
            held = self._one("SELECT 1 FROM leases WHERE task_id=? AND worker_id=?", (task_id, worker_id))
            self.db.execute("DELETE FROM leases WHERE task_id=? AND worker_id=?",
                            (task_id, worker_id))
            if not t:
                raise HiveError("not_found", task_id)
            if t["state"] not in ("running", "ready"):
                return {"accepted": False,   # someone else already finished it
                        "tasks": self._next(worker_id, health, want)}
            if status in ("error", "fatal") and not held:
                # A phone that was frozen or cut off comes back, finds the task is no longer
                # its own (its model calls are refused) and reports trouble. That is not the
                # task's fault: a good result from it would still count, its errors do not.
                return {"accepted": False, "tasks": self._next(worker_id, health, want)}
            if status == "ok":
                blob = _j(result)
                if len(blob) > self.policy["max_result_bytes"]:
                    status, error = "fatal", "result too large"
                else:
                    self.db.execute(
                        "UPDATE tasks SET state='done', result=?, finished=?, runtime=?, "
                        "winner=?, checkpoint=NULL WHERE id=?",
                        (blob, now, runtime, worker_id, task_id))
                    self.db.execute("DELETE FROM leases WHERE task_id=?", (task_id,))
                    self.db.execute("UPDATE workers SET done=done+1, streak=0 WHERE id=?",
                                    (worker_id,))
                    self._promote(task_id, now)
            if status == "yield":
                spawn = spawn or []
                if not spawn or len(spawn) > self.policy["max_spawn"]:
                    status, error = "fatal", "yield needs 1..max_spawn sub-tasks"
                else:
                    try:
                        new = self._add_tasks(t["job_id"], spawn, t["key"] + "/", now)
                    except HiveError as e:
                        status, error, new = "fatal", str(e), None
                    if new:
                        deps = _l(t["deps"], []) + new
                        self.db.executemany("INSERT INTO deps VALUES(?,?)",
                                            [(task_id, d) for d in new])
                        self.db.execute(
                            "UPDATE tasks SET state='waiting', deps=?, pending=?, checkpoint=?, "
                            "ready_at=NULL WHERE id=?",
                            (_j(deps), len(new), _j(checkpoint), task_id))
                        self.db.execute("DELETE FROM leases WHERE task_id=?", (task_id,))
            if status in ("error", "fatal"):
                attempts = t["attempts"] + 1
                w = self._one("SELECT streak FROM workers WHERE id=?", (worker_id,))
                streak = (w["streak"] if w else 0) + 1
                until = 0
                if streak >= self.policy["quarantine_streak"]:
                    until, streak = now + self.policy["quarantine_seconds"], 0
                    self._event("quarantine", worker=worker_id)
                self.db.execute("UPDATE workers SET failed=failed+1, streak=?, "
                                "quarantine_until=MAX(quarantine_until,?) WHERE id=?",
                                (streak, until, worker_id))
                if status == "fatal" or attempts >= t["max_attempts"]:
                    self._fail(t, attempts, error, now)
                elif not self._one("SELECT 1 FROM leases WHERE task_id=?", (task_id,)):
                    delay = min(self.policy["retry_backoff_cap"],
                                self.policy["retry_backoff_base"] ** attempts)
                    self.db.execute(
                        "UPDATE tasks SET state='ready', attempts=?, error=?, not_before=?, "
                        "ready_at=? WHERE id=?", (attempts, error, now + delay, now, task_id))
                    self._rj_dirty = True
                else:
                    self.db.execute("UPDATE tasks SET attempts=?, error=? WHERE id=?",
                                    (attempts, error, task_id))
            self._check_job(t["job_id"])
            self.cv.notify_all()
            return {"accepted": True, "tasks": self._next(worker_id, health, want)}

    def _next(self, worker_id, health, want):
        if not want:
            return []
        try:
            return self._lease_once(worker_id, health, int(want))
        except HiveError:
            return []

    def wait_job(self, job_id, wait=20.0, results=True):
        """Block until the job leaves 'running' (or `wait` seconds pass)."""
        deadline = time.time() + max(0.0, min(float(wait), 25.0))
        with self.cv:
            while True:
                j = self._one("SELECT state FROM jobs WHERE id=?", (job_id,))
                left = deadline - time.time()
                if not j or j["state"] != "running" or left <= 0:
                    break
                self.cv.wait(timeout=min(1.0, left))
        return self.job(job_id, results)

    def blob(self, path, offset=0, length=2 * 1024 * 1024):
        """A piece of a file below --media-root, for a phone that has to look at it."""
        if not self.media_root:
            raise HiveError("no_media_root", "coordinator was started without --media-root")
        root = os.path.realpath(self.media_root)
        full = os.path.realpath(os.path.join(root, str(path)))
        if full == root or os.path.commonpath([root, full]) != root:     # no ../, no symlink out
            raise HiveError("forbidden", "outside the media folder")
        if not os.path.isfile(full):
            raise HiveError("not_found", str(path))
        length = max(1, min(int(length), 4 * 1024 * 1024))
        with open(full, "rb") as f:
            f.seek(max(0, int(offset)))
            data = f.read(length)
        return {"size": os.path.getsize(full), "data": base64.b64encode(data).decode("ascii")}

    def rest(self, name, reason=None):
        """Give the phone called `name` no new work, for `reason`; reason=None lets it work again.
        For whoever can see what the phone itself cannot: a phone without Termux:API reads
        neither its battery level nor its temperature, but the computer it is plugged into
        can (adb), and so can a person. What it is doing already, it finishes."""
        with self.lock:
            if reason:
                if self.held.get(name) != reason:
                    self.held[name] = str(reason)[:200]
                    self._event("rest", worker=name, reason=self.held[name])
            elif self.held.pop(name, None):
                self._event("rest_over", worker=name)
                self.cv.notify_all()
        return {"ok": True, "held": dict(self.held)}

    def forget(self, job_id):
        """Drop a finished job and its tasks. A client that has copied the results
        calls this so that a million-row run does not pile up in the coordinator."""
        with self._tx():
            j = self._one("SELECT state FROM jobs WHERE id=?", (job_id,))
            if not j:
                return {"ok": False}
            if j["state"] == "running":
                raise HiveError("bad_request", "job is still running; cancel it first")
            self.db.execute("DELETE FROM deps WHERE dep_id IN (SELECT id FROM tasks WHERE job_id=?)", (job_id,))
            self.db.execute("DELETE FROM leases WHERE task_id LIKE ?", (job_id + ".%",))
            self.db.execute("DELETE FROM tasks WHERE job_id=?", (job_id,))
            self.db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        return {"ok": True}

    def prune(self, older_than_seconds):
        """Delete finished jobs (and their tasks) older than the given age."""
        cut = time.time() - older_than_seconds
        with self._tx():
            ids = [r["id"] for r in self._q(
                "SELECT id FROM jobs WHERE state!='running' AND finished<?", (cut,))]
            for jid in ids:
                self.db.execute("DELETE FROM deps WHERE task_id LIKE ?", (jid + ".%",))
                self.db.execute("DELETE FROM tasks WHERE job_id=?", (jid,))
                self.db.execute("DELETE FROM jobs WHERE id=?", (jid,))
            self.db.execute("DELETE FROM events WHERE ts<?", (cut,))
        return len(ids)

    def _fail(self, t, attempts, error, now):
        self.db.execute("UPDATE tasks SET state='failed', attempts=?, error=?, finished=? "
                        "WHERE id=?", (attempts, error, now, t["id"]))
        self.db.execute("DELETE FROM leases WHERE task_id=?", (t["id"],))
        self._event("task_failed", task=t["id"], error=(error or "")[-300:])
        # anything downstream can never run
        frontier = [t["id"]]
        while frontier:
            tid = frontier.pop()
            for r in self._q("SELECT t.id FROM deps d JOIN tasks t ON t.id=d.task_id "
                             "WHERE d.dep_id=? AND t.state='waiting'", (tid,)):
                self.db.execute("UPDATE tasks SET state='cancelled', finished=? WHERE id=?",
                                (now, r["id"]))
                frontier.append(r["id"])

    def _promote(self, done_id, now):
        """A task finished: its dependents each have one fewer thing to wait for.
        Constant work per finished task, however large the job is."""
        sub = "(SELECT task_id FROM deps WHERE dep_id=?)"
        self.db.execute(f"UPDATE tasks SET pending=pending-1 WHERE id IN {sub}", (done_id,))
        cur = self.db.execute(f"UPDATE tasks SET state='ready', ready_at=? WHERE state='waiting' "
                              f"AND pending<=0 AND id IN {sub}", (now, done_id))
        if cur.rowcount:
            self._rj_dirty = True

    def _check_job(self, job_id):
        if self._one("SELECT 1 FROM tasks WHERE job_id=? AND state IN "
                     "('waiting','ready','running') LIMIT 1", (job_id,)):
            return
        bad = self._one("SELECT 1 FROM tasks WHERE job_id=? AND state IN "
                        "('failed','cancelled') LIMIT 1", (job_id,))
        self.db.execute("UPDATE jobs SET state=?, finished=? WHERE id=? AND state='running'",
                        ("failed" if bad else "done", time.time(), job_id))

    # ---------------------------------------------------------------- reap
    def reap(self):
        with self._tx():
            self._reap(time.time())
            self.cv.notify_all()

    def _reap(self, now):
        self._reaped = now
        for l in self._q("SELECT * FROM leases WHERE expires<?", (now,)):
            self.db.execute("DELETE FROM leases WHERE task_id=? AND worker_id=?",
                            (l["task_id"], l["worker_id"]))
            self.db.execute("UPDATE workers SET lost=lost+1 WHERE id=?", (l["worker_id"],))
            t = self._one("SELECT * FROM tasks WHERE id=?", (l["task_id"],))
            if (not t or t["state"] != "running"
                    or self._one("SELECT 1 FROM leases WHERE task_id=?", (t["id"],))):
                continue
            losses = t["losses"] + 1
            self._event("lease_lost", task=t["id"], worker=l["worker_id"])
            if _l(t["requires"], {}).get("once"):
                # Work that changes things outside (tapping through an app on a phone) is not
                # started again by itself: part of it may already have happened.
                self._fail(t, t["attempts"], "the phone went away in the middle of this task; it is not "
                           "repeated automatically, because part of it may already have been done", now)
                self._check_job(t["job_id"])
            elif losses > self.policy["max_losses"]:
                self._fail(t, t["attempts"], "lost by too many workers", now)
                self._check_job(t["job_id"])
            else:  # the checkpoint stays, so the next phone resumes mid-way
                self.db.execute("UPDATE tasks SET state='ready', losses=?, ready_at=? WHERE id=?",
                                (losses, now, t["id"]))
                self._rj_dirty = True

    # ----------------------------------------------------------- LLM proxy
    def llm_call(self, worker_id, task_id, req):
        """Phones never hold the API key: they ask the coordinator, which checks
        that the caller really holds the task and that the job is within budget."""
        if self.llm is None:
            raise HiveError("no_llm", "coordinator was started without an LLM provider")
        with self.lock:
            if not self._one("SELECT 1 FROM leases WHERE task_id=? AND worker_id=?",
                             (task_id, worker_id)):
                raise HiveError("forbidden", "no lease on this task")
            job_id = task_id.rsplit(".", 1)[0]
            j = self._one("SELECT * FROM jobs WHERE id=?", (job_id,))
            if not j:
                raise HiveError("forbidden", "this job no longer exists")
            budget = _l(j["meta"], {}).get("budget_tokens")
            if budget and j["tokens_in"] + j["tokens_out"] >= budget:
                raise HiveError("budget_exceeded", f"job token budget {budget} used up")
        with self._llm_slots:   # never more than llm_concurrency calls in flight
            r = self.llm.complete(req.get("system", ""), req.get("messages", []),
                                  max_tokens=int(req.get("max_tokens", 1024)),
                                  temperature=float(req.get("temperature", 0.0)))
        with self._tx():
            self.db.execute("UPDATE jobs SET tokens_in=tokens_in+?, tokens_out=tokens_out+? "
                            "WHERE id=?", (r.get("tokens_in", 0), r.get("tokens_out", 0), job_id))
        return r

    def stats(self):
        with self.lock:
            tasks = {r["state"]: r["c"] for r in self._q(
                "SELECT state, COUNT(*) c FROM tasks GROUP BY state")}
            jobs = {r["state"]: r["c"] for r in self._q(
                "SELECT state, COUNT(*) c FROM jobs GROUP BY state")}
            ev = {r["type"]: r["c"] for r in self._q(
                "SELECT type, COUNT(*) c FROM events GROUP BY type")}
        return {"tasks": tasks, "jobs": jobs, "events": ev}
