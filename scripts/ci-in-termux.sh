#!/data/data/com.termux/files/usr/bin/sh
# CI types this script's path into the real Termux terminal, so everything here
# runs the way a person's commands do: as the app's own processes, where
# Termux:API can answer and Android's process management applies.
cd "$HOME/dh" || exit 1
{
  echo "-- termux-battery-status"
  timeout 40 termux-battery-status || echo "(no answer)"
  echo "-- doctor (the emulator's battery was set to 9%, unplugged)"
  python -m droidhive doctor --expect-battery 9
  echo "doctor exit code: $?"
  echo "-- a small cluster, as real Termux processes"
  python -m droidhive sim --workers 3 --size 300000 --chunks 12 --subtasks 6
  echo "sim exit code: $?"
} > "$HOME/dh-app.log" 2>&1
touch "$HOME/dh-app.done"
