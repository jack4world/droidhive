#!/bin/sh
# Runs on a CI machine with a booted Android emulator reachable through adb.
# Installs the real Termux app, then runs DroidHive inside it: what the
# framework can see on real Android, the test-suite, and a small cluster
# (coordinator and three workers) all on the emulated phone.
set -eu

T_HOME=/data/data/com.termux/files/home
T_PREFIX=/data/data/com.termux/files/usr

latest_apk() {   # $1 = repository, $2 = suffix the asset name must end with
  # Unsigned calls to the GitHub API share a small hourly allowance per address and get
  # a 403 when a busy runner has used it up, so sign the call when a token is at hand.
  auth="X-Anonymous: 1"
  [ -n "${GITHUB_TOKEN:-}" ] && auth="Authorization: Bearer $GITHUB_TOKEN"
  for try in 1 2 3 4; do
    url=$(curl -fsSL -H "$auth" "https://api.github.com/repos/$1/releases/latest" | python3 -c "
import json, sys
print(next((a['browser_download_url'] for a in json.load(sys.stdin)['assets'] if a['name'].endswith('$2')), ''))" 2>/dev/null) || url=""
    [ -n "$url" ] && { echo "$url"; return 0; }
    sleep 20
  done
  return 1
}

# ---- Operating the screen, driven through adb from this machine (the way a phone plugged
# ---- into a computer is driven): Android's own Settings app, no model involved.
echo "== operating the screen: read Settings, tap an entry, come back; then the same as a cluster task"
adb shell settings put system screen_off_timeout 1800000
ui_check() { python3 -m droidhive ui check --app com.android.settings --tap Battery; }
ui_check || { sleep 10; adb shell input keyevent 3; ui_check; } || {
  adb exec-out screencap -p > /tmp/termux-screen.png || true
  echo "FAILED: the screen could not be operated; what the agent saw:"; python3 -m droidhive ui screen || true; exit 1; }
python3 bench/ui_emulator.py || { adb exec-out screencap -p > /tmp/termux-screen.png || true; exit 1; }
adb shell input keyevent 3

# The GitHub release of Termux is a debug build, which is what lets `run-as` enter it.
curl -fsSL -o /tmp/termux.apk "$(latest_apk termux/termux-app github-debug_x86_64.apk)"
adb install -g /tmp/termux.apk
adb shell am start -n com.termux/.app.TermuxActivity        # first launch unpacks the bootstrap

i=0
until adb shell "run-as com.termux test -x files/usr/bin/bash" 2>/dev/null; do
  i=$((i + 1)); [ "$i" -gt 60 ] && { echo "Termux bootstrap did not appear"; exit 1; }
  sleep 5
done

# Run a command inside Termux with Termux's own environment. Commands must not contain single quotes.
termux() {
  adb wait-for-device
  adb shell "run-as com.termux $T_PREFIX/bin/env -i HOME=$T_HOME PREFIX=$T_PREFIX TMPDIR=$T_PREFIX/tmp \
    PATH=$T_PREFIX/bin LD_PRELOAD=$T_PREFIX/lib/libtermux-exec.so LANG=en_US.UTF-8 \
    $T_PREFIX/bin/bash -lc '$1'"
}

# `pkg` picks a mirror at random and some are caught mid-sync; pin the main one and retry.
termux "echo deb https://packages-cf.termux.dev/apt/termux-main stable main > $T_PREFIX/etc/apt/sources.list"
install() {
  # `yes` and the two dpkg options: an upgrade must never stop to ask about a config file
  termux "apt-get update && yes | DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade && yes | apt-get install -y $1"
}
install python || { sleep 30; install python; } || { sleep 90; install python; }

tar czf /tmp/dh.tgz droidhive tests bench scripts examples
adb push /tmp/dh.tgz /data/local/tmp/dh.tgz
adb shell chmod 644 /data/local/tmp/dh.tgz
termux "mkdir -p ~/dh && tar xzf /data/local/tmp/dh.tgz -C ~/dh"

echo "== what DroidHive sees on real Android"
termux "cd ~/dh && python -m droidhive doctor"

echo "== tests"
termux "cd ~/dh && python -m unittest tests.test_hive tests.test_agent tests.test_evolve tests.test_android tests.test_extract tests.test_llm tests.test_ui"

echo "== a small cluster on the phone itself, with workers being killed"
termux "cd ~/dh && python -m droidhive sim --workers 3 --size 300000 --chunks 12 --subtasks 6"

echo "== the extraction pipeline on the phone itself"
termux "cd ~/dh && python -m droidhive extract demo --items 600 --out ~/extract_demo"

echo "== pictures and video on the phone itself: ffmpeg from Termux, the tests, then the end-to-end check"
install ffmpeg || { sleep 30; install ffmpeg; } || { sleep 90; install ffmpeg; }
termux "cd ~/dh && python -m droidhive doctor | grep ffmpeg"
termux "cd ~/dh && DROIDHIVE_REQUIRE_MEDIA=1 python -m unittest tests.test_media"
termux "cd ~/dh && python -m droidhive extract demo --media --chaos 0.3 --out ~/extract_media_demo"

# ---- The phone as a worker of a cluster whose coordinator is on this machine: what
# ---- scripts/phone-workers.command does with real phones on a desk. Termux, python and ffmpeg
# ---- are already there, so the script only copies the code and starts the worker.
echo "== the phone as a worker: coordinator on this machine, reached through adb reverse"
python3 bench/phone_workers.py --media --size 2000000 --chunks 24 --subtasks 6 --items 400 --sim-latency 0.05 \
  --kill-after 4 --images 4 --videos 2 --out /tmp/phone_workers_out || {
  echo "FAILED: the phone did not work as a cluster worker"; cat phone-workers-phone00.log 2>/dev/null | tail -40; exit 1; }

# ---- Battery and temperature need the Termux:API app, and Termux:API only answers in the
# ---- app's own context, so this part is typed into the real terminal.
echo "== in the app's own context: battery through Termux:API, then the cluster again"
API_URL=$(latest_apk termux/termux-api .apk) || API_URL=""
if [ -z "$API_URL" ] || ! curl -fsSL -o /tmp/termux-api.apk "$API_URL" || ! adb install -g /tmp/termux-api.apk; then
  echo "Termux:API app could not be installed; skipping the app-context part"
  exit 0
fi
install termux-api || { sleep 30; install termux-api; }
adb shell dumpsys battery unplug
adb shell dumpsys battery set level 9
adb shell am start -n com.termux/.app.TermuxActivity
sleep 8
adb shell input text "sh%s$T_HOME/dh/scripts/ci-in-termux.sh"
adb shell input keyevent 66
wait_for() {   # $1 = marker file in Termux's home, $2 = tries (5 s apart)
  i=0
  until adb shell "run-as com.termux test -f files/home/$1" 2>/dev/null; do
    i=$((i + 1)); [ "$i" -gt "$2" ] && return 1
    sleep 5
  done
}
wait_for dh-app.stage1 30 || echo "the battery stage did not finish in time"
adb shell dumpsys battery reset                       # back to full and on power
adb shell "run-as com.termux touch files/home/dh-app.go"
wait_for dh-app.done 60 || echo "the cluster stage did not finish in time"
adb exec-out screencap -p > /tmp/termux-screen.png || true
adb shell "run-as com.termux cat files/home/dh-app.log" > /tmp/dh-app.log || { echo "the typed command did not run"; exit 1; }
cat /tmp/dh-app.log
grep -q "doctor exit code: 0" /tmp/dh-app.log || { echo "FAILED: the battery reading did not follow the phone (expected 9%)"; exit 1; }
grep -q "would rest now battery" /tmp/dh-app.log || { echo "FAILED: a flat, unplugged phone should say it would rest"; exit 1; }
grep -q "sim exit code: 0" /tmp/dh-app.log || { echo "FAILED: the cluster did not come back correct in the app context"; exit 1; }
echo "app context: battery reading and cluster both OK"
