#!/bin/sh
# No phone at hand? If you have Docker, this runs the tests inside the official
# Termux environment image (Termux's libc, paths and Python, without Android itself).
# The CI job `termux` runs these same commands on every push.
set -eu
cd "$(dirname "$0")/.."
docker run --rm -v "$PWD":/work:ro termux/termux-docker:x86_64 bash -c '
  set -e
  apt update && apt install -yq python ffmpeg
  cp -r /work "$HOME/droidhive" && cd "$HOME/droidhive"
  export DROIDHIVE_REQUIRE_MEDIA=1
  python -m unittest tests.test_hive tests.test_agent tests.test_evolve tests.test_android tests.test_extract tests.test_llm tests.test_media tests.test_ui
  python -m droidhive sim --workers 3 --size 300000 --chunks 12 --subtasks 6
  python -m droidhive extract demo --items 800 --out "$HOME/extract_demo"
  python -m droidhive extract demo --media --chaos 0.3 --out "$HOME/extract_media_demo"
'
