/* An HTTP/1.1 response (httpr.h). */
#include "httpr.h"

#include <string.h>

enum { STATUS, HEADER, COUNTED, CHUNK_SIZE, CHUNK, CHUNK_END, TRAILER };

void httpr_init(struct httpr *r)
{
    memset(r, 0, sizeof *r);
}

static int lower(int c) { return c >= 'A' && c <= 'Z' ? c + 32 : c; }

/* the value of header `name` (lower case, with its colon) if the line is that one, its leading blanks skipped */
static const char *value(const char *line, const char *name)
{
    while (*name) {
        if (lower((unsigned char)*line++) != *name++) {
            return NULL;
        }
    }
    while (*line == ' ' || *line == '\t') {
        line++;
    }
    return line;
}

static int has_chunked(const char *v)           /* the last coding of a Transfer-Encoding is chunked */
{
    const char *want = "chunked";
    size_t n = strlen(v);
    while (n && (v[n - 1] == ' ' || v[n - 1] == '\t')) {
        n--;
    }
    if (n < 7) {
        return 0;
    }
    for (int i = 0; i < 7; i++) {
        if (lower((unsigned char)v[n - 7 + (size_t)i]) != want[i]) {
            return 0;
        }
    }
    return 1;
}

static int number(const char *v, int base, uint32_t *out)        /* digits, then nothing but blanks or a ';' */
{
    uint32_t x = 0;
    int k = 0;
    for (;; v++, k++) {
        int c = lower((unsigned char)*v), d;
        if (c >= '0' && c <= '9') {
            d = c - '0';
        } else if (base == 16 && c >= 'a' && c <= 'f') {
            d = c - 'a' + 10;
        } else {
            break;
        }
        if (x > (0x7FFFFFFFu - (uint32_t)d) / (uint32_t)base) {
            return -1;
        }
        x = x * (uint32_t)base + (uint32_t)d;
    }
    if (!k || (*v && *v != ' ' && *v != '\t' && *v != ';')) {
        return -1;
    }
    *out = x;
    return 0;
}

static int line_end(struct httpr *r)            /* a whole line is in r->line: 0, or -1 malformed */
{
    const char *v;
    uint32_t n;
    switch (r->state) {
    case STATUS:                                /* HTTP/1.x NNN text */
        if (strncmp(r->line, "HTTP/1.", 7) || r->line[7] == 0 || r->line[8] != ' ' || number(r->line + 9, 10, &n) ||
            n < 100 || n > 599) {
            return -1;
        }
        r->status = (int)n;
        r->state = HEADER;
        return 0;
    case HEADER:
        if (r->len == 0) {                      /* the headers' end */
            if (r->status < 200) {              /* an interim response: the real one follows */
                r->status = 0;
                r->chunked = r->has_length = 0;
                r->state = STATUS;
            } else if (r->status != 200) {
                r->done = 1;
            } else if (r->chunked) {
                r->state = CHUNK_SIZE;
            } else if (r->has_length) {
                r->state = COUNTED;
                r->done = r->left == 0;
            } else {
                return -1;                      /* a body nothing tells the end of: not taken */
            }
        } else if ((v = value(r->line, "content-length:")) != NULL) {
            if (number(v, 10, &r->left)) {
                return -1;
            }
            r->has_length = 1;
        } else if ((v = value(r->line, "transfer-encoding:")) != NULL) {
            if (!has_chunked(v)) {
                return -1;
            }
            r->chunked = 1;
        } else if ((v = value(r->line, "content-encoding:")) != NULL) {
            if (value(v, "identity") == NULL) {
                return -1;                      /* compressed: not asked for */
            }
        }
        return 0;
    case CHUNK_SIZE:
        if (number(r->line, 16, &r->left)) {
            return -1;
        }
        r->state = r->left ? CHUNK : TRAILER;
        return 0;
    case CHUNK_END:                             /* the empty line after a chunk's bytes */
        r->state = CHUNK_SIZE;
        return r->len ? -1 : 0;
    default:                                    /* TRAILER */
        if (r->len == 0) {
            r->done = 1;
        }
        return 0;
    }
}

int httpr_feed(struct httpr *r, const char *p, int n, httpr_body_fn body, void *ctx)
{
    while (n > 0 && !r->done && !r->bad && !r->stopped) {
        if (r->state == COUNTED || r->state == CHUNK) {
            int k = (uint32_t)n < r->left ? n : (int)r->left;
            r->stopped = body(ctx, p, k);
            r->left -= (uint32_t)k;
            p += k;
            n -= k;
            if (r->left == 0) {
                if (r->state == COUNTED) {
                    r->done = 1;
                } else {
                    r->state = CHUNK_END;
                }
            }
            continue;
        }
        char c = *p++;
        n--;
        if ((r->state == STATUS || r->state == HEADER || r->state == TRAILER) && ++r->head > HTTPR_HEAD_MAX) {
            r->bad = 1;
        } else if (c == '\n') {
            if (r->len && r->line[r->len - 1] == '\r') {
                r->len--;
            }
            r->line[r->len] = 0;
            r->bad = line_end(r) != 0;
            r->len = 0;
        } else if (r->len < HTTPR_LINE - 1) {
            r->line[r->len++] = c;
        }                                       /* else: the rest of a long line */
    }
    return r->bad || r->stopped ? -1 : 0;
}
