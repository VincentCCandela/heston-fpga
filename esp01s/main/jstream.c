/* The streaming JSON reader (jstream.h). */
#include <string.h>

#include "jstream.h"

enum { S_VALUE, S_KEY, S_COLON, S_STRING, S_SCALAR, S_AFTER, S_DONE };

void js_init(struct jstream *js, void *ctx, js_scalar_fn on_scalar, js_close_fn on_close)
{
    memset(js, 0, sizeof *js);
    js->state = S_VALUE;
    js->ctx = ctx;
    js->on_scalar = on_scalar;
    js->on_close = on_close;
}

const char *js_key(const struct jstream *js, int k)
{
    int i = k < 0 ? js->depth + k : k;
    return (i >= 0 && i < js->depth) ? js->key[i] : "";
}

static int fail(struct jstream *js)
{
    if (!js->error) {
        js->error = (int)js->offset + 1;
    }
    return -1;
}

static void put(struct jstream *js, char c)
{
    if (js->len < JS_TEXT - 1) {
        js->text[js->len++] = c;
    } else if (js->len == JS_TEXT - 1) {
        js->cut++;
        js->len++;                                  /* counted once */
    }
}

static void emit(struct jstream *js, int kind)
{
    int n = js->len < JS_TEXT ? js->len : JS_TEXT - 1;
    js->text[n] = 0;
    if (js->on_scalar) {
        js->on_scalar(js->ctx, js, js->text, n, kind);
    }
    js->len = 0;
}

static int open_c(struct jstream *js, char c)
{
    if (js->depth >= JS_DEPTH) {
        return fail(js);
    }
    js->kind[js->depth] = c;
    js->key[js->depth][0] = 0;
    js->depth++;
    js->state = c == '{' ? S_KEY : S_VALUE;
    return 0;
}

static int close_c(struct jstream *js, char c)
{
    if (js->depth == 0 || js->kind[js->depth - 1] != (c == '}' ? '{' : '[')) {
        return fail(js);
    }
    if (js->on_close) {
        js->on_close(js->ctx, js, c == '}');
    }
    js->depth--;
    js->state = js->depth ? S_AFTER : S_DONE;
    return 0;
}

static int is_ws(char c) { return c == ' ' || c == '\t' || c == '\r' || c == '\n'; }

static int step(struct jstream *js, char c)
{
    switch (js->state) {
    case S_VALUE:
        if (is_ws(c)) return 0;
        if (c == '{' || c == '[') return open_c(js, c);
        if (c == ']' && js->depth && js->kind[js->depth - 1] == '[') return close_c(js, c);   /* an empty array */
        if (c == '"') { js->is_key = 0; js->len = 0; js->esc = 0; js->state = S_STRING; return 0; }
        if (c == '-' || (c >= '0' && c <= '9') || c == 't' || c == 'f' || c == 'n') {
            js->len = 0;
            put(js, c);
            js->state = S_SCALAR;
            return 0;
        }
        return fail(js);
    case S_KEY:
        if (is_ws(c)) return 0;
        if (c == '"') { js->is_key = 1; js->len = 0; js->esc = 0; js->state = S_STRING; return 0; }
        if (c == '}') return close_c(js, c);
        return fail(js);
    case S_COLON:
        if (is_ws(c)) return 0;
        if (c == ':') { js->state = S_VALUE; return 0; }
        return fail(js);
    case S_STRING:
        if (js->esc == 1) {                         /* after a backslash */
            js->esc = 0;
            switch (c) {
            case 'n': put(js, '\n'); break;
            case 't': put(js, '\t'); break;
            case 'r': put(js, '\r'); break;
            case 'b': put(js, '\b'); break;
            case 'f': put(js, '\f'); break;
            case 'u': js->esc = 2; put(js, '?'); break;   /* \uXXXX: not needed here; kept as '?' */
            default: put(js, c); break;             /* \" \\ \/ */
            }
            return 0;
        }
        if (js->esc >= 2) {                         /* the four hex digits of a \u */
            js->esc = js->esc == 5 ? 0 : js->esc + 1;
            return 0;
        }
        if (c == '\\') { js->esc = 1; return 0; }
        if (c == '"') {
            if (js->is_key) {
                int n = js->len < JS_KEY ? js->len : JS_KEY - 1;
                memcpy(js->key[js->depth - 1], js->text, n);
                js->key[js->depth - 1][n] = 0;
                js->len = 0;
                js->state = S_COLON;
            } else {
                emit(js, JS_STRING);
                js->state = S_AFTER;
            }
            return 0;
        }
        put(js, c);
        return 0;
    case S_SCALAR:
        if ((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '+' || c == '-' ||
            c == '.') {
            put(js, c);
            return 0;
        }
        emit(js, (js->text[0] == 't' || js->text[0] == 'f' || js->text[0] == 'n') ? JS_LITERAL : JS_NUMBER);
        js->state = S_AFTER;
        return step(js, c);                         /* the delimiter */
    case S_AFTER:
        if (is_ws(c)) return 0;
        if (c == ',') {
            if (!js->depth) return fail(js);
            js->state = js->kind[js->depth - 1] == '{' ? S_KEY : S_VALUE;
            return 0;
        }
        if (c == '}' || c == ']') return close_c(js, c);
        return fail(js);
    case S_DONE:
        return is_ws(c) ? 0 : fail(js);
    }
    return fail(js);
}

int js_feed(struct jstream *js, const char *p, size_t n)
{
    if (js->error) {
        return -1;
    }
    for (size_t i = 0; i < n; i++, js->offset++) {
        if (step(js, p[i])) {
            return -1;
        }
    }
    return 0;
}
