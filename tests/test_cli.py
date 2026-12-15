"""The command-line interface end to end: every command, the main options, the error
paths, and loading a .kev through a stand-in for QNX's traceprinter."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from culprit.cli import main
from culprit.parse import find_traceprinter, load

from simulate import armctl
from tracebuilder import TraceBuilder

ROOT = Path(__file__).resolve().parent.parent
REAL = ROOT / "examples" / "qemu-x86_64"


def run(capsys, *argv):
    code = main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture(scope="module")
def sem(tmp_path_factory):
    p = tmp_path_factory.mktemp("cli") / "sem.txt"
    # One line traceprinter would not print, to exercise the "not understood" counter.
    p.write_text(armctl("sem") + "garbage that is not an event\n", encoding="utf-8")
    return p


# ------------------------------------------------------------------- summary


def test_summary_lists_threads_and_loop_statistics(capsys, sem):
    code, out, _ = run(capsys, "summary", sem, "--top", "3")
    assert code == 0
    assert "captured with: tracelogger -w -n 0 -s 4" in out
    assert "1 line(s) not understood (see: culprit dump --unparsed)" in out
    assert "Threads by CPU time (top 3 of 5)" in out
    assert "Periodic threads (libculprit markers)" in out
    assert "control (armctl 100/4, prio 40): period 5.00 ms, deadline 5.00 ms" in out
    assert "40 cycles, 5 missed (12.5%)" in out


def test_summary_infers_loops_and_warns_about_lost_buffers(capsys, tmp_path):
    p = tmp_path / "lost.txt"
    text = armctl("sem", end_us=1_000_000, lose=(86_000, 88_000))
    p.write_text("".join(l for l in text.splitlines(keepends=True) if "culprit:" not in l), encoding="utf-8")
    code, out, _ = run(capsys, "summary", p)
    assert code == 0
    assert "Warning: the trace lost 4 buffer(s)" in out
    assert "Periodic threads (inferred from timer wake-ups)" in out


# ---------------------------------------------------------------------- dump


def test_dump_classes_unparsed_and_filters(capsys, sem):
    code, out, _ = run(capsys, "dump", sem, "--classes")
    assert code == 0 and "THREAD:THRUNNING" in out and "KER_CALL:SYNC_SEM_WAIT" in out

    _, out, _ = run(capsys, "dump", sem, "--unparsed")
    assert out.strip().endswith("garbage that is not an event")

    _, out, _ = run(capsys, "dump", sem, "--cls", "KER_CALL", "--name", "SYNC_SEM_WAIT", "--limit", "2")
    rows = [json.loads(l) for l in out.splitlines()]
    assert len(rows) == 2 and all(r["name"] == "SYNC_SEM_WAIT" and r["num"] == 108 for r in rows)

    _, out, _ = run(capsys, "dump", sem, "--cls", "USREVENT", "--limit", "1")
    (row,) = [json.loads(l) for l in out.splitlines()]
    assert row["culprit"]["kind"] == "reg"


# ------------------------------------------------------------------- analyze


def test_analyze_prints_the_blame_tree(capsys, sem):
    code, out, _ = run(capsys, "analyze", sem, "--tree")
    assert code == 0
    assert "Blame tree, worst cycle" in out
    assert "SEM 0x00008040 (SYNC_SEM_WAIT) -> telemetry" in out
    assert "ran      planner (prio 25)" in out


def test_analyze_tree_on_a_real_trace_hides_small_spans(capsys):
    path = REAL / "sem" / "trace.txt.gz"
    if not path.exists():
        pytest.skip("real trace not present")
    _, out, _ = run(capsys, "analyze", path, "--tree")
    assert "<- a hardware interrupt" in out  # control's timer pulse, delivered by clock_cpu_0
    assert "smaller span(s) hidden" in out
    assert "Note While telemetry waited for CPU 0, CPUs 1-7 were idle" in out


@pytest.mark.parametrize("query", ["control", "100/4", "4"])
def test_analyze_one_thread(capsys, sem, query):
    code, out, _ = run(capsys, "analyze", sem, "--thread", query)
    assert code == 0
    assert out.startswith("control (armctl 100/4, prio 40)")
    assert "telemetry (armctl" not in out


def test_analyze_a_whole_process(capsys, sem):
    # Every armctl thread; the ones that are not periodic have no cycles to report.
    _, out, _ = run(capsys, "analyze", sem, "--thread", "armctl")
    assert out.count("no complete cycles in the trace") == 3
    assert "Priority inversion through a semaphore" in out
    _, out, _ = run(capsys, "analyze", sem, "--thread", "armctl", "--json")
    threads = {t["thread"].split(" ")[0]: t for t in json.loads(out)["threads"]}
    assert threads["sensor"]["cycles"] == 0 and threads["sensor"]["worst_cycle"] is None
    assert threads["control"]["missed"] == 5 and threads["control"]["worst_cycle"]["tree"]


def test_analyze_top_zero_points_at_the_rest(capsys, sem):
    _, out, _ = run(capsys, "analyze", sem, "--top", "0")
    assert "...and 1 more finding(s); use --top or --json" in out


def test_errors_exit_with_code_2(capsys, sem, tmp_path):
    code, _, err = run(capsys, "analyze", sem, "--thread", "nosuch")
    assert code == 2 and "no thread matches 'nosuch'" in err
    code, _, err = run(capsys, "analyze", tmp_path / "missing.txt")
    assert code == 2 and err.startswith("culprit:")


def test_no_periodic_threads(capsys, tmp_path):
    b = TraceBuilder()
    b.th(0, "RUNNING", 1, 1, prio=0)
    b.th(10, "READY", 1, 1, prio=0).th(10, "RUNNING", 1, 1, prio=0)
    p = tmp_path / "idle.txt"
    p.write_text(b.text(), encoding="utf-8")
    code, out, _ = run(capsys, "analyze", p)
    assert code == 0 and out.startswith("No periodic threads found")


def test_cycles_per_sec_option_for_a_header_without_it(capsys, tmp_path):
    text = "".join(l for l in armctl("sem").splitlines(keepends=True) if "TRACE_CYCLES_PER_SEC" not in l)
    p = tmp_path / "nocps.txt"
    p.write_text(text, encoding="utf-8")
    code, _, err = run(capsys, "analyze", p)
    assert code == 2 and "--cps" in err
    code, out, _ = run(capsys, "analyze", p, "--cps", "1000000000", "--fail-on-miss")
    assert code == 1 and "5 of 40 cycles missed" in out


def test_python_dash_m_runs_the_cli(sem):
    out = subprocess.run(
        [sys.executable, "-m", "culprit", "analyze", str(sem), "--fail-on-miss"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
    )
    assert out.returncode == 1 and "Priority inversion through a semaphore" in out.stdout
    ver = subprocess.run([sys.executable, "-m", "culprit", "--version"], cwd=ROOT, capture_output=True, text=True)
    assert ver.returncode == 0 and ver.stdout.startswith("culprit ")


# ------------------------------------------------------- .kev and traceprinter


def fake_traceprinter(folder: Path, text: str = "", rc: int = 0, err: str = "") -> Path:
    """A stand-in for QNX's traceprinter: prints ``text`` whatever .kev it is given."""
    data = folder / "printed.txt"
    data.write_text(text, encoding="utf-8")
    helper = folder / "fake_tp.py"
    helper.write_text(
        "import sys\n"
        f"sys.stdout.write(open({str(data)!r}, encoding='utf-8').read())\n"
        f"sys.stderr.write({err!r})\n"
        f"sys.exit({rc})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        script = folder / "traceprinter.cmd"
        script.write_text(f'@"{sys.executable}" "{helper}" %*\r\n', encoding="utf-8")
    else:
        script = folder / "traceprinter"
        script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper}" "$@"\n', encoding="utf-8")
        script.chmod(0o755)
    return script


def test_kev_is_converted_with_traceprinter(capsys, tmp_path):
    tp = fake_traceprinter(tmp_path, armctl("sem"))
    kev = tmp_path / "trace.kev"
    kev.write_bytes(b"\x00binary")
    tr = load(kev, traceprinter=str(tp))
    assert tr.source == str(kev) and len(tr.events) > 1000
    code, out, _ = run(capsys, "analyze", kev, "--traceprinter", tp, "--fail-on-miss")
    assert code == 1 and "Priority inversion through a semaphore" in out


def test_traceprinter_is_found_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("CULPRIT_TRACEPRINTER", raising=False)
    monkeypatch.delenv("QNX_HOST", raising=False)
    monkeypatch.setenv("PATH", "")
    assert find_traceprinter() is None

    tp = fake_traceprinter(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert Path(find_traceprinter()).resolve() == tp.resolve()  # found on PATH
    monkeypatch.setenv("PATH", "")

    monkeypatch.setenv("CULPRIT_TRACEPRINTER", str(tp))
    assert find_traceprinter() == str(tp)

    monkeypatch.delenv("CULPRIT_TRACEPRINTER")
    host = tmp_path / "host"
    (host / "usr" / "bin").mkdir(parents=True)
    (host / "usr" / "bin" / "traceprinter").write_text("", encoding="utf-8")
    monkeypatch.setenv("QNX_HOST", str(host))
    assert find_traceprinter() == str(host / "usr" / "bin" / "traceprinter")


def test_kev_without_traceprinter_or_with_a_failing_one(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("CULPRIT_TRACEPRINTER", raising=False)
    monkeypatch.delenv("QNX_HOST", raising=False)
    monkeypatch.setenv("PATH", "")
    kev = tmp_path / "trace.kev"
    kev.write_bytes(b"\x00")
    code, _, err = run(capsys, "analyze", kev)
    assert code == 2 and "needs QNX's traceprinter" in err

    bad = fake_traceprinter(tmp_path, "", rc=3, err="cannot open trace.kev")
    with pytest.raises(RuntimeError, match=r"traceprinter failed \(3\): cannot open trace.kev"):
        load(kev, traceprinter=str(bad))
