#!/bin/bash
# run_on_target.sh: build armctl, run every --bug mode on a QNX 8.0 target,
# and bring the traces back as examples/<target-name>/<bug>/.
#
# Run on the Linux (or WSL2) host where QNX SDP 8.0 is installed:
#
#   TARGET=qnxuser@192.168.122.146 scripts/run_on_target.sh
#
# Environment:
#   TARGET   ssh destination of the QNX target (required; key-based login)
#   QNX_SDP  SDP install directory (default ~/qnx800)
#   ARCH     x86_64 (QEMU, default) or aarch64le (Raspberry Pi 4)
#   NAME     output folder under examples/ (default qemu-$ARCH)
#   BUGS     modes to capture (default "none sem fixedprio prio event")
#   SECS     seconds of tracing per mode (default 4)
#
# The target needs passwordless sudo, because tracelogger must run as root.
# The QNX 8.0 quick-start image's qnxuser account has it.
set -euo pipefail

: "${TARGET:?set TARGET=user@host for the QNX target}"
QNX_SDP=${QNX_SDP:-$HOME/qnx800}
ARCH=${ARCH:-x86_64}
NAME=${NAME:-qemu-$ARCH}
BUGS=${BUGS:-none sem fixedprio prio event}
SECS=${SECS:-4}
REPO=$(cd "$(dirname "$0")/.." && pwd)
OUT=$REPO/examples/$NAME
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 "$TARGET")
REMOTE_DIR=/data/home/$(echo "$TARGET" | cut -d@ -f1)

# shellcheck disable=SC1091
source "$QNX_SDP/qnxsdp-env.sh" >/dev/null

echo "== build ($ARCH)"
make -C "$REPO/target" ARCH="$ARCH"

echo "== copy to $TARGET:$REMOTE_DIR"
scp -q -o BatchMode=yes "$REPO/target/build/$ARCH/armctl" "$REPO/target/scripts/capture.sh" "$TARGET:$REMOTE_DIR/"
"${SSH[@]}" "chmod +x $REMOTE_DIR/armctl && uname -a"

for bug in $BUGS; do
  echo "== capture --bug=$bug"
  "${SSH[@]}" "sudo env APP=$REMOTE_DIR/armctl OUT=$REMOTE_DIR/culprit-$bug sh $REMOTE_DIR/capture.sh $bug $SECS" | tail -3
  mkdir -p "$OUT/$bug"
  scp -q -o BatchMode=yes "$TARGET:$REMOTE_DIR/culprit-$bug/*" "$OUT/$bug/"
  traceprinter -f "$OUT/$bug/trace.kev" -o "$OUT/$bug/trace.txt"
  gzip -9f "$OUT/$bug/trace.txt"
done

echo "== analyze"
for bug in $BUGS; do
  echo "---- $bug"
  (cd "$REPO" && python3 -m culprit analyze "$OUT/$bug/trace.txt.gz" --top 1)
done
