"""What a shelf of real Android phones does to a cluster, reproduced on one machine.

SimCluster already kills worker processes. Phones misbehave in more ways than
dying, and each of these is modelled here against the real worker code:

  heat        battery temperature rises with load; the phone must rest and cool
  battery     an unplugged phone drains, rests, gets plugged in, recovers
  bad Wi-Fi   per-phone latency and jitter; blackouts that reset connections
              and blackouts where packets vanish and requests just hang
  Doze        Android freezes the process for a while (SIGSTOP / SIGCONT)
  OS kills    Android reaps the process outright (SIGKILL), Termux restarts it
  slow SoC    a phone several times slower than the rest
  bad clock   a phone whose clock is 40 minutes wrong

The phone side is the real thing: the worker runs unmodified and reads its
state the way it does in Termux, by calling `getprop` and
`termux-battery-status`. Here those two commands are stand-ins on PATH that
answer in the real tools' output format from a state file the simulator
keeps updating. What this cannot tell you is how a particular handset or
Android build behaves; it tells you whether the framework copes when they
behave badly in these ways.
"""
import json
import os
import random
import shutil
import signal
import socket
import stat
import threading
import time

from .simcluster import SimCluster

# Termux has no /bin/sh, so the stand-ins name whatever `sh` this system really has.
SH = "#!" + (shutil.which("sh") or "/bin/sh") + "\n"
GETPROP = SH + """case "$1" in
  ro.product.model) echo "$DH_FAKE_MODEL" ;;
  ro.product.manufacturer) echo "$DH_FAKE_BRAND" ;;
  ro.build.version.release) echo "$DH_FAKE_ANDROID" ;;
esac
"""
BATTERY = SH + 'cat "$DH_FAKE_DIR/battery.json"\n'
WAKELOCK = SH + 'touch "$DH_FAKE_DIR/wakelock"\n'

PHONES = [  # six second-hand phones, each with its own way of being difficult
    dict(brand="Xiaomi", model="Redmi Note 8", android="11", heat=2.2, note="runs hot"),
    dict(brand="Samsung", model="Galaxy S8", android="9", battery=30, plugged=False, drain=1.2,
         note="unplugged, battery draining"),
    dict(brand="Huawei", model="P20", android="10", latency=(0.03, 0.25), blackout=(7, 14), outage=(2, 5),
         note="bad Wi-Fi: resets and hangs"),
    dict(brand="OnePlus", model="6", android="11", freeze=(8, 14), frozen=(3, 7), note="frozen by Doze"),
    dict(brand="Google", model="Pixel 3", android="12", kill=(9, 16), note="killed by the OS"),
    dict(brand="OPPO", model="A5", android="8.1", handicap=3.0, clock_skew=-2400,
         note="slow CPU, clock 40 min behind"),
]


class FlakyLink:
    """A TCP hop between one phone and the coordinator that can add delay,
    reset every connection ('drop') or swallow traffic silently ('hang')."""

    def __init__(self, target_port, latency=(0.005, 0.04), seed=0):
        self.target, self.latency = target_port, latency
        self.rng = random.Random(seed)
        self.state, self.conns, self.lock = "up", set(), threading.Lock()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(64)
        self.port = self.srv.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def set(self, state):
        self.state = state
        if state != "hang":      # leaving or entering a clean state: existing connections die
            with self.lock:
                conns, self.conns = self.conns, set()
            for c in conns:
                self._kill(c)

    @staticmethod
    def _kill(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    def close(self):
        self.closed = True
        self.set("drop")
        self.srv.close()

    def _accept(self):
        while not self.closed:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            if self.state == "drop":
                self._kill(c)
                continue
            with self.lock:
                self.conns.add(c)
            if self.state == "hang":
                continue             # accepted, never answered: the phone has to time out
            try:
                u = socket.create_connection(("127.0.0.1", self.target), timeout=5)
            except OSError:
                self._kill(c)
                continue
            for s in (c, u):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                self.conns.add(u)
            threading.Thread(target=self._pump, args=(c, u), daemon=True).start()
            threading.Thread(target=self._pump, args=(u, c), daemon=True).start()

    def _pump(self, src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                time.sleep(self.rng.uniform(*self.latency))
                while self.state == "hang" and not self.closed:
                    time.sleep(0.05)     # the packet is "in the air"
                if self.state != "up":
                    break
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            self._kill(s)
            with self.lock:
                self.conns.discard(s)


class AndroidSimCluster(SimCluster):
    def __init__(self, phones=None, seed=0, slots=2, sim_latency=0.0, policy=None, tick=0.25,
                 net_timeout=3.0):
        self.phones = [dict(p) for p in (phones or PHONES)]
        super().__init__(len(self.phones), chaos=0.0, slots=slots, sim_latency=sim_latency,
                         policy=policy, seed=seed,
                         handicap={i: p["handicap"] for i, p in enumerate(self.phones) if "handicap" in p})
        self.tick, self.net_timeout = tick, net_timeout
        self.links, self.frozen = {}, set()
        self.stats = [dict(rests=0, rest_s=0.0, blackouts=0, freezes=0, kills=0, max_temp=0.0,
                           min_battery=100, leased_while_unfit=0) for _ in self.phones]
        self._unfit_leases = [set() for _ in self.phones]
        for i, p in enumerate(self.phones):
            p.update(temp=31.0, pct=float(p.get("battery", 90)), on_charger=p.get("plugged", True),
                     resting=None, rest_since=None, unfit_since=None)

    # ---------------------------------------------------------- phone side
    def _fake_dir(self, i):
        d = os.path.join(self.dir, f"device{i}")
        if not os.path.exists(d):
            os.makedirs(os.path.join(d, "bin"))
            os.makedirs(os.path.join(d, "tmp"))
            for name, body in (("getprop", GETPROP), ("termux-battery-status", BATTERY),
                               ("termux-wake-lock", WAKELOCK)):
                path = os.path.join(d, "bin", name)
                with open(path, "w") as f:
                    f.write(body)
                os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
            self._write_battery(i)
        return d

    def _write_battery(self, i):
        p = self.phones[i]
        state = {"present": True, "technology": "Li-ion", "health": "GOOD",   # the real tool's fields
                 "plugged": "PLUGGED_AC" if p["on_charger"] else "UNPLUGGED",
                 "status": "CHARGING" if p["on_charger"] else "DISCHARGING",
                 "temperature": round(p["temp"], 1), "voltage": 3900, "current": -350000,
                 "current_average": -350000, "percentage": int(p["pct"]), "level": int(p["pct"]),
                 "scale": 100, "charge_counter": 2500000}
        path = os.path.join(self.dir, f"device{i}", "battery.json")
        with open(path + ".tmp", "w") as f:
            json.dump(state, f)
        os.replace(path + ".tmp", path)

    def _worker_cmd(self, i):
        argv, env = super()._worker_cmd(i)
        p, d = self.phones[i], self._fake_dir(i)
        if i not in self.links:
            self.links[i] = FlakyLink(self.server.server_address[1],
                                      p.get("latency", (0.005, 0.04)), seed=i)
        argv[argv.index("--coordinator") + 1] = f"http://127.0.0.1:{self.links[i].port}"
        argv[argv.index("--name") + 1] = f"{p['brand']} {p['model']}"
        argv += ["--net-timeout", str(self.net_timeout), "--health-cache", "0.5"]
        env.update(PATH=os.path.join(d, "bin") + os.pathsep + env["PATH"], TMPDIR=os.path.join(d, "tmp"),
                   DH_FAKE_DIR=d, DH_FAKE_MODEL=p["model"], DH_FAKE_BRAND=p["brand"],
                   DH_FAKE_ANDROID=p["android"], DROIDHIVE_CLOCK_SKEW=str(p.get("clock_skew", 0)))
        return argv, env

    def __enter__(self):
        super().__enter__()
        threading.Thread(target=self._world, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        for i in list(self.frozen):
            self._signal(i, signal.SIGCONT)
        for link in self.links.values():
            link.close()
        return super().__exit__(*exc)

    def _signal(self, i, sig):
        proc = self.procs.get(i)
        if proc and proc.poll() is None:
            proc.send_signal(sig)

    # ---------------------------------------------------------- the world
    def _world(self):
        rng, t0 = self.rng, time.time()
        due = {}
        for i, p in enumerate(self.phones):
            for kind in ("blackout", "freeze", "kill"):
                if kind in p:
                    due[(i, kind)] = t0 + rng.uniform(*p[kind]) * 0.5
        last = t0
        while not self.stopping.wait(self.tick):
            now = time.time()
            dt, last = now - last, now
            seen = {w["name"]: w for w in self.hive.workers()}
            for i, p in enumerate(self.phones):
                w = seen.get(f"{p['brand']} {p['model']}", {})
                st = self.stats[i]
                load = min(1.0, w.get("running", 0) / self.slots) if i not in self.frozen else 0.0
                # heat: warms with load, sheds heat in proportion to how far above ambient it is
                p["temp"] += (p.get("heat", 0.9) * load - 0.14 * (p["temp"] - 30.0)) * dt
                if p["on_charger"]:
                    p["pct"] = min(100.0, p["pct"] + 1.5 * dt)
                else:
                    p["pct"] = max(1.0, p["pct"] - p.get("drain", 0.2) * (0.3 + load) * dt)
                st["max_temp"] = max(st["max_temp"], round(p["temp"], 1))
                st["min_battery"] = min(st["min_battery"], int(p["pct"]))
                self._write_battery(i)
                resting = (w.get("health") or {}).get("throttled")
                if resting and not p["resting"]:
                    st["rests"] += 1
                    p["rest_since"] = now
                if p["resting"] and not resting and p["rest_since"]:
                    st["rest_s"] += now - p["rest_since"]
                p["resting"] = resting
                # Ground truth, independent of what the phone reports: from the moment it
                # is physically too hot (until it has cooled 3 degrees) or flat and unplugged,
                # it must not be handed anything new. 1.5 s of grace covers sensor polling.
                too_hot = p["temp"] >= 43.3 or (p["unfit_since"] and p["temp"] >= 40.3)
                flat = p["pct"] <= 14 and not p["on_charger"]
                if too_hot or flat:
                    p["unfit_since"] = p["unfit_since"] or now
                    if w:
                        for r in self.hive._q("SELECT task_id FROM leases WHERE worker_id=? "
                                              "AND started>?", (w["id"], p["unfit_since"] + 1.5)):
                            self._unfit_leases[i].add(r["task_id"])
                        st["leased_while_unfit"] = len(self._unfit_leases[i])
                else:
                    p["unfit_since"] = None
                # the owner notices the dead phone after a while and plugs it in
                if resting == "battery" and not p["on_charger"] and now - p["rest_since"] > 4:
                    p["on_charger"] = True
                for kind in ("blackout", "freeze", "kill"):
                    if now >= due.get((i, kind), 1e18):
                        due[(i, kind)] = now + rng.uniform(*p[kind])
                        getattr(self, "_" + kind)(i, p, st)

    def _blackout(self, i, p, st):
        st["blackouts"] += 1
        self.links[i].set(self.rng.choice(["drop", "hang"]))
        threading.Timer(self.rng.uniform(*p["outage"]), lambda: self.links[i].set("up")).start()

    def _freeze(self, i, p, st):
        st["freezes"] += 1
        self.frozen.add(i)
        self._signal(i, signal.SIGSTOP)

        def thaw():
            self._signal(i, signal.SIGCONT)
            self.frozen.discard(i)
        threading.Timer(self.rng.uniform(*p["frozen"]), thaw).start()

    def _kill(self, i, p, st):
        st["kills"] += 1
        self.kills += 1
        self._signal(i, signal.SIGKILL)
        self.procs[i].wait()
        threading.Timer(self.rng.uniform(1.0, 3.0), self._revive, args=(i,)).start()

    def report(self):
        seen = {w["name"]: w for w in self.hive.workers()}
        out = []
        for p, st in zip(self.phones, self.stats):
            w = seen.get(f"{p['brand']} {p['model']}", {})
            out.append(dict(phone=f"{p['brand']} {p['model']}", android=w.get("info", {}).get("android"),
                            trouble=p["note"], done=w.get("done", 0), lost=w.get("lost", 0),
                            **dict(st, rest_s=round(st["rest_s"], 1))))
        return out
