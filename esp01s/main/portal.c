/* The setup network's pieces that do not need the SDK (main/portal.h). */
#include <ctype.h>
#include <stdbool.h>
#include <string.h>

#include "portal.h"

size_t portal_dns_answer(uint8_t *b, size_t n, size_t cap, const uint8_t ip[4])
{
    if (n < 12 || n > cap) {
        return 0;
    }
    if ((b[2] & 0x80) != 0 || (b[2] & 0x78) != 0) {   /* a response, or not a standard query */
        return 0;
    }
    if (b[4] != 0 || b[5] != 1) {                       /* one question, as every resolver sends */
        return 0;
    }
    size_t p = 12;
    while (p < n && b[p] != 0) {                        /* the name, label by label */
        if ((b[p] & 0xC0) != 0) {                       /* no pointers in a question */
            return 0;
        }
        p += 1 + (size_t)b[p];
    }
    if (p + 5 > n) {                                    /* the root label, the type and the class */
        return 0;
    }
    p++;
    unsigned qtype = (unsigned)b[p] << 8 | b[p + 1], qclass = ((unsigned)b[p + 2] << 8 | b[p + 3]) & 0x7FFF;
    p += 4;
    bool a = qtype == 1 && qclass == 1;
    b[2] = (uint8_t)(0x84 | (b[2] & 0x01));             /* a response, authoritative; recursion desired copied */
    b[3] = 0x00;                                        /* no recursion here, no error */
    b[6] = 0;
    b[7] = a ? 1 : 0;                                   /* the answers */
    memset(b + 8, 0, 4);                                /* no authority, no additional: the query's EDNS dropped */
    if (!a) {
        return p;
    }
    static const uint8_t rr[12] = {0xC0, 0x0C, 0, 1, 0, 1, 0, 0, 0, 10, 0, 4};  /* the question's name, A, IN, 10 s */
    if (p + sizeof rr + 4 > cap) {
        return 0;
    }
    memcpy(b + p, rr, sizeof rr);
    memcpy(b + p + sizeof rr, ip, 4);
    return p + sizeof rr + 4;
}

static int hexval(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

int portal_form_field(const char *body, size_t len, const char *name, char *dst, size_t cap)
{
    size_t nl = strlen(name);
    for (size_t p = 0; p < len;) {
        size_t e = p;                                   /* this field: body[p .. e) */
        while (e < len && body[e] != '&') {
            e++;
        }
        if (e - p > nl && memcmp(body + p, name, nl) == 0 && body[p + nl] == '=') {
            size_t k = 0;
            for (size_t i = p + nl + 1; i < e; i++) {
                int c = (unsigned char)body[i];
                if (c == '+') {
                    c = ' ';
                } else if (c == '%') {
                    int h = i + 2 < e ? hexval(body[i + 1]) : -1, l = i + 2 < e ? hexval(body[i + 2]) : -1;
                    if (h < 0 || l < 0) {
                        return -2;
                    }
                    c = h * 16 + l;
                    i += 2;
                }
                if (c == 0 || c == '\n' || c == '\r' || k + 1 >= cap) {
                    return -2;
                }
                dst[k++] = (char)c;
            }
            dst[k] = '\0';
            return (int)k;
        }
        p = e + 1;
    }
    return -1;
}

long portal_content_length(const char *head)
{
    static const char key[] = "\ncontent-length:";
    for (const char *p = head; *p; p++) {
        size_t i = 0;
        while (key[i] && p[i] && tolower((unsigned char)p[i]) == key[i]) {
            i++;
        }
        if (key[i] == '\0') {
            const char *v = p + i;
            while (*v == ' ' || *v == '\t') {
                v++;
            }
            if (!isdigit((unsigned char)*v)) {
                return -1;
            }
            long n = 0;
            while (isdigit((unsigned char)*v) && n < 1000000) {
                n = n * 10 + (*v++ - '0');
            }
            return n;
        }
    }
    return -1;
}

void portal_html(char *dst, size_t cap, int *n, const char *s)
{
    for (; *s; s++) {
        const char *r;
        char one[2] = {*s, '\0'};
        switch (*s) {
        case '&':  r = "&amp;";  break;
        case '<':  r = "&lt;";   break;
        case '>':  r = "&gt;";   break;
        case '"':  r = "&quot;"; break;
        case '\'': r = "&#39;";  break;
        default:   r = one;      break;
        }
        for (; *r; r++, (*n)++) {
            if ((size_t)*n + 1 < cap) {
                dst[*n] = *r;
                dst[*n + 1] = '\0';
            }
        }
    }
}
