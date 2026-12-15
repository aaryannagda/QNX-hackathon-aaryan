"""Write traceprinter-style text for tests and examples.

The line layout follows the examples in the QNX 8.0 System Analysis Toolkit
docs. Times are given in microseconds from the start of the trace. The
builder starts the cycle counter just below a 32-bit boundary, so every
scenario longer than about 1 ms also exercises timestamp unwrapping.

Only the user-event layout (``USREVENT``) is a guess. The parser does not
depend on it, because it searches for the ``culprit:`` text.
"""

from __future__ import annotations


class TraceBuilder:
    def __init__(
        self,
        cps: int = 1_000_000_000,
        ncpu: int = 1,
        msb: int = 0x37B0,
        lsb0: int = 0xFFF0_0000,
        buffer_us: float | None = None,
        lose: tuple[float, float] | None = None,
    ):
        """``buffer_us``: write a CONTROL BUFFER event (numbered per CPU, like QNX) every
        ``buffer_us``. ``lose``: drop every event and buffer marker in [start, end) us, as if
        those trace buffers overflowed."""
        self.cps = cps
        self.base = (msb << 32) | lsb0
        self.buffer_us = buffer_us or (500.0 if lose else None)
        self.lose = lose
        self._next_buf = 0.0
        self._seq = 0
        self._drop = False
        self.lines = [
            "TRACEPRINTER version 1.02",
            "TRACEPARSER LIBRARY version 1.02",
            " -- HEADER FILE INFORMATION -- ",
            "       TRACE_FILE_NAME:: synthetic.kev",
            "       TRACE_VER_MAJOR:: 1",
            "       TRACE_VER_MINOR:: 01",
            "   TRACE_LITTLE_ENDIAN:: TRUE",
            "        TRACE_ENCODING:: 16 byte events",
            f"  TRACE_CYCLES_PER_SEC:: {cps}",
            f"         TRACE_CPU_NUM:: {ncpu}",
            "TRACE_TRACELOGGER_ARGS:: tracelogger -w -n 0 -s 4 -f trace.kev",
            " -- KERNEL EVENTS -- ",
        ]
        self.time(0)

    def _cycles(self, us: float) -> int:
        return self.base + round(us * self.cps / 1_000_000)

    def _stamp(self, us: float, cpu: int) -> str:
        return f"t:0x{self._cycles(us) & 0xFFFFFFFF:08x} CPU:{cpu:02d}"

    def _lost(self, us: float) -> bool:
        return self.lose is not None and self.lose[0] <= us < self.lose[1]

    def _t(self, us: float, cpu: int) -> str:
        if self.buffer_us:
            while us >= self._next_buf:
                self._seq += 1
                if not self._lost(self._next_buf):
                    self.lines.append(
                        f"{self._stamp(self._next_buf, 0)} CONTROL         :BUFFER             "
                        f"sequence = {self._seq}, num_events = 100"
                    )
                self._next_buf += self.buffer_us
        self._drop = self._lost(us)
        return self._stamp(us, cpu)

    def raw(self, line: str) -> "TraceBuilder":
        if self._drop:  # the event this line belongs to fell in a lost buffer
            self._drop = False
            return self
        self.lines.append(line)
        return self

    def time(self, us: float, cpu: int = 0) -> "TraceBuilder":
        c = self._cycles(us)
        return self.raw(f"{self._t(us, cpu)} CONTROL :TIME msb:0x{c >> 32:08x} lsb(offset):0x{c & 0xFFFFFFFF:08x}")

    def proc(self, us: float, pid: int, name: str, ppid: int = 1, cpu: int = 0) -> "TraceBuilder":
        self.raw(f"{self._t(us, cpu)} PROCESS :PROCCREATE_NAME")
        self.raw(f"                      ppid:{ppid}")
        self.raw(f"                       pid:{pid}")
        return self.raw(f"                      name:{name}")

    def th(self, us: float, state: str, pid: int, tid: int, cpu: int = 0, prio: int | None = None) -> "TraceBuilder":
        p = f"priority:{prio} policy:1 " if prio is not None else ""
        return self.raw(f"{self._t(us, cpu)} THREAD  :TH{state:<12} pid:{pid} tid:{tid} {p}")

    def kcall(self, us: float, name: str, num: int, cpu: int = 0, **args: object) -> "TraceBuilder":
        a = " ".join(f"{k}:{v}" for k, v in args.items())
        return self.raw(f"{self._t(us, cpu)} KER_CALL:{name}/{num:02d} {a}".rstrip())

    def kexit(self, us: float, name: str, num: int, cpu: int = 0, **args: object) -> "TraceBuilder":
        a = " ".join(f"{k}:{v}" for k, v in args.items())
        return self.raw(f"{self._t(us, cpu)} KER_EXIT:{name}/{num:02d} {a}".rstrip())

    def irq_enter(self, us: float, vector: int = 0, cpu: int = 0) -> "TraceBuilder":
        return self.raw(f"{self._t(us, cpu)} INT_ENTR:0x{vector:08x} ({vector})       IP:0xf008433e")

    def irq_exit(self, us: float, vector: int = 0, cpu: int = 0) -> "TraceBuilder":
        return self.raw(f"{self._t(us, cpu)} INT_EXIT:0x{vector:08x} ({vector}) inkernel:0x00000f01")

    def user(self, us: float, text: str, cpu: int = 0, code: int = 101) -> "TraceBuilder":
        return self.raw(f'{self._t(us, cpu)} USREVENT:EVENT:{code}, STR:"{text}"')

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


# Monotonic-clock origin used by the synthetic app (arbitrary).
MONO0 = 7_000_000_000


def interrupt_storm(kind: str = "isr") -> str:
    """control (prio 40, 5 ms) is released at 5100 us but interrupt work holds CPU 0 for 6 ms.

    kind="isr": as INT_ENTR/INT_EXIT around a 6 ms handler, with the CPU otherwise idle.
    kind="kernel": as QNX 8.0 shows it, a procnto thread (pid 1, prio 254) running for 6 ms.
    """
    b = TraceBuilder()
    b.proc(0, 100, "/tmp/armctl")
    b.th(0, "RUNNING", 1, 1, prio=0)
    b.th(0, "RECEIVE", 100, 4, prio=40)
    b.user(1, "culprit:reg pid=100 tid=4 name=control prio=40 policy=fifo period_us=5000 deadline_us=5000")
    # Cycle 0: normal.
    b.irq_enter(100).th(100, "READY", 100, 4, prio=40).irq_exit(100)
    b.th(100, "READY", 1, 1, prio=0).th(100, "RUNNING", 100, 4, prio=40)
    b.user(105, f"culprit:cb pid=100 tid=4 seq=0 release_ns={MONO0 + 100_000} now_ns={MONO0 + 105_000}")
    b.user(400, f"culprit:ce pid=100 tid=4 seq=0 now_ns={MONO0 + 400_000}")
    b.kcall(405, "MSG_RECEIVEV", 14, chid="0x00000002").th(405, "RECEIVE", 100, 4, prio=40)
    b.th(405, "RUNNING", 1, 1, prio=0)
    # Cycle 1: released at 5100 us, held off until 11100 us.
    if kind == "isr":
        b.irq_enter(5100).th(5100, "READY", 100, 4, prio=40)
        b.irq_exit(11100)
        b.th(11100, "READY", 1, 1, prio=0)
    else:
        b.irq_enter(5100).th(5100, "READY", 100, 4, prio=40).irq_exit(5100)
        b.th(5100, "READY", 1, 1, prio=0).th(5100, "RUNNING", 1, 20, prio=254)
        b.th(11100, "INTR", 1, 20, prio=254)
    b.th(11100, "RUNNING", 100, 4, prio=40)
    b.user(11105, f"culprit:cb pid=100 tid=4 seq=1 release_ns={MONO0 + 5_100_000} now_ns={MONO0 + 11_105_000}")
    b.user(11400, f"culprit:ce pid=100 tid=4 seq=1 now_ns={MONO0 + 11_400_000}")
    b.kcall(11405, "MSG_RECEIVEV", 14, chid="0x00000002").th(11405, "RECEIVE", 100, 4, prio=40)
    b.th(11405, "RUNNING", 1, 1, prio=0)
    return b.text()


def sem_inversion() -> str:
    """armctl --bug=sem, two control cycles on one CPU.

    pid 100 = armctl: tid 2 telemetry (prio 10), tid 3 planner (prio 25),
    tid 4 control (prio 40, 5 ms period). pid 1 tid 1 = idle.

    Cycle 0 (release 100 us) is clean. Telemetry then takes the semaphore at
    510 us and is preempted by the planner at 1100 us. Cycle 1 (release 5100 us)
    blocks on the semaphore at 5110 us until the planner finishes at 11100 us
    and telemetry posts at 11110 us. Cycle 1 ends at 11400 us: a response of
    6.3 ms against a 5 ms deadline.
    """
    S = "0x00008040"
    b = TraceBuilder()
    b.proc(0, 100, "/tmp/armctl")
    b.th(0, "RUNNING", 1, 1)
    for tid in (2, 3, 4):
        b.th(0, "RECEIVE", 100, tid)
    b.user(1, "culprit:reg pid=100 tid=2 name=telemetry prio=10 policy=fifo period_us=20000 deadline_us=0")
    b.user(2, "culprit:reg pid=100 tid=3 name=planner prio=25 policy=fifo period_us=40000 deadline_us=0")
    b.user(3, "culprit:reg pid=100 tid=4 name=control prio=40 policy=fifo period_us=5000 deadline_us=5000")

    # Cycle 0: control and telemetry are both released by the timer at 100 us.
    b.irq_enter(100).th(100, "READY", 100, 4).th(100, "READY", 100, 2).irq_exit(100)
    b.th(100, "READY", 1, 1).th(100, "RUNNING", 100, 4)
    b.user(105, f"culprit:cb pid=100 tid=4 seq=0 release_ns={MONO0 + 100_000} now_ns={MONO0 + 105_000}")
    b.kcall(110, "SYNC_SEM_WAIT", 108, sync_p=S, try_op=0)
    b.kcall(120, "SYNC_SEM_POST", 107, sync_p=S)
    b.user(500, f"culprit:ce pid=100 tid=4 seq=0 now_ns={MONO0 + 500_000}")
    b.kcall(505, "MSG_RECEIVEV", 14, chid="0x00000002").th(505, "RECEIVE", 100, 4).th(505, "RUNNING", 100, 2)

    # Telemetry takes the semaphore; the planner preempts it while it holds it.
    b.kcall(510, "SYNC_SEM_WAIT", 108, sync_p=S, try_op=0)
    b.irq_enter(1100).th(1100, "READY", 100, 3).irq_exit(1100)
    b.th(1100, "READY", 100, 2).th(1100, "RUNNING", 100, 3)

    # Cycle 1: control preempts the planner, then blocks on the semaphore.
    b.irq_enter(5100).th(5100, "READY", 100, 4).irq_exit(5100)
    b.th(5100, "READY", 100, 3).th(5100, "RUNNING", 100, 4)
    b.user(5105, f"culprit:cb pid=100 tid=4 seq=1 release_ns={MONO0 + 5_100_000} now_ns={MONO0 + 5_105_000}")
    b.kcall(5110, "SYNC_SEM_WAIT", 108, sync_p=S, try_op=0).th(5110, "SEM", 100, 4).th(5110, "RUNNING", 100, 3)

    # The planner's burst ends; telemetry finally runs and posts.
    b.kcall(11100, "MSG_RECEIVEV", 14, chid="0x00000003").th(11100, "RECEIVE", 100, 3).th(11100, "RUNNING", 100, 2)
    b.kcall(11110, "SYNC_SEM_POST", 107, sync_p=S).th(11110, "READY", 100, 4)
    b.th(11110, "READY", 100, 2).th(11110, "RUNNING", 100, 4)
    b.user(11400, f"culprit:ce pid=100 tid=4 seq=1 now_ns={MONO0 + 11_400_000}")
    b.kcall(11410, "MSG_RECEIVEV", 14, chid="0x00000002").th(11410, "RECEIVE", 100, 4).th(11410, "RUNNING", 100, 2)
    b.kcall(11420, "MSG_RECEIVEV", 14, chid="0x00000004").th(11420, "RECEIVE", 100, 2).th(11420, "RUNNING", 1, 1)
    return b.text()
