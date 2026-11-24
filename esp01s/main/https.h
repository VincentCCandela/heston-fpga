/* One HTTPS GET, its body handed over as it arrives (https.c). */
#pragma once

#include "httpr.h"

enum { HTTPS_OK = 0, HTTPS_CONNECT = -1, HTTPS_SEND = -2, HTTPS_CUT = -3, HTTPS_BAD = -4, HTTPS_STOPPED = -5 };

/* GET https://<host><path>, with `extra` more header lines (each ended by CRLF, "" for none), the server's certificate
 * checked against the roots in pem.  0: the response is whole (*status; its body went to `body` if that is 200);
 * HTTPS_CONNECT no connection (or no memory); HTTPS_SEND the request could not be sent; HTTPS_CUT it ended early, or
 * nothing came for timeout_ms; HTTPS_BAD it is malformed; HTTPS_STOPPED by the body's function (*stopped what it
 * returned).  *status: 0 until it is known. */
int https_get(const char *host, const char *path, const char *extra, const char *pem, int timeout_ms, httpr_body_fn body,
              void *ctx, int *status, int *stopped);
