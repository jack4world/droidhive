#!/data/data/com.termux/files/usr/bin/sh
# Copy to ~/.termux/boot/ (needs the Termux:Boot app) and edit the three values.
export DROIDHIVE_TOKEN="put-your-token-here"
COORDINATOR="http://192.168.1.10:8787"
REPO="$HOME/droidhive"
sh "$REPO/scripts/termux-worker.sh" "$COORDINATOR" --allow-code >> "$HOME/droidhive-worker.log" 2>&1 &
