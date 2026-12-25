"""The process that runs on each phone (inside Termux).

It only ever makes outgoing HTTP requests, so it works behind any Wi-Fi NAT,
and it assumes it can be killed at any moment: Android may reap it, the
battery may die, the Wi-Fi may drop. Nothing here is precious; the
coordinator re-issues whatever was lost.
"""
import importlib.util
import json
import os
import queue
import random
import shutil
import threading
import time
import traceback
import uuid

from . import __version__, media
from .agent.llm import OpenAICompat, Proxy, Sim
from .agent.loop import Cancelled
from .device import HealthProbe, probe_static
from . import extract  # noqa: F401  (registers the `extract` task kind)
from .executors import REGISTRY, Fatal, Yield
from .protocol import HiveError, Http


class Ctx:
    def __init__(self, worker, t):
        self.worker, self.task = worker, t
        self.inputs = t.get("inputs") or {}
        self.checkpoint_state = t.get("checkpoint")
        self.caps = worker.caps
        self.http, self.scratch = worker.http, worker.scratch
        self.worker_name = worker.name

    def cancelled(self):
        return self.task["id"] in self.worker.cancel or self.worker.stop.is_set()

    def checkpoint(self, state):
        """Hand the state to the background sender and carry on. The task never
        waits for the network: on a bad link only the newest state is sent."""
        self.worker.ckpt[self.task["id"]] = json.loads(json.dumps(state))   # snapshot now
        self.worker.ckpt_ready.set()

    def llm(self, kind):
        if kind == "sim":
            return Sim(self.worker.sim_latency)
        if kind == "local":
            if not self.worker.local_llm:
                raise Fatal("this phone has no local LLM configured (--local-llm URL)")
            return OpenAICompat(os.environ.get("DROIDHIVE_LOCAL_MODEL", "local"),
                                base=self.worker.local_llm)
        return Proxy(self.worker.http, self.worker.id, self.task["id"])


class Worker:
    def __init__(self, url, token, name=None, slots=None, caps=(), tags=(),
                 state_dir="~/.droidhive", plugins=None, max_temp=43.0, min_battery=15,
                 handicap=1.0, local_llm=None, sim_latency=0.0, log=print,
                 net_timeout=30.0, health_cache=20.0, adb_serial=None):
        self.adb_serial, self.ui_lock = adb_serial, threading.Lock()
        self.http = Http(url, token, timeout=net_timeout)
        self.net_timeout = net_timeout
        if media.available() and "media" not in caps:
            caps = tuple(caps) + ("media",)       # this phone can shrink pictures and cut video frames
        self.caps, self.tags = tuple(caps), tuple(tags)
        self.state_dir = os.path.expanduser(state_dir)
        os.makedirs(self.state_dir, exist_ok=True)
        self.scratch = os.path.join(self.state_dir, "scratch")
        shutil.rmtree(self.scratch, ignore_errors=True)   # whatever a killed run left behind
        os.makedirs(self.scratch, exist_ok=True)
        self.id = self._load_id()
        self.static = probe_static()
        self.name = name or self.static.get("model") or self.id
        ram = self.static.get("ram_mb") or 2048
        self.slots = slots or max(1, min(self.static["cores"] // 2, ram // 700, 4))
        self.probe = HealthProbe(max_temp, min_battery, health_cache)
        self.handicap, self.local_llm, self.sim_latency = handicap, local_llm, sim_latency
        self.log = log or (lambda *a: None)
        self.stop = threading.Event()
        self.running, self.cancel = {}, set()
        self.lock = threading.Lock()
        self.hb_interval = 8.0
        self.wake = threading.Event()   # set whenever a slot frees up
        self.queue = queue.Queue()
        self.ckpt, self.ckpt_ready = {}, threading.Event()
        if plugins:
            self._load_plugins(plugins)

    def _load_id(self):
        path = os.path.join(self.state_dir, "worker_id")
        if os.path.exists(path):
            return open(path).read().strip()
        wid = "w" + uuid.uuid4().hex[:10]
        with open(path, "w") as f:
            f.write(wid)
        return wid

    def _load_plugins(self, folder):
        for fn in sorted(os.listdir(folder)):
            if fn.endswith(".py"):
                spec = importlib.util.spec_from_file_location("dh_plugin_" + fn[:-3],
                                                              os.path.join(folder, fn))
                spec.loader.exec_module(importlib.util.module_from_spec(spec))

    def info(self):
        kinds = [k for k, (_, cap) in REGISTRY.items() if cap is None or cap in self.caps]
        return dict(self.static, name=self.name, slots=self.slots, caps=list(self.caps),
                    tags=list(self.tags), kinds=kinds, version=__version__)

    def register(self):
        r = self.http.post("/register", {"worker_id": self.id, "info": self.info()})
        self.hb_interval = max(1.0, r.get("lease_seconds", 45) / 4.0)

    # ------------------------------------------------------------------
    def run(self):
        delay = 1.0
        while not self.stop.is_set():
            try:
                self.register()
                break
            except HiveError as e:
                self.log(f"[{self.name}] coordinator not reachable ({e}); retrying")
                self.stop.wait(delay)
                delay = min(30.0, delay * 2)
        threading.Thread(target=self._heartbeats, daemon=True).start()
        threading.Thread(target=self._checkpoints, daemon=True).start()
        for _ in range(self.slots):
            threading.Thread(target=self._slot, daemon=True).start()
        self.log(f"[{self.name}] online: {self.slots} slot(s), caps={list(self.caps)}")
        delay = 1.0
        while not self.stop.is_set():
            health = self.probe.read()
            if health.get("throttled"):
                self.stop.wait(2.0)
                continue
            free = self.slots - len(self.running)
            if free <= 0:
                self.wake.wait(0.5)
                self.wake.clear()
                continue
            try:
                tasks = self.http.post("/lease", {"worker_id": self.id, "health": health,
                                                  "free": free, "wait": 10},
                                       timeout=10 + self.net_timeout)["tasks"]
                delay = 1.0
            except HiveError as e:
                if e.code == "unknown_worker":
                    try:
                        self.register()
                    except HiveError:
                        pass
                self.stop.wait(delay * random.uniform(0.7, 1.3))
                delay = min(5.0, delay * 2)   # asking again is cheap; do not sit out a short outage
                continue
            for t in tasks:
                with self.lock:
                    self.running[t["id"]] = t
                self.queue.put(t)

    def _slot(self):
        """One execution slot. It keeps its own connection to the coordinator and,
        when it hands in a result, is given its next task in the same reply; the
        main loop's long-poll is only needed when the phone has gone idle."""
        while not self.stop.is_set():
            try:
                t = self.queue.get(timeout=1.0)
            except queue.Empty:
                continue
            while t is not None and not self.stop.is_set():
                t = self._run_task(t)
            self.wake.set()

    def _checkpoints(self):
        while not self.stop.is_set():
            self.ckpt_ready.wait(1.0)
            self.ckpt_ready.clear()
            for tid in list(self.ckpt):
                state = self.ckpt.pop(tid, None)
                if state is None or tid not in self.running:
                    continue          # the task has finished since; its result supersedes this
                try:
                    self.http.post("/checkpoint", {"worker_id": self.id, "task_id": tid, "state": state})
                except HiveError:
                    pass              # best effort; worst case a few steps get redone elsewhere

    def _heartbeats(self):
        while not self.stop.wait(self.hb_interval):
            try:
                r = self.http.post("/heartbeat", {"worker_id": self.id, "health": self.probe.read(),
                                                  "running": list(self.running)})
                self.cancel.update(r.get("cancel", []))
            except HiveError as e:
                if e.code == "unknown_worker":
                    try:
                        self.register()
                    except HiveError:
                        pass

    def _run_task(self, t):
        t0 = time.time()
        msg = None
        try:
            entry = REGISTRY.get(t["kind"])
            if not entry:
                raise Fatal(f"unknown task kind {t['kind']}")
            result = entry[0](Ctx(self, t), t["payload"])
            msg = {"status": "ok", "result": result}
        except Yield as y:
            msg = {"status": "yield", "spawn": y.spawn, "checkpoint": y.state}
        except Cancelled:
            msg = None
        except Fatal as e:
            msg = {"status": "fatal", "error": str(e)}
        except Exception:
            msg = {"status": "error", "error": traceback.format_exc()[-2000:]}
        if self.handicap > 1 and msg:  # test hook: pretend to be a slow phone
            end = time.time() + (self.handicap - 1) * (time.time() - t0)
            while time.time() < end and t["id"] not in self.cancel and not self.stop.is_set():
                time.sleep(0.05)
        nxt = None
        self.ckpt.pop(t["id"], None)
        if msg and t["id"] not in self.cancel:
            health = self.probe.read()
            msg.update(worker_id=self.id, task_id=t["id"], runtime=time.time() - t0,
                       health=health, want=0 if health.get("throttled") else 1)
            nxt = next(iter(self._deliver(msg)), None)
        with self.lock:
            self.running.pop(t["id"], None)
            self.cancel.discard(t["id"])
            if nxt is not None:
                self.running[nxt["id"]] = nxt
        return nxt

    def _deliver(self, msg):
        """A finished result is worth keeping through a Wi-Fi drop: retry ~10 min.
        Returns the next task(s) the coordinator handed back, if any."""
        delay, deadline = 1.0, time.time() + 600
        while not self.stop.is_set():
            try:
                return self.http.post("/complete", msg).get("tasks") or []
            except HiveError as e:
                if e.code != "network" or time.time() > deadline:
                    self.log(f"[{self.name}] could not deliver {msg['task_id']}: {e}")
                    return []
                self.stop.wait(delay * random.uniform(0.7, 1.3))
                delay = min(8.0, delay * 2)
        return []
