"""bench/phone_workers.py against two pretend phones.

The pretend adb runs what would run inside Termux on this machine instead, each "phone" with
its own home folder. What is checked here is the script's own logic: getting phones ready,
starting a worker on each through `adb reverse`, the workloads and their checks, a worker
killed half-way, and a phone that cannot be entered. What Android itself does is checked by
the emulator job in CI and on real phones."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAKE_ADB = r'''#!{python}
import json, os, shutil, subprocess, sys
ROOT = {root!r}
state = json.load(open(os.path.join(ROOT, "state.json")))
argv = sys.argv[1:]
if argv[:1] == ["devices"]:
    print("List of devices attached")
    for serial in state["phones"]:
        print(serial + "\tdevice")
    sys.exit(0)
assert argv[0] == "-s", argv
serial, argv = argv[1], argv[2:]
me = state["phones"][serial]
home = os.path.join(ROOT, serial, "home")
os.makedirs(home, exist_ok=True)
if argv[0] in ("reverse", "install"):
    print("Success")
    sys.exit(0)
if argv[0] == "push":
    os.makedirs(os.path.join(ROOT, serial, "tmp"), exist_ok=True)
    shutil.copy(argv[1], os.path.join(ROOT, serial, "tmp", os.path.basename(argv[2])))
    sys.exit(0)
assert argv[0] == "shell", argv
command = argv[1]
if command.startswith("getprop "):
    print(me["props"].get(command.split()[1], ""))
elif command == "dumpsys battery":
    print("  AC powered: false\n  USB powered: true\n  level: 81\n  temperature: %d" % me.get("temp", 312))
elif command.startswith("pm list packages"):
    print("package:com.termux")
elif command.startswith(("chmod ", "am start")):
    pass
elif command.startswith("run-as com.termux "):
    if not me.get("debuggable", True):
        print("run-as: package not debuggable: com.termux")
        sys.exit(1)
    rest = command[len("run-as com.termux "):]
    if rest.startswith("test "):                       # Android 10 has no such program
        print("run-as: exec failed for test: No such file or directory")
        sys.exit(1)
    if rest == "id" or rest.startswith("ls files/usr/bin/bash"):
        sys.exit(0)
    inner = rest[rest.index("-lc '") + 5:-1].replace("/data/local/tmp", os.path.join(ROOT, serial, "tmp"))
    sys.exit(subprocess.run(["bash", "-c", inner], env=dict(os.environ, HOME=home)).returncode)
else:
    sys.stderr.write("fake adb: " + command + "\n")
    sys.exit(1)
'''


class TestPhoneWorkers(unittest.TestCase):
    def run_script(self, phones, *flags):
        with tempfile.TemporaryDirectory(prefix="dh-fake-phones-") as root:
            with open(os.path.join(root, "state.json"), "w") as f:
                json.dump({"phones": phones}, f)
            adb = os.path.join(root, "adb")
            with open(adb, "w") as f:
                f.write(FAKE_ADB.format(python=sys.executable, root=root))
            os.chmod(adb, os.stat(adb).st_mode | stat.S_IXUSR)
            env = dict(os.environ, PATH=root + os.pathsep + os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"],
                       PYTHONWARNINGS="ignore", PYTHONIOENCODING="utf-8")
            p = subprocess.run([sys.executable, os.path.join(ROOT, "bench", "phone_workers.py"), "--out", os.path.join(root, "out"),
                                *flags], cwd=root, env=env, capture_output=True, text=True, timeout=600)
            return p.returncode, p.stdout + p.stderr

    def test_two_phones_do_the_work_and_one_worker_is_killed_half_way(self):
        props = {"ro.product.brand": "Redmi", "ro.product.model": "K30", "ro.build.version.release": "10",
                 "ro.product.cpu.abi": "arm64-v8a"}
        rc, out = self.run_script({"aaa": {"props": props}, "bbb": {"props": dict(props, **{"ro.product.model": "BRC-AN00"})}},
                                  "--size", "400000", "--chunks", "16", "--subtasks", "4", "--items", "600",
                                  "--sim-latency", "0.02", "--kill-after", "1.5", "--lease-seconds", "4",
                                  "--probe", "--sweep", "1,2", "--soak", "0.05")
        self.assertEqual(rc, 0, out)
        self.assertIn("RESULT: the phones did the work, and every result checks out", out)
        self.assertIn("杀掉了 phone00 上的工人", out)
        self.assertIn("杀工人 1 次", out)
        self.assertNotIn("[失败]", out)
        self.assertIn("phone01 Redmi BRC-AN00：完成任务", out)
        self.assertIn("电池温度 31.2°C", out)
        self.assertIn("[通过] 休息中的 phone01 在这一轮里接了 0 个任务", out)
        self.assertIn("每台 2 个槽位", out)                                         # the same job at each setting
        self.assertIn("最快的是每台", out)
        self.assertIn("第 1 轮", out)                                               # and kept busy for a while
        self.assertIn("power_supply:", out)

    def test_the_same_job_without_a_framework_and_on_dask_is_put_next_to_it(self):
        props = {"ro.product.brand": "Redmi", "ro.product.model": "K30", "ro.build.version.release": "10"}
        import shutil
        there = []                                     # only what is already here: a test installs nothing
        for name, module in (("dask", "distributed"), ("celery", "celery"), ("ray", "ray")):
            try:
                __import__(module)
                if name != "celery" or shutil.which("redis-server"):
                    there.append(name)
            except ImportError:
                pass
        dask = ["--try", ",".join(there)] if there else []
        rc, out = self.run_script({"aaa": {"props": props}, "bbb": {"props": props}}, "--no-workloads", "--size", "400000",
                                  "--chunks", "16", "--baseline", "2", *dask)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("内容提取", out)                                            # the standard workloads were skipped
        self.assertIn("phone00 Redmi K30，不用框架，2 个进程，独自算完全部", out)
        self.assertIn("phone01 Redmi K30，DroidHive（协调器在电脑上），2 个槽位，独自算完全部", out)
        self.assertIn("比不用框架", out)
        self.assertIn("DroidHive，2 台一起，每台 2 个槽位", out)
        self.assertIn("合起来最快是", out)
        if "dask" in there:
            self.assertIn("调度器和 2 个单线程工人都在这台手机上", out)
        if "celery" in there:
            self.assertIn("Redis 和一个 2 进程的工人都在这台手机上", out)
        if "ray" in there:
            self.assertIn("2 个 CPU 的本机集群", out)
        for name in there:
            self.assertNotIn(f"{name}，2 个进程：没有跑成", out.lower())

    def test_a_warm_phone_is_rested_and_the_other_carries_on(self):
        props = {"ro.product.brand": "Redmi", "ro.product.model": "K30", "ro.build.version.release": "10"}
        rc, out = self.run_script({"aaa": {"props": props, "temp": 441}, "bbb": {"props": props, "temp": 300}},
                                  "--size", "200000", "--chunks", "8", "--subtasks", "2", "--items", "600",
                                  "--sim-latency", "0", "--kill-after", "0", "--soak", "0.08", "--soak-slots", "2,1",
                                  "--max-temp", "43")
        self.assertEqual(rc, 0, out)
        self.assertIn("phone00 电池 44.1°C，到了上限 43.0°C：让它休息", out)
        self.assertNotIn("phone01 电池 30.0°C，到了上限", out)
        self.assertNotIn("四度以上", out)                                            # warm, not dangerous: the run goes on
        self.assertIn("第 3 轮", out)
        self.assertIn("每台 2 个槽位：全程平均每分钟", out)                           # once for each setting asked for
        self.assertIn("每台 1 个槽位：全程平均每分钟", out)

    def test_a_hot_phone_stops_the_long_runs(self):
        props = {"ro.product.brand": "Redmi", "ro.product.model": "K30", "ro.build.version.release": "10"}
        rc, out = self.run_script({"aaa": {"props": props}}, "--size", "200000", "--chunks", "8", "--subtasks", "2",
                                  "--items", "600", "--sim-latency", "0", "--kill-after", "0", "--sweep", "1,2",
                                  "--soak", "5", "--max-temp", "27")                # the pretend battery is at 31.2
        self.assertEqual(rc, 0, out)
        self.assertIn("后面的档位不再试", out)
        self.assertNotIn("每台 1 个槽位：", out)
        self.assertIn("第 1 轮", out)
        self.assertNotIn("第 2 轮", out)
        self.assertIn("停下：电池温度超过上限 27.0°C 四度以上", out)

    def test_a_phone_that_cannot_be_entered_is_named_and_the_run_fails(self):
        props = {"ro.product.brand": "HONOR", "ro.product.model": "X", "ro.build.version.release": "14"}
        rc, out = self.run_script({"aaa": {"props": props, "debuggable": False}}, "--setup-only")
        self.assertEqual(rc, 2, out)
        self.assertIn("进不了这台手机上的 Termux", out)
        self.assertIn("RESULT: NO PHONE READY", out)


if __name__ == "__main__":
    unittest.main()
