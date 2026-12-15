# Culprit: design

**One line:** Culprit reads a QNX 8.0 kernel trace and tells you which deadline was missed, which thread made it late, and how to fix it.

Category: **Developer Tooling & Host Tools**. Target for demos: QNX 8.0 on QEMU (x86_64), run in WSL2.

## The problem

Real-time systems on QNX, such as robot joint controllers, ADAS pipelines and infusion pumps, usually fail through rare deadline misses, not crashes. The evidence is in the kernel trace (`tracelogger`), but a few seconds of trace holds hundreds of thousands of events. Finding *why* one control cycle was 6 ms late in the IDE's System Profiler takes an expert hours of clicking.

The usual causes are QNX-specific, and they look identical from the outside:

| Root cause | What the trace shows | Fix |
|---|---|---|
| A `sem_t` used as a lock | High-priority thread in `THSEM`; the poster is `THREADY` behind a medium-priority thread. Semaphores have no priority inheritance. | Use a `pthread_mutex_t` (priority inheritance by default on QNX) |
| A server channel made with `_NTO_CHF_FIXED_PRIORITY` | Client in `THREPLY`; the server thread is `THREADY` at its own low priority behind a medium thread | Drop the flag so the server inherits the client's priority |
| A wrong priority assignment | Control thread `THREADY` while a higher-priority, non-critical thread runs | Re-rank priorities, or move the work |
| A send chain | A → B → C, each blocked on the next server | Shorten or remove the chain |

Culprit's job is to turn "cycle 1043 was late" into "it was late because of *this* chain, and here is the line to change".

## Pipeline

```
 QNX target (QEMU)                                     Host (Windows / Linux)
 ─────────────────                                     ──────────────────────
 capture.sh                                            traceprinter (from QNX SDP)
   tracelogger -w  ──► trace.kev ───── copy ─────────►   │  .kev → text
   app linked with libculprit (cycle markers)            ▼
   pidin snapshot  ──► pidin.txt ───── copy ─────────► culprit
                                                          parse → model → detectors → blame chains
                                                          → findings (JSON)
                                                          → explanation (rule-based, or Claude if a key is set)
                                                          → terminal | HTML report | Perfetto JSON | CI exit code
```

Captured traces are also committed to the repo as `traceprinter` text. Judges can run Culprit on them without a QNX licence.

## Model

Built from `traceprinter` text. The parser uses regexes rather than fixed columns, because padding varies.

- **Thread timelines.** For each `(pid, tid)`, a list of `[t0, t1, state]` intervals from `THREAD` events (`THRUNNING`, `THREADY`, `THSEM`, `THMUTEX`, `THREPLY`, `THSEND`, `THRECEIVE`, …).
- **CPU occupancy.** Who was running on each CPU at each instant.
- **Sync objects** (needs wide mode, `-w`):
  - `SYNC_MUTEX_LOCK` / `SYNC_MUTEX_UNLOCK` with `sync_p` and `owner`
  - semaphore wait and post on the same `sync_p`
  - condvar wait with `mutex->owner`
- **Messages.** `MSG_SENDV` (coid) → `COMM SND_MESSAGE` (rcvid, pid) → `MSG_REPLYV` (rcvid) links each client to the server thread that handled it.
- **Thread metadata.** Names, priorities, periods and budgets come from:
  - `libculprit` registration events: `culprit:reg pid= tid= name= prio= period_us= budget_us=`
  - the `pidin` snapshot
  - `THREAD_CREATE` and `SCHED_SET` arguments
- **Cycles.** `culprit:cb` and `culprit:ce` user events give each cycle's release, start and end, and so its lateness and whether it missed the deadline.
- **Inferred cycles** (`culprit/infer.py`), when there are no markers. Threads woken by the kernel's `clock_cpu_N` threads at a steady period are periodic loops:
  - the period comes from the median gap between wake-ups, refined by a fit through the earliest wake-ups (wake-ups are only ever late);
  - a cycle runs from its release until the thread next waits for the timer.
- **Per-moment priority.** Each interval keeps the priority QNX logged on the event that started it. QNX 8.0 logs a fresh `THREADY` when a mutex owner is boosted, so inheritance is visible.
- **Flows.** `culprit:fb` / `culprit:fe` give a piece of data's origin (e.g. a sample's release) and the time it was acted on, possibly in another thread.
- **Lost buffers.** Each CPU numbers its `CONTROL :BUFFER` events, so a jump in the sequence marks lost trace data on that CPU.

## Detectors

1. **Deadline miss.** The cycle's end is later than its release plus its deadline (by default, the period).
2. **Blame chain** (the core). For each missed cycle, walk every non-running span of the watched thread and attribute the lost time:
   - `READY` → who held the CPU. A lower-priority holder points to an inversion further up the chain; a higher-priority holder means a priority-assignment problem.
   - `SEM` / `MUTEX` / `CONDVAR` → find the thread that released the object (post or unlock on the same `sync_p`), then recurse into *its* timeline for the same span.
   - `REPLY` / `SEND` → find the server thread through the `COMM` events, then recurse.

   The result is a tree whose leaves account for the lost time. For example: "control lost 6.1 ms: blocked on sem 0x8040 held by telemetry (prio 10), which was preempted by planner (prio 25) for 5.9 ms."
3. **Priority inversion.** A blame chain where a thread whose priority falls between the waiter's and the holder's ran while the holder waited. Classified by mechanism: semaphore, fixed-priority channel, or mutex without priority inheritance.
   In a longer chain, the inversion is pinned on the first link where priority fell below the culprit's:
   - Semaphores, condition variables, joins and pulses never pass priority on.
   - Mutexes and messages do, unless the thread at the other end is seen ready or running below the culprit.
3b. **Other causes along the chain.**
   - Event-driven waits: a `RECEIVE` ended by an application thread's pulse or message is followed into that thread, giving late input, input not ready yet, or inversion through an event.
   - Waits on the system: `INTR` (hardware), `WAITPAGE` / `STACK` (page faults), `WAITTHREAD`, `NET_*` (Qnet), `STOPPED`.
   - The victim's own timer waits: the release wait (late wake-up) versus a sleep it chose mid-cycle.
   - Execution overruns: compared with the thread's usual cycle, measured from each cycle's own start.
   - Flows: blamed back from the last stage over the whole origin-to-end window; a last stage that only polls on its timer is a sampling delay.
   - Notes: other CPUs idle while a thread waited, and cycles overlapping lost trace buffers. Mostly-lost cycles are not guessed at.
4. **Scheduling latency.** The delay from `READY` to `RUNNING` per thread, as p50, p99 and max.
5. **CPU hog.** Each thread's share of the CPU in the window around a miss.
6. **Interrupt pressure.** Time between `INT_ENTR` and `INT_EXIT` per window.

## The AI layer

Diagnosis is deterministic, so it works with no API key. The AI turns it into answers.

- **`culprit explain`.** Sends findings JSON to Claude, plus optional source context: with `--src`, Culprit greps for `sem_wait`, `ChannelCreate`, `pthread_attr_setschedparam` and so on near the culprit threads. Claude writes the root cause and a concrete fix, quoting the measured numbers. With no key, a rule-based template produces a shorter version.
- **`culprit ask`.** Chat with your trace. Claude never sees a raw dump. It calls tools over the model, for example:
  - `list_findings()`
  - `thread_timeline(tid, t0, t1)`
  - `blame(cycle)`
  - `who_ran(cpu, t0, t1)`
  - `sync_history(sync_p)`
  - `latency_stats(tid)`

  This answers questions like "Why does cycle 412 look different from the others?"

## Outputs

- A terminal summary: misses, the top culprits, and blame trees.
- A single-file HTML report: per-thread swimlanes, misses highlighted, the blame chain drawn over the timeline, and the AI explanation.
- `culprit export --perfetto`: Chrome-JSON trace that opens in ui.perfetto.dev.
- `culprit diff base new --max-p99-regression 10%`: fails CI (non-zero exit) when latency gets worse. Ships with a GitHub Action that runs on committed traces.

## The demo app: `target/demo/armctl`

A simulated robot-joint controller. All threads are pinned to CPU 0 with `ThreadCtl(_NTO_TCTL_RUNMASK)` so they contend for one core.

| Thread | Priority | Period | Work |
|---|---|---|---|
| control | 40 | 5 ms | Asks the `sensor` server for a reading (`MsgSend`), updates shared state under a lock, computes for 300 µs. Emits cycle markers. |
| sensor server | 12 (idle) | n/a | Replies to sensor requests (80 µs of work) |
| telemetry | 10 | 20 ms | Holds the state lock for 1.5 ms while it serializes a snapshot |
| planner | 25 | 40 ms, phase +1 ms | 10 ms CPU burst |

`--bug` picks the planted defect. The symptom is the same every time: about 6 ms late, once every 40 ms. The root cause differs:

| `--bug=` | Change | Culprit should say |
|---|---|---|
| `none` | mutex with priority inheritance, normal channel | No misses. Used as the baseline for `diff`. |
| `sem` | state lock is a `sem_t` | Inversion: telemetry, holding the semaphore, was preempted by planner |
| `fixedprio` | sensor channel made with `_NTO_CHF_FIXED_PRIORITY` | Inversion: the sensor server ran at fixed priority 12, behind planner |
| `prio` | planner at priority 45 | Priority assignment: planner outranks control |

The video's core beat: **three runs, the same symptom, three different root causes, and Culprit names each one correctly.**

## Unknowns to settle on the first real capture

- The exact labels and arguments for semaphore and mutex kernel calls in wide mode (`SYNC_SEM_WAIT`? `SYNC_MUTEX_LOCK owner:`?).
- How `traceprinter` prints user string events (`USREVENT`?). Culprit's markers carry `culprit:` key=value text so the parser doesn't depend on that layout.
- Whether `tracelogger -s N` needs `-n 0` to run for the full N seconds.
- Where the host `traceprinter` binary lives in SDP 8.0, and whether it needs the licence at run time on the host.
- Whether 1 ms timer resolution keeps the planned phase offsets.

## Plan (deadline 15 Dec 2026; check the exact time on Devpost)

| Day | Who | Work |
|---|---|---|
| 4–5 Dec | Aaryan | myQNX account and free licence; WSL2; QNX Software Center and SDP 8.0 in WSL2; boot a QEMU image |
| 4–5 Dec | Claude | Repo scaffold, demo app, `libculprit`, capture script, parser against the documented format |
| 6 Dec | both | First real capture of all four `--bug` modes; fix the parser against real output; commit the sample traces |
| 7–8 Dec | Claude | Model, detectors and blame chains; terminal output; tests on real traces |
| 9 Dec | Claude | HTML report and Perfetto export |
| 10 Dec | Claude | `explain` and `ask` with Claude |
| 11 Dec | Claude | `diff` and the CI gate (GitHub Action) |
| 12 Dec | both | README, build and run instructions, codelab tutorial (for the bonus prize) |
| 13 Dec | Aaryan | Record the video (under 3 min) and upload it to YouTube |
| 14 Dec | Aaryan | Public repo and LICENSE check, then submit on Devpost |
| 15 Dec | n/a | Buffer |

## How this maps to the judging criteria

- **Technological implementation.**
  - Target code that only makes sense on QNX: pulses, channels, `_NTO_CHF_FIXED_PRIORITY`, `ThreadCtl` runmask, `TraceEvent` user events.
  - A parser and causal model built on QNX's own trace format.
  - It runs on real QNX 8.0 traces.
- **Design.** One command from `.kev` to answer. An HTML report, a Perfetto export and a CI gate make it a product, not a script.
- **Potential impact.** Timing bugs are the most expensive class of bug in QNX's markets: automotive, medical and robotics. Culprit cuts diagnosis from hours to seconds, and the CI gate stops regressions before they ship.
- **Innovation and AI creativity.** Diagnosis is a deterministic causal analysis, so it can't hallucinate a cause. Claude explains it and answers follow-up questions by calling tools over the trace model, instead of guessing from raw text.
