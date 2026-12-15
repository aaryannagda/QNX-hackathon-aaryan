import json
from functools import lru_cache

import pytest

from culprit.blame import analyze, diagnose_cycle, primary
from culprit.cli import main
from culprit.explain import describe, report_to_dict
from culprit.model import build
from culprit.parse import parse_text

from simulate import armctl, chain, event, misc, overrun, pipeline, system
from tracebuilder import interrupt_storm, sem_inversion

CONTROL, SENSOR, TELEMETRY, PLANNER = (100, 4), (100, 1), (100, 2), (100, 3)


@lru_cache(maxsize=None)
def trace_text(bug, **kw):
    return armctl(bug, **kw)


def report(bug, **kw):
    model = build(parse_text(trace_text(bug, **kw), source=f"sim-{bug}"))
    (r,) = analyze(model)
    return model, r


def test_none_has_no_misses():
    _, r = report("none")
    assert len(r.cycles) == 40
    assert r.missed == [] and r.findings == []


@pytest.mark.parametrize(
    "bug, cause, mechanism, culprit, holder",
    [
        ("sem", "inversion", "semaphore", PLANNER, TELEMETRY),
        ("fixedprio", "inversion", "fixed_priority_server", PLANNER, SENSOR),
        ("prio", "preemption", None, PLANNER, None),
    ],
)
def test_same_symptom_different_root_cause(bug, cause, mechanism, culprit, holder):
    _, r = report(bug)
    assert len(r.missed) == 5  # one per planner burst (every 40 ms over 200 ms)
    assert len(r.findings) == 1
    f = r.findings[0]
    assert (f.cause, f.mechanism, f.culprit, f.holder) == (cause, mechanism, culprit, holder)
    assert len(f.cycles) == 5
    # Each miss loses roughly the planner's burst.
    assert all(5_800_000 < lost < 6_100_000 for lost in f.lost)


def test_semaphore_finding_names_the_object_and_call():
    model, r = report("sem")
    f = r.findings[0]
    assert f.state == "SEM" and f.obj == "0x00008040" and f.call == "SYNC_SEM_WAIT"
    d = describe(model, f)
    assert d["title"] == "Priority inversion through a semaphore"
    assert "pthread_mutex_t" in d["fix"]
    assert d["chain"][0].startswith("control (prio 40) was blocked")
    assert "telemetry (prio 10), which posts it" in d["chain"][1]
    assert "planner (prio 25) held the CPU" in d["chain"][2]


def test_fixed_priority_explanation_mentions_the_flag():
    model, r = report("fixedprio")
    d = describe(model, r.findings[0])
    assert "_NTO_CHF_FIXED_PRIORITY" in d["why"] and "_NTO_CHF_FIXED_PRIORITY" in d["fix"]


def test_long_critical_section_is_not_an_inversion():
    # Mutex with priority inheritance works, but telemetry holds the lock for 12 ms.
    _, r = report("none", telem_hold_us=12_000)
    assert r.missed
    f = r.findings[0]
    assert f.cause == "critical_section" and f.holder == TELEMETRY and f.state == "MUTEX"


def test_primary_cause_of_hand_built_trace():
    model = build(parse_text(sem_inversion()))
    late = [c for c in model.cycles if c.missed]
    assert len(late) == 1
    tree, diags = diagnose_cycle(model, late[0])
    d = primary(late[0], diags)
    assert (d.cause, d.mechanism, d.culprit, d.holder) == ("inversion", "semaphore", PLANNER, TELEMETRY)
    assert d.lost_ns == 5_990_000


def test_json_report_is_serializable():
    model, r = report("sem")
    data = json.loads(json.dumps(report_to_dict(model, [r])))
    (t,) = data["threads"]
    assert t["missed"] == 5 and t["cycles"] == 40
    assert t["findings"][0]["title"] == "Priority inversion through a semaphore"
    assert t["worst_cycle"]["tree"]


def chain_report(kind):
    model = build(parse_text(chain(kind), source=kind))
    (r,) = analyze(model)
    return model, r


def test_priority_lost_at_semaphore_before_a_working_mutex():
    # control -SEM-> logger -MUTEX-> flusher (inherits logger's 10), planner (25) runs.
    # The mutex did its job; the semaphore is where control's 40 was lost.
    model, r = chain_report("sem_then_mutex")
    assert r.missed
    f = r.findings[0]
    assert (f.cause, f.mechanism) == ("inversion", "semaphore")
    assert [model.short(k) for k in (f.holder, f.ready, f.culprit)] == ["logger", "flusher", "planner"]
    assert len(f.cycles) == len(r.missed)
    d = describe(model, f)
    assert "logger was itself waiting for flusher" in d["why"]
    assert any("flusher (prio 8, boosted to 10)" in line for line in d["chain"])


def test_priority_lost_at_fixed_server_after_a_working_mutex():
    # control -MUTEX-> client (boosted to 40) -REPLY-> server on a fixed-priority channel (12).
    model, r = chain_report("mutex_then_fixed")
    assert r.missed
    f = r.findings[0]
    assert (f.cause, f.mechanism) == ("inversion", "fixed_priority_server")
    assert [model.short(k) for k in (f.waiter, f.holder, f.culprit)] == ["client", "server", "planner"]
    d = describe(model, f)
    assert d["why"].startswith("control (prio 40) was waiting for client through a mutex, which passes its priority on")
    assert "_NTO_CHF_FIXED_PRIORITY" in d["fix"]


def test_server_shows_inherited_priority_in_chain():
    # In --bug=sem the sensor server runs at its client's priority (40) while serving it.
    model, r = report("sem")
    tree = r.worst_tree
    running_sensor = [n for n in _walk(tree) if n.kind == "running" and n.key == SENSOR]
    assert running_sensor and all(n.prio == 40 for n in running_sensor)


@pytest.mark.parametrize(
    "kind, cause, mechanism, holder, culprit, title",
    [
        # control is released by producer's pulse; planner keeps producer off the CPU.
        ("inversion", "inversion", "event", "producer", "planner", "Priority inversion through an event"),
        # producer sometimes computes for 6 ms before it sends.
        ("slow_producer", "late_input", None, "producer", "producer", "Late input"),
        # producer's own timer fires 5.5 ms after control's cycle is due.
        ("not_ready", "late_wakeup", "upstream", "producer", "producer", "Input not ready yet"),
        # timer-driven control sleeps 5.2 ms inside each cycle (not a late wake-up).
        ("sleep", "sleep", "nanosleep", None, None, "Waiting inside the cycle"),
    ],
)
def test_event_driven_loops_and_mid_cycle_waits(kind, cause, mechanism, holder, culprit, title):
    model = build(parse_text(event(kind), source=kind))
    (r,) = analyze(model)
    assert r.missed
    f = r.findings[0]
    assert (f.cause, f.mechanism) == (cause, mechanism)
    assert (model.short(f.holder) if f.holder else None) == holder
    assert (model.short(f.culprit) if f.culprit else None) == culprit
    assert len(f.cycles) == len(r.missed)
    assert describe(model, f)["title"] == title


@pytest.mark.parametrize(
    "kind, cause, mechanism, holder, title",
    [
        ("driver", "hardware", "chain", "driver", "Waiting on hardware (through driver)"),
        ("own_intr", "hardware", "own", "control", "Waiting on hardware"),
        ("paging", "paging", "own", "control", "Page faults"),
        ("paging_chain", "paging", "chain", "driver", "Page faults (in driver)"),
    ],
)
def test_waits_on_the_system(kind, cause, mechanism, holder, title):
    model = build(parse_text(system(kind), source=kind))
    (r,) = analyze(model)
    assert len(r.missed) == 4  # every 8th cycle is slow
    f = r.findings[0]
    assert (f.cause, f.mechanism, model.short(f.holder)) == (cause, mechanism, holder)
    assert len(f.cycles) == 4
    assert describe(model, f)["title"] == title


def test_timer_threads_are_not_mistaken_for_hardware():
    # Every thread in --bug=sem is released by procnto's clock threads; none of the
    # verdicts may claim a hardware wait.
    _, r = report("sem")
    assert all(f.cause != "hardware" for f in r.findings)


def test_idle_cores_are_pointed_out_on_multicore():
    # 4 CPUs, all of armctl's threads on CPU 0: CPUs 1-3 sat idle while telemetry waited.
    model = build(parse_text(armctl("sem", ncpu=4), source="sim-sem-4cpu"))
    (r,) = analyze(model)
    note = describe(model, r.findings[0])["note"]
    assert note.startswith("While telemetry waited for CPU 0, CPUs 1-3 were idle")
    assert "only ever ran on CPU 0" in note and "_NTO_TCTL_RUNMASK" in note


def test_no_idle_core_note_on_one_cpu():
    model, r = report("sem")
    assert describe(model, r.findings[0])["note"] is None


def test_occasional_slow_path_is_compared_with_the_usual_cycle():
    model = build(parse_text(overrun("slow_path"), source="slow_path"))
    (r,) = analyze(model)
    f = r.findings[0]
    assert f.cause == "execution" and len(f.cycles) == 4
    d = describe(model, f)
    assert "18.7 times its usual 300.0 us" in d["why"]
    assert "the extra ones: 20 MEM_MAP" in d["why"]
    assert "occasional slow path" in d["fix"]


def test_slow_loop_counts_each_cycle_once():
    model = build(parse_text(overrun("slow_loop"), source="slow_loop"))
    (r,) = analyze(model)
    d = describe(model, r.findings[0])
    assert "own code ran 5.20 ms, about its usual 5.20 ms" in d["why"]
    assert "because the cycle before it was still running" in d["why"]
    assert d["fix"].startswith("Every cycle of control takes about this long")


def test_lost_trace_buffers_are_not_guessed_at():
    # Buffers covering 86-88 ms are lost, in the middle of the miss released at 85 ms.
    model = build(parse_text(armctl("sem", lose=(86_000, 88_000)), source="sem-lost"))
    assert [(g.cpu, g.buffers) for g in model.gaps] == [(0, 4)]
    (r,) = analyze(model)
    assert {f.cause: len(f.cycles) for f in r.findings} == {"inversion": 4, "trace_gap": 1}
    d = describe(model, next(f for f in r.findings if f.cause == "trace_gap"))
    assert d["title"] == "Trace data lost"
    assert "4 buffers lost on CPU 0" in d["why"] and "-k" in d["fix"]


def test_small_trace_gap_keeps_the_verdict_but_flags_it():
    model = build(parse_text(armctl("sem", lose=(88_000, 88_500)), source="sem-lost-small"))
    (r,) = analyze(model)
    (f,) = r.findings
    assert f.cause == "inversion" and len(f.cycles) == 5 and f.gap_cycles == 1
    assert "1 of these 5 cycles overlap lost trace data (1 buffer lost on CPU 0)" in describe(model, f)["note"]


def test_cli_warns_about_lost_buffers(tmp_path, capsys):
    p = tmp_path / "lost.txt"
    p.write_text(armctl("sem", lose=(86_000, 88_000)), encoding="utf-8")
    main(["analyze", str(p)])
    assert capsys.readouterr().out.startswith("Warning: the trace lost 4 buffer(s) of events on CPU(s) 0")


def _strip_markers(text):
    return "".join(line for line in text.splitlines(keepends=True) if "culprit:" not in line)


def test_loops_are_found_without_markers():
    from culprit.infer import infer_cycles

    # One simulated second, so even the 40 ms planner wakes the 20+ times inference needs.
    model = build(parse_text(_strip_markers(trace_text("sem", end_us=1_000_000)), source="sem-no-markers"))
    assert model.cycles == []
    found = {i.key: i for i in infer_cycles(model)}
    assert set(found) == {CONTROL, TELEMETRY, PLANNER}  # the sensor server has no timer
    assert found[CONTROL].period_ns == 5_000_000 and found[PLANNER].period_ns == 40_000_000
    reports = {r.key: r for r in analyze(model)}
    r = reports[CONTROL]
    assert len(r.missed) == 25  # one per planner burst
    f = r.findings[0]
    assert (f.cause, f.mechanism, f.culprit, f.holder) == ("inversion", "semaphore", PLANNER, TELEMETRY)
    assert not reports[TELEMETRY].missed and not reports[PLANNER].missed


def test_cli_infers_loops_when_there_are_no_markers(tmp_path, capsys):
    p = tmp_path / "nomarkers.txt"
    p.write_text(_strip_markers(trace_text("sem", end_us=1_000_000)), encoding="utf-8")
    assert main(["analyze", str(p), "--fail-on-miss"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("This trace has no libculprit cycle markers, so Culprit found the periodic threads")
    assert "Priority inversion through a semaphore" in out
    assert "No missed deadlines: armctl/2 (" in out and "armctl/3 (" in out


def test_flow_through_three_threads_blames_the_stage_that_lost_priority():
    from culprit.blame import analyze_flows

    model = build(parse_text(pipeline("inversion"), source="pipeline"))
    assert len(model.flows) == 40 and all(fl.end_ns for fl in model.flows)
    (fr,) = analyze_flows(model)
    assert fr.name == "sample" and [model.short(k) for k in fr.begin_keys] == ["sampler"]
    assert model.short(fr.report.key) == "control" and len(fr.report.missed) == 5
    f = fr.report.findings[0]
    # filter (30) outranks planner (25); sampler (10) does not: that link is where it broke.
    assert (f.cause, f.mechanism) == ("inversion", "event")
    assert [model.short(k) for k in (f.waiter, f.holder, f.culprit)] == ["filter", "sampler", "planner"]
    assert "filter (prio 30) still outranked planner" in describe(model, f)["why"]


def test_flow_misses_that_no_thread_cycle_shows():
    # control's own cycle is always on time, but each sample waits 4.8 ms for control's tick.
    from culprit.blame import analyze_flows

    model = build(parse_text(pipeline("sampling"), source="sampling"))
    (r,) = analyze(model)
    assert r.missed == []
    (fr,) = analyze_flows(model)
    assert len(fr.report.missed) == len(fr.report.cycles) > 30
    f = fr.report.findings[0]
    assert (f.cause, f.mechanism) == ("late_wakeup", "sampling")
    assert describe(model, f)["title"] == "Picked up on the next timer tick"


def test_cli_reports_flows_and_fails_on_flow_misses(tmp_path, capsys):
    p = tmp_path / "sampling.txt"
    p.write_text(pipeline("sampling"), encoding="utf-8")
    assert main(["analyze", str(p), "--fail-on-miss"]) == 1  # only the flow misses
    out = capsys.readouterr().out
    assert "Flow sample (sampler -> control)" in out and "end-to-end deadline" in out
    data = json.loads(_run_json(p, capsys))
    assert data["flows"][0]["missed"] == data["flows"][0]["instances"]


def _run_json(p, capsys):
    main(["analyze", str(p), "--json"])
    return capsys.readouterr().out


@pytest.mark.parametrize(
    "text, cause, mechanism, culprit, title",
    [
        (lambda: armctl("nopi"), "inversion", "mutex_without_pi", "planner",
         "Priority inversion through a mutex without priority inheritance"),
        (lambda: misc("condvar"), "inversion", "condvar", "planner", "Priority inversion through a condition variable"),
        (lambda: misc("slow_server"), "slow_server", None, "server", "Slow server"),
        (lambda: misc("contention"), "cpu_contention", "same_priority", "hog", "Same-priority thread kept the CPU"),
        (lambda: misc("late_irq"), "late_wakeup", "interrupt", None, "Late interrupt"),
        (lambda: system("thread_create"), "thread_create", "own", "control", "Creating a thread inside the cycle"),
        (lambda: system("qnet"), "network", "own", "control", "Waiting on another node"),
        (lambda: system("stopped"), "stopped", "own", "control", "Thread stopped"),
        (lambda: interrupt_storm("isr"), "interrupts", None, None, "Interrupt load"),
        (lambda: interrupt_storm("kernel"), "interrupts", "kernel", "1/20", "Kernel and interrupt work"),
    ],
    ids=["mutex_no_pi", "condvar", "slow_server", "same_prio", "late_irq", "thread_create", "qnet", "stopped",
         "isr_storm", "kernel_storm"],
)
def test_remaining_causes(text, cause, mechanism, culprit, title):
    model = build(parse_text(text(), source=title))
    (r,) = analyze(model)
    assert r.missed
    f = r.findings[0]
    assert (f.cause, f.mechanism) == (cause, mechanism)
    assert (model.short(f.culprit) if f.culprit else None) == culprit
    assert len(f.cycles) == len(r.missed)  # one cause explains every miss
    assert describe(model, f)["title"] == title


def test_idle_thread_is_never_blamed():
    # In the ISR storm, CPU 0's idle thread "held" the CPU while control was ready.
    model = build(parse_text(interrupt_storm("isr")))
    (r,) = analyze(model)
    assert all(f.culprit is None or not model.is_idle(f.culprit) for f in r.findings)


def _walk(nodes):
    for n in nodes:
        yield n
        yield from _walk(n.children)


def test_cli_fail_on_miss(tmp_path, capsys):
    for bug, code in (("sem", 1), ("none", 0)):
        p = tmp_path / f"{bug}.txt"
        p.write_text(trace_text(bug), encoding="utf-8")
        assert main(["analyze", str(p), "--fail-on-miss"]) == code
    out = capsys.readouterr().out
    assert "Priority inversion through a semaphore" in out
    assert "0 of 40 cycles missed" in out
