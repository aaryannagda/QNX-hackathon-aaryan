# Culprit

**Culprit reads a QNX 8.0 kernel trace and tells you which deadline was missed, which thread made it late, and how to fix it.**

Hackathon category: **Developer Tooling & Host Tools**.
- Host tool: Python, Windows / macOS / Linux.
- Target side: built with QNX SDP 8.0 `qcc`, run on QNX 8.0 (QEMU x86_64).

```
control (armctl 10735651/5, prio 40)
  49 of 403 cycles missed the 5.00 ms deadline (12.2%). Response p50 1.48 ms, p99 7.34 ms, worst 7.52 ms.

  #1 Priority inversion through a semaphore
     49 miss(es), 5.83 ms lost per miss, worst cycle 1 (7.52 ms response)
     control (prio 40) was blocked 6.15 ms waiting on a semaphore [0x0000005c4c258070, SYNC_SEM_WAIT]
        └ telemetry (prio 10), which posts it, was ready but not running for 6.15 ms
           └ planner (prio 25) held the CPU for 5.72 ms
     Why  control (prio 40) waits on a semaphore that telemetry (prio 10) posts. Semaphores have no
          owner, so QNX cannot lend telemetry the waiting thread's priority. planner (prio 25)
          outranks telemetry, so it ran instead ...
     Fix  Protect the shared data with a pthread_mutex_t instead of a sem_t. QNX mutexes use
          priority inheritance by default ...
```
*The output above is real: Culprit run on a trace captured on QNX 8.0 (`examples/qemu-x86_64/sem/`).*

## The problem

Real-time systems on QNX usually fail through deadline misses, not crashes. Robot joint controllers, ADAS pipelines and infusion pumps are typical cases. A control loop that runs late once every 40 ms looks the same whether the cause is:

- a **semaphore used as a lock** (semaphores have no priority inheritance),
- a **server channel created with `_NTO_CHF_FIXED_PRIORITY`**, so the server stops inheriting its client's priority, or
- a **priority set one notch too high**.

The kernel trace (`tracelogger`) holds the answer. But a few seconds of trace is hundreds of thousands of events, and finding the cause by hand takes an expert hours. Culprit does it in about two seconds.

## What Culprit does

1. **Parses** `traceprinter` output, the text form of a `.kev` kernel trace.
2. **Rebuilds every thread's timeline**: running, ready, or blocked (semaphore, mutex, reply, and so on). For each wait it also records:
   - the kernel call that started it,
   - the thread that ended it (who posted, unlocked or replied).
3. **Finds missed deadlines** from cycle markers that the app emits with `libculprit` (two small C files).
4. **Builds a blame chain for every missed cycle.** Every nanosecond between release and completion is attributed:
   - **running**: the thread's own work.
   - **ready**: whoever held the CPU is charged.
   - **blocked**: Culprit follows the thread that ended the wait and attributes *its* time over the same span, recursively.
5. **Classifies the cause** against QNX's failure patterns:
   - priority inversion through a semaphore, a fixed-priority server, a mutex without priority inheritance, or a condition variable
   - preemption by a higher-priority thread
   - a lock held too long
   - a slow server
   - interrupt load
   - a late wake-up
   - execution overrun
6. **Explains each finding** in plain English: the chain, why it happens on QNX, and a concrete fix. Misses that share a cause are grouped together.

The diagnosis is deterministic, built from the trace's own causal links, so it can't invent a cause. See [docs/DESIGN.md](docs/DESIGN.md).

## Results on real QNX 8.0

The demo app `armctl` is a simulated robot-joint controller. Its 5 ms control loop shares CPU 0 with a sensor server, a telemetry thread and a path planner. `--bug` selects one planted defect. Every defect produces the **same symptom**, about 6 ms late once every 40 ms, from a **different root cause**. Culprit names each one correctly:

| `--bug=` | Missed deadlines (armctl's own count) | Culprit's verdict |
|---|---|---|
| `none` | 0 / 403 (worst 2.2 ms) | No misses |
| `sem` | 49 / 403 (worst 7.5 ms) | **Priority inversion through a semaphore**: telemetry held it, planner ran |
| `fixedprio` | 51 / 403 (worst 8.4 ms) | **Priority inversion through a fixed-priority server**: sensor stuck at prio 12 behind planner |
| `prio` | 52 / 403 (worst 11.9 ms) | **Preempted by a higher-priority thread**: planner at prio 45 |

Captured on 13 Dec 2026 on the QNX 8.0 quick-start QEMU image:
- `uname`: `QNX qnxqemu 8.0.0 2026/06/05-16:26:03EDT x86pc x86_64`, 8 CPUs.
- Tracing: `tracelogger -w`.

Raw data for each mode is in [`examples/qemu-x86_64/<bug>/`](examples/qemu-x86_64):
- `trace.kev`: the binary kernel trace.
- `trace.txt.gz`: the `traceprinter` output.
- `armctl.txt`: the app's own miss count.
- `pidin.txt`: thread priorities during the run.
- `system.txt`: `uname` and `pidin info`.

## Quick start without QNX (for reviewers)

The repo includes the real traces, so the analyzer runs anywhere with Python 3.10 or newer. It has no runtime dependencies.

```sh
git clone https://github.com/aaryannagda/QNX-hackathon-aaryan.git
cd QNX-hackathon-aaryan
pip install -e .            # or skip this and use "python -m culprit" from the repo root

culprit analyze examples/qemu-x86_64/sem/trace.txt.gz --tree
culprit analyze examples/qemu-x86_64/fixedprio/trace.txt.gz
culprit analyze examples/qemu-x86_64/prio/trace.txt.gz
culprit analyze examples/qemu-x86_64/none/trace.txt.gz
```

## Build and run on QNX 8.0 (full reproduction)

Tested setup:

| | |
|---|---|
| **QNX version** | QNX SDP 8.0 (QNX OS 8.0.0), free non-commercial QNX Everywhere licence |
| **Target** | QNX 8.0 Quick Start Target Image for QEMU, x86_64 (QSC package `com.qnx.qnx800.quickstart.qemu`), 8 vCPUs, 4 GB |
| **Toolchain** | `qcc` from SDP 8.0, GCC 12.2.0, variant `gcc_ntox86_64` |
| **Host** | Ubuntu 24.04 (here as WSL2 on Windows 11), QEMU 8.2 with KVM, Python 3.10+ |

`aarch64le` (Raspberry Pi 4) builds with `make ARCH=aarch64le` but has not been tested on hardware.

### 1. Install QNX SDP 8.0 and the QEMU image (host)

1. Create a myQNX account. Then, signed in, accept the non-commercial licence at https://www.qnx.com/products/everywhere/
2. Install the QNX Software Center (Linux) from https://www.qnx.com/download/group.html?programid=29178
3. In the Software Center, install **QNX SDP 8.0** to `~/qnx800` and the package **`com.qnx.qnx800.quickstart.qemu`**.
4. Install QEMU and libvirt (for the `virbr0` network bridge `mkqnximage` uses), and give yourself KVM access:

   ```sh
   sudo apt install -y qemu-system-x86 qemu-utils libvirt-daemon-system bridge-utils
   sudo usermod -aG kvm,libvirt $USER        # log out and in again (WSL: wsl --shutdown)
   sudo virsh net-start default; sudo virsh net-autostart default
   ```

### 2. Boot QNX 8.0 on QEMU

```sh
cd ~/qnx800 && source qnxsdp-env.sh
cd images/qemu && ./unpack_qemu_image.sh
cd qemu && mkqnximage --run               # this terminal becomes the QNX serial console
```

From a second terminal:
1. Find the target's IP address:
   ```sh
   ip neigh show dev virbr0                  # or: mkqnximage --getip (needs the arp tool)
   ```
2. Install your SSH key, entering the account's password once:
   ```sh
   ssh-copy-id qnxuser@<target-ip>
   ```

The quick-start image documents `root`/`root` for the console. If you don't know the `qnxuser` password, set one with `passwd qnxuser` as root.

### 3. Build, capture and analyze: one command

```sh
cd QNX-hackathon-aaryan
TARGET=qnxuser@<target-ip> scripts/run_on_target.sh
```

The script runs on the host, in this order:
1. Builds `target/` with `qcc`.
2. Copies `armctl` and `capture.sh` to the target.
3. For each `--bug` mode, runs `capture.sh` as root. That starts `tracelogger -w`, runs `armctl`, and saves a `pidin` snapshot.
4. Copies the results back to `examples/qemu-x86_64/<bug>/`.
5. Converts each `.kev` with the host `traceprinter` from SDP 8.0.
6. Runs `culprit analyze` on each.

### 3b. The same steps by hand

On the host:

```sh
source ~/qnx800/qnxsdp-env.sh
make -C target ARCH=x86_64                          # -> target/build/x86_64/armctl
scp target/build/x86_64/armctl target/scripts/capture.sh qnxuser@<target-ip>:
```

On the QNX target (as root):

```sh
sudo sh capture.sh sem 4                            # -> /tmp/culprit-sem/{trace.kev,pidin.txt,armctl.txt,system.txt}
./armctl --bug=sem --seconds=2                      # or run the app on its own; it prints its miss count
```

Back on the host:

```sh
scp -r qnxuser@<target-ip>:/tmp/culprit-sem .
traceprinter -f culprit-sem/trace.kev -o culprit-sem/trace.txt
culprit analyze culprit-sem/trace.txt --tree        # or pass trace.kev directly; culprit runs traceprinter itself
```

## Evidence of QNX use

| Where | What is QNX-specific |
|---|---|
| [`target/Makefile`](target/Makefile) | Built with QNX SDP 8.0 `qcc -Vgcc_nto$(ARCH)` |
| [`target/demo/armctl.c`](target/demo/armctl.c) | Uses QNX kernel APIs, each listed below |
| [`target/libculprit/culprit.c`](target/libculprit/culprit.c) | `trace_logf()` user events (`_NTO_TRACE_USERFIRST`+n) in the QNX kernel trace |
| [`target/scripts/capture.sh`](target/scripts/capture.sh) | QNX `tracelogger -w -n 0 -s N` and `pidin`, run on the target |
| [`culprit/parse.py`](culprit/parse.py) | Parser for QNX 8.0 `traceprinter` output, including details seen only on real QNX 8.0 (listed below) |
| [`culprit/model.py`](culprit/model.py), [`culprit/blame.py`](culprit/blame.py) | QNX scheduling semantics, listed below |
| [`examples/qemu-x86_64/`](examples/qemu-x86_64) | Real QNX 8.0 traces. Their headers read `TRACE_SYSNAME:: QNX` and `TRACE_SYS_RELEASE:: 8.0.0` |
| [`tests/test_real_traces.py`](tests/test_real_traces.py) | Checks the release header and Culprit's verdict on every real trace |

The QNX kernel APIs in `armctl.c`:
- `ChannelCreate(_NTO_CHF_FIXED_PRIORITY)`
- `ConnectAttach`
- `MsgSend` / `MsgReceive` / `MsgReply`
- timer pulses through `SIGEV_PULSE_INIT` and `MsgReceivePulse`
- `ThreadCtl(_NTO_TCTL_RUNMASK)`
- `ClockCycles()`
- `SYSPAGE_ENTRY(qtime)`

The QNX 8.0 trace-format details `parse.py` handles:
- 64-bit timestamps
- multi-line wide-mode kernel-call arguments
- `PROCTHREAD_NAME` thread names
- user events as `d0..dN` words

The QNX scheduling semantics in the model and blame engine:
- thread states (`THSEM`, `THREPLY`, `THMUTEX`, `THINTR`, ...)
- message-passing priority inheritance
- `_NTO_CHF_FIXED_PRIORITY`
- semaphores' lack of an owner
- timer pulses delivered through `clock_cpu_N` interrupt threads

## Use Culprit on your own QNX app

1. Add `target/libculprit/culprit.{h,c}` to your project.
2. Register each periodic thread and bracket each cycle:

   ```c
   #include "culprit.h"

   culprit_register_thread("control", 5000 /* period us */, 5000 /* deadline us */);
   for (seq = 0;; seq++) {
       wait_for_tick();
       culprit_cycle_begin(seq, release_ns);   /* CLOCK_MONOTONIC time the cycle was due */
       do_work();
       culprit_cycle_end(seq);
   }
   ```

3. Capture with `tracelogger -w` and run `culprit analyze`. Wide mode is required, because Culprit needs kernel-call arguments such as `sync_p`.

## Command reference

```sh
culprit analyze TRACE [--thread NAME] [--tree] [--json] [--fail-on-miss] [--top N]
culprit summary TRACE [--top N]      # threads by CPU, ready latency, periodic-thread stats
culprit dump TRACE [--classes | --unparsed | --cls KER_CALL --name SYNC_SEM_WAIT]
```

- `TRACE` can be `traceprinter` text, `.txt.gz`, or a `.kev`. For a `.kev`, `traceprinter` is found through `QNX_HOST`, `PATH` or `--traceprinter`.
- `--json` gives a machine-readable report.
- `--fail-on-miss` exits 1 on any missed deadline, for use as a CI gate.

## Tests

```sh
pip install -e .[dev]
python -m pytest        # 30 tests
```

The suite has three parts:
- `tests/test_real_traces.py` runs Culprit on the four real QNX 8.0 traces.
- `tests/simulate.py` is a small single-CPU QNX-like scheduler that replays armctl's `--bug` modes. It drives the unit tests for the blame engine.
- `tests/test_parse.py` checks the parser against the line formats in the QNX documentation.

## Limitations

- **Cycle markers are needed.** Culprit needs `libculprit`'s markers to know each loop's deadline. An app without them still gets `culprit summary`, but not deadline analysis.
- **Priorities come from two places:** the registration marker and the priority field on thread events. Priority-inheritance boosts are not modelled hop by hop through long chains.
- **Planned but not built yet:**
  - an HTML timeline report,
  - Claude-generated explanations and "ask your trace" questions (today's explanations are rule-based),
  - a `diff` of two traces for CI.

## Repository layout

| Path | What it is |
|---|---|
| `target/demo/armctl.c` | Demo controller with planted defects (`--bug=none/sem/fixedprio/prio`) |
| `target/libculprit/` | Thread registration and cycle markers as trace user events |
| `target/scripts/capture.sh` | Runs on the target: `tracelogger -w` plus the app plus `pidin` |
| `scripts/run_on_target.sh` | Runs on the host: build, copy, capture every mode, convert, analyze |
| `culprit/parse.py` | `traceprinter` text to events |
| `culprit/model.py` | Thread timelines, CPU occupancy, wakers, cycles |
| `culprit/blame.py` | Blame chains, cause classification, findings |
| `culprit/explain.py` | Titles, chains, why and fix text; JSON report |
| `culprit/cli.py` | `analyze`, `summary`, `dump` |
| `examples/qemu-x86_64/` | Real QNX 8.0 captures |
| `tests/` | pytest suite (real traces, simulator, parser) |
| `docs/DESIGN.md` | Architecture and plan |

## Project history

Everything was created during the hackathon submission period, starting 4 Dec 2026. There was no earlier codebase.

## License

MIT. See [LICENSE](LICENSE).
