"""Regression tests on real QNX 8.0 traces of armctl (QEMU x86_64, 8 CPUs).

Captured with target/scripts/capture.sh and converted with the host
traceprinter from SDP 8.0. See examples/qemu-x86_64/<bug>/.
"""

from pathlib import Path

import pytest

from culprit.blame import analyze
from culprit.model import build
from culprit.parse import load

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "qemu-x86_64"


def report(bug):
    path = EXAMPLES / bug / "trace.txt.gz"
    if not path.exists():
        pytest.skip(f"{path} not present")
    model = build(load(path))
    (r,) = analyze(model)
    return model, r


@pytest.mark.parametrize(
    "bug, cause, mechanism, culprit, holder",
    [
        ("sem", "inversion", "semaphore", "planner", "telemetry"),
        ("fixedprio", "inversion", "fixed_priority_server", "planner", "sensor"),
        ("prio", "preemption", None, "planner", None),
    ],
)
def test_real_trace_root_cause(bug, cause, mechanism, culprit, holder):
    model, r = report(bug)
    assert model.trace.header["TRACE_SYS_RELEASE"] == "8.0.0"
    assert len(r.cycles) == 403 and 40 <= len(r.missed) <= 60
    top = r.findings[0]
    assert (top.cause, top.mechanism) == (cause, mechanism)
    assert model.short(top.culprit) == culprit
    assert (model.short(top.holder) if top.holder else None) == holder
    # The top finding explains (nearly) every miss.
    assert len(top.cycles) >= 0.9 * len(r.missed)


def test_real_trace_baseline_is_clean():
    model, r = report("none")
    assert len(r.cycles) == 403 and r.missed == [] and r.findings == []
    assert model.processes[r.key[0]] == "armctl"
    assert model.threads[r.key].name == "control" and model.threads[r.key].prio == 40
