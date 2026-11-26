/* What the strategy on the board says, read as it says it: the computer's end of the ring buffers the board's
   processor writes (sw/lib/outq.h).  The board never waits for this program, and this program's reading never waits
   for a disk or a terminal:

     - one thread (real-time priority where the system allows it, its memory locked) only reads the board: it looks at
       the rings' counts again and again, about once a millisecond, takes the words written since, checks them
       (overwritten meanwhile? the record's hash, its number) and puts the records into a queue of its own;
     - the other prints the orders and the rest, and writes every record to a file.

   It keeps its own place in the rings, so it can be stopped and started, and the cable pulled and put back: it goes on
   from the last record it had, or says how many it missed.  Only reads go to the board (and, with --feed, a recorded
   cycle's input).

       gcc -O3 -march=native -Wall -Wextra -pthread -I sw/lib -o build/board_listen tools/board_listen.c
       build/board_listen --baud 2000000 --dir build/live --model lsv --seen build/live/lsv.seen

   Times are New York's.  Records: build/live/<day>_<model>.jsonl, a line each, as board_records.py decodes them.

   tools/board_live.py builds and starts it, tools/run_cycle.py reads a recorded cycle with it. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/serial.h>
#include <math.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#include "outq.h"

/* the board's registers (rtl/soc/soc.v) */
#define A_STATUS 0x8001u
#define A_PROGRESS 0x8005u
#define A_LEVEL 0x8008u
#define A_RING 0xA000u
#define A_FEED 0xB000u
#define REPLY_MS 250                     /* a reply takes a millisecond or two, 20 at most */
#define RX_BUFFER 1024u                  /* the bytes the processor's receive buffer holds */

/* the records' types (sw/lib/strategy.h) */
enum { OUT_SAY = 1, OUT_ORDER = 2, OUT_CANCEL = 3, OUT_OPENED = 5, OUT_CLOSED = 6, OUT_CANDIDATE = 7, OUT_EQUITY = 8,
       OUT_BOOK = 9 };
/* this program's own, in the queue between its threads */
enum { EV_LINK = 100, EV_RUN = 101, EV_BAD = 103, EV_STOP = 104, EV_PROGRESS = 105, EV_NORING = 106 };

static const char *port = "/dev/ttyUSB0", *jsonl_path, *dir_path, *raw_path, *seen_path, *feed_path, *model = "lsv";
static long baud = 2000000;
static int cycles_wanted, quiet, stall_ms;
static atomic_int stopping, exit_code;

static int64_t now_ns(clockid_t c) {
    struct timespec t;
    clock_gettime(c, &t);
    return (int64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
static int64_t mono(void) { return now_ns(CLOCK_MONOTONIC); }

/* ---- the queue between the threads: one writer, one reader, no lock -------------------------------------------- */
#define Q_WORDS (1u << 20)
static uint32_t *Q;
static _Atomic uint32_t q_head, q_tail;  /* words, free-running: head the writer's, tail the reader's */
static _Atomic uint32_t q_full;          /* records that found no room */
static int q_event;

/* an entry: words that follow, kind, lane, the monotonic ns it came (2 words), then its words */
static void q_put(uint32_t kind, uint32_t lane, int64_t t, const uint32_t *w, uint32_t n) {
    uint32_t h = atomic_load_explicit(&q_head, memory_order_relaxed), need = n + 5;
    if (Q_WORDS - (h - atomic_load_explicit(&q_tail, memory_order_acquire)) < need) {
        atomic_fetch_add_explicit(&q_full, 1, memory_order_relaxed);
        return;
    }
    const uint32_t e[5] = {n, kind, lane, (uint32_t)t, (uint32_t)((uint64_t)t >> 32)};
    for (uint32_t i = 0; i < 5; i++) Q[(h + i) & (Q_WORDS - 1)] = e[i];
    for (uint32_t i = 0; i < n; i++) Q[(h + 5 + i) & (Q_WORDS - 1)] = w[i];
    atomic_store_explicit(&q_head, h + need, memory_order_release);
    const uint64_t one = 1;
    ssize_t r = write(q_event, &one, sizeof one);
    (void)r;
}

static void q_event_put(uint32_t kind, uint32_t a, uint32_t b) {
    const uint32_t w[2] = {a, b};
    q_put(kind, 0, mono(), w, 2);
}

/* ---- the link: the interpreter's commands (rtl/top/bus_bridge.v) ------------------------------------------------ */
static int fd = -1;

static speed_t baud_of(long b) {
    switch (b) {
    case 115200: return B115200;
    case 1000000: return B1000000;
    case 2000000: return B2000000;
    default: return B0;
    }
}

static void port_close(void) {
    if (fd >= 0) close(fd);
    fd = -1;
}

static int port_open(void) {             /* 0, or errno (EBUSY: another program has it) */
    fd = open(port, O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return errno;
    struct termios t;
    struct serial_struct ss;
    if (flock(fd, LOCK_EX | LOCK_NB)) {  /* as pyserial's exclusive ports (host/hestonfpga/link.py) */
        port_close();
        return EBUSY;
    }
    if (tcgetattr(fd, &t)) { int e = errno; port_close(); return e; }
    cfmakeraw(&t);
    cfsetispeed(&t, baud_of(baud));
    cfsetospeed(&t, baud_of(baud));
    t.c_cflag |= CLOCAL | CREAD;
    t.c_cflag &= ~(tcflag_t)(CRTSCTS | CSTOPB | PARENB);
    t.c_cc[VMIN] = 0;
    t.c_cc[VTIME] = 0;
    if (tcsetattr(fd, TCSANOW, &t)) { int e = errno; port_close(); return e; }
    if (!ioctl(fd, TIOCGSERIAL, &ss)) {  /* the FT232R's latency timer at 1 ms instead of 16 */
        ss.flags |= ASYNC_LOW_LATENCY;
        ioctl(fd, TIOCSSERIAL, &ss);
    }
    tcflush(fd, TCIOFLUSH);
    return 0;
}

static int send_all(const uint8_t *p, size_t n) {
    while (n) {
        ssize_t k = write(fd, p, n);
        if (k > 0) { p += k; n -= (size_t)k; continue; }
        if (k < 0 && errno != EAGAIN && errno != EINTR) return -1;
        struct pollfd pf = {fd, POLLOUT, 0};
        if (poll(&pf, 1, 1000) <= 0 && errno != EINTR) return -1;
    }
    return 0;
}

static int recv_all(uint8_t *p, size_t n, int timeout_ms) {
    int64_t end = mono() + (int64_t)timeout_ms * 1000000;
    while (n) {
        ssize_t k = read(fd, p, n);
        if (k > 0) { p += k; n -= (size_t)k; continue; }
        if (k < 0 && errno != EAGAIN && errno != EINTR) return -1;
        int64_t left = (end - mono()) / 1000000;
        if (left <= 0) { errno = ETIMEDOUT; return -1; }
        struct pollfd pf = {fd, POLLIN, 0};
        int r = poll(&pf, 1, left > 100 ? 100 : (int)left + 1);
        if (r < 0 && errno != EINTR) return -1;
        if (r > 0 && (pf.revents & (POLLHUP | POLLERR | POLLNVAL)) && !(pf.revents & POLLIN)) return -1;
        if (atomic_load(&stopping)) return -1;
    }
    return 0;
}

static void drain(int quiet_ms) {        /* what the board was still sending */
    uint8_t junk[512];
    for (;;) {
        struct pollfd pf = {fd, POLLIN, 0};
        if (poll(&pf, 1, quiet_ms) <= 0 || read(fd, junk, sizeof junk) <= 0) return;
    }
}

static int link_sync(void) {             /* the interpreter idle and answering, as link.py's sync() */
    static const uint8_t zeros[4096];
    static const size_t fills[] = {8, 4 * 4096 + 16, 4 * 65535 + 16};
    for (unsigned f = 0; f < sizeof fills / sizeof *fills && !atomic_load(&stopping); f++) {
        for (size_t pos = 0; pos < fills[f]; pos += sizeof zeros)
            if (send_all(zeros, fills[f] - pos < sizeof zeros ? fills[f] - pos : sizeof zeros)) return -1;
        drain(60);
        uint8_t q = '?', id[4];
        if (send_all(&q, 1)) return -1;
        if (!recv_all(id, 4, 1000) && !memcmp(id, "HST1", 4)) return 0;
    }
    return -1;
}

static size_t put_read(uint8_t *p, uint32_t addr, uint32_t n) {
    p[0] = 'R'; p[1] = (uint8_t)addr; p[2] = (uint8_t)(addr >> 8); p[3] = (uint8_t)n; p[4] = (uint8_t)(n >> 8);
    return 5;
}
static uint32_t word(const uint8_t *p) {
    return p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

/* ---- the reader ------------------------------------------------------------------------------------------------- */
static struct lane {
    uint32_t base, size;
    uint32_t pos;                        /* the next word to read, counted from the program's start */
    int in_step;                         /* pos is where a record starts */
    int numbered;                        /* next is known: */
    uint32_t next;                       /* the next record's number in its lane */
    int again;                           /* the same words read again, not whole before */
    int over;                            /* looks that found the place overwritten */
} lane[OUTQ_LANES] = {{OUTQ_BASE0, OUTQ_SIZE0, 0, 0, 0, 0, 0, 0}, {OUTQ_BASE1, OUTQ_SIZE1, 0, 0, 0, 0, 0, 0}};
static uint32_t run_id;
static int have_run;
static _Atomic uint64_t n_polls, n_records, n_bad;
static _Atomic int64_t longest_ns;       /* between two looks at the board */
static uint8_t *feed;
static size_t feed_n, feed_pos;
static uint32_t level = RX_BUFFER;
static uint32_t last_progress;
static int have_progress;

static void new_run(const uint32_t *h) {
    run_id = h[OUTQ_H_RUN];
    have_run = 1;
    for (int i = 0; i < OUTQ_LANES; i++) {
        uint32_t claim = h[OUTQ_H_CLAIM0 + i];
        lane[i].pos = claim <= lane[i].size ? 0 : claim - lane[i].size;
        lane[i].in_step = lane[i].pos == 0;
        lane[i].numbered = lane[i].in_step;
        lane[i].next = 0;
        lane[i].again = lane[i].over = 0;
    }
    q_event_put(EV_RUN, run_id, 0);
}

static int whole(const uint32_t *w, uint32_t n) {        /* a record at w, its words, or 0 */
    if (n < OUTQ_HEAD + OUTQ_TAIL || w[0] >> 24 != OUTQ_MARK) return 0;
    uint32_t k = (w[0] & 0xFFFFu) + OUTQ_HEAD + OUTQ_TAIL;
    if (k > n) return 0;
    uint32_t h = OUTQ_HASH0;
    for (uint32_t i = 0; i < k - 1; i++) h = (h ^ w[i]) * OUTQ_PRIME;
    return h == w[k - 1] ? (int)k : 0;
}

/* the words of lane i from its place on, n of them, the last the end of a record */
static void take(int i, const uint32_t *w, uint32_t n, int64_t t) {
    struct lane *l = &lane[i];
    if (l->in_step) {                    /* records one after the other, up to the last word; if not, once more */
        uint32_t p = 0;
        int k;
        while (p < n && (k = whole(w + p, n - p)) > 0) p += (uint32_t)k;
        if (p < n && l->again++ < 3) return;
        if (p < n) {
            atomic_fetch_add(&n_bad, 1);
            q_event_put(EV_BAD, (uint32_t)i, l->pos + p);
        }
    }
    l->again = 0;
    uint32_t p = 0;
    while (p < n) {
        int k = whole(w + p, n - p);
        uint32_t num = k ? w[p + 1] : 0;
        if (!k || (l->numbered && num - l->next > 0x7FFFFFFFu)) {   /* not a record's start, or one from before */
            l->in_step = 0;
            p++;
            continue;
        }
        l->in_step = 1;
        l->numbered = 1;
        l->next = num + 1;
        q_put(w[p] >> 16 & 0xFFu, (uint32_t)i, t, w + p, (uint32_t)k);
        atomic_fetch_add_explicit(&n_records, 1, memory_order_relaxed);
        p += (uint32_t)k;
    }
    l->in_step = 1;                      /* the last word was a record's end */
    l->pos += n;
}

/* a look at the board: the counts, then the words written since: 0; -1 the link is lost */
static int look(void) {
    static uint8_t tx[8192], rx[8192];
    static uint32_t h[OUTQ_HDR], got[512];
    size_t ntx = 0, nrx = 0;
    if (feed_pos < feed_n && level < RX_BUFFER - 16 - 64) {     /* a recorded cycle into the receive buffer */
        size_t n = (RX_BUFFER - 16 - level) / 4 * 4;
        if (n > feed_n - feed_pos) n = feed_n - feed_pos;
        tx[0] = 'W'; tx[1] = (uint8_t)A_FEED; tx[2] = (uint8_t)(A_FEED >> 8);
        tx[3] = (uint8_t)(n / 4); tx[4] = (uint8_t)(n / 4 >> 8);
        memcpy(tx + 5, feed + feed_pos, n);
        ntx = 5 + n;
        feed_pos += n;
    }
    ntx += put_read(tx + ntx, A_RING, OUTQ_HDR);
    ntx += put_read(tx + ntx, A_STATUS, 1);
    ntx += put_read(tx + ntx, A_PROGRESS, 1);
    nrx = 4 * (OUTQ_HDR + 2);
    if (feed_n) { ntx += put_read(tx + ntx, A_LEVEL, 1); nrx += 4; }
    if (send_all(tx, ntx) || recv_all(rx, nrx, REPLY_MS)) return -1;
    for (int k = 0; k < OUTQ_HDR; k++) h[k] = word(rx + 4 * k);
    uint32_t status = word(rx + 4 * OUTQ_HDR), progress = word(rx + 4 * OUTQ_HDR + 4);
    if (feed_n) level = word(rx + 4 * OUTQ_HDR + 8);
    static int64_t last;
    int64_t t = mono();
    if (last && t - last > atomic_load_explicit(&longest_ns, memory_order_relaxed)) atomic_store(&longest_ns, t - last);
    last = t;
    atomic_fetch_add_explicit(&n_polls, 1, memory_order_relaxed);
    if (!have_progress || progress != last_progress) {
        have_progress = 1;
        last_progress = progress;
        q_event_put(EV_PROGRESS, progress, status);
    }
    /* what changes everything is believed the second or third time it is read */
    static int stops, odd_runs;
    static uint32_t odd_run;
    static int64_t odd_magic;
    if (status & 2u || !(status & 1u) || progress >> 31) {
        if (++stops < 3) return 0;
        q_event_put(EV_STOP, status, progress);
        atomic_store(&exit_code, 3);
        atomic_store(&stopping, 1);
        return 0;
    }
    stops = 0;
    if (h[OUTQ_H_MAGIC] != OUTQ_MAGIC) {                /* for seconds: no strategy there (a start clears it for a moment) */
        if (!odd_magic) odd_magic = t;
        else if (t - odd_magic > 5000000000) {
            q_event_put(EV_NORING, h[0], 0);
            atomic_store(&exit_code, 4);
            atomic_store(&stopping, 1);
        }
        return 0;
    }
    odd_magic = 0;
    if (!have_run || h[OUTQ_H_RUN] != run_id) {
        if (!odd_runs || h[OUTQ_H_RUN] != odd_run) {
            odd_runs = 1;
            odd_run = h[OUTQ_H_RUN];
            return 0;
        }
        new_run(h);
    }
    odd_runs = 0;
    for (int more = 1, rounds = 0; more && rounds < 64 && !atomic_load(&stopping); rounds++) {
        uint32_t n[OUTQ_LANES], first[OUTQ_LANES];
        more = 0;
        ntx = nrx = 0;
        for (int i = 0; i < OUTQ_LANES; i++) {
            struct lane *l = &lane[i];
            uint32_t end = h[OUTQ_H_END0 + i], claim = h[OUTQ_H_CLAIM0 + i];
            n[i] = first[i] = 0;
            if (claim - end > OUTQ_WINDOW) continue;            /* (not the board's counts: the link lied) */
            if (end - l->pos > 0x7FFFFFFFu) end = l->pos;       /* (counts from before: nothing) */
            if (claim - l->pos > l->size && claim - l->pos <= 0x7FFFFFFFu) {    /* overwritten before it was read */
                if (!l->over++) continue;                       /* (believed the second time) */
                l->pos = claim - l->size;
                l->in_step = 0;
                if (end - l->pos > 0x7FFFFFFFu) end = l->pos;
            }
            l->over = 0;
            n[i] = end - l->pos;
            if (n[i] > l->size) n[i] = 0;
            if (!n[i]) continue;
            more = 1;
            uint32_t at = l->pos % l->size;
            first[i] = n[i] < l->size - at ? n[i] : l->size - at;
            ntx += put_read(tx + ntx, A_RING + l->base + at, first[i]);
            if (n[i] > first[i]) ntx += put_read(tx + ntx, A_RING + l->base, n[i] - first[i]);
            nrx += 4 * n[i];
        }
        if (!more) break;
        ntx += put_read(tx + ntx, A_RING, OUTQ_HDR);
        nrx += 4 * OUTQ_HDR;
        if (send_all(tx, ntx) || recv_all(rx, nrx, REPLY_MS)) return -1;
        if (stall_ms) usleep((useconds_t)(rand() % (stall_ms * 1000 + 1)));     /* a test: a reader held up */
        t = mono();
        for (int k = 0; k < OUTQ_HDR; k++) h[k] = word(rx + nrx - 4 * OUTQ_HDR + 4 * k);
        if (h[OUTQ_H_MAGIC] != OUTQ_MAGIC || h[OUTQ_H_RUN] != run_id) return 0;    /* started again meanwhile */
        const uint8_t *p = rx;
        for (int i = 0; i < OUTQ_LANES; i++) {
            struct lane *l = &lane[i];
            for (uint32_t k = 0; k < n[i]; k++, p += 4) got[k] = word(p);
            if (!n[i]) continue;
            uint32_t over = h[OUTQ_H_CLAIM0 + i] - l->pos;      /* overwritten while they were read: */
            over = over > l->size ? over - l->size : 0;
            if (over > n[i]) over = n[i];
            if (over) { l->pos += over; l->in_step = 0; }
            take(i, got + over, n[i] - over, t);
        }
        last = mono();
    }
    return 0;
}

static void *reader(void *arg) {
    (void)arg;
    struct sched_param sp = {.sched_priority = 40};
    pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);     /* (where the user may; else as any program) */
    int said = 0;
    while (!atomic_load(&stopping)) {
        if (fd < 0) {
            int e = port_open();
            if (!e && link_sync()) { port_close(); e = ETIMEDOUT; }
            if (e) {
                if (!said || said != e) q_event_put(EV_LINK, 0, (uint32_t)e);
                said = e;
                for (int k = 0; k < 10 && !atomic_load(&stopping); k++) usleep(50000);
                continue;
            }
            q_event_put(EV_LINK, 1, 0);
            said = 0;
        }
        errno = 0;
        if (look() && !atomic_load(&stopping)) {
            int e = errno ? errno : EIO;
            if (e == ETIMEDOUT && !link_sync()) {       /* a byte lost: in step again, on the same port */
                q_event_put(EV_LINK, 2, 0);
                continue;
            }
            port_close();
            q_event_put(EV_LINK, 0, (uint32_t)e);
            said = e;
            usleep(200000);
        }
    }
    port_close();
    const uint64_t one = 1;
    ssize_t r = write(q_event, &one, sizeof one);
    (void)r;
    return NULL;
}

/* ---- the records, decoded (host/hestonfpga/board_records.py decode_record) -------------------------------------- */
typedef struct { const uint8_t *p, *end; int bad; } rd_t;
static void rd(rd_t *r, void *v, size_t n) {
    if ((size_t)(r->end - r->p) < n) { memset(v, 0, n); r->bad = 1; r->p = r->end; return; }
    memcpy(v, r->p, n);
    r->p += n;
}
static int32_t ri(rd_t *r) { int32_t v; rd(r, &v, 4); return v; }
static uint32_t ru(rd_t *r) { uint32_t v; rd(r, &v, 4); return v; }
static int64_t rq(rd_t *r) { int64_t v; rd(r, &v, 8); return v; }
static double rf(rd_t *r) { double v; rd(r, &v, 8); return v; }
static void rs(rd_t *r, char *s) {       /* a symbol: letters, digits and the like only */
    rd(r, s, 8);
    s[8] = 0;
    for (int i = 0; i < 8; i++) if (s[i] && (s[i] < 0x21 || s[i] > 0x7E || s[i] == '"' || s[i] == '\\')) s[i] = '?';
}

/* one line of JSON, built here */
static char J[16384];
static size_t jlen;
static int comma;
static void js(const char *f, ...) __attribute__((format(printf, 1, 2)));
static void js(const char *f, ...) {
    va_list a;
    va_start(a, f);
    int k = vsnprintf(J + jlen, sizeof J - jlen, f, a);
    va_end(a);
    if (k > 0) jlen += (size_t)k < sizeof J - jlen ? (size_t)k : sizeof J - jlen - 1;
}
static void key(const char *k) { js("%s\"%s\": ", comma ? ", " : "", k); comma = 1; }
static void j_i(const char *k, int64_t v) { key(k); js("%lld", (long long)v); }
static void j_b(const char *k, int v) { key(k); js(v ? "true" : "false"); }
static void j_s(const char *k, const char *v) { key(k); js("\"%s\"", v); }
static void j_f(const char *k, double v) {               /* the shortest text that reads back as v (Python's repr) */
    key(k);
    if (isnan(v)) { js("NaN"); return; }
    if (isinf(v)) { js(v > 0 ? "Infinity" : "-Infinity"); return; }
    char b[40];
    for (int d = 15; d <= 17; d++) {
        snprintf(b, sizeof b, "%.*g", d, v);
        if (strtod(b, NULL) == v) break;
    }
    if (!strpbrk(b, ".e")) strcat(b, ".0");
    js("%s", b);
}
static void open_obj(void) { js("{"); comma = 0; }
static void close_obj(void) { js("}"); comma = 1; }
static void open_key(const char *k, char c) { key(k); js("%c", c); comma = 0; }

static void date_of(int32_t day, char *s) {              /* days since 1970 */
    time_t t = (time_t)day * 86400;
    struct tm g = {0};
    gmtime_r(&t, &g);
    strftime(s, 16, "%Y-%m-%d", &g);
}

static int n_cycles, n_orders;
static uint32_t cur_run, n_runs;         /* the program's run the records are of */
static uint64_t n_missed[OUTQ_LANES];    /* the records written and not read */
static FILE *fj;

static void say(const char *f, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *f, ...) {
    va_list a;
    va_start(a, f);
    int64_t w = now_ns(CLOCK_REALTIME);
    time_t ws = (time_t)(w / 1000000000);
    struct tm l;
    char b[16];
    localtime_r(&ws, &l);
    strftime(b, sizeof b, "%H:%M:%S", &l);
    printf("%s.%03d  ", b, (int)(w % 1000000000 / 1000000));
    vprintf(f, a);
    putchar('\n');
    fflush(stdout);
    va_end(a);
}

static const char *kind_name(int k) { return k == 0 ? "put" : k == 1 ? "call" : k == 2 ? "condor" : "?"; }
static const char *note(int c) {
    static const char *t[] = {"?", "stale chain", "the desk's prices (the engine failed)", "waiting for the close", "stopped",
                              "the day's loss limit", "no book", "the input was malformed: dropped to the next cycle",
                              "the chain had more quotes than the board holds (the ones it used least dropped)",
                              "no orders on these prices this cycle: the newest option quote was this many seconds old"};
    return t[c >= 1 && c <= 9 ? c : 0];
}

static int64_t wall_of(int64_t t) { return now_ns(CLOCK_REALTIME) - (mono() - t); }    /* a monotonic time's, UTC ns */

static void clock_text(int64_t unix_s, char *s) {
    time_t t = (time_t)unix_s;
    struct tm l = {0};
    localtime_r(&t, &l);
    strftime(s, 16, "%H:%M:%S", &l);
}

static void day_file(int64_t unix_s) {   /* --dir: <New York date>_<model>.jsonl there */
    static char open_day[16];
    char d[16], name[1024];
    time_t t = (time_t)unix_s;
    struct tm l;
    if (!dir_path) return;
    localtime_r(&t, &l);
    strftime(d, sizeof d, "%Y-%m-%d", &l);
    if (fj && !strcmp(d, open_day)) return;
    if (fj) fclose(fj);
    snprintf(name, sizeof name, "%s/%s_%s.jsonl", dir_path, d, model);
    fj = fopen(name, "a");
    if (!fj) { perror(name); exit(2); }
    strcpy(open_day, d);
}

/* a record: its JSON line into J, and what there is to see of it */
static void record(uint32_t type, const uint32_t *w, uint32_t n, int64_t t) {
    rd_t r = {(const uint8_t *)(w + OUTQ_HEAD), (const uint8_t *)(w + n - OUTQ_TAIL), 0};
    char sym[9], day[16], legs[256] = "";
    size_t ln = 0;
    int show = !quiet;
    jlen = 0;
    open_obj();
    switch (type) {
    case OUT_SAY: {
        int code = ri(&r);
        rs(&r, sym);
        double a = rf(&r), b = rf(&r);
        j_s("type", "say"); j_i("code", code); j_s("symbol", sym); j_f("a", a); j_f("b", b); j_i("now", rq(&r));
        if (show) say("note: %s %s %g", note(code), sym, a);
        break;
    }
    case OUT_ORDER: {
        j_s("type", "order");
        int id = ri(&r), opening = ri(&r), position = ri(&r);
        rs(&r, sym);
        int64_t expiry = rq(&r);
        int kind = ri(&r), nl = ri(&r);
        j_i("id", id); j_b("opening", opening); j_i("position", position); j_s("symbol", sym); j_i("expiry", expiry);
        j_s("kind", kind_name(kind));
        open_key("legs", '[');
        if (nl < 0 || nl > 4) { nl = 0; r.bad = 1; }
        for (int i = 0; i < nl; i++) {
            if (comma) js(", ");
            open_obj();
            int side = ri(&r), d = ri(&r), sm = ri(&r), call = ri(&r);
            double K = rf(&r), tgt = rf(&r);
            date_of(d, day);
            j_i("side", side); j_s("day", day); j_f("strike", sm / 1000.0); j_b("call", call); j_f("K", K); j_f("target", tgt);
            close_obj();
            ln += (size_t)snprintf(legs + ln, sizeof legs - ln, "%s%s %c%g", i ? ", " : "", (side > 0) == (opening != 0) ? "buy" : "sell",
                                   call ? 'C' : 'P', K);
        }
        js("]"); comma = 1;
        int qty = ri(&r);
        double limit = rf(&r), width = rf(&r);
        int64_t placed = rq(&r), life = rq(&r);
        int reason = ri(&r);
        double why = rf(&r);
        j_i("qty", qty); j_f("limit", limit); j_f("width", width); j_i("placed", placed); j_i("life", life);
        j_i("reason", reason); j_f("reason_a", why);
        n_orders++;
        if (!r.bad) {
            char at[16], age[64] = "";
            int64_t now = now_ns(CLOCK_REALTIME) / 1000000000;
            clock_text(placed, at);
            date_of((int32_t)(expiry / 86400), day);
            if (now > life) snprintf(age, sizeof age, " - OVER, from before");
            else if (placed > 0 && placed < now - 120) snprintf(age, sizeof age, " - sent %lld minutes ago", (long long)(now - placed) / 60);
            say("ORDER %d, %s, sent %s: %s %s, %s: %s, x%d, for %.2f or %s%s", id, opening ? "OPEN" : "CLOSE", at, sym,
                kind == 2 ? "iron condor" : kind == 1 ? "call spread" : "put spread", day, legs, qty, limit,
                opening ? "more" : "less", age);
        }
        break;
    }
    case OUT_CANCEL: {
        int o = ri(&r);
        j_s("type", "cancel"); j_i("order", o); j_i("now", rq(&r));
        say("order %d cancelled: the market did not pay its price", o);
        break;
    }
    case OUT_OPENED: {
        int position = ri(&r), o = ri(&r), qty = ri(&r);
        double credit = rf(&r), fees = rf(&r);
        int how = ri(&r);
        j_s("type", "opened"); j_i("position", position); j_i("order", o); j_i("qty", qty); j_f("credit", credit);
        j_f("fees", fees); j_i("how", how); j_i("now", rq(&r));
        say("order %d filled: position %d opened, x%d for %.2f", o, position, qty, credit);
        break;
    }
    case OUT_CLOSED: {
        int position = ri(&r), qty = ri(&r);
        double debit = rf(&r), fees = rf(&r), pnl = rf(&r);
        int reason = ri(&r);
        double a = rf(&r);
        j_s("type", "closed"); j_i("position", position); j_i("qty", qty); j_f("debit", debit); j_f("fees", fees);
        j_f("pnl", pnl); j_i("reason", reason); j_f("a", a); j_i("now", rq(&r));
        say("position %d closed, x%d for %.2f: %+.2f after fees", position, qty, debit, pnl);
        break;
    }
    case OUT_CANDIDATE: {
        j_s("type", "candidate");
        rs(&r, sym);
        int64_t chain_now = rq(&r), expiry = rq(&r);
        int kind = ri(&r), nl = ri(&r);
        j_s("symbol", sym); j_i("chain_now", chain_now); j_i("expiry", expiry); j_s("kind", kind_name(kind));
        open_key("legs", '[');
        if (nl < 0 || nl > 4) { nl = 0; r.bad = 1; }
        for (int i = 0; i < nl; i++) {
            if (comma) js(", ");
            open_obj();
            int side = ri(&r), call = ri(&r), sm = ri(&r), model = ri(&r);
            j_i("side", side); j_b("call", call); j_f("strike", sm / 1000.0); j_b("model", model);
            close_obj();
            ln += (size_t)snprintf(legs + ln, sizeof legs - ln, " %c%c%g", side > 0 ? '+' : '-', call ? 'C' : 'P', sm / 1000.0);
        }
        js("]"); comma = 1;
        static const char *names[9] = {"mid0", "nat0", "fair0", "fair1", "width", "p_max", "p_loss", "p_full", "vrp"};
        double v[9];
        for (int i = 0; i < 9; i++) { v[i] = rf(&r); j_f(names[i], v[i]); }
        int why = ri(&r), qty = ri(&r), decision = ri(&r);
        double limit = rf(&r), room = rf(&r), edge = v[0] - v[2], credit = v[3] + edge;
        j_i("why", why); j_i("qty", qty); j_i("decision", decision); j_f("limit", limit); j_f("room", room);
        j_f("edge", edge); j_f("credit", credit); j_f("natural", v[1] + v[3] - v[2]); j_f("max_loss", v[4] - credit);
        if (show && why == 0 && !r.bad)
            say("candidate passing: %s %s%s: credit %.3f, edge %.3f", sym, kind_name(kind), legs, credit, edge);
        break;
    }
    case OUT_EQUITY: {
        int64_t now = rq(&r);
        double realized = rf(&r), fees = rf(&r), unreal = rf(&r), risk = rf(&r);
        int positions = ri(&r), orders = ri(&r), today = ri(&r);
        double capital = rf(&r);
        j_s("type", "equity"); j_i("now", now); j_f("realized", realized); j_f("fees", fees); j_f("unrealized", unreal);
        j_f("open_risk", risk); j_i("positions", positions); j_i("orders", orders); j_i("new_today", today);
        j_f("capital", capital); j_i("board_mask", ru(&r));
        n_cycles++;
        if (show)
            say("the cycle's end: %d positions, %d orders open, realized %.2f (read: %llu records in all, %llu missed, the "
                "longest between two looks %.1f ms)", positions, orders, realized, (unsigned long long)atomic_load(&n_records),
                (unsigned long long)(n_missed[0] + n_missed[1]),
                (double)atomic_load(&longest_ns) * 1e-6);
        break;
    }
    case OUT_BOOK: {
        rs(&r, sym);
        int64_t chain_now = rq(&r);
        double spot = rf(&r), S1 = rf(&r);
        int nlegs = ri(&r), window = ri(&r), board = ri(&r);
        double rms = rf(&r), worst = rf(&r);
        int inside = ri(&r), fit_n = ri(&r), solves = ri(&r);
        double rv = rf(&r);
        int events = ri(&r);
        j_s("type", "book"); j_s("symbol", sym); j_i("chain_now", chain_now); j_f("spot", spot); j_f("S1", S1);
        j_i("legs", nlegs); j_i("window", window); j_b("board", board); j_f("fit_rms", rms); j_f("fit_worst", worst);
        j_i("fit_inside", inside); j_i("fit_n", fit_n); j_i("fit_solves", solves); j_f("rv", rv); j_i("events", events);
        static const char *stages[6] = {"carry", "equivalents", "surface", "book", "symbol", "model"};
        uint32_t ms[8];
        for (int i = 0; i < 8; i++) ms[i] = ru(&r);
        open_key("ms", '{');
        for (int i = 0; i < 6; i++) j_i(stages[i], ms[i]);
        close_obj();
        if (show)
            say("book %-5s %3d legs, %d expiries traded; fit %5.2f vol points rms, %d/%d inside; %.1f s", sym, nlegs, window,
                rms * 100, inside, fit_n, ms[4] / 1000.0);
        break;
    }
    default:
        key("type"); js("\"unknown %u\"", type);
    }
    if (r.bad) j_b("short", 1);
    char when[40];
    int64_t wall = wall_of(t);
    time_t ws = (time_t)(wall / 1000000000);
    struct tm g;
    gmtime_r(&ws, &g);
    strftime(when, sizeof when, "%Y-%m-%dT%H:%M:%S", &g);
    key("received"); js("\"%s.%06d+00:00\"", when, (int)(wall % 1000000000 / 1000));
    j_i("run", cur_run); j_i("n", w[2]); j_i("clk", w[3]);
    close_obj();
    day_file(wall / 1000000000);
    if (fj) { fputs(J, fj); fputc('\n', fj); }
}

/* ---- the other thread ------------------------------------------------------------------------------------------- */
typedef struct { uint32_t run, seq, n, w[256]; } kept_t;
static kept_t *kept;                     /* --raw: every record, to be written in the order they were made */
static size_t n_kept, cap_kept;
static struct { uint32_t run, next[OUTQ_LANES]; } seen;         /* the last records written down (--seen) */
static int have_seen, seen_fd = -1;
static int by_seq(const void *a, const void *b) {
    const kept_t *x = a, *y = b;
    return x->run != y->run ? (x->run < y->run ? -1 : 1) : x->seq < y->seq ? -1 : x->seq > y->seq;
}

static void one(uint32_t kind, uint32_t ln, int64_t t, const uint32_t *w, uint32_t n) {
    switch (kind) {
    case EV_LINK:
        if (w[0] == 2) say("a byte lost on the link: in step again");
        else if (w[0]) say("reading the board on %s at %ld baud", port, baud);
        else if (w[1] == EBUSY) say("another program has %s: waiting for it", port);
        else say("the link to the board is lost (%s): trying again", strerror((int)w[1]));
        return;
    case EV_RUN:
        cur_run = w[0];
        n_runs++;
        if (!have_seen || seen.run != cur_run) { seen.run = cur_run; seen.next[0] = seen.next[1] = 0; }
        have_seen = 1;
        if (!quiet) say("the program's run %08x", cur_run);
        return;
    case EV_BAD: say("a record of lane %u at word %u does not read back: looking for the next", w[0], w[1]); return;
    case EV_NORING:
        say("the program on the board does not write this way (window 0x%08x): load the strategy (board_live.py --load)", w[0]);
        return;
    case EV_STOP:
        say("the processor %s: status 0x%08x, progress 0x%08x", w[0] & 2 ? "trapped" : w[0] & 1 ? "came to its end" : "is not running",
            w[0], w[1]);
        return;
    case EV_PROGRESS:
        if (!quiet) say("progress 0x%08x", w[0]);
        return;
    default: break;
    }
    if (w[1] - seen.next[ln] > 0x7FFFFFFFu) return;     /* had it, in an earlier run of this program */
    if (w[1] != seen.next[ln]) {
        uint32_t k = w[1] - seen.next[ln];
        n_missed[ln] += k;
        if (ln) say("not read: %u reports (candidates, books, notes) written while nobody read", k);
        else say("NOT READ: %u order records written while nobody read", k);
    }
    seen.next[ln] = w[1] + 1;
    if (raw_path && n <= 256) {
        if (n_kept == cap_kept) {
            cap_kept = cap_kept ? 2 * cap_kept : 1024;
            kept = realloc(kept, cap_kept * sizeof *kept);
            if (!kept) { perror("memory"); exit(2); }
        }
        kept[n_kept].run = n_runs;
        kept[n_kept].seq = w[2];
        kept[n_kept].n = n;
        memcpy(kept[n_kept].w, w, 4 * n);
        n_kept++;
    }
    record(kind, w, n, t);
}

static int take_queue(void) {            /* what has come: how many entries */
    static uint32_t w[1024];
    int k = 0;
    uint32_t tail = atomic_load_explicit(&q_tail, memory_order_relaxed);
    while (tail != atomic_load_explicit(&q_head, memory_order_acquire)) {
        uint32_t e[5];
        for (uint32_t i = 0; i < 5; i++) e[i] = Q[(tail + i) & (Q_WORDS - 1)];
        for (uint32_t i = 0; i < e[0] && i < 1024; i++) w[i] = Q[(tail + 5 + i) & (Q_WORDS - 1)];
        tail += e[0] + 5;
        atomic_store_explicit(&q_tail, tail, memory_order_release);
        one(e[1], e[2], (int64_t)((uint64_t)e[4] << 32 | e[3]), w, e[0]);
        k++;
    }
    if (k && fj) fflush(fj);
    if (k && seen_fd >= 0 && have_seen) {
        ssize_t r = pwrite(seen_fd, &seen, sizeof seen, 0);
        (void)r;
    }
    return k;
}

static void on_signal(int s) {
    (void)s;
    atomic_store(&stopping, 1);
}

static void usage(void) {
    fprintf(stderr, "board_listen [--port DEVICE] [--baud N] [--dir DIR --model NAME | --jsonl FILE] [--seen FILE] [--raw FILE] "
                    "[--feed FILE] [--cycles N] [--quiet] [--stall MS]\n");
    exit(2);
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(a, "--quiet")) { quiet = 1; continue; }
        if (!v) usage();
        i++;
        if (!strcmp(a, "--port")) port = v;
        else if (!strcmp(a, "--baud")) baud = atol(v);
        else if (!strcmp(a, "--jsonl")) jsonl_path = v;
        else if (!strcmp(a, "--dir")) dir_path = v;
        else if (!strcmp(a, "--model")) model = v;
        else if (!strcmp(a, "--seen")) seen_path = v;
        else if (!strcmp(a, "--raw")) raw_path = v;
        else if (!strcmp(a, "--feed")) feed_path = v;
        else if (!strcmp(a, "--cycles")) cycles_wanted = atoi(v);
        else if (!strcmp(a, "--stall")) stall_ms = atoi(v);
        else usage();
    }
    if (baud_of(baud) == B0) usage();
    if (feed_path) {
        FILE *f = fopen(feed_path, "rb");
        if (!f) { perror(feed_path); return 2; }
        fseek(f, 0, SEEK_END);
        long k = ftell(f);
        rewind(f);
        feed = calloc(1, (size_t)k + 8);
        if (!feed || fread(feed, 1, (size_t)k, f) != (size_t)k) { perror(feed_path); return 2; }
        fclose(f);
        feed_n = ((size_t)k + 3) / 4 * 4;
    }
    if (jsonl_path && !(fj = fopen(jsonl_path, "a"))) { perror(jsonl_path); return 2; }
    if (seen_path) {
        seen_fd = open(seen_path, O_RDWR | O_CREAT | O_CLOEXEC, 0644);
        if (seen_fd < 0) { perror(seen_path); return 2; }
        have_seen = pread(seen_fd, &seen, sizeof seen, 0) == (ssize_t)sizeof seen;
    }
    setenv("TZ", "America/New_York", 1);
    tzset();
    Q = mmap(NULL, 4 * Q_WORDS, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_POPULATE, -1, 0);
    q_event = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (Q == MAP_FAILED || q_event < 0) { perror("queue"); return 2; }
    mlockall(MCL_CURRENT);               /* (as far as the user may) */
    struct sigaction sa = {.sa_handler = on_signal};
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    pthread_t th;
    if (pthread_create(&th, NULL, reader, NULL)) { perror("thread"); return 2; }
    while (!atomic_load(&stopping)) {
        struct pollfd pf = {q_event, POLLIN, 0};
        poll(&pf, 1, 200);
        uint64_t x;
        ssize_t r = read(q_event, &x, sizeof x);
        (void)r;
        take_queue();
        if (cycles_wanted && n_cycles >= cycles_wanted) atomic_store(&stopping, 1);
    }
    pthread_join(th, NULL);
    take_queue();
    if (raw_path) {                      /* as the program on this computer writes them (sw/host/io_host.c) */
        FILE *f = fopen(raw_path, "wb");
        if (!f) { perror(raw_path); return 2; }
        qsort(kept, n_kept, sizeof *kept, by_seq);
        for (size_t i = 0; i < n_kept; i++) {
            uint32_t k = kept[i].n - OUTQ_HEAD - OUTQ_TAIL, head = (kept[i].w[0] >> 16 & 0xFFu) | k << 16;
            fwrite(&head, 4, 1, f);
            fwrite(kept[i].w + OUTQ_HEAD, 4, k, f);
        }
        fclose(f);
    }
    if (fj) fclose(fj);
    unsigned long long m = n_missed[0] + n_missed[1], b = atomic_load(&n_bad), full = atomic_load(&q_full);
    say("%d cycles, %d orders; %llu records, %llu looks at the board (the longest between two %.1f ms); missed %llu, unreadable %llu, "
        "no room here %llu", n_cycles, n_orders, (unsigned long long)atomic_load(&n_records),
        (unsigned long long)atomic_load(&n_polls), (double)atomic_load(&longest_ns) * 1e-6, m, b, full);
    if (feed_n && feed_pos < feed_n) say("fed %zu of %zu bytes", feed_pos, feed_n);
    int code = atomic_load(&exit_code);    /* 1: records missed; 3: the processor stopped; 4: no strategy on it */
    return code ? code : m || b || full ? 1 : 0;
}
