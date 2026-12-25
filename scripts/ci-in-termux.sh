#!/data/data/com.termux/files/usr/bin/sh
# CI types this script's path into the real Termux terminal, so it runs the way
# a person's commands do: in the app's own context, where Termux:API can answer.
cd "$HOME/dh" || exit 1
{
  echo "-- termux-battery-status"
  timeout 40 termux-battery-status || echo "(no answer)"
  echo "-- doctor (the emulator's battery was set to 9%, unplugged)"
  python -m droidhive doctor --expect-battery 9
  echo "doctor exit code: $?"
} > "$HOME/dh-app.log" 2>&1
touch "$HOME/dh-app.done"
