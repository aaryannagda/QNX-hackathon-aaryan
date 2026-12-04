import json
from functools import lru_cache

import pytest

from culprit.blame import analyze, diagnose_cycle, primary
from culprit.cli import main
from culprit.explain import describe, report_to_dict
from culprit.model import build
from culprit.parse import parse_text

from simulate import armctl
from tracebuilder import sem_inversion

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


def test_cli_fail_on_miss(tmp_path, capsys):
    for bug, code in (("sem", 1), ("none", 0)):
        p = tmp_path / f"{bug}.txt"
        p.write_text(trace_text(bug), encoding="utf-8")
        assert main(["analyze", str(p), "--fail-on-miss"]) == code
    out = capsys.readouterr().out
    assert "Priority inversion through a semaphore" in out
    assert "0 of 40 cycles missed" in out
