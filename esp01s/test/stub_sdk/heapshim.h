/* Put before every SDK and module source (sim_sdk.py, -include): their heap is sim_heap.c's, counted and limited, and
 * the socket calls under TLS go through sim_heap.c too, which can break the network on purpose. */
#pragma once
#define _GNU_SOURCE
#include <assert.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/select.h>
#include <sys/time.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_system.h"
void *sh_malloc(size_t n);
void *sh_calloc(size_t n, size_t s);
void *sh_realloc(void *p, size_t n);
void sh_free(void *p);
char *sh_strdup(const char *s);
char *sh_strndup(const char *s, size_t n);
int sh_asprintf(char **out, const char *fmt, ...);
int sh_vasprintf(char **out, const char *fmt, va_list a);
ssize_t sh_read(int fd, void *b, size_t n);
int sh_getaddrinfo(const char *host, const char *port, const struct addrinfo *hints, struct addrinfo **out);
int sh_connect(int fd, const struct sockaddr *a, socklen_t n);
int sh_select(int n, fd_set *r, fd_set *w, fd_set *e, struct timeval *t);
#undef strdup
#undef strndup
#define malloc sh_malloc
#define calloc sh_calloc
#define realloc sh_realloc
#define free sh_free
#define strdup sh_strdup
#define strndup sh_strndup
#define asprintf sh_asprintf
#define vasprintf sh_vasprintf
#define read sh_read
#define select sh_select
#define getaddrinfo sh_getaddrinfo
#define connect sh_connect
