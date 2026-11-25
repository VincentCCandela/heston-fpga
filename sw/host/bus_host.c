/* The pipeline's bus on this computer (sw/lib/bus.h): the USB link's protocol (rtl/top/bus_bridge.v:
   'W' addr count words, 'R' addr count, 'X' mask -> 'K', '?' -> "HST1") to the board on a serial port, or to the
   bit-accurate simulator (tools/bus_sim.py) through a pipe.  Writes are queued, a run of consecutive addresses
   as one command, and go with the next read or wait in one transfer, which ends with that read or wait (the
   interpreter takes no bytes while it sends a reply, so nothing may follow it in the same transfer).

     bus_open("/dev/ttyUSB0")           the board at 1 Mbaud
     bus_open("/dev/ttyUSB0@2000000")   ... at 2 Mbaud (the LSV build)
     bus_open("sim:heston")             the simulator: heston, bates, lsv, rb */
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>
#include <sys/wait.h>

#include "../lib/bus.h"
#include "bus_host.h"

#define CHUNK 4096                              /* words a command carries at most */
static int fd_in = -1, fd_out = -1;
static pid_t sim_pid = 0;
static uint8_t tx[4 * 65536 + 64];
static size_t ntx = 0;
static size_t w_head = (size_t)-1;              /* where the open 'W' command starts in tx, if any */
static uint16_t w_next;                         /* the address its next word would have */
static uint32_t w_count;
static double timeout_s = 20.0;
bus_stats_t bus_stats;

static void die(const char *what) {
    fprintf(stderr, "bus: %s: %s\n", what, errno ? strerror(errno) : "failed");
    exit(2);
}

static void put(const void *p, size_t n) {
    if (ntx + n > sizeof tx) die("transfer too long");
    memcpy(tx + ntx, p, n);
    ntx += n;
}

static FILE *tx_log = NULL;                     /* BUS_TX_LOG=FILE: every byte sent, for the checks */

static void send_all(const uint8_t *p, size_t n) {
    if (tx_log) fwrite(p, 1, n, tx_log);
    while (n) {
        ssize_t k = write(fd_out, p, n);
        if (k < 0) { if (errno == EINTR) continue; die("write"); }
        p += k; n -= (size_t)k;
    }
}

static void recv_all(uint8_t *p, size_t n) {
    struct timespec t0;
    clock_gettime(CLOCK_MONOTONIC, &t0);
    while (n) {
        struct pollfd pf = {fd_in, POLLIN, 0};
        int r = poll(&pf, 1, 100);
        if (r < 0) { if (errno == EINTR) continue; die("poll"); }
        if (r == 0) {
            struct timespec t;
            clock_gettime(CLOCK_MONOTONIC, &t);
            if ((t.tv_sec - t0.tv_sec) + 1e-9 * (t.tv_nsec - t0.tv_nsec) > timeout_s) {
                errno = 0;
                die("no reply from the device in time");
            }
            continue;
        }
        ssize_t k = read(fd_in, p, n);
        if (k < 0) { if (errno == EINTR || errno == EAGAIN) continue; die("read"); }
        if (k == 0) { errno = 0; die("the device closed the link"); }
        p += k; n -= (size_t)k;
    }
}

void bus_write(uint16_t addr, uint32_t v) {
    if (w_head != (size_t)-1 && addr == w_next && w_count < CHUNK) {
        w_count++;
        tx[w_head + 3] = (uint8_t)w_count;
        tx[w_head + 4] = (uint8_t)(w_count >> 8);
    } else {
        uint8_t h[5] = {'W', (uint8_t)addr, (uint8_t)(addr >> 8), 1, 0};
        w_head = ntx;
        put(h, 5);
        w_count = 1;
    }
    uint8_t b[4] = {(uint8_t)v, (uint8_t)(v >> 8), (uint8_t)(v >> 16), (uint8_t)(v >> 24)};
    put(b, 4);
    w_next = (uint16_t)(addr + 1);
}

void bus_write_n(uint16_t addr, const uint32_t *v, int n) {
    for (int k = 0; k < n; k++) bus_write((uint16_t)(addr + k), v[k]);
}

/* reads and waits queued for the next transfer: each read lands in its destination, each wait's 'K' is checked,
   when the transfer comes back */
#define QMAX 256
/* the bytes of read and wait commands one transfer may send: while the interpreter waits for an engine or sends a
   reply it takes no bytes, and those behind pile up in the board's 512-byte receive FIFO (as the Python's clients
   split their batches: rbergomi/host/rbfpga/client.py QUEUE) */
#define QUEUE 320
static struct { uint32_t *dst; int n; } q[QMAX];         /* n < 0: a wait */
static int nq = 0;
static size_t q_bytes = 0, q_cmd = 0;

void bus_sync(void) {
    static uint8_t r[4 * 65536 + QMAX];
    if (!nq && !ntx) return;
    send_all(tx, ntx);
    bus_stats.bytes_tx += ntx;
    ntx = 0;
    w_head = (size_t)-1;
    if (q_bytes) recv_all(r, q_bytes);
    bus_stats.bytes_rx += q_bytes;
    bus_stats.transfers++;
    size_t pos = 0;
    for (int k = 0; k < nq; k++) {
        if (q[k].n < 0) {
            if (r[pos++] != 'K') { errno = 0; die("expected 'K' after a wait: the link is out of step"); }
            continue;
        }
        for (int i = 0; i < q[k].n; i++, pos += 4)
            q[k].dst[i] = r[pos] | (uint32_t)r[pos + 1] << 8 | (uint32_t)r[pos + 2] << 16 | (uint32_t)r[pos + 3] << 24;
    }
    nq = 0;
    q_bytes = 0;
    q_cmd = 0;
}

static void enqueue(const uint8_t *cmd, size_t ncmd, uint32_t *dst, int n, size_t nreply) {
    if (nq == QMAX || q_bytes + nreply > 4 * 65536 || (nq && q_cmd + ncmd > QUEUE)) bus_sync();
    q_cmd += ncmd;
    put(cmd, ncmd);
    w_head = (size_t)-1;
    q[nq].dst = dst; q[nq].n = n; nq++;
    q_bytes += nreply;
}

void bus_read_q(uint16_t addr, uint32_t *dst, int n) {
    while (n > 0) {
        int m = n < CHUNK ? n : CHUNK;
        uint8_t c[5] = {'R', (uint8_t)addr, (uint8_t)(addr >> 8), (uint8_t)m, (uint8_t)(m >> 8)};
        enqueue(c, 5, dst, m, 4 * (size_t)m);
        dst += m; addr = (uint16_t)(addr + m); n -= m;
    }
}

void bus_read_n(uint16_t addr, uint32_t *v, int n) {
    bus_read_q(addr, v, n);
    bus_sync();
}

uint32_t bus_read(uint16_t addr) {
    uint32_t v;
    bus_read_n(addr, &v, 1);
    return v;
}

/* queued: the reads after it in the transfer see the engine done */
void bus_wait(uint32_t mask) {
    uint8_t c[2] = {'X', (uint8_t)mask};
    enqueue(c, 2, NULL, -1, 1);
}

/* the interpreter idle and answering: fillers until a pending command is complete, then '?' (as link.py's sync) */
static void sync_link(void) {
    static const size_t fills[] = {8, 4 * CHUNK + 16, 4 * 65535 + 16};
    for (unsigned f = 0; f < sizeof fills / sizeof fills[0]; f++) {
        static uint8_t zeros[4096];
        for (size_t pos = 0; pos < fills[f]; pos += sizeof zeros) {
            size_t n = fills[f] - pos < sizeof zeros ? fills[f] - pos : sizeof zeros;
            send_all(zeros, n);
        }
        usleep(200000);
        uint8_t junk[256];
        for (;;) {                              /* whatever it was still sending */
            struct pollfd pf = {fd_in, POLLIN, 0};
            if (poll(&pf, 1, 50) <= 0) break;
            if (read(fd_in, junk, sizeof junk) <= 0) break;
        }
        uint8_t q = '?', id[4];
        send_all(&q, 1);
        double keep = timeout_s;
        timeout_s = 2.0;
        struct pollfd pf = {fd_in, POLLIN, 0};
        if (poll(&pf, 1, 2000) > 0) {
            recv_all(id, 4);
            timeout_s = keep;
            if (!memcmp(id, "HST1", 4)) return;
        }
        timeout_s = keep;
    }
    errno = 0;
    die("no answer to the identification request (not this design, or no bitstream loaded)");
}

static speed_t baud_of(long b) {
    switch (b) {
    case 115200: return B115200;
    case 1000000: return B1000000;
    case 2000000: return B2000000;
    default: errno = 0; die("unsupported baud rate"); return B0;
    }
}

void bus_open(const char *spec) {
    const char *log = getenv("BUS_TX_LOG"), *limit = getenv("BUS_TIMEOUT");
    if (log && *log) tx_log = fopen(log, "wb");
    if (limit && *limit) timeout_s = atof(limit);       /* seconds a reply may take (the simulated LSV engine's march) */
    if (!strncmp(spec, "sim:", 4)) {
        int to_sim[2], from_sim[2];
        if (pipe(to_sim) || pipe(from_sim)) die("pipe");
        sim_pid = fork();
        if (sim_pid < 0) die("fork");
        if (sim_pid == 0) {
            dup2(to_sim[0], 0); dup2(from_sim[1], 1);
            close(to_sim[1]); close(from_sim[0]);
            const char *root = getenv("HESTON_FPGA_ROOT");
            char script[4096];
            snprintf(script, sizeof script, "%s/tools/bus_sim.py", root ? root : ".");
            execlp("python3", "python3", "-s", script, spec + 4, (char *)NULL);
            _exit(127);
        }
        close(to_sim[0]); close(from_sim[1]);
        fd_out = to_sim[1];
        fd_in = from_sim[0];
        signal(SIGPIPE, SIG_IGN);
        return;
    }
    char path[512];
    long baud = 1000000;
    snprintf(path, sizeof path, "%s", spec);
    char *at = strchr(path, '@');
    if (at) { *at = 0; baud = strtol(at + 1, NULL, 10); }
    int fd = open(path, O_RDWR | O_NOCTTY);
    if (fd < 0) die(path);
    struct termios t;
    if (tcgetattr(fd, &t)) die("tcgetattr");
    cfmakeraw(&t);
    cfsetispeed(&t, baud_of(baud));
    cfsetospeed(&t, baud_of(baud));
    t.c_cflag |= CLOCAL | CREAD;
    t.c_cflag &= ~(CRTSCTS | CSTOPB | PARENB);
    t.c_cc[VMIN] = 0;
    t.c_cc[VTIME] = 0;
    if (tcsetattr(fd, TCSANOW, &t)) die("tcsetattr");
    tcflush(fd, TCIOFLUSH);
    fd_in = fd_out = fd;
    sync_link();
}

void bus_close(void) {
    bus_sync();
    if (tx_log) { fclose(tx_log); tx_log = NULL; }
    if (fd_out >= 0) close(fd_out);
    if (fd_in >= 0 && fd_in != fd_out) close(fd_in);
    fd_in = fd_out = -1;
    if (sim_pid > 0) { waitpid(sim_pid, NULL, 0); sim_pid = 0; }
}
