#!/bin/sh
# No phone at hand? If you have Docker, this runs the tests inside the official
# Termux environment image (Termux's libc, paths and Python, without Android itself).
# NOTE: written without being run (no Docker registry access where this was developed).
set -eu
cd "$(dirname "$0")/.."
docker run --rm -v "$PWD":/work:ro termux/termux-docker:x86_64 bash -c '
  set -e
  apt update && apt install -yq python
  cp -r /work "$HOME/droidhive" && cd "$HOME/droidhive"
  python -m unittest tests.test_hive tests.test_agent tests.test_evolve tests.test_android
  python -m droidhive sim --workers 3 --size 300000 --chunks 12 --subtasks 6
'
