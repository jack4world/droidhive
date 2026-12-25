#!/bin/sh
# Runs on a CI machine with a booted Android emulator reachable through adb.
# Installs the real Termux app, then runs DroidHive inside it: device probing
# against real Android, the test-suite, and a small cluster (coordinator and
# three workers) all on the emulated phone.
set -eu

T_HOME=/data/data/com.termux/files/home
T_PREFIX=/data/data/com.termux/files/usr

# The GitHub release of Termux is a debug build, which is what lets `run-as` enter it.
APK_URL=$(curl -fsSL https://api.github.com/repos/termux/termux-app/releases/latest | python3 -c "
import json, sys
print(next(a['browser_download_url'] for a in json.load(sys.stdin)['assets']
           if a['name'].endswith('github-debug_x86_64.apk')))")
curl -fsSL -o /tmp/termux.apk "$APK_URL"
adb install -g /tmp/termux.apk
adb shell am start -n com.termux/.app.TermuxActivity        # first launch unpacks the bootstrap

i=0
until adb shell "run-as com.termux test -x files/usr/bin/bash" 2>/dev/null; do
  i=$((i + 1)); [ "$i" -gt 60 ] && { echo "Termux bootstrap did not appear"; exit 1; }
  sleep 5
done

# Run a command inside Termux with Termux's own environment.
termux() {
  adb shell "run-as com.termux $T_PREFIX/bin/env -i HOME=$T_HOME PREFIX=$T_PREFIX TMPDIR=$T_PREFIX/tmp \
    PATH=$T_PREFIX/bin LD_PRELOAD=$T_PREFIX/lib/libtermux-exec.so LANG=en_US.UTF-8 \
    $T_PREFIX/bin/bash -lc '$1'"
}

termux "yes | pkg upgrade -y || true; pkg install -y python"

# Copy the repository in.
tar czf /tmp/dh.tgz droidhive tests bench scripts
adb push /tmp/dh.tgz /data/local/tmp/dh.tgz
adb shell chmod 644 /data/local/tmp/dh.tgz
termux "mkdir -p ~/dh && tar xzf /data/local/tmp/dh.tgz -C ~/dh"

echo "== what DroidHive sees on real Android"
termux "cd ~/dh && python -m droidhive doctor"

echo "== the emulator battery set to 9 percent and unplugged: the reading should follow"
adb shell dumpsys battery unplug
adb shell dumpsys battery set level 9
termux "cd ~/dh && python -m droidhive doctor --expect-battery 9"
adb shell dumpsys battery reset

echo "== the same with the Termux:API app (not fatal if it cannot be set up here)"
API_URL=$(curl -fsSL https://api.github.com/repos/termux/termux-api/releases/latest | python3 -c "
import json, sys
print(next((a['browser_download_url'] for a in json.load(sys.stdin)['assets'] if a['name'].endswith('.apk')), ''))") || API_URL=""
if [ -n "$API_URL" ] && curl -fsSL -o /tmp/termux-api.apk "$API_URL" && adb install -g /tmp/termux-api.apk; then
  termux "pkg install -y termux-api" || true
  termux "timeout 20 termux-battery-status" || echo "termux-battery-status did not answer"
  termux "cd ~/dh && python -m droidhive doctor" || true
else
  echo "Termux:API app could not be installed; skipped"
fi

echo "== tests"
termux "cd ~/dh && python -m unittest tests.test_hive tests.test_agent tests.test_evolve tests.test_android"

echo "== a small cluster on the phone itself, with workers being killed"
termux "cd ~/dh && python -m droidhive sim --workers 3 --size 300000 --chunks 12 --subtasks 6"
