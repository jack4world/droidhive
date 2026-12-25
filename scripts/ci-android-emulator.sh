#!/bin/sh
# Runs on a CI machine with a booted Android emulator reachable through adb.
# Installs the real Termux app, then runs DroidHive inside it: device probing
# against real Android, the test-suite, and a small cluster (coordinator and
# three workers) all on the emulated phone.
# NOTE: written without being run. The parts most likely to need adjusting are
# marked "(unverified)".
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

# Copy the repository in. (unverified: on some API levels the app cannot read /data/local/tmp)
tar czf /tmp/dh.tgz droidhive tests bench scripts
adb push /tmp/dh.tgz /data/local/tmp/dh.tgz
adb shell chmod 644 /data/local/tmp/dh.tgz
termux "mkdir -p ~/dh && tar xzf /data/local/tmp/dh.tgz -C ~/dh"

echo "== device probe on real Android"
termux "cd ~/dh && python -c 'from droidhive.device import probe_static, HealthProbe; print(probe_static()); print(HealthProbe().read())'"

echo "== the emulator's battery set to 9%, unplugged: the reading should follow"
adb shell dumpsys battery unplug
adb shell dumpsys battery set level 9
termux "cd ~/dh && python -c 'from droidhive.device import HealthProbe; h = HealthProbe().read(); print(h); assert h[\"battery\"] in (9, None), h'"
adb shell dumpsys battery reset

echo "== tests"
termux "cd ~/dh && python -m unittest tests.test_hive tests.test_agent tests.test_evolve tests.test_android"

echo "== a small cluster on the phone itself, with workers being killed"
termux "cd ~/dh && python -m droidhive sim --workers 3 --size 300000 --chunks 12 --subtasks 6"
