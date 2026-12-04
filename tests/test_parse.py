import textwrap

from culprit.parse import parse_culprit, parse_int, parse_text

# Line layouts as shown in the QNX 8.0 System Analysis Toolkit documentation.
DOC_SAMPLE = textwrap.dedent(
    """\
    TRACEPRINTER version 1.02
    TRACEPARSER LIBRARY version 1.02
     -- HEADER FILE INFORMATION --
           TRACE_VER_MAJOR:: 1
           TRACE_VER_MINOR:: 01
            TRACE_ENCODING:: 16 byte events
      TRACE_CYCLES_PER_SEC:: 736629000
             TRACE_CPU_NUM:: 1
    TRACE_TRACELOGGER_ARGS:: tracelogger -d1 -n 3 -f all_classes.kev
     -- KERNEL EVENTS --
    t:0x4f81e320 CPU:00 CONTROL: BUFFER sequence = 33, num_events = 714
    t:0x4f81e320 CPU:00 CONTROL :TIME msb:0x000037b0 lsb(offset):0x4f81e014
    t:0x4f82017a CPU:00 PROCESS :PROCCREATE_NAME
                          ppid:0
                           pid:1
                          name:proc/boot/procnto-smp-instr
    t:0x4f820f9a CPU:00 THREAD  :THCREATE      pid:1 tid:1
    t:0x4f821358 CPU:00 THREAD  :THREADY       pid:1 tid:1
    t:0x4f854140 CPU:00 THREAD  :THRUNNING     pid:1511472 tid:1
    t:0x4f860ee2 CPU:00 KER_CALL:THREAD_CREATE/46 func_p:f0023170 arg_p:eff6e000
    t:0x4f86735e CPU:00 KER_CALL:TIMER_TIMEOUT/75 timeout_flags:0x00000050 ntime(sec):30
    t:0x4f86e276 CPU:00 KER_CALL:MSG_SENDV/11 coid:0x00000000 msg:"" (0x00040116)
    t:0x4f8697d3 CPU:00 INT_ENTR:0x00000000 (0)       IP:0xf008433e
    t:0x4f86cff6 CPU:00 INT_EXIT:0x00000000 (0) inkernel:0x00000f01
    t:0x4f86e756 CPU:00 COMM    :SND_MESSAGE   rcvid:0x0000004f pid:159762
    """
)


def by_name(trace, name):
    return [e for e in trace.events if e.name == name]


def test_header_and_event_count():
    tr = parse_text(DOC_SAMPLE)
    assert tr.cycles_per_sec == 736629000
    assert tr.ncpu == 1
    assert tr.header["TRACE_TRACELOGGER_ARGS"].startswith("tracelogger")
    assert len(tr.events) == 12
    assert tr.unparsed == []


def test_events_sorted_by_time_and_unwrapped_with_msb():
    tr = parse_text(DOC_SAMPLE)
    cycles = [e.cycles for e in tr.events]
    assert cycles == sorted(cycles)
    assert all(e.cycles >> 32 == 0x37B0 for e in tr.events)
    assert tr.events[0].ns == 0
    # INT_ENTR (0x4f8697d3) is printed after MSG_SENDV (0x4f86e276) but happened earlier.
    names = [e.name for e in tr.events]
    assert names.index("0x00000000") < names.index("MSG_SENDV")


def test_process_name_on_continuation_lines():
    (ev,) = by_name(parse_text(DOC_SAMPLE), "PROCCREATE_NAME")
    assert ev.cls == "PROCESS"
    assert ev.args["name"] == "proc/boot/procnto-smp-instr"
    assert ev.arg_int("pid") == 1 and ev.arg_int("ppid") == 0


def test_kernel_call_number_and_args():
    tr = parse_text(DOC_SAMPLE)
    (send,) = by_name(tr, "MSG_SENDV")
    assert send.cls == "KER_CALL" and send.num == 11
    assert send.arg_int("coid") == 0
    (tmo,) = by_name(tr, "TIMER_TIMEOUT")
    assert tmo.args["ntime(sec)"] == "30" and tmo.num == 75


def test_interrupts_threads_comm_and_control():
    tr = parse_text(DOC_SAMPLE)
    entr = [e for e in tr.events if e.cls == "INT_ENTR"][0]
    assert entr.name == "0x00000000" and entr.args["IP"] == "0xf008433e"
    (ready,) = by_name(tr, "THREADY")
    assert ready.cls == "THREAD" and ready.arg_int("tid") == 1
    (snd,) = by_name(tr, "SND_MESSAGE")
    assert snd.cls == "COMM" and snd.arg_int("rcvid") == 0x4F and snd.arg_int("pid") == 159762
    (buf,) = by_name(tr, "BUFFER")
    assert buf.args["sequence"] == "33" and buf.args["num_events"] == "714"


def test_wrap_and_straggler():
    head = "TRACE_CYCLES_PER_SEC:: 1000000000\n"
    tr = parse_text(
        head
        + "t:0xffffff00 CPU:00 THREAD  :THRUNNING pid:1 tid:1\n"
        + "t:0x00000100 CPU:00 THREAD  :THREADY pid:1 tid:1\n"
        + "t:0xfffffff0 CPU:01 THREAD  :THRUNNING pid:1 tid:2\n"
    )
    ns = [(e.ns, e.args["tid"], e.cpu) for e in tr.events]
    # The CPU 1 event is a straggler from just before the wrap: it sorts in the middle.
    assert ns == [(0, "1", 0), (0xF0, "2", 1), (0x200, "1", 0)]


def test_culprit_markers():
    f = parse_culprit('t:0x1 CPU:00 USREVENT:EVENT:101, STR:"culprit:cb pid=100 tid=4 seq=7 release_ns=10 now_ns=25"')
    assert f == {"kind": "cb", "pid": "100", "tid": "4", "seq": "7", "release_ns": "10", "now_ns": "25"}
    m = parse_culprit('culprit:mark pid=1 tid=2 text=telemetry: snapshot start"')
    assert m["kind"] == "mark" and m["text"] == "telemetry: snapshot start"
    assert parse_culprit("THREAD :THRUNNING pid:1 tid:1") is None


def test_parse_int_forms():
    assert parse_int("0x1f") == 31
    assert parse_int("-1") == -1
    assert parse_int("0012") == 12
    assert parse_int("4f81e014") == 0x4F81E014
    assert parse_int("nope") is None
