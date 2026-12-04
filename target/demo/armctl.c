/*
 * armctl: a simulated robot-joint controller with planted timing defects,
 * used to demonstrate Culprit on QNX 8.0.
 *
 *   armctl [--bug=none|sem|fixedprio|prio] [--seconds=N]
 *
 * Every thread is pinned to CPU 0 (ThreadCtl runmask) so they compete for one
 * core, as they would on a small controller. All priorities are SCHED_FIFO.
 *
 *   control    prio 40  every 5 ms   asks the sensor server for the joint angle
 *                                    (MsgSend), updates shared state under the
 *                                    state lock, computes for 300 us. Deadline:
 *                                    end of its period.
 *   sensor     prio 12  server       replies to each request after 80 us of work
 *   telemetry  prio 10  every 20 ms  holds the state lock 1.5 ms per snapshot
 *   planner    prio 25  every 40 ms  10 ms CPU burst, starting 1 ms after
 *                                    telemetry has taken the lock
 *
 * The --bug modes all produce the same symptom (control about 6 ms late, once
 * every 40 ms) from different root causes:
 *
 *   none       state lock is a pthread mutex (priority inheritance) and the
 *              sensor channel is normal: no misses. Baseline.
 *   sem        state lock is a sem_t. Semaphores have no owner, so no priority
 *              inheritance: telemetry holds it, planner preempts telemetry,
 *              control waits for the whole planner burst.
 *   fixedprio  sensor channel created with _NTO_CHF_FIXED_PRIORITY. The server
 *              no longer inherits control's priority, so it sits READY at
 *              prio 12 behind planner while control is REPLY-blocked.
 *   prio       planner given prio 45, above control: a plain priority
 *              assignment mistake.
 */
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <semaphore.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/neutrino.h>
#include <sys/siginfo.h>
#include <sys/syspage.h>

#include "culprit.h"

#define US 1000ULL
#define MS 1000000ULL

/* Scheduling plan. */
#define PRIO_CONTROL     40
#define PRIO_PLANNER     25
#define PRIO_PLANNER_BAD 45
#define PRIO_SENSOR      12
#define PRIO_TELEMETRY   10

#define CONTROL_PERIOD   (5 * MS)
#define CONTROL_WORK_US  300
#define SENSOR_WORK_US   80
#define TELEM_PERIOD     (20 * MS)
#define TELEM_HOLD_US    1500
#define PLAN_PERIOD      (40 * MS)
#define PLAN_PHASE       (1 * MS)
#define PLAN_BURST_US    10000

#define PULSE_CODE_TICK  (_PULSE_CODE_MINAVAIL)
#define SENSOR_MSG_READ  0x0101

enum bug { BUG_NONE, BUG_SEM, BUG_FIXEDPRIO, BUG_PRIO };
static const char *const bug_names[] = { "none", "sem", "fixedprio", "prio" };

typedef struct {
    uint16_t type;
    uint16_t joint;
} sensor_req_t;

typedef struct {
    int32_t angle_mdeg;
} sensor_rep_t;

typedef struct {
    int chid;
    int coid;
    timer_t timer;
} ticker_t;

static enum bug g_bug = BUG_NONE;
static uint64_t g_t0;            /* common CLOCK_MONOTONIC base for every timer */
static uint64_t g_cycles_per_sec;
static int g_sensor_chid = -1;
static int g_planner_prio = PRIO_PLANNER;

static sem_t g_state_sem;
static pthread_mutex_t g_state_mtx;
static struct {
    double angle_deg;
    double command;
    unsigned long snapshots;
} g_state;

/* Control-loop statistics, written only by the control thread. */
static volatile unsigned g_cycles;
static volatile unsigned g_misses;
static volatile uint64_t g_worst_response_ns;

/* ------------------------------------------------------------------ helpers */

static void die(const char *what)
{
    fprintf(stderr, "armctl: %s: %s\n", what, strerror(errno));
    exit(EXIT_FAILURE);
}

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static void ns_to_ts(uint64_t ns, struct timespec *ts)
{
    ts->tv_sec = (time_t)(ns / 1000000000ULL);
    ts->tv_nsec = (long)(ns % 1000000000ULL);
}

/*
 * Busy-wait on ClockCycles() rather than clock_gettime() so the spin makes no
 * kernel calls and does not flood the trace. The TSC is per-CPU, which is fine
 * because every thread is pinned to CPU 0.
 */
static void burn_us(unsigned us)
{
    uint64_t end = ClockCycles() + g_cycles_per_sec * us / 1000000ULL;
    while (ClockCycles() < end) {
        /* spin */
    }
}

static void pin_to_cpu0(void)
{
    if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)0x1) == -1) {
        die("ThreadCtl(_NTO_TCTL_RUNMASK)");
    }
}

/*
 * Periodic wake-up the QNX way: a timer delivers a pulse to a private
 * channel, and the thread blocks in MsgReceivePulse(). The pulse carries the
 * thread's own priority, so receiving it does not change the thread's priority.
 */
static void ticker_start(ticker_t *t, int prio, uint64_t phase_ns, uint64_t period_ns)
{
    struct sigevent ev;
    struct itimerspec its;

    t->chid = ChannelCreate(0);
    if (t->chid == -1) {
        die("ChannelCreate(ticker)");
    }
    t->coid = ConnectAttach(0, 0, t->chid, _NTO_SIDE_CHANNEL, 0);
    if (t->coid == -1) {
        die("ConnectAttach(ticker)");
    }
    SIGEV_PULSE_INIT(&ev, t->coid, prio, PULSE_CODE_TICK, 0);
    if (timer_create(CLOCK_MONOTONIC, &ev, &t->timer) == -1) {
        die("timer_create");
    }
    ns_to_ts(g_t0 + phase_ns, &its.it_value);
    ns_to_ts(period_ns, &its.it_interval);
    if (timer_settime(t->timer, TIMER_ABSTIME, &its, NULL) == -1) {
        die("timer_settime");
    }
}

static void ticker_wait(ticker_t *t)
{
    struct _pulse pulse;
    if (MsgReceivePulse(t->chid, &pulse, sizeof pulse, NULL) == -1) {
        die("MsgReceivePulse");
    }
}

static void state_lock(void)
{
    if (g_bug == BUG_SEM) {
        while (sem_wait(&g_state_sem) == -1) {
            if (errno != EINTR) {
                die("sem_wait");
            }
        }
    } else {
        pthread_mutex_lock(&g_state_mtx);
    }
}

static void state_unlock(void)
{
    if (g_bug == BUG_SEM) {
        sem_post(&g_state_sem);
    } else {
        pthread_mutex_unlock(&g_state_mtx);
    }
}

static pthread_t spawn(const char *name, int prio, void *(*fn)(void *), void *arg)
{
    pthread_attr_t attr;
    struct sched_param sp;
    pthread_t tid;
    int rc;

    memset(&sp, 0, sizeof sp);
    sp.sched_priority = prio;
    pthread_attr_init(&attr);
    pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
    pthread_attr_setschedparam(&attr, &sp);
    rc = pthread_create(&tid, &attr, fn, arg);
    pthread_attr_destroy(&attr);
    if (rc != EOK) {
        errno = rc;
        die(name);
    }
    pthread_setname_np(tid, name);
    return tid;
}

/* ------------------------------------------------------------------ threads */

/* A fake joint encoder: a triangle wave between -45 and +45 degrees. */
static int32_t read_encoder(void)
{
    static int32_t angle = 0;
    static int32_t step = 250;

    angle += step;
    if (angle >= 45000 || angle <= -45000) {
        step = -step;
    }
    return angle;
}

static void *sensor_main(void *arg)
{
    (void)arg;
    pin_to_cpu0();
    culprit_register_thread("sensor", 0, 0);

    for (;;) {
        sensor_req_t req;
        sensor_rep_t rep;
        int rcvid = MsgReceive(g_sensor_chid, &req, sizeof req, NULL);

        if (rcvid == -1) {
            die("MsgReceive(sensor)");
        }
        if (rcvid == 0) {
            continue; /* a pulse; nothing to do */
        }
        if (req.type != SENSOR_MSG_READ) {
            MsgError(rcvid, ENOSYS);
            continue;
        }
        burn_us(SENSOR_WORK_US); /* "read the encoder over SPI" */
        rep.angle_mdeg = read_encoder();
        MsgReply(rcvid, EOK, &rep, sizeof rep);
    }
    return NULL;
}

static void *control_main(void *arg)
{
    ticker_t tick;
    int coid;
    unsigned seq;

    (void)arg;
    pin_to_cpu0();
    culprit_register_thread("control", CONTROL_PERIOD / US, CONTROL_PERIOD / US);

    coid = ConnectAttach(0, 0, g_sensor_chid, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) {
        die("ConnectAttach(sensor)");
    }
    ticker_start(&tick, PRIO_CONTROL, 0, CONTROL_PERIOD);

    for (seq = 0;; seq++) {
        sensor_req_t req = { SENSOR_MSG_READ, 1 };
        sensor_rep_t rep;
        uint64_t release, response;

        ticker_wait(&tick);
        release = g_t0 + (uint64_t)seq * CONTROL_PERIOD;
        culprit_cycle_begin(seq, release);

        if (MsgSend(coid, &req, sizeof req, &rep, sizeof rep) == -1) {
            die("MsgSend(sensor)");
        }

        state_lock();
        g_state.angle_deg = rep.angle_mdeg / 1000.0;
        g_state.command = 0.8 * (0.0 - g_state.angle_deg); /* P-control toward 0 deg */
        state_unlock();

        burn_us(CONTROL_WORK_US); /* the control law and actuator output */
        culprit_cycle_end(seq);

        response = now_ns() - release;
        g_cycles++;
        if (response > CONTROL_PERIOD) {
            g_misses++;
        }
        if (response > g_worst_response_ns) {
            g_worst_response_ns = response;
        }
    }
    return NULL;
}

static void *telemetry_main(void *arg)
{
    ticker_t tick;

    (void)arg;
    pin_to_cpu0();
    culprit_register_thread("telemetry", TELEM_PERIOD / US, 0);
    ticker_start(&tick, PRIO_TELEMETRY, 0, TELEM_PERIOD);

    for (;;) {
        ticker_wait(&tick);
        state_lock();
        burn_us(TELEM_HOLD_US); /* serialize a state snapshot while holding the lock */
        g_state.snapshots++;
        state_unlock();
    }
    return NULL;
}

static void *planner_main(void *arg)
{
    ticker_t tick;

    (void)arg;
    pin_to_cpu0();
    culprit_register_thread("planner", PLAN_PERIOD / US, 0);
    ticker_start(&tick, g_planner_prio, PLAN_PHASE, PLAN_PERIOD);

    for (;;) {
        ticker_wait(&tick);
        burn_us(PLAN_BURST_US); /* trajectory planning */
    }
    return NULL;
}

/* --------------------------------------------------------------------- main */

static void usage(void)
{
    fprintf(stderr, "usage: armctl [--bug=none|sem|fixedprio|prio] [--seconds=N]\n");
    exit(EXIT_FAILURE);
}

int main(int argc, char **argv)
{
    unsigned seconds = 5;
    struct timespec end;
    int i;

    for (i = 1; i < argc; i++) {
        if (strncmp(argv[i], "--bug=", 6) == 0) {
            const char *b = argv[i] + 6;
            unsigned k;
            for (k = 0; k < sizeof bug_names / sizeof bug_names[0]; k++) {
                if (strcmp(b, bug_names[k]) == 0) {
                    break;
                }
            }
            if (k == sizeof bug_names / sizeof bug_names[0]) {
                usage();
            }
            g_bug = (enum bug)k;
        } else if (strncmp(argv[i], "--seconds=", 10) == 0) {
            seconds = (unsigned)strtoul(argv[i] + 10, NULL, 10);
            if (seconds == 0) {
                usage();
            }
        } else {
            usage();
        }
    }

    pin_to_cpu0();
    g_cycles_per_sec = SYSPAGE_ENTRY(qtime)->cycles_per_sec;

    if (g_bug == BUG_SEM) {
        /* Defect: a counting semaphore used as a lock. No owner, no priority inheritance. */
        if (sem_init(&g_state_sem, 0, 1) == -1) {
            die("sem_init");
        }
    } else {
        pthread_mutexattr_t ma;
        pthread_mutexattr_init(&ma);
        pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT); /* QNX default, made explicit */
        if (pthread_mutex_init(&g_state_mtx, &ma) != EOK) {
            die("pthread_mutex_init");
        }
        pthread_mutexattr_destroy(&ma);
    }

    /* Defect for --bug=fixedprio: the server stops inheriting its clients' priority. */
    g_sensor_chid = ChannelCreate(g_bug == BUG_FIXEDPRIO ? _NTO_CHF_FIXED_PRIORITY : 0);
    if (g_sensor_chid == -1) {
        die("ChannelCreate(sensor)");
    }

    /* Defect for --bug=prio: the planner outranks the control loop. */
    g_planner_prio = (g_bug == BUG_PRIO) ? PRIO_PLANNER_BAD : PRIO_PLANNER;

    /* Start every timer from one aligned base, at least 100 ms in the future. */
    g_t0 = (now_ns() / (100 * MS) + 2) * (100 * MS);

    spawn("sensor", PRIO_SENSOR, sensor_main, NULL);
    spawn("telemetry", PRIO_TELEMETRY, telemetry_main, NULL);
    spawn("planner", g_planner_prio, planner_main, NULL);
    spawn("control", PRIO_CONTROL, control_main, NULL);

    printf("armctl: bug=%s pid=%d running for %u s\n", bug_names[g_bug], getpid(), seconds);
    fflush(stdout);

    ns_to_ts(g_t0 + (uint64_t)seconds * 1000 * MS, &end);
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &end, NULL) == EINTR) {
        /* retry */
    }

    printf("armctl: bug=%s cycles=%u misses=%u worst_response_us=%llu deadline_us=%llu\n",
           bug_names[g_bug], g_cycles, g_misses,
           (unsigned long long)(g_worst_response_ns / US),
           (unsigned long long)(CONTROL_PERIOD / US));
    return EXIT_SUCCESS;
}
