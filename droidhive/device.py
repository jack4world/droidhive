"""What kind of phone is this, and is it healthy enough to take work right now?

Works inside Termux on Android and degrades gracefully everywhere else (on a
laptop every reading is simply None and nothing is ever throttled).
"""
import glob
import json
import os
import platform
import shutil
import subprocess
import time


def _run(argv, timeout=5):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def _meminfo():
    out = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                out[k] = int(v.split()[0]) // 1024  # MB
    except Exception:
        pass
    return out


def microbench(seconds=0.15):
    """Pure-Python loop speed, in millions of iterations per second."""
    n, t0 = 0, time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        x = 0
        for i in range(20000):
            x += i * i % 7
        n += 20000
    return round(n / (time.perf_counter() - t0) / 1e6, 3)


def _ram_mb():
    """Memory of this machine. /proc on Linux and Android; sysconf elsewhere (macOS)."""
    total = _meminfo().get("MemTotal", 0)
    if not total:
        try:
            total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
        except (ValueError, OSError, AttributeError):
            total = 0
    return total


def probe_static():
    mem = {"MemTotal": _ram_mb()}
    info = {"cores": os.cpu_count() or 1, "ram_mb": mem.get("MemTotal", 0),
            "arch": platform.machine(), "python": platform.python_version(),
            "perf": microbench(), "android": None, "model": platform.node()}
    if shutil.which("getprop"):
        info["android"] = _run(["getprop", "ro.build.version.release"]) or None
        model = " ".join(x for x in (_run(["getprop", "ro.product.manufacturer"]),
                                     _run(["getprop", "ro.product.model"])) if x)
        info["model"] = model or info["model"]
    return info


def battery_percent(d):
    """Charge level from termux-battery-status output. `level`/`scale` is what
    Android broadcasts to every app and is present on all devices; `percentage`
    comes from the fuel gauge and is missing or bogus on some older phones, so
    it is only the fallback."""
    level, scale = d.get("level"), d.get("scale")
    if isinstance(level, (int, float)) and isinstance(scale, (int, float)) and scale > 0 and level >= 0:
        return int(round(100.0 * level / scale))
    pct = d.get("percentage")
    return int(pct) if isinstance(pct, (int, float)) and 0 <= pct <= 100 else None


def _battery():
    """(percent, plugged, temp_c, source). Asks Termux:API first, then sysfs;
    source says which one answered ('termux-api', 'sysfs' or None)."""
    if shutil.which("termux-battery-status"):
        try:
            d = json.loads(_run(["termux-battery-status"], timeout=8) or "{}")
            pct = battery_percent(d)
            if pct is not None:
                plugged = str(d.get("plugged", "")).upper() not in ("", "UNPLUGGED")
                return pct, plugged, d.get("temperature"), "termux-api"
        except Exception:
            pass
    base = "/sys/class/power_supply/battery/"
    try:
        pct = int(open(base + "capacity").read())
        status = open(base + "status").read().strip().lower()
        try:
            temp = int(open(base + "temp").read()) / 10.0
        except Exception:
            temp = None
        return pct, status in ("charging", "full"), temp, "sysfs"
    except Exception:
        return None, None, None, None


def _cpu_temp(root="/sys/class/thermal"):
    """The hottest processor sensor, in deg C, or None when none can be read.
    A phone has dozens of "thermal zones" and many are not temperatures at all: on a Redmi K30
    the zone called `soc` reads 274000 and two limit-setting zones read a constant 75000, next
    to real processor sensors at 44 to 49 degrees. So when zones name themselves, only those
    that are processor sensors count; a zone without a name is taken on its value alone."""
    named, unnamed = [], []
    for p in glob.glob(os.path.join(root, "thermal_zone*", "temp")):
        try:
            v = int(open(p).read().strip())
            v = v / 1000.0 if v > 1000 else float(v)
        except Exception:
            continue
        if not 5 < v < 120:
            continue
        try:
            kind = open(os.path.join(os.path.dirname(p), "type")).read().strip().lower()
        except Exception:
            kind = ""
        if not kind:
            unnamed.append(v)
        elif kind.startswith(("cpu", "tsens", "mtktscpu", "soc-thermal", "soc_thermal", "apc", "big", "little")) \
                or "cpu" in kind and not kind.startswith(("lmh", "bcl")):
            named.append(v)
    pool = named or unnamed
    return max(pool) if pool else None


class HealthProbe:
    def __init__(self, max_temp=43.0, min_battery=15, cache_seconds=20):
        self.max_temp, self.min_battery, self.cache = max_temp, min_battery, cache_seconds
        self._at, self._last, self._resting = 0.0, {}, None

    def read(self):
        if time.time() - self._at < self.cache and self._last:
            return self._last
        pct, plugged, btemp, source = _battery()
        h = {"battery": pct, "plugged": plugged, "temp": btemp, "battery_source": source,
             "cpu_temp": _cpu_temp(),
             "mem_free_mb": _meminfo().get("MemAvailable")}
        try:
            h["load"] = round(os.getloadavg()[0], 2)
        except Exception:
            pass
        h["throttled"] = self._throttle(h)
        self._at, self._last = time.time(), h
        return h

    def _throttle(self, h):
        """Old batteries are the real hazard of a phone farm: back off early, and
        only come back after cooling a few degrees so we do not flap."""
        temp, pct = h.get("temp"), h.get("battery")
        margin = 3.0 if self._resting == "hot" else 0.0
        if temp is not None and temp >= self.max_temp - margin:
            self._resting = "hot"
        elif pct is not None and not h.get("plugged") and pct <= self.min_battery + (
                5 if self._resting == "battery" else 0):
            self._resting = "battery"
        else:
            self._resting = None
        return self._resting
