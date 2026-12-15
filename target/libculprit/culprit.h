/*
 * libculprit: thread registration and cycle markers for the Culprit analyzer.
 *
 * Each call inserts a QNX kernel-trace user string event through trace_logf()
 * (TraceEvent _NTO_TRACE_INSERTUSRSTREVENT). The text describes itself,
 * as "culprit:<kind> key=value ...", so the host parser does not depend on how
 * traceprinter lays out user events. When tracelogger is not running, the
 * calls fail harmlessly and the application carries on.
 *
 * Two clocks are involved. The trace timestamps events in ClockCycles(); the
 * application reasons in CLOCK_MONOTONIC. So cycle markers carry now_ns (and
 * release_ns), and the analyzer derives the offset between the two clocks from
 * the markers themselves.
 */
#ifndef CULPRIT_H
#define CULPRIT_H

#include <sys/trace.h>

#ifdef __cplusplus
extern "C" {
#endif

/* User event codes, inside [_NTO_TRACE_USERFIRST, _NTO_TRACE_USERLAST]. */
#define CULPRIT_EV_REGISTER    (_NTO_TRACE_USERFIRST + 100)
#define CULPRIT_EV_CYCLE_BEGIN (_NTO_TRACE_USERFIRST + 101)
#define CULPRIT_EV_CYCLE_END   (_NTO_TRACE_USERFIRST + 102)
#define CULPRIT_EV_MARK        (_NTO_TRACE_USERFIRST + 103)
#define CULPRIT_EV_FLOW_BEGIN  (_NTO_TRACE_USERFIRST + 104)
#define CULPRIT_EV_FLOW_END    (_NTO_TRACE_USERFIRST + 105)

/*
 * Name the calling thread (pthread_setname_np) and record its scheduling
 * policy and priority in the trace. For a periodic thread, give its period
 * and relative deadline in microseconds; otherwise pass 0 for both.
 */
int culprit_register_thread(const char *name, unsigned period_us, unsigned deadline_us);

/*
 * Bracket one iteration of a periodic loop. release_ns is the CLOCK_MONOTONIC
 * time the cycle *should* have started, so lateness is measurable even when
 * the thread was held up before it could log anything.
 */
int culprit_cycle_begin(unsigned seq, unsigned long long release_ns);
int culprit_cycle_end(unsigned seq);

/* Free-form annotation shown on the timeline, e.g. "telemetry: snapshot". */
int culprit_mark(const char *text);

/*
 * End-to-end flows: one piece of data travelling through several threads, for
 * example sensor sample -> filter -> actuator command. Call culprit_flow_begin()
 * where the data is born and culprit_flow_end() where it has been acted on, in
 * whichever threads those are, with the same flow name (no spaces) and id. Pass
 * the id along with the data (for example in a pulse's value).
 *
 * origin_ns is the CLOCK_MONOTONIC time the flow's clock starts, typically the
 * sample's release time, so a late producer counts against the flow; 0 means
 * "now". deadline_us is the end-to-end budget.
 */
int culprit_flow_begin(const char *flow, unsigned id, unsigned long long origin_ns, unsigned deadline_us);
int culprit_flow_end(const char *flow, unsigned id);

#ifdef __cplusplus
}
#endif

#endif /* CULPRIT_H */
