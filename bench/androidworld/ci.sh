#!/bin/bash
# Runs inside the GitHub Actions emulator step (see .github/workflows/androidworld.yml):
# the emulator is up, android_world is installed. What to run comes from the environment.
set -u
TASKS="${DH_AW_TASKS:-smoke}"
OUT="${DH_AW_OUT:-androidworld_out}"
adb devices
adb shell getprop ro.build.version.release
if [ "$TASKS" = "smoke" ]; then
  # no model: one task with fixed steps, two where the agent says "done" at once (they must be scored as failed)
  python bench/androidworld/run.py --setup --model none --tasks SystemBluetoothTurnOn,ContactsAddContact,ClockStopWatchRunning \
    --out "$OUT" || exit 1
  python - "$OUT/results-0.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
rows = {x["task"]: x for x in r["rows"]}
print(json.dumps(r["summary"], ensure_ascii=False))
assert len(rows) == 3, "three tasks were asked for"
assert not any(x["error"] for x in rows.values()), "the harness could not run a task"
assert not rows["ContactsAddContact"]["success"] and not rows["ClockStopWatchRunning"]["success"], \
    "an agent that did nothing was scored a success"
print("fixed steps for SystemBluetoothTurnOn:", "PASSED the benchmark's check" if rows["SystemBluetoothTurnOn"]["success"] else "did not pass (see the steps above)")
print("SMOKE OK: tasks are set up, acted on through adb, and checked")
PY
  exit $?
fi
[ "$TASKS" = "pilot" ] && TASKS="every:8"
python bench/androidworld/run.py --setup --tasks "$TASKS" --shard "${DH_AW_SHARD:-0}" --shards "${DH_AW_SHARDS:-1}" \
  --budget-tokens "${DH_AW_BUDGET:-0}" --out "$OUT"
