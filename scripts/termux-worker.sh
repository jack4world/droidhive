#!/data/data/com.termux/files/usr/bin/sh
# Usage: DROIDHIVE_TOKEN=... sh scripts/termux-worker.sh http://<coordinator>:8787 [worker flags]
# Keeps the phone awake and restarts the worker whenever Android kills it.
set -u
URL="${1:?coordinator URL, e.g. http://192.168.1.10:8787}"
shift
: "${DROIDHIVE_TOKEN:?export DROIDHIVE_TOKEN first}"
cd "$(dirname "$0")/.."
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock
while true; do
  python -m droidhive worker --coordinator "$URL" "$@"
  echo "worker exited; restarting in 5s (Ctrl-C twice to stop)"
  sleep 5
done
