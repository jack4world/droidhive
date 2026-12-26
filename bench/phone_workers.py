"""Real phones as workers: Termux on every phone plugged into this computer, the coordinator here.

    python bench/phone_workers.py                # set up whatever is missing, then run the workloads
    python bench/phone_workers.py --setup-only   # only install and check
    python bench/phone_workers.py --tests        # also run the test-suite inside Termux on every phone
    python bench/phone_workers.py --media        # also install ffmpeg on the phones and run pictures and video

What it puts on a phone that has no Termux: the Termux app, taken from the app's own GitHub
releases (the debug build: `adb shell run-as com.termux` can enter only a debug build, and that
is what lets this script do the rest without anybody typing on the phone); then, inside Termux,
python (and ffmpeg with --media) from a Termux package mirror the phone can reach. The code of
this repository is copied over the cable into ~/dh-bench.

The coordinator runs inside this process and listens on 127.0.0.1 only. Each phone reaches it
through `adb reverse`: the phone's own 127.0.0.1:<port> leads back here over USB, so the Wi-Fi
is not involved and nothing listens on the network.

The workloads, on the phones only: a CPU map-reduce, an agent that splits its own work, the
extraction pipeline with one phone's worker killed half-way, and (with --media) pictures and
video cut down by the phones' own ffmpeg. Every result is checked against a known answer.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from droidhive import ui
from droidhive.client import Client
from droidhive.coordinator import serve
from droidhive.hive import Hive
from droidhive.simcluster import MAP_CODE, REDUCE_CODE, count_primes, run_jobs

T_HOME = "/data/data/com.termux/files/home"
T_PREFIX = "/data/data/com.termux/files/usr"
RELEASES = "https://api.github.com/repos/termux/termux-app/releases/latest"
MIRRORS = ("https://mirrors.tuna.tsinghua.edu.cn/termux/apt/termux-main",
           "https://mirrors.ustc.edu.cn/termux/apt/termux-main",
           "https://packages-cf.termux.dev/apt/termux-main",
           "https://packages.termux.dev/apt/termux-main")
TESTS = "tests.test_hive tests.test_agent tests.test_evolve tests.test_android tests.test_extract tests.test_llm tests.test_ui"
UPDATE = "apt-get -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 -o Acquire::Retries=1 update"
APT = (UPDATE + " && yes | DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confdef "
       "-o Dpkg::Options::=--force-confold upgrade && yes | apt-get install -y ")
PRINT, DOWNLOAD = threading.Lock(), threading.Lock()
STOP = 'pkill -9 -f "[d]roidhive worker .*--name {} "'      # [d]: so that the pattern does not match itself


class SetupError(Exception):
    """This phone could not be made ready; the message says what a person has to do."""


class Phone:
    def __init__(self, serial, name, adb="adb"):
        self.serial, self.name, self.adb_path = serial, name, adb
        self.proc, self.log, self.ffmpeg = None, None, False
        self.brand = self.prop("ro.product.brand")
        self.model = self.prop("ro.product.model")
        self.android = self.prop("ro.build.version.release")
        self.abi = self.prop("ro.product.cpu.abi") or "arm64-v8a"
        self.who = f"{self.brand} {self.model}".strip() or serial

    def adb(self, *args, timeout=60):
        """-> (exit code, everything it printed)"""
        try:
            p = subprocess.run([self.adb_path, "-s", self.serial, *args], capture_output=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 124, f"no answer within {timeout} seconds"
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")

    def sh(self, command, timeout=60):
        return self.adb("shell", command, timeout=timeout)

    def prop(self, name):
        return self.sh("getprop " + name)[1].strip()

    def wrap(self, command):
        """`command` as it has to be written to run inside Termux, with Termux's own environment."""
        if "'" in command:
            raise ValueError("a command for Termux must not contain single quotes")
        return (f"run-as com.termux {T_PREFIX}/bin/env -i HOME={T_HOME} PREFIX={T_PREFIX} TMPDIR={T_PREFIX}/tmp "
                f"PATH={T_PREFIX}/bin LD_PRELOAD={T_PREFIX}/lib/libtermux-exec.so LANG=en_US.UTF-8 "
                f"{T_PREFIX}/bin/bash -lc '{command}'")

    def termux(self, command, timeout=900):
        return self.sh(self.wrap(command), timeout=timeout)

    def spawn(self, command, log_path):
        """Start a long-running command inside Termux; its output goes to log_path on this computer."""
        if self.log:
            self.log.close()
        self.log = open(log_path, "ab")
        return subprocess.Popen([self.adb_path, "-s", self.serial, "shell", self.wrap(command)],
                                stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def battery(self):
        """What Android itself says: {level %, temp deg C, powered}"""
        out, got = self.sh("dumpsys battery")[1], {}
        for line in out.splitlines():
            key, _, value = line.strip().partition(": ")
            got[key] = value
        try:
            return {"level": int(got["level"]), "temp": int(got["temperature"]) / 10.0,
                    "powered": "true" in (got.get("AC powered"), got.get("USB powered"), got.get("Wireless powered"))}
        except (KeyError, ValueError):
            return {"level": None, "temp": None, "powered": None}


def say_for(ph):
    def say(text):
        with PRINT:
            for line in str(text).splitlines() or [""]:
                print(f"  [{ph.name} {ph.model}] {line}", flush=True)
    return say


def brief(text, limit=300):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return " / ".join(lines[-3:])[:limit]


# ------------------------------------------------------------------ getting a phone ready
def fetch_apk(abi, cache, say):
    """The Termux app for this kind of processor, from Termux's own releases. -> path of the file"""
    req = urllib.request.Request(RELEASES, headers={"Accept": "application/vnd.github+json", "User-Agent": "droidhive"})
    if os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            release = json.load(r)
    except OSError as e:
        raise SetupError(f"这台电脑现在连不上 GitHub，拿不到 Termux 的安装包（{e}）。"
                         "可以在手机上自己装 Termux（F-Droid 版），再按 README“上真机”一节手动启动工人。")
    asset = next((a for a in release.get("assets", []) if a["name"].endswith(f"github-debug_{abi}.apk")), None)
    if asset is None:
        raise SetupError(f"Termux {release.get('tag_name')} 的发布里没有适合 {abi} 的安装包")
    os.makedirs(cache, exist_ok=True)
    dest = os.path.join(cache, asset["name"])
    if not (os.path.exists(dest) and os.path.getsize(dest) == asset["size"]):
        say(f"下载 {asset['name']}（{asset['size'] / 1e6:.0f} MB），来源：{asset['browser_download_url']}")
        try:
            with urllib.request.urlopen(asset["browser_download_url"], timeout=60) as r, open(dest + ".part", "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
        except OSError as e:
            raise SetupError(f"下载 Termux 安装包失败（{e}）")
        os.replace(dest + ".part", dest)
    if os.path.getsize(dest) != asset["size"]:
        raise SetupError("下载下来的 Termux 安装包大小不对，删掉 .phone-cache 后重试")
    digest = str(asset.get("digest") or "")
    if digest.startswith("sha256:"):
        with open(dest, "rb") as f:
            if hashlib.sha256(f.read()).hexdigest() != digest[7:]:
                raise SetupError("下载下来的 Termux 安装包校验和不对，删掉 .phone-cache 后重试")
    return dest


def pack_code(folder):
    """This repository's code as one file to copy to the phones."""
    path = os.path.join(folder, "dh.tgz")
    skip = lambda t: None if "__pycache__" in t.name or t.name.endswith((".pyc", ".db")) else t
    with tarfile.open(path, "w:gz") as tar:
        for part in ("droidhive", "tests", "bench", "scripts", "examples", "__main__.py", "pyproject.toml"):
            if os.path.exists(os.path.join(ROOT, part)):
                tar.add(os.path.join(ROOT, part), arcname=part, filter=skip)
    return path


def setup(ph, code, cache, want_ffmpeg=False, say=print):
    """Make this phone able to run a worker. Skips whatever is already there. Raises SetupError."""
    if "package:com.termux" not in ph.sh("pm list packages com.termux")[1].split():
        with DOWNLOAD:                                 # two phones of one kind share one download
            apk = fetch_apk(ph.abi, cache, say)
        say("安装 Termux。手机上如果弹出确认窗口，请点“继续安装”或“允许”（小米的窗口只等 10 秒）")
        rc, out = ph.adb("install", "-g", apk, timeout=300)
        if rc or "Success" not in out:
            rc, out = ph.adb("install", apk, timeout=300)
        if rc or "Success" not in out:
            hint = ""
            if "USER_RESTRICTED" in out:
                hint = "。小米 / 红米：开发者选项里打开“USB 安装”，安装时在手机弹窗里点“继续安装”"
            elif "UPDATE_INCOMPATIBLE" in out or "ALREADY_EXISTS" in out:
                hint = "。手机上已经有另一个来源的 Termux，两者签名不同装不到一起"
            elif "ABORTED" in out or "rejected" in out or "CANCEL" in out.upper():
                hint = ("。安装被手机拒绝，或弹窗没有人点：重跑时看着手机，在弹窗里点“允许”或“继续安装”；"
                        "荣耀 / 华为没有弹窗时，先在设置里关掉“纯净模式”再试")
            raise SetupError(f"Termux 没有装上：{brief(out)}{hint}")
        say("Termux 已安装")
    rc, out = ph.sh("run-as com.termux id")
    if rc:
        raise SetupError(f"电脑进不了这台手机上的 Termux（{brief(out)}）。只有 GitHub 发布的调试版允许这样做；"
                         "如果手机上装的是 F-Droid 版，要么卸掉它重跑这个脚本，要么按 README“上真机”一节在手机上手动启动工人。")
    # `ls`, not `test -x`: Android 10 has no `test` program for run-as to start
    unpacked = lambda: "No such file" not in ph.sh("run-as com.termux ls files/usr/bin/bash")[1] and \
        not ph.sh("run-as com.termux ls files/usr/bin/bash")[0]
    if not unpacked():
        say("第一次打开 Termux，等它解开自带的基础环境（请保持手机亮屏）")
        ph.sh("am start -n com.termux/.app.TermuxActivity")
        deadline = time.time() + 300
        while not unpacked():
            if time.time() > deadline:
                rc, out = ph.sh("run-as com.termux ls files/usr/bin/bash")
                try:
                    seen = ui.Adb(ph.serial, adb=ph.adb_path).screen().describe(limit=12)
                except (ui.UiError, ui.Refused) as e:
                    seen = f"（读不到屏幕：{e}）"
                raise SetupError("Termux 的基础环境一直没有出现。请在手机上手动打开一次 Termux，等它显示出命令行，再重跑。"
                                 f"\n检查命令的回答：{brief(out) or rc}\n手机屏幕上现在是：\n{seen}")
            time.sleep(5)
        time.sleep(5)
    missing = [p for p, wanted in (("python", True), ("ffmpeg", want_ffmpeg)) if wanted and ph.termux(f"command -v {p}")[0]]
    if missing:
        mirror = None
        for m in MIRRORS:                             # the first package mirror this phone's network reaches
            ph.termux(f"echo deb {m} stable main > {T_PREFIX}/etc/apt/sources.list")
            if not ph.termux(UPDATE, timeout=300)[0]:
                mirror = m
                break
        if mirror is None:
            raise SetupError("手机连不上 Termux 的软件源。请确认手机连着能上网的 Wi-Fi，再重跑。")
        for package in missing:
            say(f"在 Termux 里安装 {package}（软件源 {mirror.split('/')[2]}；第一次要几分钟）")
            for attempt in range(3):
                rc, out = ph.termux(APT + package, timeout=2400)
                if not rc and not ph.termux(f"command -v {package}")[0]:
                    break
                time.sleep(20)
            else:
                if package == "python":
                    raise SetupError(f"python 没有装上：{brief(out)}")
                say(f"{package} 没有装上，跳过需要它的部分：{brief(out)}")
    ph.ffmpeg = not ph.termux("command -v ffmpeg && command -v ffprobe")[0]
    rc, out = ph.adb("push", code, "/data/local/tmp/dh.tgz", timeout=120)
    if rc:
        raise SetupError(f"代码没有拷到手机上：{brief(out)}")
    ph.sh("chmod 644 /data/local/tmp/dh.tgz")
    rc, out = ph.termux("mkdir -p ~/dh-bench.new && tar xzf /data/local/tmp/dh.tgz -C ~/dh-bench.new && "
                        "rm -rf ~/dh-bench && mv ~/dh-bench.new ~/dh-bench")
    if rc:
        raise SetupError(f"代码没有在 Termux 里解开：{brief(out)}")
    rc, out = ph.termux("cd ~/dh-bench && python -m droidhive doctor")
    say(out.strip())
    if rc:
        raise SetupError("doctor 没有通过")


def run_tests(ph, say):
    t0 = time.time()
    media = " tests.test_media" if ph.ffmpeg else ""       # with the phone's own ffmpeg, when it has one
    must = "DROIDHIVE_REQUIRE_MEDIA=1 " if ph.ffmpeg else ""
    rc, out = ph.termux(f"cd ~/dh-bench && {must}python -W ignore -m unittest {TESTS}{media} 2>&1 | tail -n 40", timeout=3000)
    with open(f"phone-workers-{ph.name}-tests.log", "w", encoding="utf-8") as f:
        f.write(out)
    ran = next((l for l in out.splitlines() if l.startswith("Ran ")), "没有跑完")
    ok = any(l.strip() == "OK" or l.startswith("OK (") for l in out.splitlines())
    say(f"测试：{ran}，{'全部通过' if ok else '有失败，见 phone-workers-' + ph.name + '-tests.log'}（{time.time() - t0:.0f} 秒）")
    return ok


# ------------------------------------------------------------------ the cluster
class PhoneCluster:
    """The coordinator in this process, one worker inside Termux on every phone."""

    def __init__(self, phones, llm=None, slots=None, lease=15, sim_latency=0.0, meter=None):
        self.phones, self.llm, self.slots, self.sim_latency = phones, llm, slots, sim_latency
        self.meter = meter                             # a Thermometer: it rests a phone that gets too hot
        self.policy = {"lease_seconds": lease, "worker_dead_seconds": lease * 2}
        self.n, self.kills = len(phones), 0
        self.token = "ph-" + os.urandom(12).hex()

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="droidhive-phones-")
        self.hive = Hive(os.path.join(self.dir, "hive.db"), policy=self.policy, llm=self.llm)
        self.server = serve(self.hive, "127.0.0.1", 0, self.token, block=False)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.client = Client(self.url, self.token)
        try:
            for ph in self.phones:
                ph.termux(STOP.format(ph.name), timeout=30)     # left over from a run that was cut short
                rc, out = ph.adb("reverse", f"tcp:{self.port}", f"tcp:{self.port}")
                if rc:
                    raise SetupError(f"{ph.name}: adb reverse 没有成功（{brief(out)}）")
                self.start(ph)
            deadline = time.time() + 90
            while time.time() < deadline and sum(w["alive"] for w in self.hive.workers()) < self.n:
                time.sleep(0.5)
            alive = {w["name"] for w in self.hive.workers() if w["alive"]}
            if len(alive) < self.n:
                gone = [ph.name for ph in self.phones if ph.name not in alive]
                raise SetupError(f"这些手机上的工人没有连上协调器：{gone}。看 phone-workers-<名字>.log")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        if self.meter:
            self.meter.cluster = self
        return self

    def start(self, ph):
        slots = f" --slots {self.slots}" if self.slots else ""
        ph.proc = ph.spawn(f"cd ~/dh-bench && DROIDHIVE_TOKEN={self.token} exec python -m droidhive worker "
                           f"--coordinator {self.url} --name {ph.name} --state-dir ~/.dh-bench-state --allow-code "
                           f"--sim-latency {self.sim_latency}{slots}",
                           f"phone-workers-{ph.name}.log")

    def kill(self, ph):
        """As Android does it: the worker is gone without a word."""
        self.kills += 1
        ph.termux(STOP.format(ph.name), timeout=30)
        try:
            ph.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            ph.proc.kill()

    def __exit__(self, *exc):
        if self.meter:
            self.meter.cluster = None
        for ph in self.phones:
            ph.termux(STOP.format(ph.name), timeout=30)
            ph.adb("reverse", "--remove", f"tcp:{self.port}")
            if ph.proc is not None:
                try:
                    ph.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    ph.proc.kill()
            if ph.log:
                ph.log.close()
        self.server.shutdown()
        self.server.server_close()
        self.hive.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def tally(self):
        """{worker name: {task kind: (tasks done, seconds of work)}}"""
        names = {w["id"]: w["name"] for w in self.hive.workers()}
        with self.hive.lock:
            rows = self.hive.db.execute("SELECT winner, kind, COUNT(*) n, SUM(runtime) t FROM tasks "
                                        "WHERE state='done' AND winner IS NOT NULL GROUP BY winner, kind").fetchall()
        out = {}
        for r in rows:
            out.setdefault(names.get(r["winner"], r["winner"]), {})[r["kind"]] = (r["n"], r["t"] or 0.0)
        return out


class Thermometer(threading.Thread):
    """Reads every phone's battery level and temperature while the work runs, through adb: a
    phone without Termux:API cannot read them itself. A phone whose battery reaches `limit`
    is told, through the coordinator, to take no new work until it has cooled by 3 degrees."""

    def __init__(self, phones, every=20, limit=None, log=print):
        super().__init__(daemon=True)
        self.phones, self.every, self.limit, self.log = phones, every, limit, log
        self.done, self.cluster, self.resting, self.rests = threading.Event(), None, set(), 0
        self.first = {ph.name: ph.battery() for ph in phones}
        self.last = dict(self.first)
        self.hottest = {ph.name: self.first[ph.name]["temp"] for ph in phones}

    def run(self):
        while not self.done.wait(self.every):
            self.read()

    def read(self):
        for ph in self.phones:
            b = ph.battery()
            if b["temp"] is None:
                continue
            self.last[ph.name] = b
            self.hottest[ph.name] = max(self.hottest[ph.name] or b["temp"], b["temp"])
            c = self.cluster
            if c is None or self.limit is None:
                continue
            if b["temp"] >= self.limit and ph.name not in self.resting:
                self.resting.add(ph.name)
                self.rests += 1
                c.hive.rest(ph.name, f"battery {b['temp']} C, limit {self.limit} C (read over adb)")
                self.log(f"  （{ph.name} 电池 {b['temp']}°C，到了上限 {self.limit}°C：让它休息，降到 {self.limit - 3}°C 再接活）")
            elif b["temp"] <= self.limit - 3 and ph.name in self.resting:
                self.resting.discard(ph.name)
                c.hive.rest(ph.name, None)
                self.log(f"  （{ph.name} 电池降到 {b['temp']}°C：继续接活）")


PROBE = ('echo power_supply: $(ls /sys/class/power_supply/ 2>&1); '
         'for f in /sys/class/power_supply/*/capacity /sys/class/power_supply/*/temp /sys/class/power_supply/*/status; '
         'do echo "$f = $(cat $f 2>&1 | head -c 60)"; done; '
         'for z in /sys/class/thermal/thermal_zone*; do echo "$z $(cat $z/type 2>&1 | head -c 40) = $(cat $z/temp 2>&1 | head -c 40)"; done '
         '| sort -t= -k2 -n -r | head -n 12')


def probe(ph, say):
    """What a process inside Termux can read about this phone's battery and heat, without Termux:API."""
    say("Termux 里读得到的电池和温度信息（没有装 Termux:API）：\n" + ph.termux(PROBE, timeout=60)[1].strip())


def primes_round(c, size, chunks):
    """One CPU map-reduce over the whole cluster. -> (seconds, the count it came back with)"""
    step = size // chunks
    ranges = [{"lo": i * step, "hi": size if i == chunks - 1 else (i + 1) * step} for i in range(chunks)]
    t0 = time.time()
    job = c.client.wait(c.client.map_reduce("primes", ranges, MAP_CODE, REDUCE_CODE), timeout=1800)
    return time.time() - t0, (job["outputs"].get("reduce") or {}).get("primes")


def too_hot(meter, limit):
    """Phones well past the limit at which they are rested: the long runs stop altogether."""
    meter.read()
    return [f"{name} {b['temp']}°C" for name, b in meter.last.items() if b["temp"] is not None and b["temp"] >= limit + 4]


def sweep(phones, a, meter, log=print):
    """The same job with different numbers of tasks at once per phone: which is fastest here?
    -> (ok, the fastest setting)"""
    log(f"\n== 每台手机同时跑几个任务最快：同一个质数任务（{a.size} 以内，{a.chunks} 块），槽位数依次取 {a.sweep}")
    want, ok, times = count_primes(a.size), True, {}
    for slots in a.sweep:
        hot = too_hot(meter, a.max_temp)
        if hot:
            log(f"  停下：电池温度超过上限 {a.max_temp}°C 四度以上（{hot}），后面的档位不再试")
            break
        with PhoneCluster(phones, slots=slots, lease=a.lease_seconds, meter=meter) as c:
            dt, got = primes_round(c, a.size, a.chunks)
            share = {name: kinds.get("python", (0, 0.0)) for name, kinds in c.tally().items()}
        ok &= got == want
        times[slots] = dt
        meter.read()
        log(f"  每台 {slots} 个槽位：{dt:.1f} 秒，结果{'正确' if got == want else '错误'}；"
            + "；".join(f"{name} 做了 {n} 块、平均每块 {t / n:.2f} 秒、电池 {meter.last[name]['temp']}°C"
                        for name, (n, t) in sorted(share.items()) if n))
    best = min(times, key=times.get) if times else None
    if best is not None:
        log(f"  最快的是每台 {best} 个槽位（{times[best]:.1f} 秒）；工人自己选的默认值是 4")
    return ok, best


def soak(phones, a, slots, meter, log=print):
    """Keep the phones busy for a while: does the work slow down as they warm up?"""
    log(f"\n== 连续干 {a.soak:g} 分钟：一轮接一轮地跑同一个质数任务（每台 {slots or '默认'} 个槽位），看速度和温度怎么变")
    want, ok, rounds = count_primes(a.size), True, []
    with PhoneCluster(phones, slots=slots, lease=a.lease_seconds, meter=meter) as c:
        t0 = time.time()
        while time.time() - t0 < a.soak * 60:
            dt, got = primes_round(c, a.size, a.chunks)
            ok &= got == want
            rounds.append(dt)
            meter.read()
            log(f"  第 {len(rounds)} 轮：{dt:.1f} 秒，结果{'正确' if got == want else '错误'}；"
                + "，".join(f"{ph.name} 电池 {meter.last[ph.name]['temp']}°C" for ph in phones)
                + f"（已经 {(time.time() - t0) / 60:.1f} 分钟）")
            hot = too_hot(meter, a.max_temp)
            if hot:
                log(f"  停下：电池温度超过上限 {a.max_temp}°C 四度以上（{hot}）")
                break
    if len(rounds) >= 2:
        half = rounds[len(rounds) // 2:]
        log(f"  共 {len(rounds)} 轮：第一轮 {rounds[0]:.1f} 秒，最后一轮 {rounds[-1]:.1f} 秒，"
            f"最慢的一轮 {max(rounds):.1f} 秒（比第一轮慢 {(max(rounds) / rounds[0] - 1) * 100:.0f}%）")
        log(f"  每台 {slots or '默认'} 个槽位：全程平均每分钟 {a.chunks * len(rounds) / (sum(rounds) / 60):.0f} 块，"
            f"后半段平均每分钟 {a.chunks * len(half) / (sum(half) / 60):.0f} 块；期间让手机休息了 {meter.rests} 次")
    return ok


PYPI = ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple")


def last_json(text):
    """The last line of `text` that is a JSON object, or {"error": ...}."""
    for line in reversed(text.strip().splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                pass
    return {"error": brief(text) or "no answer"}


def on_all(phones, command, timeout):
    """Run one command inside Termux on every phone at the same time. -> {name: (exit code, output)}"""
    got = {}
    threads = [threading.Thread(target=lambda ph=ph: got.__setitem__(ph.name, ph.termux(command.format(name=ph.name), timeout=timeout)))
               for ph in phones]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return got


def versus(seconds, base):
    """"多花了 12%" / "少花了 5%": how `seconds` stands against `base`."""
    more = (seconds / base - 1) * 100
    return f"多花了 {more:.0f}%" if more >= 0 else f"少花了 {-more:.0f}%"


def compare(phones, a, meter, log=print):
    """The same job with no framework at all, on every phone alone, next to DroidHive on all of
    them together: what does the scheduling and the trip over the cable cost?
    -> (ok, {(phone name, processes): seconds without a framework})"""
    log(f"\n== 和“不用任何框架”比：同一个质数任务（{a.size} 以内，{a.chunks} 块），每台手机直接起 N 个 python 进程分着算")
    want, ok, alone = count_primes(a.size), True, {}
    for procs in a.baseline:
        hot = too_hot(meter, a.max_temp)
        if hot:
            log(f"  停下：电池温度超过上限 {a.max_temp}°C 四度以上（{hot}）")
            break
        got = on_all(phones, f"cd ~/dh-bench && python bench/same_job.py procs --size {a.size} --chunks {a.chunks} --procs {procs}", 1800)
        for ph in phones:
            r = last_json(got[ph.name][1])
            if r.get("primes") == want:
                alone[(ph.name, procs)] = r["seconds"]
                log(f"  {ph.name} {ph.who}，不用框架，{procs} 个进程，独自算完全部：{r['seconds']:.1f} 秒，结果正确"
                    + (f"（Python 自带的 multiprocessing.Pool 在这台手机上不能用：{r['pool']}）" if r.get("pool") != "ok" else ""))
            else:
                ok = False
                log(f"  {ph.name} {ph.who}，不用框架，{procs} 个进程：没有算对或没有算完：{r}")
        for ph in phones:                              # the same phone, the same number of processes, through DroidHive
            with PhoneCluster([ph], slots=procs, lease=a.lease_seconds, meter=meter) as c:
                dt, right = primes_round(c, a.size, a.chunks)
            ok &= right == want
            base = alone.get((ph.name, procs))
            log(f"  {ph.name} {ph.who}，DroidHive（协调器在电脑上），{procs} 个槽位，独自算完全部：{dt:.1f} 秒，结果{'正确' if right == want else '错误'}"
                + (f" → 比不用框架{versus(dt, base)}" if base else ""))
        if len(phones) > 1:
            with PhoneCluster(phones, slots=procs, lease=a.lease_seconds, meter=meter) as c:
                dt, right = primes_round(c, a.size, a.chunks)
            ok &= right == want
            mine = [alone[(ph.name, procs)] for ph in phones if (ph.name, procs) in alone]
            line = f"  DroidHive，{len(phones)} 台一起，每台 {procs} 个槽位：{dt:.1f} 秒，结果{'正确' if right == want else '错误'}"
            if len(mine) == len(phones):
                ideal = 1 / sum(1 / t for t in mine)   # what the phones could do together if handing out work cost nothing
                line += f"；按各自不用框架的速度，{len(phones)} 台合起来最快是 {ideal:.1f} 秒 → 框架{versus(dt, ideal)}"
            log(line)
        meter.read()
    return ok, alone


# name -> (what it is called, Termux packages (apt), pip packages, the module that must import, how it runs on the phone)
FRAMEWORKS = {
    "dask": ("Dask distributed", [], ["distributed"], "distributed", "调度器和 {n} 个单线程工人都在这台手机上"),
    "celery": ("Celery", ["redis"], ["celery", "redis"], "celery, redis", "Redis 和一个 {n} 进程的工人都在这台手机上"),
    "ray": ("Ray", [], ["ray"], "ray", "{n} 个 CPU 的本机集群"),
}


def try_framework(name, phones, a, alone, meter, log=print):
    """Can a general-purpose framework be put on these phones, and how long does the same job
    take on it? Installed inside Termux with apt and pip only (nothing is compiled: a framework
    that needs a compiler on the phone counts as not installable here), then bench/same_job.py
    runs the job on it, everything on the phone itself."""
    title, apt, pip, module, where = FRAMEWORKS[name]
    log(f"\n== 换一个通用的开源框架：{title}，装进手机的 Termux（只用 apt 和 pip，不装编译器；装不上就如实记下）")
    have = lambda ph: not ph.termux(f'python -c "import {module}"')[0]
    for ph in phones:
        if ph.termux("python -m pip --version")[0]:
            ph.termux("yes | apt-get install -y python-pip", timeout=900)
    if apt:
        got = on_all(phones, "yes | apt-get install -y " + " ".join(apt) + " 2>&1 | tail -n 4", 900)
        for ph in phones:
            if got[ph.name][0]:
                log(f"  {ph.name} {ph.who}：apt install {' '.join(apt)} 没有成功：{brief(got[ph.name][1], 300)}")
    for index in PYPI:
        for binary in ("--only-binary=:all: ", ""):
            missing = [ph for ph in phones if not have(ph)]
            if not missing:
                break
            got = on_all(missing, f"python -m pip install --no-input --disable-pip-version-check -i {index} {binary}{' '.join(pip)} 2>&1 | tail -n 8", 1200)
            for ph in missing:
                if not have(ph):
                    log(f"  {ph.name} {ph.who}：pip install {binary}{' '.join(pip)}（{index.split('/')[2]}）没有成功：{brief(got[ph.name][1], 400)}")
    ready = []
    for ph in phones:
        if have(ph):
            ready.append(ph)
            log(f"  {ph.name} {ph.who}：{title} 装上了")
        else:
            log(f"  {ph.name} {ph.who}：{title} 没有装上，这台手机上没法比")
    want = count_primes(a.size)
    for procs in a.baseline if ready else []:
        hot = too_hot(meter, a.max_temp)
        if hot:
            log(f"  停下：电池温度超过上限 {a.max_temp}°C 四度以上（{hot}）")
            break
        got = on_all(ready, f"cd ~/dh-bench && python bench/same_job.py {name} --size {a.size} --chunks {a.chunks} --procs {procs} 2>/dev/null", 1800)
        for ph in ready:
            r = last_json(got[ph.name][1])
            if r.get("primes") == want:
                base = alone.get((ph.name, procs))
                log(f"  {ph.name} {ph.who}，{title} {r.get('version', '')}，{where.format(n=procs)}：{r['seconds']:.1f} 秒，结果正确"
                    + (f"；不用框架是 {base:.1f} 秒 → {title} {versus(r['seconds'], base)}" if base else "")
                    + (f"（工人的启动方式：{r['pool']}；先试过的：{r['tried']}）" if r.get("tried") else ""))
            else:
                log(f"  {ph.name} {ph.who}，{title}，{procs} 个进程：没有跑成：{r}")
        meter.read()
    return True


def here_seconds(size, chunks):
    """How long one middle chunk of the map-reduce takes on this computer, alone."""
    scope = {}
    exec(MAP_CODE, scope)
    step = size // chunks
    t0 = time.time()
    scope["main"]({"lo": (chunks // 2) * step, "hi": (chunks // 2 + 1) * step}, {})
    return time.time() - t0


def workloads(c, a, out_dir, log=print):
    from droidhive.extract import demo as xdemo, visual
    from droidhive.extract.run import run_extraction
    from droidhive.extract.schema import MEDIA_SCHEMA
    from droidhive.extract.synth import generate
    ok = True
    log("\n== 重计算：质数 map-reduce，然后一个会自己拆分任务的 agent")
    ok &= run_jobs(c, a.size, a.chunks, a.subtasks, log)

    if len(c.phones) > 1:
        log("\n== 让一台手机休息：它不该再接到新任务，另一台把活干完")
        idle = c.phones[-1]
        done = lambda: c.tally().get(idle.name, {}).get("python", (0, 0.0))[0]
        before = done()
        c.hive.rest(idle.name, "asked to rest by the test")
        dt, got = primes_round(c, a.size // 8, max(8, a.chunks // 8))
        took = done() - before
        c.hive.rest(idle.name, None)
        right = got == count_primes(a.size // 8)
        ok &= right and took == 0
        log(f"  [{'通过' if right and took == 0 else '失败'}] 休息中的 {idle.name} 在这一轮里接了 {took} 个任务；"
            f"结果{'正确' if right else '错误'}，{dt:.1f} 秒")

    log(f"\n== 内容提取：{a.items} 条合成内容，替身模型每次回答等 {a.sim_latency} 秒（真实模型回答也要时间）"
        + ("；中途杀掉一台手机上的工人再拉起来" if a.kill_after else ""))
    rows, gold = generate(a.items, 20261225)
    victim = c.phones[0]

    def strike():
        c.kill(victim)
        log(f"  （第 {a.kill_after:.0f} 秒：杀掉了 {victim.name} 上的工人，5 秒后重新启动）")
        time.sleep(5)
        c.start(victim)
    timer = threading.Timer(a.kill_after, strike) if a.kill_after else None
    t0 = time.time()
    if timer:
        timer.start()
    results, summary = run_extraction(c.client, rows, MEDIA_SCHEMA, os.path.join(out_dir, "extract"), llm="sim", gold=gold,
                                      seed=20261225, metrics=["likes", "comments", "shares"], time_field="published_at",
                                      timeout=3600, fresh=True, forget=False)
    if timer:
        timer.cancel()
        timer.join()
    events = c.hive.stats()["events"]
    log(f"用时 {time.time() - t0:.1f} 秒（{a.items / max(time.time() - t0, 0.001):.0f} 条/秒）；杀工人 {c.kills} 次，"
        f"租约丢失重发 {events.get('lease_lost', 0)} 次，最终失败的任务 {events.get('task_failed', 0)} 个")
    for name, passed, detail in xdemo.check(rows, results, summary):
        ok &= bool(passed)
        log(f"  [{'通过' if passed else '失败'}] {name}：{detail}")

    if a.media:
        from droidhive import media
        log("\n== 图片和视频：手机用自己的 ffmpeg 缩图、抽帧")
        without = [ph.name for ph in c.phones if not ph.ffmpeg]
        if not media.available():
            log("  跳过：这台电脑没有 ffmpeg，画不出测试用的图片和视频（brew install ffmpeg）")
        elif without:
            log(f"  跳过：这些手机上没有装好 ffmpeg：{without}")
        else:
            folder = os.path.join(out_dir, "media_files")
            mrows, expected = visual.make_media(folder, a.images, a.videos)
            oracle = visual.PixelOracle()
            c.hive.media_root, c.hive.llm = folder, oracle
            t0 = time.time()
            mresults, msummary = run_extraction(c.client, mrows, visual.VISUAL_SCHEMA, os.path.join(out_dir, "media"),
                                                llm="proxy", chunk=4, image_field="image", video_field="video",
                                                timeout=1800, fresh=True, forget=False)
            log(f"{a.images} 张图片、{a.videos} 段视频，用时 {time.time() - t0:.1f} 秒，收到 {len(oracle.sizes)} 张画面")
            for name, passed, detail in visual.check(mrows, expected, mresults, msummary, oracle, undisturbed=True):
                ok &= bool(passed)
                log(f"  [{'通过' if passed else '失败'}] {name}：{detail}")
    return ok


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--setup-only", action="store_true", help="get the phones ready and stop")
    p.add_argument("--tests", action="store_true", help="also run the test-suite inside Termux on every phone")
    p.add_argument("--media", action="store_true", help="also install ffmpeg on the phones and run pictures and video")
    p.add_argument("--size", type=int, default=40_000_000, help="primes below this number")
    p.add_argument("--chunks", type=int, default=160)
    p.add_argument("--subtasks", type=int, default=16)
    p.add_argument("--items", type=int, default=3000, help="made-up posts for the extraction")
    p.add_argument("--images", type=int, default=12)
    p.add_argument("--videos", type=int, default=6)
    p.add_argument("--kill-after", type=float, default=6.0, help="seconds into the extraction at which one worker is killed (0 = never)")
    p.add_argument("--slots", type=int, help="tasks at once per phone (default: what the worker picks for the phone)")
    p.add_argument("--sim-latency", type=float, default=0.2,
                   help="seconds the stand-in model takes per answer, in place of a real model's thinking time")
    p.add_argument("--lease-seconds", type=float, default=15, help="a silent worker loses its task after this long")
    p.add_argument("--probe", action="store_true", help="show what Termux can read about battery and heat on each phone")
    p.add_argument("--sweep", type=lambda v: [int(x) for x in v.split(",") if x], default=[],
                   help="also time the CPU job with these numbers of tasks at once per phone, e.g. 4,6,8")
    p.add_argument("--soak", type=float, default=0, help="also keep the phones busy for this many minutes")
    p.add_argument("--soak-slots", type=lambda v: [int(x) for x in v.split(",") if x], default=[],
                   help="do the long run once for each of these numbers of tasks at once per phone, e.g. 8,4")
    p.add_argument("--max-temp", type=float, default=43.0,
                   help="battery deg C (as Android reports it) at which a phone is rested; 4 above it the long runs stop")
    p.add_argument("--baseline", type=lambda v: [int(x) for x in v.split(",") if x], default=[],
                   help="also do the CPU job with no framework (N plain processes per phone) and compare, e.g. 4,8")
    p.add_argument("--try", dest="frameworks", type=lambda v: [x for x in v.split(",") if x], default=[],
                   help="also try to install these in Termux and do the same job on them: dask,celery,ray")
    p.add_argument("--try-dask", action="store_true", help="the same as --try dask")
    p.add_argument("--no-workloads", action="store_true", help="skip the standard workloads; only the extra runs asked for")
    p.add_argument("--out", default="phone_workers_out")
    a = p.parse_args()
    a.frameworks = [f for f in (["dask"] if a.try_dask else []) + a.frameworks if f in FRAMEWORKS]

    serials = ui.devices()
    if not serials:
        sys.exit("adb 看不到已授权的手机。插上 USB，打开“USB 调试”，并在手机上点“允许”。")
    phones = [Phone(s, f"phone{i:02d}") for i, s in enumerate(serials)]
    for ph in phones:
        b = ph.battery()
        print(f"{ph.name} = {ph.serial}：{ph.who}，Android {ph.android}，{ph.abi}，电量 {b['level']}%，电池 {b['temp']}°C")

    print("\n== 准备手机：Termux、python、这个仓库的代码" + ("、ffmpeg" if a.media else ""))
    folder = tempfile.mkdtemp(prefix="droidhive-pack-")
    code, ready, failed = pack_code(folder), [], {}

    def prepare(ph):
        try:
            setup(ph, code, os.path.join(ROOT, ".phone-cache"), a.media, say_for(ph))
            ready.append(ph)
        except SetupError as e:
            failed[ph.name] = str(e)
        except Exception as e:                       # one phone's trouble must not stop the other
            failed[ph.name] = f"{type(e).__name__}: {e}"
    threads = [threading.Thread(target=prepare, args=(ph,)) for ph in phones]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    shutil.rmtree(folder, ignore_errors=True)
    ready.sort(key=lambda ph: ph.name)
    for name, why in sorted(failed.items()):
        print(f"  [{name}] 没有准备好：{why}")
    print(f"准备好的手机：{[ph.name + ' ' + ph.model for ph in ready] or '没有'}")
    if not ready:
        print("RESULT: NO PHONE READY")
        sys.exit(2)
    if a.setup_only:
        print("RESULT:", "phones ready" if not failed else "SOME PHONES NOT READY")
        sys.exit(0 if not failed else 1)

    ok = not failed
    if a.probe:
        print("\n== 不装 Termux:API 时，手机自己能读到什么")
        for ph in ready:
            probe(ph, say_for(ph))
    if a.tests:
        print("\n== 在每台手机的 Termux 里跑测试（同时进行，要几分钟到十几分钟）")
        passed = {}
        threads = [threading.Thread(target=lambda ph=ph: passed.__setitem__(ph.name, run_tests(ph, say_for(ph)))) for ph in ready]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok &= all(passed.values())

    os.makedirs(a.out, exist_ok=True)
    meter = Thermometer(ready, limit=a.max_temp)
    meter.start()
    t0, tally = time.time(), {}
    try:
        if not a.no_workloads:
            with PhoneCluster(ready, slots=a.slots, lease=a.lease_seconds, sim_latency=a.sim_latency, meter=meter) as c:
                caps = {w["name"]: f"{w['info'].get('slots', '?')} 个槽位，{'/'.join(w['info'].get('caps', []))}" for w in c.client.workers()}
                print(f"\n集群：协调器在这台电脑上（只听 127.0.0.1:{c.port}），工人在手机的 Termux 里：{json.dumps(caps, ensure_ascii=False)}")
                ok &= workloads(c, a, a.out)
                tally = c.tally()
    except SetupError as e:
        print(f"集群没有跑起来：{e}")
        print("RESULT: FAILED")
        sys.exit(1)
    finally:
        meter.read()

    here = here_seconds(a.size, a.chunks)
    if not a.no_workloads:
        print(f"\n== 每台手机做了多少（总用时 {time.time() - t0:.0f} 秒）")
    for ph in ready if not a.no_workloads else []:
        mine = tally.get(ph.name, {})
        n, t = mine.get("python", (0, 0.0))
        per = t / n if n else None
        first, last = meter.first[ph.name], meter.last[ph.name]
        print(f"  {ph.name} {ph.who}：完成任务 {sum(v[0] for v in mine.values())} 个"
              f"（{'，'.join(f'{k} {v[0]}' for k, v in sorted(mine.items())) or '无'}）")
        if per:
            print(f"    质数的一块计算：这台手机平均 {per:.2f} 秒（几个槽位同时在算），这台电脑单独算 {here:.2f} 秒，手机慢 {per / here:.1f} 倍")
        print(f"    电池温度 {first['temp']}°C → {last['temp']}°C，最高 {meter.hottest[ph.name]}°C；电量 {first['level']}% → {last['level']}%")
    best = a.slots
    try:
        if a.sweep:
            fine, best = sweep(ready, a, meter)
            ok &= fine
        for slots in (a.soak_slots or [best]) if a.soak else []:
            ok &= soak(ready, a, slots, meter)
        alone = {}
        if a.baseline:
            fine, alone = compare(ready, a, meter)
            ok &= fine
        for name in dict.fromkeys(a.frameworks):
            ok &= try_framework(name, ready, a, alone, meter)
    except SetupError as e:
        print(f"集群没有跑起来：{e}")
        ok = False
    meter.done.set()
    if a.sweep or a.soak or a.baseline or a.frameworks:
        print("\n== 全程的电池温度和电量（安卓自己报的）")
        for ph in ready:
            first, last = meter.first[ph.name], meter.last[ph.name]
            print(f"  {ph.name} {ph.who}：{first['temp']}°C → {last['temp']}°C，最高 {meter.hottest[ph.name]}°C；电量 {first['level']}% → {last['level']}%")
    print("\nRESULT:", "the phones did the work, and every result checks out" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
