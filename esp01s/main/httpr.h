/* An HTTP/1.1 response read as it arrives: its status, then its body as it comes, out of its chunks or counted by its
 * Content-Length.  Nothing here depends on the SDK: esp01s/test/ compiles it on the PC.
 */
#pragma once

#include <stddef.h>
#include <stdint.h>

#define HTTPR_LINE 200               /* a line's bytes kept (the rest of a longer one is dropped) */
#define HTTPR_HEAD_MAX 16384         /* the status line and headers at most */

typedef int (*httpr_body_fn)(void *ctx, const char *p, int n);      /* non-zero: no more of it */

struct httpr {
    int state;
    int status;                      /* 0: not read yet */
    int chunked, has_length, done;
    int stopped;                     /* what the body's function returned, if not 0 */
    int bad;                         /* malformed */
    uint32_t left;                   /* of the body, or of the chunk */
    uint32_t head;                   /* bytes of the status line and headers so far */
    int len;
    char line[HTTPR_LINE];
};

void httpr_init(struct httpr *r);
/* n bytes more: 0; -1 malformed (bad) or the body's function stopped it (stopped).  A body is handed over only with the
 * status 200; with another, done is set as the headers end (the body is not read). */
int  httpr_feed(struct httpr *r, const char *p, int n, httpr_body_fn body, void *ctx);
