#!/usr/bin/env bash
# Launch run_track_a_all.sh detached and report PID + first log lines.
set -u
BASE="${1:?base}"; MODES="${2:-main}"
SCRIPT=/mnt/e/S5M2/lumen-plus/evidence/track-a/scripts/run_track_a_all.sh
mkdir -p "$BASE"
nohup bash "$SCRIPT" "$BASE" "$MODES" > "$BASE/launch-${MODES// /_}.log" 2>&1 < /dev/null &
pid=$!
echo "$pid" > "$BASE/launch.pid"
sleep 2
echo "PID=$pid alive=$(kill -0 "$pid" 2>/dev/null && echo yes || echo no)"
head -20 "$BASE/launch-${MODES// /_}.log" 2>/dev/null || true