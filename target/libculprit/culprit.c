/*
 * libculprit: see culprit.h.
 */
#include "culprit.h"

#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>

static unsigned long long mono_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (unsigned long long)ts.tv_sec * 1000000000ULL + (unsigned long long)ts.tv_nsec;
}

static const char *policy_name(int policy)
{
    switch (policy) {
    case SCHED_FIFO:     return "fifo";
    case SCHED_RR:       return "rr";
    case SCHED_SPORADIC: return "sporadic";
    default:             return "other";
    }
}

int culprit_register_thread(const char *name, unsigned period_us, unsigned deadline_us)
{
    int policy = 0;
    struct sched_param sp = { 0 };

    pthread_getschedparam(pthread_self(), &policy, &sp);
    if (name != NULL) {
        pthread_setname_np(pthread_self(), name);
    }
    /* On QNX, pthread_self() is the kernel thread ID, the tid in the trace. */
    return trace_logf(CULPRIT_EV_REGISTER,
                      "culprit:reg pid=%d tid=%d name=%s prio=%d policy=%s period_us=%u deadline_us=%u",
                      getpid(), (int)pthread_self(), name != NULL ? name : "?",
                      sp.sched_priority, policy_name(policy), period_us, deadline_us);
}

int culprit_cycle_begin(unsigned seq, unsigned long long release_ns)
{
    return trace_logf(CULPRIT_EV_CYCLE_BEGIN,
                      "culprit:cb pid=%d tid=%d seq=%u release_ns=%llu now_ns=%llu",
                      getpid(), (int)pthread_self(), seq, release_ns, mono_ns());
}

int culprit_cycle_end(unsigned seq)
{
    return trace_logf(CULPRIT_EV_CYCLE_END,
                      "culprit:ce pid=%d tid=%d seq=%u now_ns=%llu",
                      getpid(), (int)pthread_self(), seq, mono_ns());
}

int culprit_mark(const char *text)
{
    return trace_logf(CULPRIT_EV_MARK, "culprit:mark pid=%d tid=%d text=%s",
                      getpid(), (int)pthread_self(), text != NULL ? text : "");
}

int culprit_flow_begin(const char *flow, unsigned id, unsigned long long origin_ns, unsigned deadline_us)
{
    unsigned long long now = mono_ns();
    return trace_logf(CULPRIT_EV_FLOW_BEGIN,
                      "culprit:fb pid=%d tid=%d flow=%s id=%u origin_ns=%llu now_ns=%llu deadline_us=%u",
                      getpid(), (int)pthread_self(), flow != NULL ? flow : "flow", id,
                      origin_ns != 0 ? origin_ns : now, now, deadline_us);
}

int culprit_flow_end(const char *flow, unsigned id)
{
    return trace_logf(CULPRIT_EV_FLOW_END, "culprit:fe pid=%d tid=%d flow=%s id=%u now_ns=%llu",
                      getpid(), (int)pthread_self(), flow != NULL ? flow : "flow", id, mono_ns());
}
