"""The Android-specific paths: device probing through Termux's commands, resting
when hot or flat, wrong clocks, bad links. Nothing here needs a phone."""
import json
import os
import tempfile
import time
import unittest

from droidhive import device
from droidhive.androidsim import BATTERY, GETPROP, AndroidSimCluster, FlakyLink
from droidhive.coordinator import serve
from droidhive.hive import Hive
from droidhive.protocol import HiveError, Http
from droidhive.simcluster import MAP_CODE, REDUCE_CODE, count_primes


class FakeTermux:
    """Puts stand-ins for `getprop` and `termux-battery-status` on PATH."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp()
        for name, body in (("getprop", GETPROP), ("termux-battery-status", BATTERY)):
            path = os.path.join(self.dir, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        self.old = dict(os.environ)
        os.environ.update(PATH=self.dir + os.pathsep + os.environ["PATH"], DH_FAKE_DIR=self.dir,
                          DH_FAKE_MODEL="Redmi Note 8", DH_FAKE_BRAND="Xiaomi", DH_FAKE_ANDROID="11")
        self.battery(80, 30.0, False)
        return self

    def battery(self, pct, temp, plugged):
        with open(os.path.join(self.dir, "battery.json"), "w") as f:   # the real tool's output shape
            json.dump({"health": "GOOD", "percentage": pct, "temperature": temp, "current": -350000,
                       "plugged": "PLUGGED_AC" if plugged else "UNPLUGGED",
                       "status": "CHARGING" if plugged else "DISCHARGING"}, f)

    def __exit__(self, *a):
        os.environ.clear()
        os.environ.update(self.old)


class TestDevice(unittest.TestCase):
    def test_probe_reads_model_and_android_version(self):
        with FakeTermux():
            info = device.probe_static()
        self.assertEqual((info["model"], info["android"]), ("Xiaomi Redmi Note 8", "11"))
        self.assertGreater(info["cores"], 0)
        self.assertGreater(info["perf"], 0)

    def test_hot_phone_rests_until_it_has_cooled_three_degrees(self):
        with FakeTermux() as t:
            probe = device.HealthProbe(max_temp=43.0, min_battery=15, cache_seconds=0)
            seen = []
            for temp in (35.0, 42.9, 43.0, 44.0, 41.0, 40.1, 39.9, 42.0):
                t.battery(80, temp, True)
                seen.append(probe.read()["throttled"])
        self.assertEqual(seen, [None, None, "hot", "hot", "hot", "hot", None, None])

    def test_flat_unplugged_phone_rests_until_charged_or_plugged(self):
        with FakeTermux() as t:
            probe = device.HealthProbe(max_temp=43.0, min_battery=15, cache_seconds=0)
            seen = []
            for pct, plugged in ((40, False), (15, False), (18, False), (21, False), (10, False), (10, True)):
                t.battery(pct, 30.0, plugged)
                h = probe.read()
                seen.append(h["throttled"])
        self.assertEqual(seen, [None, "battery", "battery", None, "battery", None])
        self.assertEqual((h["battery"], h["plugged"], h["temp"], h["battery_source"]),
                         (10, True, 30.0, "termux-api"))

    def test_reading_matches_what_a_real_termux_api_printed(self):
        # Captured verbatim from termux-battery-status on Android 11 (emulator, battery forced to 9%).
        real = json.loads("""{"present": true, "technology": "Li-ion", "health": "GOOD",
            "plugged": "UNPLUGGED", "status": "CHARGING", "temperature": 25.0, "voltage": 5000,
            "current": 900000, "current_average": 900000, "percentage": 100, "level": 9,
            "scale": 100, "charge_counter": 10000}""")
        self.assertEqual(device.battery_percent(real), 9)                 # what Android reports to apps
        self.assertEqual(device.battery_percent({"percentage": 57}), 57)  # older Termux:API: no level
        self.assertEqual(device.battery_percent({"level": 180, "scale": 200}), 90)
        for junk in ({}, {"percentage": -2147483648}, {"level": -1, "scale": 100, "percentage": 250}):
            self.assertIsNone(device.battery_percent(junk))
        with FakeTermux() as t:
            with open(os.path.join(t.dir, "battery.json"), "w") as f:
                json.dump(real, f)
            h = device.HealthProbe(cache_seconds=0).read()
        self.assertEqual((h["battery"], h["plugged"], h["temp"], h["throttled"]), (9, False, 25.0, "battery"))

    def test_cpu_temperature_ignores_zones_that_are_not_temperatures(self):
        """The zones a real Redmi K30 showed: `soc` and two limit-setting zones are not sensors."""
        def zones(spec):
            root = tempfile.mkdtemp(prefix="dh-thermal-")
            for i, (kind, value) in enumerate(spec):
                os.makedirs(os.path.join(root, f"thermal_zone{i}"))
                if kind is not None:
                    open(os.path.join(root, f"thermal_zone{i}", "type"), "w").write(kind + "\n")
                open(os.path.join(root, f"thermal_zone{i}", "temp"), "w").write(str(value) + "\n")
            return root
        redmi = zones([("soc", 274000), ("lmh-dcvs-01", 75000), ("lmh-dcvs-00", 75000), ("cpu-1-0-lowf", 48800),
                       ("cpu-1-0-step", 48500), ("cpu-0-5-step", 44300), ("battery", 31000), ("xo-therm-adc", 35000)])
        self.assertEqual(device._cpu_temp(redmi), 48.8)
        self.assertEqual(device._cpu_temp(zones([(None, 41000), (None, 39)])), 41.0)      # nameless zones: by value
        self.assertEqual(device._cpu_temp(zones([("mtktscpu", 52000), ("mtktsbattery", 33000)])), 52.0)
        self.assertIsNone(device._cpu_temp(zones([("soc", 274000), ("lmh-dcvs-00", 75000)])))
        self.assertIsNone(device._cpu_temp(zones([])))

    def test_no_termux_tools_means_no_readings_and_no_throttling(self):
        old = os.environ["PATH"]
        os.environ["PATH"] = tempfile.mkdtemp()         # a laptop: nothing to ask
        try:
            pct, plugged, temp, source = device._battery()
        finally:
            os.environ["PATH"] = old
        if pct is None:                                  # (a laptop with a battery reports via sysfs)
            self.assertIsNone(device.HealthProbe()._throttle({"battery": None, "temp": None}))


class TestLinkAndClock(unittest.TestCase):
    def setUp(self):
        self.hive = Hive()
        self.srv = serve(self.hive, "127.0.0.1", 0, "tok", block=False)
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.environ.pop("DROIDHIVE_CLOCK_SKEW", None)

    def test_phone_with_wrong_clock_resyncs_itself(self):
        os.environ["DROIDHIVE_CLOCK_SKEW"] = "-2400"     # 40 minutes behind
        c = Http(f"http://127.0.0.1:{self.port}", "tok")
        self.assertIn("tasks", c.post("/stats"))
        self.assertAlmostEqual(c.clock_offset, 2400, delta=5)
        self.assertIn("tasks", c.post("/stats"))         # and stays in sync afterwards

    def test_wrong_token_is_not_told_the_time(self):
        os.environ["DROIDHIVE_CLOCK_SKEW"] = "-2400"
        with self.assertRaises(HiveError) as e:
            Http(f"http://127.0.0.1:{self.port}", "wrong").post("/stats")
        self.assertEqual((e.exception.code, e.exception.extra.get("server_time")), ("unauthorized", None))

    def test_forged_clock_correction_is_rejected(self):
        c = Http(f"http://127.0.0.1:{self.port}", "tok")

        def forged(path, body, ts, timeout):             # a man in the middle lying about the time
            raise HiveError("clock_skew", "", {"server_time": int(time.time()) + 10 ** 6, "proof": "00" * 32})
        c._send = forged
        with self.assertRaises(HiveError) as e:
            c.post("/stats")
        self.assertEqual((e.exception.code, c.clock_offset), ("unauthorized", 0.0))

    def test_resting_phone_is_not_given_work(self):
        self.hive.register("w", {"kinds": ["echo"]})
        self.hive.submit_job("j", [{"key": "a", "kind": "echo"}, {"key": "b", "kind": "echo"}])
        self.assertEqual(self.hive.lease("w", {"throttled": "hot", "temp": 44}, 1), [])
        (t,) = self.hive.lease("w", {"throttled": None, "temp": 39}, 1)
        r = self.hive.complete("w", t["id"], "ok", result=1, want=1, health={"throttled": "battery"})
        self.assertEqual(r["tasks"], [])                 # no next task piggybacked either

    def test_a_phone_can_be_told_to_rest_by_whoever_sees_what_it_cannot(self):
        """A phone without Termux:API reads neither battery nor heat; the computer it is plugged into can."""
        self.hive.register("w", {"kinds": ["echo"], "name": "phone00"})
        self.hive.submit_job("j", [{"key": "a", "kind": "echo"}, {"key": "b", "kind": "echo"}])
        self.hive.rest("phone00", "battery 44.0 C, read over adb")
        self.assertEqual(self.hive.lease("w", {"throttled": None}, 1), [])
        self.assertEqual(self.hive.workers()[0]["held"], "battery 44.0 C, read over adb")
        self.hive.rest("phone00", None)
        (t,) = self.hive.lease("w", {"throttled": None}, 1)
        self.hive.rest("phone00", "hot again")
        r = self.hive.complete("w", t["id"], "ok", result=1, want=1, health={"throttled": None})
        self.assertEqual(r["tasks"], [])                 # what it was doing is accepted; nothing new is handed over
        self.assertEqual([e["type"] for e in self.hive.events(type_="rest")], ["rest", "rest"])

    def test_link_resets_and_hangs_then_recovers(self):
        link = FlakyLink(self.port, latency=(0.0, 0.01))
        c = Http(f"http://127.0.0.1:{link.port}", "tok", timeout=0.5)
        self.assertIn("tasks", c.post("/stats"))
        link.set("drop")
        with self.assertRaises(HiveError) as e:
            c.post("/stats")
        self.assertEqual(e.exception.code, "network")
        link.set("hang")
        t0 = time.time()
        with self.assertRaises(HiveError):
            c.post("/stats")
        self.assertGreater(time.time() - t0, 0.4)        # it had to time out
        link.set("up")
        self.assertIn("tasks", c.post("/stats"))
        link.close()


class TestAndroidCluster(unittest.TestCase):
    def test_work_survives_heat_bad_wifi_doze_kills_and_a_wrong_clock(self):
        with AndroidSimCluster(seed=3, slots=2, sim_latency=0.05) as c:
            size, n = 1_200_000, 48
            ranges = [{"lo": i * size // n, "hi": (i + 1) * size // n} for i in range(n)]
            j1 = c.client.map_reduce("primes", ranges, MAP_CODE, REDUCE_CODE)
            subs = [{"prompt": f"compute {i}", "sim": {"answer": str(i * i), "exact": True, "steps": 3,
                                                       "exprs": [f"{i}*{i}", f"{i}*{i}+0", f"{i}*{i}-0"]}}
                    for i in range(1, 25)]
            harness = {"agent": {"tools": ["calc", "delegate"]}, "system_prompt": "x"}
            j2 = c.client.agent("sum of squares", harness=harness, llm="sim",
                                extra={"sim": {"answer": "4900", "subtasks": subs, "exact": True}})
            j3 = c.client.submit("burst", [{"key": f"e{i}", "kind": "sleep", "payload": {"seconds": 0.15}}
                                           for i in range(700)])
            r1, r2, r3 = (c.client.wait(j, timeout=400) for j in (j1, j2, j3))
            phones = {p["phone"]: p for p in c.report()}
        self.assertEqual(r1["outputs"]["reduce"]["primes"], count_primes(size))
        self.assertEqual(r2["outputs"]["root"]["answer"], "4900")
        self.assertEqual(r3["counts"], {"done": 700})
        self.assertEqual(phones["Xiaomi Redmi Note 8"]["android"], "11")       # read through getprop
        self.assertGreater(phones["Xiaomi Redmi Note 8"]["rests"], 0)          # it overheated and rested
        self.assertGreater(phones["OPPO A5"]["done"], 0)                        # the wrong clock was corrected
        self.assertEqual(sum(p["leased_while_unfit"] for p in phones.values()), 0)
        self.assertGreater(sum(p["blackouts"] + p["freezes"] + p["kills"] for p in phones.values()), 0)


class TestScripts(unittest.TestCase):
    def test_no_variable_runs_into_chinese_punctuation(self):
        """The bash that ships with macOS takes the first byte of a Chinese character that
        directly follows $NAME as part of the name: the variable comes out empty and the
        line is garbled. ${NAME} is safe."""
        import glob
        import re
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
        bad = []
        for path in sorted(glob.glob(os.path.join(root, "*"))):
            with open(path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if re.search(r"\$[A-Za-z_][A-Za-z_0-9]*[^\x00-\x7f]", line):
                        bad.append(f"{os.path.basename(path)}:{n}: {line.strip()}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
