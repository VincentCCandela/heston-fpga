/* The board's writer (sw/lib/outq.c, the code the board runs) and the computer's reader (tools/board_listen.c, the very
   program) against each other, on a simulated board: the USB link's interpreter (rtl/top/bus_bridge.v) on a
   pseudo-terminal, the window's 512 words, a 50 MHz clock.  The writer and the interpreter take turns word by word, so
   that records are overwritten while they are being read.  The records come as the strategy's do: bursts of candidates,
   orders, quiet times.  Checked: every record the reader gives out is one the board made, whole, once, in order; and

     normal   a reader that looks every 1 to 3 ms misses nothing
     stalls   nor does one held up for as much as 35 ms at a time
     slow     held up for longer: it counts what it missed, exactly, orders apart
     late     started when the board has written for a long time: the end of it, whole
     again    stopped and started (--seen), the board writing on: nothing twice, the missed counted
     noise    bytes of the link wrong: no wrong record comes out
     restart  the board's program started again and again

       test_outq READER MODE SEED [CYCLES] */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/personality.h>
#include <sys/wait.h>
#include <termios.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>

#define OUTQ_TEST
#include "../lib/outq.c"

#define MS 50000ull                      /* cycles */
static uint64_t rng;
static uint32_t rnd(uint32_t n) {        /* 0 .. n - 1 */
    rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17;
    return (uint32_t)(rng >> 20) % n;
}

/* ---- the board: the window, the clock, its program as a coroutine ----------------------------------------------- */
static uint32_t window[OUTQ_WINDOW];
static uint64_t clk, target;
static ucontext_t bus_ctx, cpu_ctx;
static int cpu_done;
static void turn(void) { while (clk >= target) swapcontext(&cpu_ctx, &bus_ctx); }
void win_put(int i, uint32_t w) {
    if (i < 0 || i >= OUTQ_WINDOW) { fprintf(stderr, "a write outside the window: %d\n", i); abort(); }
    window[i] = w;
    clk += 30 + rnd(20);
    turn();
}
uint32_t win_clock(void) { clk += 5; return (uint32_t)clk; }
static void compute(uint64_t cycles) { clk += cycles; turn(); }             /* not passing by the pump */
static void wait_for(uint64_t cycles) {                                     /* in io_getc, bus_wait */
    for (uint64_t end = clk + cycles; clk < end;) { clk += 400; outq_pump(); turn(); }
}

typedef struct { uint32_t run, seq, lane, type, n, w[60]; int dropped, seen; } truth_t;
static truth_t *T;
static size_t nt, cap_t;
static uint32_t runs, run_seq;

static void emit(int ln, int type, int n) {
    uint32_t f[OUTQ_HEAD + 60 + OUTQ_TAIL];
    if (nt == cap_t) { cap_t = cap_t ? 2 * cap_t : 4096; T = realloc(T, cap_t * sizeof *T); }
    truth_t *t = &T[nt++];
    memset(t, 0, sizeof *t);
    t->run = runs; t->seq = run_seq++; t->lane = (uint32_t)ln; t->type = (uint32_t)type; t->n = (uint32_t)n;
    for (int i = 0; i < n; i++) t->w[i] = rnd(4) ? rnd(0xFFFFFFFFu) : rnd(5);
    t->w[0] = t->seq; t->w[1] = t->run;
    memcpy(f + OUTQ_HEAD, t->w, 4 * (size_t)n);
    uint32_t d = dropped;
    outq_record(ln, type, f, n);
    t->dropped = dropped != d;
}

static uint32_t rows[8448];
static int cycles_to_do;

static void one_cycle(void) {
    for (int s = 0; s < 6; s++) {
        wait_for(rnd(400) * MS);                          /* the module's bytes */
        if (!rnd(3)) emit(1, 1, 9);
        for (int k = 900 + (int)rnd(900); k > 0; k--) { compute(rnd(5 * MS)); outq_pump(); }   /* carry: the trees */
        outq_return();
        for (int i = 0; i < 8448; i++) rows[i] = 0xB5070029u;          /* (words like a record's first) */
        compute(rnd(3000) * MS);
        if (!rnd(4)) emit(1, 1, 9);
        outq_lend(rows, 8448);
        for (int k = rnd(s == 3 ? 110 : 25); k > 0; k--) { compute(10000 + rnd(60000)); emit(1, 7, rnd(2) ? 41 : 49); }
        compute(rnd(2 * MS));
        outq_lend(rows, 8448);
        emit(1, 9, 37);
    }
    wait_for(rnd(30) * MS);
    outq_lend(rows, 8448);
    compute(rnd(20) * MS);
    for (int k = rnd(8); k > 0; k--) { compute(5000 + rnd(20000)); emit(0, 3 + (int)rnd(1), 3); }
    for (int k = rnd(4); k > 0; k--) { compute(5000 + rnd(20000)); emit(0, 6, 13); }
    for (int k = rnd(10); k > 0; k--) { compute(5000 + rnd(20000)); emit(0, 2, rnd(2) ? 37 : 53); }
    for (int k = rnd(50); k > 0; k--) { compute(20000 + rnd(4000)); emit(1, 7, rnd(2) ? 41 : 49); }
    emit(1, 8, 16);
    wait_for((100 + rnd(3000)) * MS);
}

static int restarts;
static void cpu_main(void) {
    for (int c = 0; c < cycles_to_do; c++) {
        if (c == 0 || (restarts && !rnd(2))) {            /* the program starts */
            runs++;
            run_seq = 0;
            outq_start(0x1000u + runs * 77777u);
        }
        one_cycle();
    }
    wait_for(4000 * MS);                                  /* what waits goes out */
    cpu_done = 1;
    for (;;) { clk = target; swapcontext(&cpu_ctx, &bus_ctx); }
}

static uint64_t bus_clk;
static void run_to(uint64_t t) {                          /* the processor up to the bus's time */
    target = t;
    while (clk < target) swapcontext(&bus_ctx, &cpu_ctx);
}

/* ---- the interpreter on the pseudo-terminal --------------------------------------------------------------------- */
static int ptm, noise;
static uint64_t latency_max = 3 * MS, stall_max;
static int stall_in = 1000;              /* one look in this many is held up */

static void out(const uint8_t *p, size_t n) {
    static uint8_t b[1 << 18];
    memcpy(b, p, n);
    if (noise) {
        for (size_t i = 0; i < n; i++) if (!rnd((uint32_t)noise)) b[i] ^= (uint8_t)(1u << rnd(8));
        if (n && !rnd((uint32_t)noise)) n--;              /* a byte lost: the reader waits for it in vain */
    }
    for (size_t k = 0; k < n;) {
        ssize_t r = write(ptm, b + k, n - k);
        if (r > 0) { k += (size_t)r; continue; }
        if (errno == EAGAIN) { struct pollfd pf = {ptm, POLLOUT, 0}; poll(&pf, 1, 100); continue; }
        return;                          /* nobody there */
    }
}

static uint32_t bus_read(uint32_t a) {
    bus_clk += 1000;                     /* 20 us a word at 2 Mbaud */
    run_to(bus_clk);
    if (a >= 0xA000 && a < 0xA000 + OUTQ_WINDOW) return window[a - 0xA000];
    if (a == 0x8001) return 1;
    if (a == 0x8005) return 0x43590000u;
    return 0;
}

static int state, got;                   /* the interpreter's: 0 a command, 1 its header, 2 its data */
static uint8_t hd[5];
static uint32_t left;
static void byte_in(uint8_t c) {
    static uint8_t reply[4 * 65536];
    if (state == 0) {
        if (c == 'W' || c == 'R') { hd[0] = c; got = 1; state = 1; }
        else if (c == '?') out((const uint8_t *)"HST1", 4);
        return;
    }
    if (state == 1) {
        hd[got++] = c;
        if (got < 5) return;
        uint32_t a = hd[1] | (uint32_t)hd[2] << 8, n = hd[3] | (uint32_t)hd[4] << 8;
        if (!n) { state = 0; return; }
        if (hd[0] == 'W') { left = 4 * n; state = 2; return; }
        for (uint32_t i = 0; i < n; i++) {
            uint32_t v = bus_read(a + i);
            for (int k = 0; k < 4; k++) reply[4 * i + (uint32_t)k] = (uint8_t)(v >> 8 * k);
        }
        out(reply, 4 * (size_t)n);
        state = 0;
        return;
    }
    if (--left == 0) state = 0;
}

static int serve(int ms) {               /* the reader's commands for at most ms of real time without any: how many bytes */
    struct pollfd pf = {ptm, POLLIN, 0};
    if (poll(&pf, 1, ms) <= 0 || !(pf.revents & POLLIN)) return 0;
    uint8_t b[8192];
    ssize_t n = read(ptm, b, sizeof b);
    if (n <= 0) return 0;
    bus_clk += MS / 2 + rnd((uint32_t)latency_max);
    if (stall_max && !rnd((uint32_t)stall_in)) bus_clk += rnd((uint32_t)stall_max);
    run_to(bus_clk);
    for (ssize_t i = 0; i < n; i++) byte_in(b[i]);
    return (int)n;
}

/* ---- the reader, and what it gave out --------------------------------------------------------------------------- */
static char slave[128], dir[64];
static const char *reader_path;
static int instance;

static pid_t start_reader(void) {
    char raw[128], seen[128], log[128], js[128];
    snprintf(raw, sizeof raw, "%s/raw%d", dir, instance);
    snprintf(seen, sizeof seen, "%s/seen", dir);
    snprintf(log, sizeof log, "%s/log%d", dir, instance);
    snprintf(js, sizeof js, "%s/jsonl", dir);
    instance++;
    fflush(stdout);
    pid_t p = fork();
    if (p == 0) {
        int f = open(log, O_WRONLY | O_CREAT | O_TRUNC, 0644);
        dup2(f, 1); dup2(f, 2);
        personality(ADDR_NO_RANDOMIZE);                  /* (the thread sanitizer's shadow memory wants it) */
        execl(reader_path, reader_path, "--port", slave, "--baud", "2000000", "--raw", raw, "--seen", seen, "--jsonl", js,
              (char *)NULL);
        _exit(127);
    }
    return p;
}

static int stop_reader(pid_t p) {        /* its exit status, served until it is gone */
    kill(p, SIGTERM);
    int st;
    for (int k = 0; k < 4000; k++) {
        if (waitpid(p, &st, WNOHANG) == p) return WIFEXITED(st) ? WEXITSTATUS(st) : -1;
        serve(5);
    }
    kill(p, SIGKILL);
    waitpid(p, &st, 0);
    return -2;
}

static int bad;
static void fail(const char *what, long a, long b) { printf("  FAIL: %s (%ld, %ld)\n", what, a, b); bad++; }

static long check_raw(int k) {           /* the records of instance k: each one the board's */
    char name[128];
    snprintf(name, sizeof name, "%s/raw%d", dir, k);
    FILE *f = fopen(name, "rb");
    if (!f) { fail("no records file", k, 0); return 0; }
    long n = 0, last_run = -1, last_seq = -1;
    uint32_t head, w[256];
    while (fread(&head, 4, 1, f) == 1) {
        uint32_t len = head >> 16, type = head & 0xFFFF;
        if (len > 60 || fread(w, 4, len, f) != len) { fail("a record cut short", (long)len, n); break; }
        size_t i = 0;                    /* (the truth is in order: by run and number) */
        size_t lo = 0, hi = nt;
        while (lo < hi) {
            size_t m = (lo + hi) / 2;
            if (T[m].run < w[1] || (T[m].run == w[1] && T[m].seq < w[0])) lo = m + 1; else hi = m;
        }
        i = lo;
        if (i >= nt || T[i].run != w[1] || T[i].seq != w[0]) { fail("a record the board never made", w[1], w[0]); continue; }
        if (T[i].type != type || T[i].n != len || memcmp(T[i].w, w, 4 * len)) fail("a record changed on the way", w[1], w[0]);
        if (T[i].dropped) fail("a record that was never written", w[1], w[0]);
        if (T[i].seen++) fail("a record twice", w[1], w[0]);
        if ((long)w[1] < last_run || ((long)w[1] == last_run && (long)w[0] <= last_seq)) fail("records out of order", w[1], w[0]);
        last_run = w[1]; last_seq = w[0];
        n++;
    }
    fclose(f);
    return n;
}

static long missed_in_log(int k, int orders) {           /* the reader's own count */
    char name[128], line[512];
    snprintf(name, sizeof name, "%s/log%d", dir, k);
    FILE *f = fopen(name, "r");
    long n = 0;
    while (f && fgets(line, sizeof line, f)) {
        unsigned v;
        char *p = strstr(line, orders ? "NOT READ: " : "not read: ");
        if (p && sscanf(p + 10, "%u", &v) == 1) n += v;
    }
    if (f) fclose(f);
    return n;
}

int main(int argc, char **argv) {
    if (argc < 4) return 2;
    reader_path = argv[1];
    const char *mode = argv[2];
    rng = 0x9E3779B97F4A7C15ull * (uint64_t)(atoi(argv[3]) + 1);
    for (int i = 0; i < 20; i++) rnd(2);
    cycles_to_do = argc > 4 ? atoi(argv[4]) : 3;
    int m_stalls = !strcmp(mode, "stalls"), m_slow = !strcmp(mode, "slow"), m_late = !strcmp(mode, "late"),
        m_again = !strcmp(mode, "again"), m_noise = !strcmp(mode, "noise"), m_restart = !strcmp(mode, "restart");
    if (m_stalls) { stall_max = 33 * MS; stall_in = 10; }
    if (m_slow) { stall_max = 700 * MS; stall_in = 20; }
    if (m_restart) restarts = 1;
    snprintf(dir, sizeof dir, "/tmp/test_outq_XXXXXX");
    if (!mkdtemp(dir)) return 2;
    ptm = posix_openpt(O_RDWR | O_NOCTTY | O_NONBLOCK);
    if (ptm < 0 || grantpt(ptm) || unlockpt(ptm) || ptsname_r(ptm, slave, sizeof slave)) { perror("pty"); return 2; }
    int keep = open(slave, O_RDWR | O_NOCTTY);            /* so that the master stays up between readers */
    struct termios t;
    tcgetattr(keep, &t);
    cfmakeraw(&t);
    tcsetattr(keep, TCSANOW, &t);
    static char stack[1 << 18];
    getcontext(&cpu_ctx);
    cpu_ctx.uc_stack.ss_sp = stack;
    cpu_ctx.uc_stack.ss_size = sizeof stack;
    cpu_ctx.uc_link = &bus_ctx;
    makecontext(&cpu_ctx, cpu_main, 0);
    for (int i = 0; i < OUTQ_WINDOW; i++) window[i] = rnd(0xFFFFFFFFu);     /* what the memory held before */
    window[0] = 0;
    bus_clk = 1000;
    run_to(bus_clk);
    if (m_late) { bus_clk += (20000 + rnd(20000)) * MS; run_to(bus_clk); }
    if (m_noise) noise = 3000;
    size_t before = nt;                  /* the records made before the reader was there */
    pid_t p = start_reader();
    long given = 0;
    int served_after = 0, status = 0;
    uint64_t next_stop = bus_clk + (500 + rnd(8000)) * MS;
    int idle = 0;
    while (served_after < 400) {
        if (serve(200)) idle = 0;
        else if (++idle > 50) { fail("the reader does not read", 0, 0); break; }
        if (cpu_done) served_after++;
        if (m_again && !cpu_done && bus_clk > next_stop) {
            stop_reader(p);
            state = 0;
            char b[8192];
            while (read(ptm, b, sizeof b) > 0) { }
            bus_clk += rnd(4) ? rnd(30 * (uint32_t)MS) : rnd(8000) * MS;    /* gone for a moment, or for long */
            run_to(bus_clk);
            p = start_reader();
            next_stop = bus_clk + (500 + rnd(8000)) * MS;
        }
    }
    status = stop_reader(p);
    if (status < 0 || status > 1) fail("the reader's end", status, 0);
    for (int k = 0; k < instance; k++) given += check_raw(k);
    long miss[2] = {0, 0}, total[2] = {0, 0}, dropped_n = 0, first_seen = -1;
    for (size_t i = 0; i < nt; i++) {
        total[T[i].lane]++;
        dropped_n += T[i].dropped;
        if (T[i].seen && first_seen < 0) first_seen = (long)i;
        if (!T[i].seen) miss[T[i].lane]++;
    }
    long said[2] = {0, 0};
    for (int k = 0; k < instance; k++) { said[0] += missed_in_log(k, 1); said[1] += missed_in_log(k, 0); }
    if ((!strcmp(mode, "normal") || m_stalls) && (miss[0] || miss[1])) fail("records missed", miss[0], miss[1]);
    if (dropped_n) fail("records dropped on the board", dropped_n, 0);
    /* every record not given out is one the reader said it missed (those after the last it saw apart: none here) */
    if (!m_noise && !m_restart && (said[0] != miss[0] || said[1] != miss[1])) {
        fail("orders' records missed, and said to be", miss[0], said[0]);
        fail("reports missed, and said to be", miss[1], said[1]);
    }
    if (!given) fail("nothing came", 0, 0);
    printf("[%s] %-8s seed %-4s %ld of %ld records (%ld of %ld orders') in %d runs of the reader, %zu made before it; missed %ld + %ld, "
           "said %ld + %ld\n", bad ? "FAIL" : "ok  ", mode, argv[3], given, (long)nt, total[0] - miss[0], total[0], instance, before,
           miss[0], miss[1], said[0], said[1]);
    char cmd[256];
    if (!bad) { snprintf(cmd, sizeof cmd, "rm -rf %s", dir); if (system(cmd)) return 2; }
    else printf("  kept: %s\n", dir);
    return bad ? 1 : 0;
}
