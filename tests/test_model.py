from culprit.model import build
from culprit.parse import parse_text

from tracebuilder import sem_inversion

US = 1_000
CONTROL, TELEMETRY, PLANNER, IDLE = (100, 4), (100, 2), (100, 3), (1, 1)


def model():
    return build(parse_text(sem_inversion(), source="sem_inversion"))


def test_timestamps_survive_the_32bit_wrap():
    m = model()
    ns = [e.ns for e in m.trace.events]
    assert ns == sorted(ns)
    assert m.trace.duration_ns == 11_420 * US


def test_names_priorities_and_process():
    m = model()
    assert m.threads[CONTROL].name == "control" and m.threads[CONTROL].prio == 40
    assert m.threads[PLANNER].prio == 25 and m.threads[TELEMETRY].prio == 10
    assert m.threads[CONTROL].deadline_us == 5000
    assert m.processes[100] == "armctl"
    assert m.label(CONTROL) == "control (armctl 100/4, prio 40)"
    assert [t.name for t in m.find_threads("planner")] == ["planner"]


def test_semaphore_wait_has_call_and_waker():
    m = model()
    sem = [iv for iv in m.threads[CONTROL].intervals if iv.state == "SEM"]
    assert len(sem) == 1
    iv = sem[0]
    assert (iv.start, iv.end) == (5_110 * US, 11_110 * US)
    assert iv.call is not None and iv.call.name == "SYNC_SEM_WAIT"
    assert iv.call.args["sync_p"] == "0x00008040"
    assert iv.waker.kind == "thread" and iv.waker.key == TELEMETRY


def test_timer_wakeups_come_from_interrupts():
    m = model()
    recv = [iv for iv in m.threads[CONTROL].intervals if iv.state == "RECEIVE" and not iv.open]
    assert recv[0].waker.kind == "irq"
    assert recv[0].waker.vector == "0x00000000"


def test_who_ran_while_control_was_blocked():
    m = model()
    ran = m.who_ran(0, 5_110 * US, 11_110 * US)
    assert ran[0] == (PLANNER, 5_990 * US)
    assert ran[1] == (TELEMETRY, 10 * US)


def test_telemetry_was_ready_but_starved():
    m = model()
    states = m.threads[TELEMETRY].time_in_states(5_110 * US, 11_110 * US)
    assert states["READY"] == 5_990 * US
    assert max(m.threads[TELEMETRY].ready_latencies()) == 10_000 * US


def test_cycles_and_deadline_miss():
    m = model()
    c0, c1 = [c for c in m.cycles if c.key == CONTROL]
    assert c0.release_ns == 100 * US and c0.response_ns == 400 * US and not c0.missed
    assert c1.release_ns == 5_100 * US and c1.start_latency_ns == 5 * US
    assert c1.response_ns == 6_300 * US and c1.missed and c1.overrun_ns == 1_300 * US


def test_kernel_calls_attributed_to_running_thread():
    m = model()
    assert m.threads[CONTROL].kernel_calls == 5
    assert m.threads[TELEMETRY].kernel_calls == 3
    assert m.threads[PLANNER].kernel_calls == 1
