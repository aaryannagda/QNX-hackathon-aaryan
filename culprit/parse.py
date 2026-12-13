"""Parse QNX ``traceprinter`` text output into timestamped events.

``tracelogger`` writes a binary ``.kev`` file. ``traceprinter`` (shipped with
QNX SDP 8.0, runs on the host) turns it into text lines like::

    t:0x4f86e276 CPU:00 KER_CALL:MSG_SENDV/11 coid:0x00000000 msg:"" (0x00040116)
    t:0x4f821358 CPU:00 THREAD  :THREADY       pid:1 tid:1
    t:0x4f8697d3 CPU:00 INT_ENTR:0x00000000 (0)       IP:0xf008433e

The parser is deliberately lenient. Column padding differs between QNX
releases and modes, so lines are split with regular expressions, not fixed
columns. Unknown event classes are kept with whatever ``key:value`` arguments
can be found.

The printed timestamp is the low 32 bits of the 64-bit ClockCycles() counter.
It wraps every few seconds, so the parser unwraps it using the ``CONTROL :TIME``
events, which carry the high 32 bits, and detects wraps between them.
"""

from __future__ import annotations

import gzip
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

EVENT_RE = re.compile(r"^t:(?P<t>0x[0-9a-fA-F]+|\d+)\s+CPU:\s*(?P<cpu>\d+)\s*(?P<rest>.*)$")
CLASS_RE = re.compile(r"^(?P<cls>[A-Z][A-Z0-9_]*)\s*:\s*(?P<event>\S*)\s*(?P<args>.*)$")
HEADER_RE = re.compile(r"^\s*(?P<key>TRACE_[A-Z0-9_]+)::\s*(?P<value>.*?)\s*$")
# key:value. Keys may look like ``sync->owner``, ``ntime(sec)`` or ``info->priority``.
ARG_COLON_RE = re.compile(r"(?P<key>[A-Za-z_][\w\->.\[\]()]*):(?P<value>\"[^\"]*\"|\S+)")
# key = value, used by CONTROL events ("sequence = 33, num_events = 714").
ARG_EQ_RE = re.compile(r"(?P<key>[A-Za-z_]\w*)\s*=\s*(?P<value>[^,\s]+)")
CULPRIT_RE = re.compile(r"culprit:(?P<kind>[a-z]+)\b(?P<body>.*)$")
CONT_RE = re.compile(r"^\s*[A-Za-z_][\w\->.\[\]()]*:\S")
KV_RE = re.compile(r"(?P<key>\w+)=(?P<value>[^\s\"]*)")

WRAP = 1 << 32
HALF = 1 << 31


@dataclass(slots=True)
class Event:
    """One kernel event, as printed by traceprinter."""

    line: int  # 1-based line number in the text
    lsb: int  # printed timestamp: low 32 bits of ClockCycles()
    cpu: int
    cls: str  # THREAD, KER_CALL, KER_EXIT, COMM, PROCESS, INT_ENTR, USREVENT, ...
    name: str  # THRUNNING, MSG_SENDV, SND_MESSAGE, interrupt vector, ...
    num: int | None  # kernel call number for KER_CALL / KER_EXIT
    args: dict[str, str]
    text: str
    cycles: int = 0  # unwrapped 64-bit cycle count
    ns: int = 0  # nanoseconds since the start of the trace
    culprit: dict[str, str] | None = None  # parsed "culprit:<kind> k=v ..." marker

    def arg_int(self, key: str, default: int | None = None) -> int | None:
        """An argument parsed as an integer (decimal or 0x hex)."""
        value = self.args.get(key)
        if value is None:
            return default
        return parse_int(value, default)


@dataclass
class Trace:
    """A parsed trace: header attributes plus events sorted by time."""

    header: dict[str, str]
    events: list[Event]
    cycles_per_sec: int
    unparsed: list[tuple[int, str]] = field(default_factory=list)
    source: str = ""

    @property
    def ncpu(self) -> int:
        declared = parse_int(self.header.get("TRACE_CPU_NUM", ""), None)
        seen = max((e.cpu for e in self.events), default=-1) + 1
        return max(declared or 0, seen, 1)

    @property
    def duration_ns(self) -> int:
        return self.events[-1].ns if self.events else 0

    def cycles_to_ns(self, cycles: int) -> int:
        return cycles * 1_000_000_000 // self.cycles_per_sec


def parse_int(value: str, default: int | None = None) -> int | None:
    """Parse ``0x1f``, ``-1``, ``0012`` (decimal) or bare hex such as ``4f81e014``."""
    v = value.strip().rstrip(",")
    try:
        if v.lower().startswith(("0x", "-0x")):
            return int(v, 16)
        return int(v, 10)
    except ValueError:
        pass
    if re.fullmatch(r"[0-9a-fA-F]+", v):
        return int(v, 16)
    return default


def parse_args(text: str) -> dict[str, str]:
    args: dict[str, str] = {}
    for m in ARG_COLON_RE.finditer(text):
        args[m.group("key")] = m.group("value")
    for m in ARG_EQ_RE.finditer(text):
        args.setdefault(m.group("key"), m.group("value"))
    return args


def parse_culprit(text: str) -> dict[str, str] | None:
    """Parse a libculprit marker such as ``culprit:cb pid=1 tid=4 seq=7 ...``."""
    m = CULPRIT_RE.search(text)
    if not m:
        return None
    body = m.group("body")
    fields: dict[str, str] = {"kind": m.group("kind")}
    # text= is free-form and always last: keep the rest of the line.
    text_at = body.find(" text=")
    if text_at >= 0:
        fields["text"] = body[text_at + len(" text=") :].strip().rstrip('"').strip()
        body = body[:text_at]
    for kv in KV_RE.finditer(body):
        fields[kv.group("key")] = kv.group("value")
    return fields


def parse_text(text: str | Iterable[str], cycles_per_sec: int | None = None, source: str = "") -> Trace:
    """Parse traceprinter output. ``text`` is the whole output or an iterable of lines."""
    lines = text.splitlines() if isinstance(text, str) else list(text)
    header: dict[str, str] = {}
    events: list[Event] = []
    unparsed: list[tuple[int, str]] = []

    for lineno, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        m = EVENT_RE.match(line)
        if m:
            events.append(_make_event(lineno, m, line))
            continue
        h = HEADER_RE.match(line)
        if h:
            header[h.group("key")] = h.group("value")
            continue
        if events and not line.strip().startswith("--") and (line[:1].isspace() or CONT_RE.match(line)):
            # Continuation of the previous event: PROCCREATE_NAME's ppid/pid/name, or wide-mode
            # kernel-call arguments, one per line. QNX 8.0 right-aligns the keys, so a long
            # key such as event->sigev_notify_function_p starts in column 0.
            prev = events[-1]
            prev.args.update(parse_args(line))
            prev.text += "\n" + line
            if prev.culprit is None:
                prev.culprit = parse_culprit(line)
            continue
        if line.startswith(("TRACEPRINTER", "TRACEPARSER", " --", "--")):
            continue
        if len(unparsed) < 1000:
            unparsed.append((lineno, line))

    cps = cycles_per_sec or parse_int(header.get("TRACE_CYCLES_PER_SEC", ""), None)
    if not cps:
        raise ValueError(
            "trace has no TRACE_CYCLES_PER_SEC header; pass cycles_per_sec explicitly (--cps)"
        )
    if any(e.cycles > 0xFFFFFFFF for e in events):
        pass  # QNX 8.0 prints the full 64-bit cycle count: nothing to unwrap
    else:
        _unwrap(events)
    events.sort(key=lambda e: (e.cycles, e.line))
    base = events[0].cycles if events else 0
    for e in events:
        e.ns = (e.cycles - base) * 1_000_000_000 // cps
    return Trace(header=header, events=events, cycles_per_sec=cps, unparsed=unparsed, source=source)


def _decode_words(args: dict[str, str]) -> str:
    """Rebuild a user-event string from its d0..dN words (little-endian 32-bit)."""
    out = bytearray()
    i = 0
    while f"d{i}" in args:
        w = parse_int(args[f"d{i}"], 0) or 0
        out += (w & 0xFFFFFFFF).to_bytes(4, "little")
        i += 1
    return out.split(b"\0", 1)[0].decode("latin-1")


def _make_event(lineno: int, m: re.Match[str], line: str) -> Event:
    raw = int(m.group("t"), 0)
    lsb = raw & 0xFFFFFFFF
    cpu = int(m.group("cpu"))
    rest = m.group("rest")
    c = CLASS_RE.match(rest)
    if c:
        cls, name, argtext = c.group("cls"), c.group("event"), c.group("args")
    else:
        cls, name, argtext = "UNKNOWN", "", rest
    num = None
    if "/" in name and cls in ("KER_CALL", "KER_EXIT"):
        name, _, n = name.partition("/")
        num = parse_int(n, None)
    args = parse_args(argtext)
    culprit = parse_culprit(line)
    if culprit is None and cls == "USREVENT" and "d0" in args:
        # traceprinter sometimes omits STR:"..." and prints only the raw words.
        culprit = parse_culprit(_decode_words(args))
    return Event(
        line=lineno,
        lsb=lsb,
        cpu=cpu,
        cls=cls,
        name=name,
        num=num,
        args=args,
        text=line,
        cycles=raw,  # replaced by _unwrap when only the low 32 bits were printed
        culprit=culprit,
    )


def _unwrap(events: list[Event]) -> None:
    """Rebuild 64-bit cycle counts from the printed low 32 bits.

    ``CONTROL :TIME msb:0x... lsb(offset):0x...`` events give the high word
    directly. Between them, a large backwards jump in the low word means it
    wrapped. A large forwards jump means an event from just before a wrap
    (events from different CPUs can interleave slightly out of order).
    """
    msb = _initial_msb(events)
    last: int | None = None
    for e in events:
        if e.cls == "CONTROL" and e.name == "TIME" and "msb" in e.args:
            new_msb = parse_int(e.args["msb"], None)
            if new_msb is not None:
                msb = new_msb
                anchor = parse_int(e.args.get("lsb(offset)", ""), None)
                if anchor is not None and e.lsb < anchor and anchor - e.lsb > HALF:
                    msb += 1  # this event is already past the wrap that follows the anchor
                last = e.lsb
                e.cycles = (msb << 32) | e.lsb
                continue
        if last is not None:
            if e.lsb < last and last - e.lsb > HALF:
                msb += 1
            elif e.lsb > last and e.lsb - last > HALF:
                e.cycles = ((msb - 1) << 32) | e.lsb  # straggler from before the wrap
                continue
        last = e.lsb
        e.cycles = (msb << 32) | e.lsb


def _initial_msb(events: list[Event]) -> int:
    """High word for events printed before the first CONTROL :TIME event.

    Taken from the first TIME event, minus one if the first event sits just
    before a wrap that happened before the TIME anchor.
    """
    for e in events:
        if e.cls == "CONTROL" and e.name == "TIME" and "msb" in e.args:
            msb = parse_int(e.args["msb"], None)
            if msb is None:
                break
            anchor = parse_int(e.args.get("lsb(offset)", ""), e.lsb)
            first = events[0].lsb
            if first > anchor and first - anchor > HALF:
                msb -= 1
            return msb
    return 0


# --------------------------------------------------------------------------- loading


def find_traceprinter(explicit: str | None = None) -> str | None:
    """Locate the host traceprinter from QNX SDP 8.0."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    if os.environ.get("CULPRIT_TRACEPRINTER"):
        candidates.append(os.environ["CULPRIT_TRACEPRINTER"])
    found = shutil.which("traceprinter")
    if found:
        candidates.append(found)
    qnx_host = os.environ.get("QNX_HOST")
    if qnx_host:
        for name in ("traceprinter", "traceprinter.exe"):
            candidates.append(str(Path(qnx_host) / "usr" / "bin" / name))
    for c in candidates:
        if Path(c).is_file():
            return c
    return None


def load(path: str | os.PathLike[str], traceprinter: str | None = None, cycles_per_sec: int | None = None) -> Trace:
    """Load a trace from traceprinter text, or from a .kev file by running traceprinter."""
    p = Path(path)
    if p.suffix.lower() == ".kev":
        tp = find_traceprinter(traceprinter)
        if tp is None:
            raise FileNotFoundError(
                "a .kev file needs QNX's traceprinter: source qnxsdp-env.sh (sets QNX_HOST), "
                "put traceprinter on PATH, or pass --traceprinter. "
                "Alternatively convert on the target: traceprinter -f trace.kev -o trace.txt"
            )
        out = subprocess.run([tp, "-f", str(p)], capture_output=True, text=True, errors="replace", check=False)
        if out.returncode != 0 and not out.stdout:
            raise RuntimeError(f"traceprinter failed ({out.returncode}): {out.stderr.strip()}")
        return parse_text(out.stdout, cycles_per_sec=cycles_per_sec, source=str(p))
    if p.suffix.lower() == ".gz":
        with gzip.open(p, "rt", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    else:
        text = p.read_text(encoding="utf-8", errors="replace")
    return parse_text(text, cycles_per_sec=cycles_per_sec, source=str(p))
