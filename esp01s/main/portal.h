/* The setup network's small pieces that do not need the SDK (main/portal.c), so that esp01s/test/ checks them on the
 * PC: the DNS answers that send every name to the module, and the reading of the setup page's form. */
#pragma once

#include <stddef.h>
#include <stdint.h>

/* The answer to the DNS query in b[0 .. n), written over it: an A question is answered with ip (4 bytes, network
 * order), any other with no answer and no error.  Returns the answer's length, or 0 to send nothing (not a query, or
 * not one this can read). */
size_t portal_dns_answer(uint8_t *b, size_t n, size_t cap, const uint8_t ip[4]);

/* The value of field name in an application/x-www-form-urlencoded body of len bytes, decoded into dst (cap bytes,
 * NUL-terminated).  Returns its length; -1 if the field is absent; -2 if it does not fit, or holds a NUL, a newline
 * or a bad %-escape. */
int portal_form_field(const char *body, size_t len, const char *name, char *dst, size_t cap);

/* The request's Content-Length (head: its headers, NUL-terminated), or -1 if there is none or it is not a number. */
long portal_content_length(const char *head);

/* s into dst at *n with & < > " ' as entities, as snprintf would: *n grows by the full length even past cap, and
 * what fits is NUL-terminated. */
void portal_html(char *dst, size_t cap, int *n, const char *s);
