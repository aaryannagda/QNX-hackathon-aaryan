# Build the Culprit target side with the QNX SDP 8.0 toolchain.
#
#   source ~/qnx800/qnxsdp-env.sh
#   make ARCH=x86_64        # QEMU / x86_64 targets
#   make ARCH=aarch64le     # Raspberry Pi 4 and other AArch64 targets
#
# libculprit is two source files (culprit.h, culprit.c): drop them into any
# project, or link them in as below.

ARCH   ?= x86_64
CC      = qcc -Vgcc_nto$(ARCH)
CFLAGS ?= -O2 -g
CFLAGS += -Wall -Wextra -std=gnu11 -Ilibculprit
OUT     = build/$(ARCH)

.PHONY: all clean

all: $(OUT)/armctl

$(OUT)/armctl: demo/armctl.c libculprit/culprit.c libculprit/culprit.h
	@mkdir -p $(OUT)
	$(CC) $(CFLAGS) -o $@ demo/armctl.c libculprit/culprit.c

clean:
	rm -rf build
