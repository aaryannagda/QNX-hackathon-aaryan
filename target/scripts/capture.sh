#!/bin/sh
# capture.sh: record a QNX kernel trace of armctl for Culprit.
# Run as root on the QNX 8.0 target (tracelogger needs root).
#
#   sh capture.sh <bug> [seconds]      bug: none | sem | fixedprio | prio | event
#
# Output goes to /tmp/culprit-<bug>/:
#   trace.kev    kernel trace (wide mode)
#   pidin.txt    thread names, priorities and states while the app runs
#   armctl.txt   the app's own summary (cycles, misses, worst response)
#   system.txt   uname and pidin info, for the report header
set -e

BUG=${1:-none}
SECS=${2:-4}
APP=${APP:-./armctl}
OUT=${OUT:-/tmp/culprit-$BUG}

APP_SECS=$((SECS - 2))
[ "$APP_SECS" -ge 1 ] || APP_SECS=1

mkdir -p "$OUT"
rm -f "$OUT"/*

# Wide mode (-w): Culprit needs kernel-call arguments such as sync_p and the
# mutex owner, which fast mode leaves out. -n 0 lifts the buffer-count limit
# so that -s decides when logging stops.
tracelogger -w -n 0 -s "$SECS" -f "$OUT/trace.kev" &
TL_PID=$!
sleep 1   # tracing must be on before the app registers its threads

"$APP" --bug="$BUG" --seconds="$APP_SECS" > "$OUT/armctl.txt" 2>&1 &
APP_PID=$!
sleep 1
pidin -p "$APP_PID" > "$OUT/pidin.txt" 2>&1 || true

wait "$APP_PID" || true
wait "$TL_PID" || true
{ uname -a; pidin info; } > "$OUT/system.txt" 2>&1 || true

echo "capture done: $OUT"
cat "$OUT/armctl.txt"
ls -l "$OUT"
