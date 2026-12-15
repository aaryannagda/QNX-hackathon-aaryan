"""Edge cases of the parser, the model, loop inference and the explanations."""

import pytest

from culprit.blame import analyze
from culprit.explain import _cpu_list, _who, describe
from culprit.fmt import fmt_ns, percentile
from culprit.infer import infer_cycles
from culprit.model import Flow, build
from culprit.parse import parse_text

from simulate import armctl, overrun, pipeline
from tracebuilder import MONO0, TraceBuilder, sem_inversion

CPS = "TRACE_CYCLES_PER_SEC:: 1000000000\n"


def _model(text):
    return build(parse_text(text))


def _cb(b, us, seq, release_us):
    b.user(us, f"culprit:cb pid=100 tid=4 seq={seq} release_ns={MONO0 + release_us * 1000} now_ns={MONO0 + us * 1000}")


def _ce(b, us, seq):
    b.user(us, f"culprit:ce pid=100 tid=4 seq={seq} now_ns={MONO0 + us * 1000}")


def _control_trace(cycle1):
    """control (40, 5 ms) runs cycle 0 normally; ``cycle1(b)`` writes what happens from 5100 us."""
    b = TraceBuilder()
    b.proc(0, 100, "/tmp/armctl")
    b.th(0, "RUNNING", 1, 1, prio=0)
    b.th(0, "RECEIVE", 100, 4, prio=40)
    b.user(1, "culprit:reg pid=100 tid=4 name=control prio=40 policy=fifo period_us=5000 deadline_us=5000")
    b.irq_enter(100).th(100, "READY", 100, 4, prio=40).irq_exit(100)
    b.th(100, "READY", 1, 1, prio=0).th(100, "RUNNING", 100, 4, prio=40)
    _cb(b, 105, 0, 100)
    _ce(b, 400, 0)
    b.kcall(405, "MSG_RECEIVEV", 14, chid="0x00000002").th(405, "RECEIVE", 100, 4, prio=40)
    b.th(405, "RUNNING", 1, 1, prio=0)
    b.irq_enter(5100).th(5100, "READY", 100, 4, prio=40).irq_exit(5100)
    b.th(5100, "READY", 1, 1, prio=0).th(5100, "RUNNING", 100, 4, prio=40)
    _cb(b, 5105, 1, 5100)
    cycle1(b)
    return b.text()


# ------------------------------------------------------------------ blame engine


def test_a_holder_with_no_events_is_unexplained_not_guessed():
    # control waits on a semaphore that logger posts, but the trace has no events for
    # logger until 11.0 ms (it started tracing late, or its events were filtered out).
    def cycle1(b):
        b.user(2, "culprit:reg pid=100 tid=2 name=logger prio=10 policy=fifo period_us=0 deadline_us=0")
        b.kcall(5110, "SYNC_SEM_WAIT", 108, sync_p="0x00008040").th(5110, "SEM", 100, 4, prio=40)
        b.th(5110, "RUNNING", 1, 1, prio=0)
        b.th(11000, "READY", 1, 1, prio=0).th(11000, "RUNNING", 100, 2, prio=10)
        b.kcall(11110, "SYNC_SEM_POST", 107, sync_p="0x00008040").th(11110, "READY", 100, 4, prio=40)
        b.th(11110, "READY", 100, 2, prio=10).th(11110, "RUNNING", 100, 4, prio=40)
        _ce(b, 11400, 1)

    model = _model(_control_trace(cycle1))
    (r,) = analyze(model)
    f = r.findings[0]
    assert f.cause == "unknown"
    d = describe(model, f)
    assert d["title"] == "Unexplained delay"
    assert d["chain"][-1].endswith("logger (prio 10), which posts it, has no events in the trace for 5.89 ms")


def test_overrun_with_too_few_cycles_to_compare_uses_the_plain_text():
    def cycle1(b):  # runs 6.3 ms straight
        _ce(b, 11400, 1)

    model = _model(_control_trace(cycle1))
    (r,) = analyze(model)
    f = r.findings[0]
    assert f.cause == "execution"
    assert describe(model, f)["why"].startswith("control's own code ran for 6.30 ms")


def test_quiet_slow_path_says_what_a_kernel_trace_cannot_show():
    model = _model(overrun("quiet_slow_path"))
    (r,) = analyze(model)
    d = describe(model, r.findings[0])
    assert "made no extra kernel calls" in d["why"] and "cache misses" in d["why"]
    assert "occasional slow path" in d["fix"]


def test_moderate_overrun_gets_the_general_advice():
    model = _model(overrun("moderate"))
    (r,) = analyze(model)
    d = describe(model, r.findings[0])
    assert "1.9 times its usual 3.00 ms" in d["why"]
    assert d["fix"].startswith("Profile the loop body")


def test_note_for_a_thread_that_also_runs_on_another_cpu():
    def elsewhere(b):
        # After the run, telemetry spends 50 ms on CPU 2: its runmask is not just CPU 0.
        b.th(200_000, "READY", 1, 3, cpu=2, prio=0).th(200_000, "RUNNING", 100, 2, cpu=2, prio=10)
        b.th(250_000, "RECEIVE", 100, 2, cpu=2, prio=10).th(250_000, "RUNNING", 1, 3, cpu=2, prio=0)

    model = _model(armctl("sem", ncpu=4, after=elsewhere))
    (r,) = analyze(model)
    note = describe(model, r.findings[0])["note"]
    assert "CPUs 1-3 were idle" in note
    assert "telemetry has run on CPUs 0 and 2; check that its runmask includes the idle ones." in note


# ---------------------------------------------------------------- explanations


def test_cpu_lists_and_names_without_a_priority():
    assert _cpu_list([2]) == "CPU 2"
    assert _cpu_list([1, 2, 3]) == "CPUs 1-3"
    assert _cpu_list([1, 3, 5]) == "CPUs 1, 3 and 5"
    model = _model(sem_inversion())  # its idle thread's events carry no priority
    assert _who(model, (1, 1)) == "1/1"
    assert _who(model, (1, 1), 7) == "1/1 (prio 7)"
    assert _who(model, None) == "an unknown thread"


def test_number_formatting():
    assert fmt_ns(None) == "-"
    assert fmt_ns(812) == "812 ns"
    assert fmt_ns(41_300) == "41.3 us"
    assert fmt_ns(6_420_000) == "6.42 ms"
    assert fmt_ns(3_512_000_000) == "3.512 s"
    assert percentile([], 50) is None
    assert percentile([5, 1, 3], 50) == 3


# ------------------------------------------------------------------- inference


def test_irregular_wakeups_are_not_taken_for_a_loop():
    b = TraceBuilder()
    b.th(0, "RUNNING", 1, 1, prio=0)
    t = 0
    for i in range(40):
        b.th(t, "RECEIVE", 100, 7, prio=20)
        t += 1000 + (i * 7919) % 4000  # gaps between 1 and 5 ms, no pattern
        b.irq_enter(t).th(t, "READY", 100, 7, prio=20).irq_exit(t).th(t, "RUNNING", 100, 7, prio=20)
        t += 50
    model = _model(b.text())
    assert infer_cycles(model) == []


def test_loops_released_by_another_thread_are_not_inferred():
    text = pipeline("inversion", end_us=1_000_000)
    model = _model("".join(l for l in text.splitlines(keepends=True) if "culprit:" not in l))
    found = {i.key for i in infer_cycles(model)}
    assert found == {(100, 1), (100, 3)}  # sampler and planner; not filter or control


# ----------------------------------------------------------------------- model


def test_state_at_and_flow_latency():
    model = _model(sem_inversion())
    control = model.threads[(100, 4)]
    assert control.state_at(6_000_000).state == "SEM"
    assert control.state_at(-1) is None
    done = Flow("f", 1, (100, 1), origin_ns=100, deadline_ns=50, end_key=(100, 4), end_ns=200)
    assert done.latency_ns == 100 and done.missed
    open_ = Flow("f", 2, (100, 1), origin_ns=100, deadline_ns=50)
    assert open_.latency_ns is None and not open_.missed


def test_marks_names_from_any_event_and_a_late_registration():
    b = TraceBuilder()
    b.th(0, "RUNNING", 100, 4, prio=40)
    b.raw(f"{b._t(1, 0)} SYSTEM  :THREAD_NAME pid:100 tid:9 name:worker")
    b.user(2, "culprit:mark pid=100 tid=4 text=snapshot start")
    _cb(b, 3, 0, 3)
    b.user(4, "culprit:reg pid=100 tid=4 name=control prio=40 policy=fifo period_us=5000 deadline_us=5000")
    _ce(b, 10, 0)
    model = _model(b.text())
    assert model.threads[(100, 9)].name == "worker"
    assert [m.text for m in model.marks] == ["snapshot start"]
    (c,) = model.cycles
    assert c.deadline_ns == 5_000_000  # filled in from the registration that came after the cycle began


# ---------------------------------------------------------------------- parser


def test_events_before_the_first_time_anchor_belong_before_the_wrap():
    tr = parse_text(
        CPS
        + "t:0xfffffff0 CPU:00 THREAD  :THRUNNING pid:1 tid:1\n"
        + "t:0x00000010 CPU:00 CONTROL :TIME msb:0x00000005 lsb(offset):0x00000010\n"
        + "t:0x00000020 CPU:00 THREAD  :THREADY pid:1 tid:1\n"
    )
    assert [e.cycles for e in tr.events] == [(4 << 32) | 0xFFFFFFF0, (5 << 32) | 0x10, (5 << 32) | 0x20]


def test_a_time_anchor_printed_just_after_its_wrap():
    tr = parse_text(
        CPS
        + "t:0x00000005 CPU:00 CONTROL :TIME msb:0x00000007 lsb(offset):0xfffffff0\n"
        + "t:0x00000009 CPU:00 THREAD  :THREADY pid:1 tid:1\n"
    )
    assert [e.cycles for e in tr.events] == [(8 << 32) | 5, (8 << 32) | 9]


def test_an_unreadable_time_anchor_and_an_unknown_event_class():
    tr = parse_text(
        CPS
        + "t:0x00000100 CPU:00 THREAD  :THRUNNING pid:1 tid:1\n"
        + "t:0x00000200 CPU:00 CONTROL :TIME msb:zz lsb(offset):0x00000200\n"
        + "t:0x00000300 CPU:00 ???\n"
    )
    assert [e.cycles for e in tr.events] == [0x100, 0x200, 0x300]
    assert tr.events[-1].cls == "UNKNOWN"
    assert tr.cycles_to_ns(2_000_000_000) == 2_000_000_000


@pytest.mark.parametrize("cpus, expected", [([0, 2], "CPUs 0 and 2"), ([4, 5, 6, 7], "CPUs 4-7")])
def test_cpu_list_forms(cpus, expected):
    assert _cpu_list(cpus) == expected


def test_what_woke_a_wait_timer_or_hardware():
    from culprit.blame import Node, _wake_kind

    b = TraceBuilder()
    for tid, name in ((20, "clock_cpu_0"), (21, "intr_dev0"), (22, "pf")):
        b.th(0, "RUNNING", 1, tid, prio=254)
        b.raw(f"{b._t(1, 0)} SYSTEM  :THREAD_NAME pid:1 tid:{tid} name:{name}")
    model = _model(b.text())

    def wait(state, holder=None):
        return Node("blocked", (100, 4), 0, 10, 10, state=state, holder=holder)

    assert _wake_kind(model, wait("INTR")) == "interrupt"
    assert _wake_kind(model, wait("NANOSLEEP", (1, 21))) == "timer"
    assert _wake_kind(model, wait("RECEIVE")) == "timer"  # nobody known: the old default
    assert _wake_kind(model, wait("RECEIVE", (1, 20))) == "timer"
    assert _wake_kind(model, wait("RECEIVE", (1, 21))) == "interrupt"
    assert _wake_kind(model, wait("RECEIVE", (1, 22))) == "timer"  # unknown kernel thread: the old default


def test_lost_buffers_on_several_cpus_are_merged():
    from culprit.model import TraceGap

    model = _model(sem_inversion())
    model.gaps = [TraceGap(0, 100, 300, 1), TraceGap(1, 200, 400, 2), TraceGap(2, 500, 600, 1)]
    assert model.gap_overlap(0, 1000) == 400  # [100, 400) and [500, 600)
    assert model.gap_overlap(250, 550) == 200
    assert [g.cpu for g in model.gaps_in(350, 510)] == [1, 2]


def test_small_model_lookups():
    model = _model(sem_inversion())
    assert model.thread((100, 4)) is model.threads[(100, 4)]
    assert model.label(None) == "unknown" and model.short(None) == "unknown"
    assert model.cpus_used((9, 9)) == set()
    c = model.cycles[0]
    c.deadline_ns = None
    assert c.overrun_ns == 0 and not c.missed
