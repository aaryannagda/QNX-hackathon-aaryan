# Culprit

**Culprit reads a QNX 8.0 kernel trace and tells you which deadline was missed, which thread made it late, and how to fix it.**

> Status: in development for the QNX 8.0 hackathon (Dec 2026).
> - Written:
>   - the target-side demo app and capture script
>   - the host parser and thread-timeline model
>   - blame chains with rule-based explanations: `culprit analyze`, `summary` and `dump`
> - **Verified on real QNX 8.0:**
>   - armctl was built with `qcc` and run on the QNX 8.0 quick-start image on QEMU x86_64 (8 CPUs).
>   - Traces were captured with `tracelogger -w`.
>   - Culprit names the correct root cause for every `--bug` mode. See `examples/qemu-x86_64/`.
>
> See [docs/DESIGN.md](docs/DESIGN.md).

## Why

On QNX, a control loop that is late once every 40 ms looks the same whether the cause is:

- a semaphore used as a lock,
- a server channel created with `_NTO_CHF_FIXED_PRIORITY`, or
- a priority set one notch too high.

The kernel trace holds the answer, but reading it by hand takes an expert hours. Culprit builds a causal model of the trace and walks the blame chain for every missed deadline. It then explains the result in plain English, optionally with Claude.

## Repository layout

| Path | What it is |
|---|---|
| `target/libculprit/` | Tiny QNX library: registers threads and marks control-loop cycles with `TraceEvent` user events |
| `target/demo/armctl.c` | A robot-joint controller with four planted timing defects (`--bug=none/sem/fixedprio/prio`) |
| `target/scripts/capture.sh` | Runs on the target: starts `tracelogger -w`, runs the app and saves a `pidin` snapshot |
| `culprit/parse.py` | Parses `traceprinter` text, unwrapping the 32-bit cycle timestamps |
| `culprit/model.py` | Per-thread state timelines, CPU occupancy, wakers and control-loop cycles |
| `culprit/blame.py` | Blame chains: attributes every nanosecond of a missed cycle, follows waits to the thread that ended them, and classifies the cause |
| `culprit/explain.py` | Plain-English title, chain, why and fix for each finding (no AI needed) |
| `culprit/cli.py` | `culprit analyze`, `culprit summary` and `culprit dump` |
| `tests/` | pytest suite. `simulate.py` is a small QNX-like scheduler that replays armctl's `--bug` modes as traceprinter text. `tracebuilder.py` writes that text. |
| `docs/DESIGN.md` | Architecture, detectors and plan |

## Run the host analyzer

Requires Python 3.10+. There are no runtime dependencies.

```sh
pip install -e .[dev]
python -m pytest
culprit analyze trace.txt --tree            # why each deadline was missed, and how to fix it
culprit analyze trace.txt --json            # the same, machine-readable
culprit analyze trace.txt --fail-on-miss    # exit 1 on any miss (CI gate)
culprit summary /path/to/trace.txt          # traceprinter text output
culprit summary trace.kev                   # runs QNX's traceprinter (needs QNX_HOST or --traceprinter)
culprit dump trace.txt --classes            # event counts by class and name
culprit dump trace.txt --unparsed           # lines the parser did not understand
```

## Build the target side

Requirements:
- QNX SDP 8.0 (QNX Everywhere licence)
- toolchain `qcc` (gcc for QNX)
- target: x86_64 QEMU image made with `mkqnximage`

Commands:

```sh
source ~/qnx800/qnxsdp-env.sh
make -C target ARCH=x86_64        # or ARCH=aarch64le for Raspberry Pi 4
```

Copy `target/build/<arch>/armctl` and `target/scripts/capture.sh` to the target. Then, as root:

```sh
sh capture.sh sem 4               # writes /tmp/culprit-sem/{trace.kev,pidin.txt,armctl.txt}
```

## License

MIT. See [LICENSE](LICENSE).
