"""A `ui` task on a real Android system, sent through a real coordinator and worker.

    python bench/ui_emulator.py [adb-serial]

Needs one Android device or emulator reachable through adb (English system language).
No model: the steps are scripted. It opens the system Settings app, taps "Battery",
checks that the battery page came up, goes back, and returns what is on the screen.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive import ui
from droidhive.simcluster import SimCluster

found = ui.devices()
serial = sys.argv[1] if len(sys.argv) > 1 else (found[0] if found else None)
if not serial:
    sys.exit("adb sees no device")
SETTINGS = "com.android.settings"
# Texts that are there on Android 11 and on Android 14 alike; the list may open already scrolled.
script = [{"action": "tap", "find": "Battery", "scroll": True, "tries": 8},
          {"expect": "usage", "tries": 10},              # the battery page
          {"action": "back"},
          {"expect": "notifications", "tries": 10}]      # the list of settings again
with SimCluster(1, worker_args={0: ["--allow-ui", "--adb-serial", serial]}) as c:
    caps = [w["info"]["caps"] for w in c.client.workers()]
    job = c.client.wait(c.client.ui("open Settings, look at the Battery page, come back", [SETTINGS], start=SETTINGS,
                                    script=script, max_steps=40), timeout=300)
out = (job.get("outputs") or {}).get("ui") or {"status": job["state"], "steps": [], "result": job.get("errors")}
print("worker capabilities:", caps)
for s in out["steps"]:
    print(f"  {s['n']:>2}. [{s['app']}] {s['note']}")
print("status:", out["status"])
print("on the screen at the end:", str(out["result"])[:300].replace("\n", " / "))
ok = out["status"] == "done" and "notifications" in str(out["result"]).casefold()
print("RESULT:", "a ui task ran on this Android system through the cluster" if ok else "FAILED")
sys.exit(0 if ok else 1)
