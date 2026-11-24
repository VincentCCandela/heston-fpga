/* One HTTPS GET over the SDK's TLS (esp-tls).  Its HTTP client (esp_http_client) is not used: it reads past its buffer
 * when the first two chunks of a body arrive with the headers, takes half a minute of nothing for a body's end, and
 * follows redirects with the request's keys.
 */
#include "https.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_log.h"
#include "esp_tls.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/sockets.h"

#include "hft.h"

static const char *TAG = "https";
#define TOTAL_MS 600000u                        /* the longest a whole response may take */
#define REQUEST_MAX 1024

/* bytes to read within timeout_ms: 1; 0 none came; -1 an error */
static int readable(esp_tls_t *tls, int timeout_ms)
{
    if (esp_tls_get_bytes_avail(tls) > 0) {
        return 1;
    }
    int fd = tls->sockfd;
    fd_set r;
    FD_ZERO(&r);
    FD_SET(fd, &r);
    struct timeval t = {.tv_sec = timeout_ms / 1000, .tv_usec = timeout_ms % 1000 * 1000};
    return select(fd + 1, &r, NULL, NULL, &t);
}

static int send_request(esp_tls_t *tls, const char *host, const char *path, const char *extra)
{
    char *q = malloc(REQUEST_MAX);              /* it holds the keys: zeroed before it is given back */
    if (q == NULL) {
        return -1;
    }
    int n = snprintf(q, REQUEST_MAX, "GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: Mozilla/5.0 (heston-fpga)\r\n"
                     "Accept: application/json\r\nAccept-Encoding: identity\r\nConnection: close\r\n%s\r\n", path, host,
                     extra);
    int r = n > 0 && n < REQUEST_MAX ? 0 : -1;
    for (int off = 0; !r && off < n;) {
        int k = (int)esp_tls_conn_write(tls, q + off, (size_t)(n - off));
        if (k <= 0) {
            r = -1;
        } else {
            off += k;
        }
    }
    memset(q, 0, REQUEST_MAX);
    free(q);
    return r;
}

int https_get(const char *host, const char *path, const char *extra, const char *pem, int timeout_ms, httpr_body_fn body,
              void *ctx, int *status, int *stopped)
{
    *status = *stopped = 0;
    esp_tls_cfg_t cfg = {.cacert_buf = (const unsigned char *)pem, .cacert_bytes = strlen(pem) + 1, .timeout_ms = timeout_ms};
    esp_tls_t *tls = esp_tls_init();
    if (tls == NULL) {
        return HTTPS_CONNECT;
    }
    int r = HTTPS_CONNECT;
    if (esp_tls_conn_new_sync(host, (int)strlen(host), 443, &cfg, tls) == 1) {
        tls_mem_keep();                         /* the handshake done: the response's records to come */
        r = send_request(tls, host, path, extra) ? HTTPS_SEND : HTTPS_OK;
    }
    if (r == HTTPS_OK) {
        static struct httpr h;                  /* one at a time: the fetch task's */
        static char buf[1024];
        size_t since = 0;
        uint32_t t0 = ms_now();
        httpr_init(&h);
        while (!h.done) {
            int k = readable(tls, timeout_ms);
            if (k > 0) {
                k = (int)esp_tls_conn_read(tls, buf, sizeof buf);
                if ((k == ESP_TLS_ERR_SSL_WANT_READ || k == ESP_TLS_ERR_SSL_WANT_WRITE) && ms_now() - t0 <= TOTAL_MS) {
                    continue;                   /* a record that was not the response's: the next */
                }
            }
            if (k <= 0 || ms_now() - t0 > TOTAL_MS) {       /* nothing for timeout_ms, an error, the connection's end */
                r = HTTPS_CUT;
                break;
            }
            if (httpr_feed(&h, buf, k, body, ctx)) {
                r = h.stopped ? HTTPS_STOPPED : HTTPS_BAD;
                break;
            }
            if ((since += (size_t)k) >= 16384) {            /* the idle task's turn (the watchdog), whatever arrives */
                since = 0;
                vTaskDelay(1);
            }
        }
        *status = h.status;
        *stopped = h.stopped;
    } else {
        ESP_LOGW(TAG, "%s: %s", host, r == HTTPS_SEND ? "the request could not be sent" : "no connection");
    }
    if (tls->server_fd.fd >= 0) {
        tls->sockfd = -1;                       /* the same socket: esp_tls_conn_delete would close it twice */
    }
    esp_tls_conn_delete(tls);
    return r;
}
