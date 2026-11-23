/* A JSON reader that takes the text a few bytes at a time, as it arrives over TLS, and keeps no more of it than
 * one token: the module fetches chains of a megabyte with tens of kilobytes of RAM (esp01s/main/fetch.c).
 *
 * It calls back for every scalar (a string's text unquoted, a number's or a literal's text as it stands) with the
 * path of keys down to it (an array adds no key, so every element of an array sits at the same path), and for
 * every object or array that closes.  Nothing here depends on the SDK: esp01s/test/ compiles it on the PC.
 */
#pragma once

#include <stddef.h>

#define JS_DEPTH 10              /* nesting at most */
#define JS_KEY 40                /* a key's bytes kept (a longer one is cut) */
#define JS_TEXT 160              /* a scalar's bytes kept (a longer one is cut; js_cut counts them) */

enum { JS_STRING = 1, JS_NUMBER = 2, JS_LITERAL = 3 };          /* a scalar's kind (literal: true, false, null) */

struct jstream;
/* path[0 .. depth-1]: the keys from the outermost object in; "" for an array's level */
typedef void (*js_scalar_fn)(void *ctx, struct jstream *js, const char *text, int len, int kind);
typedef void (*js_close_fn)(void *ctx, struct jstream *js, int is_object);

struct jstream {
    int depth;                   /* containers open */
    char kind[JS_DEPTH];         /* '{' or '[' */
    char key[JS_DEPTH][JS_KEY];  /* the key the current value sits under, per level */
    int state;
    int esc;                     /* inside a string: after a backslash (1), in a \uXXXX (2 .. 5) */
    int is_key;                  /* the string being read is a key */
    char text[JS_TEXT];
    int len;
    int cut;                     /* scalars longer than JS_TEXT */
    int error;                   /* malformed input: the byte offset + 1 */
    long offset;
    void *ctx;
    js_scalar_fn on_scalar;
    js_close_fn on_close;
};

void js_init(struct jstream *js, void *ctx, js_scalar_fn on_scalar, js_close_fn on_close);
/* feeds n bytes; returns 0, or -1 once the input is malformed (js->error) */
int  js_feed(struct jstream *js, const char *p, size_t n);
/* the key at a level, counted from the outside (0) or, for negative k, from the inside (-1: the current one) */
const char *js_key(const struct jstream *js, int k);
