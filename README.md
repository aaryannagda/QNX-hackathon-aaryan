# Culprit

**Culprit reads a QNX 8.0 kernel trace and tells you which deadline was missed, which thread made it late, why, and how to fix it.**

- **Category:** Developer Tooling & Host Tools
- **Host tool:** Python 3.10+, no dependencies; runs on Windows, macOS and Linux.
- **Target side:** C, built with QNX SDP 8.0 `qcc`, run on QNX 8.0 (the quick-start QEMU image, x86_64).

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
*This is real output: Culprit run on a trace captured on QNX 8.0 ([`examples/qemu-x86_64/sem/`](examples/qemu-x86_64/sem)).*

## Why it exists

Real-time systems on QNX usually fail by missing deadlines, not by crashing. Robot controllers, ADAS pipelines and infusion pumps are typical examples. A loop that runs 6 ms late every 40 ms looks the same whatever the cause:
- a semaphore used as a lock,
- a server channel created with `_NTO_CHF_FIXED_PRIORITY`, or
- a priority set one notch too high.

The kernel trace holds the answer. But four seconds of `tracelogger` output is about 260,000 lines of text, and finding the cause by hand takes an expert a long time. Culprit does it in about two seconds.

## How it works

1. **Parses** `traceprinter` output. Given a `.kev`, it runs `traceprinter` itself.
2. **Rebuilds every thread's timeline**: running, ready or blocked. For each span it also records:
   - the kernel call behind each wait,
   - the thread that ended it,
   - the priority QNX logged at that moment, so priority-inheritance boosts are visible.
3. **Finds the late work:**
   - cycles marked with `libculprit` (two small C files),
   - timer-driven loops found from the trace alone (`--infer`),
   - end-to-end flows of data across threads.
4. **Accounts for every nanosecond** between release and completion:
   - **ready time** is charged to whoever held the CPU;
   - **blocked time** is charged to the thread that ended the wait, followed recursively through semaphores, mutexes, messages and pulses.
5. **Names the cause and the fix** in plain English, grouping misses that share a cause.

The diagnosis is deterministic and works offline, with no AI and no API key. It is built from the trace's own causal links, so it cannot invent a cause.

| Causes it recognises | |
|---|---|
| **Priority inversion** | Through a semaphore, a fixed-priority server, a mutex without priority inheritance, a condition variable, or a pulse. In a longer chain, it finds the link where the priority was lost. |
| **CPU** | Preemption by a higher-priority thread, a same-priority thread keeping the CPU, kernel and interrupt work, a dependency starved of CPU |
| **Waiting** | A lock held too long, a slow server, late input from the thread feeding the loop, input not produced yet, a late wake-up or interrupt, a sleep inside the cycle, hardware (`InterruptWait`), page faults, thread creation, Qnet, a stopped thread |
| **Own code** | Execution overrun, compared with the thread's usual cycle and kernel calls |
| **Flows** | Data that waits for the last stage's next timer tick |

It also points out two more things:
- **Idle cores:** other CPUs sat idle while a thread waited, which usually means its runmask is too narrow.
- **Lost trace data:** a cycle overlaps lost trace buffers. Culprit reports this instead of guessing.

## Results on real QNX 8.0

The demo app [`armctl`](target/demo/armctl.c) is a simulated robot-joint controller. Its 5 ms control loop shares CPU 0 with:
- a sensor server,
- a telemetry thread,
- a path planner.

`--bug` plants one defect. The first four give the same symptom (about 6 ms late, once every 40 ms) from different root causes. Culprit names each one:

| `--bug=` | Misses (armctl's own count) | Culprit's verdict |
|---|---|---|
| `none` | 0 / 403 | No misses |
| `sem` | 49 / 403 | **Priority inversion through a semaphore**: telemetry holds it, planner runs |
| `fixedprio` | 51 / 403 | **Priority inversion through a fixed-priority server**: sensor stuck at prio 12 behind planner |
| `prio` | 52 / 403 | **Preempted by a higher-priority thread**: planner set to prio 45 |
| `event` | 51 / 401 | **Priority inversion through an event**: the pipeline sampler (prio 10) → filter (30) → control (40) is held up at the sampler. The end-to-end `sample` flow gets the same verdict. |

On the four timer-driven traces, `--infer` ignores the markers and still finds:
- the same loops and periods,
- miss counts within 3 of the marker results,
- the same verdict.

The traces were captured on the QNX 8.0 quick-start QEMU image (`QNX qnxqemu 8.0.0 ... x86_64`, 8 CPUs) with `tracelogger -w`. Each [`examples/qemu-x86_64/<bug>/`](examples/qemu-x86_64) folder holds:
- `trace.kev`: the binary trace,
- `trace.txt.gz`: the `traceprinter` text,
- `armctl.txt`: the app's own miss count,
- `pidin.txt`: priorities during the run,
- `system.txt`: `uname` and `pidin info`.

## Try it without QNX

The real traces are in the repo, so the analyzer runs anywhere with Python 3.10 or newer:

```sh
git clone https://github.com/aaryannagda/QNX-hackathon-aaryan.git
cd QNX-hackathon-aaryan
pip install -e .            # or skip this and use "python -m culprit"

culprit analyze examples/qemu-x86_64/sem/trace.txt.gz --tree
culprit analyze examples/qemu-x86_64/fixedprio/trace.txt.gz
culprit analyze examples/qemu-x86_64/prio/trace.txt.gz
culprit analyze examples/qemu-x86_64/event/trace.txt.gz          # pulse pipeline and end-to-end flow
culprit analyze examples/qemu-x86_64/sem/trace.txt.gz --infer    # no markers: find the loops alone
culprit analyze examples/qemu-x86_64/none/trace.txt.gz
```

## Build and run on QNX 8.0

| Tested setup | |
|---|---|
| **QNX version** | QNX SDP 8.0 (QNX OS 8.0.0), free non-commercial QNX Everywhere licence |
| **Target** | QNX 8.0 Quick Start Target Image for QEMU, x86_64 (package `com.qnx.qnx800.quickstart.qemu`), 8 vCPUs |
| **Toolchain** | `qcc` from SDP 8.0, GCC 12.2.0, variant `gcc_ntox86_64` |
| **Host** | Ubuntu 24.04 (WSL2 on Windows 11), QEMU with KVM, Python 3.10+ |

### 1. Install SDP 8.0 and the QEMU image

1. Create a myQNX account and accept the non-commercial licence at https://www.qnx.com/products/everywhere/
2. Install the QNX Software Center from https://www.qnx.com/download/group.html?programid=29178.
3. In the Software Center, install **QNX SDP 8.0** to `~/qnx800` and the package **`com.qnx.qnx800.quickstart.qemu`**.
4. Install QEMU and libvirt, for the `virbr0` bridge that `mkqnximage` uses:

   ```sh
   sudo apt install -y qemu-system-x86 qemu-utils libvirt-daemon-system bridge-utils
   sudo usermod -aG kvm,libvirt $USER        # then log out and in (WSL: wsl --shutdown)
   sudo virsh net-start default; sudo virsh net-autostart default
   ```

### 2. Boot QNX 8.0

```sh
cd ~/qnx800 && source qnxsdp-env.sh
cd images/qemu && ./unpack_qemu_image.sh
cd qemu && mkqnximage --run               # this terminal becomes the QNX console
```

In a second terminal, find the target's address and install your SSH key:

```sh
ip neigh show dev virbr0
ssh-copy-id qnxuser@<target-ip>           # if needed, set the password as root (root/root): passwd qnxuser
```

### 3. Build, capture and analyze: one command

```sh
cd QNX-hackathon-aaryan
TARGET=qnxuser@<target-ip> scripts/run_on_target.sh
```

[`scripts/run_on_target.sh`](scripts/run_on_target.sh) runs these steps:
1. Builds [`target/`](target) with `qcc`.
2. Copies `armctl` to the target.
3. For each `--bug` mode, runs [`capture.sh`](target/scripts/capture.sh) as root. That runs `tracelogger -w`, `armctl` and `pidin`.
4. Brings the results back to `examples/qemu-x86_64/<bug>/`.
5. Converts each trace with the host `traceprinter`.
6. Runs `culprit analyze` on each.

You can choose modes with `BUGS="sem event"`, and the trace length with `SECS=4`.

To run the steps by hand instead:

```sh
make -C target ARCH=x86_64                                   # host, after sourcing qnxsdp-env.sh
scp target/build/x86_64/armctl target/scripts/capture.sh qnxuser@<target-ip>:
ssh qnxuser@<target-ip> sudo sh capture.sh sem 4             # -> /tmp/culprit-sem/trace.kev
scp qnxuser@<target-ip>:/tmp/culprit-sem/trace.kev .
culprit analyze trace.kev --tree                             # runs traceprinter from QNX_HOST
```

## Evidence of QNX use

| Where | What is QNX-specific |
|---|---|
| [`target/Makefile`](target/Makefile) | Built with SDP 8.0 `qcc -Vgcc_nto$(ARCH)` |
| [`target/demo/armctl.c`](target/demo/armctl.c) | QNX kernel APIs: `ChannelCreate(_NTO_CHF_FIXED_PRIORITY)`, `ConnectAttach`, `MsgSend`/`MsgReceive`/`MsgReply`, timer pulses (`SIGEV_PULSE_INIT`, `MsgReceivePulse`), `MsgSendPulse`, `ThreadCtl(_NTO_TCTL_RUNMASK)`, `ClockCycles()`, `SYSPAGE_ENTRY(qtime)` |
| [`target/libculprit/`](target/libculprit) | Cycle and flow markers written into the QNX kernel trace with `trace_logf()` (`_NTO_TRACE_USERFIRST`+n) |
| [`target/scripts/capture.sh`](target/scripts/capture.sh) | `tracelogger -w` and `pidin`, run on the target |
| [`culprit/parse.py`](culprit/parse.py) | Reads QNX 8.0 `traceprinter` output: 64-bit timestamps, multi-line kernel-call arguments, `PROCTHREAD_NAME`, user events as raw `d0..dN` words, per-CPU buffer numbering |
| [`culprit/model.py`](culprit/model.py), [`culprit/blame.py`](culprit/blame.py) | QNX scheduling semantics: thread states (`THSEM`, `THREPLY`, `THMUTEX`, `THINTR`, `THWAITPAGE`, ...), client-driven message priority, `_NTO_CHF_FIXED_PRIORITY`, owner-less semaphores, pulses lending no priority, the boost events QNX logs for mutex owners, timer delivery via `clock_cpu_N` threads |
| [`examples/qemu-x86_64/`](examples/qemu-x86_64) | Real traces whose headers read `TRACE_SYSNAME:: QNX` and `TRACE_SYS_RELEASE:: 8.0.0` |

## Use Culprit in your own QNX app

1. Add [`target/libculprit/culprit.{h,c}`](target/libculprit) to your project.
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

3. Optionally, track data that crosses threads:

   ```c
   culprit_flow_begin("sample", n, release_ns, 5000 /* end-to-end budget, us */);   /* where the data is born */
   culprit_flow_end("sample", n);                                                  /* where it is acted on */
   ```

4. Capture with `tracelogger -w`, then run `culprit analyze`. Wide mode is needed for kernel-call arguments such as `sync_p`.

Without markers, `culprit analyze` still finds timer-driven loops and uses each one's period as its deadline. Use `--deadline US` to set a different deadline. Event-driven loops and flows need the markers.

## Command reference

```sh
culprit analyze TRACE [--tree] [--thread NAME] [--top N] [--json] [--fail-on-miss] [--infer] [--deadline US]
culprit summary TRACE [--top N] [--infer]
culprit dump    TRACE [--classes | --unparsed | --cls KER_CALL --name SYNC_SEM_WAIT --limit N]
```

- `TRACE` can be `traceprinter` text, `.txt.gz`, or `.kev`. For `.kev`, `traceprinter` is found through `--traceprinter`, `PATH` or `QNX_HOST`.
- `analyze` explains every late cycle, then every late end-to-end flow. `--tree` adds the full blame tree of the worst one.
- `summary` lists threads by CPU use and scheduling latency, plus per-loop miss statistics. `dump` prints parsed events.
- `--json` writes a machine-readable report. `--fail-on-miss` exits 1 on any miss, so Culprit can act as a CI gate.

## Testing

```sh
pip install -e .[dev]
python -m pytest            # 105 tests
```

- **Results:** the tests pass on Windows (Python 3.13) and Linux (3.12), and run 98% of the analyzer's code.
- **Real QNX 8.0 traces** ([`tests/test_real_traces.py`](tests/test_real_traces.py)): the verdict for every `--bug` mode, with and without the markers.
- **Every other cause** ([`tests/simulate.py`](tests/simulate.py)): a small QNX-like scheduler writes `traceprinter` text, with one scenario per cause in the table above.
- **The command line and the parser:** every command and option end to end, including `.kev` loading, plus edge cases such as timestamp wrap-around and lost buffers.
- **The C code and the scripts:** checked by building with `qcc` (no warnings) and by running `run_on_target.sh` on QNX 8.0. Culprit's miss counts match armctl's own.

## Limitations

- **Markers:** without them, only timer-driven loops are found. Event-driven loops and flows need `libculprit`.
- **Indirect evidence:** some verdicts rest on it.
  - A thread counts as pinned when it ran on one CPU over 99% of the time. The trace records only a pointer to the runmask.
  - A wait counts as hardware when it is in `INTR` or was ended by a non-clock kernel thread.
- **Not in a kernel trace:** cache misses, CPU frequency changes, and time taken by a VM's host. For an overrun with no extra kernel calls, Culprit says so instead of guessing.
- **Tested setup:** QEMU x86_64 only. `make -C target ARCH=aarch64le` builds cleanly for ARM64 (for example, a Raspberry Pi 4), but that build has not been run on hardware.

## Repository layout

| Path | Contents |
|---|---|
| [`culprit/`](culprit) | The analyzer: `parse`, `model` (timelines), `infer` (loops without markers), `blame` (chains and causes), `explain` (text and JSON), `cli` |
| [`target/demo/armctl.c`](target/demo/armctl.c) | Demo controller with planted defects (`--bug=none/sem/fixedprio/prio/event`) |
| [`target/libculprit/`](target/libculprit) | Thread, cycle and flow markers for the trace |
| [`target/scripts/capture.sh`](target/scripts/capture.sh), [`scripts/run_on_target.sh`](scripts/run_on_target.sh) | Capture on the target; build, capture and analyze from the host |
| [`examples/qemu-x86_64/`](examples/qemu-x86_64) | Real QNX 8.0 traces |
| [`tests/`](tests) | Test suite and the scheduler simulator |
| [`docs/DESIGN.md`](docs/DESIGN.md) | Design notes |

## Project history and licence

Culprit was written from scratch during the hackathon, starting on 4 Dec 2026. It is released under the MIT licence; see [LICENSE](LICENSE).
