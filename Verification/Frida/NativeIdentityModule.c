// Minimal read-only arm64e native module probe: zero hooks, zero mutation.
#include <dlfcn.h>
#include <inttypes.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static int append_raw(char **cursor, size_t *remaining, const char *text) {
    size_t len = strlen(text);
    if (len >= *remaining) return -2;
    memcpy(*cursor, text, len);
    *cursor += len;
    *remaining -= len;
    **cursor = '\0';
    return 0;
}

static int append_json_string(char **cursor, size_t *remaining, const char *text) {
    if (append_raw(cursor, remaining, "\"") != 0) return -2;
    const unsigned char *p = (const unsigned char *)(text ? text : "");
    while (*p) {
        unsigned char c = *p++;
        char esc[7];
        if (c == '"') {
            if (append_raw(cursor, remaining, "\\\"") != 0) return -2;
        } else if (c == '\\') {
            if (append_raw(cursor, remaining, "\\\\") != 0) return -2;
        } else if (c == '\b') {
            if (append_raw(cursor, remaining, "\\b") != 0) return -2;
        } else if (c == '\f') {
            if (append_raw(cursor, remaining, "\\f") != 0) return -2;
        } else if (c == '\n') {
            if (append_raw(cursor, remaining, "\\n") != 0) return -2;
        } else if (c == '\r') {
            if (append_raw(cursor, remaining, "\\r") != 0) return -2;
        } else if (c == '\t') {
            if (append_raw(cursor, remaining, "\\t") != 0) return -2;
        } else if (c < 0x20) {
            snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)c);
            if (append_raw(cursor, remaining, esc) != 0) return -2;
        } else {
            if (*remaining <= 1) return -2;
            **cursor = (char)c;
            *cursor += 1;
            *remaining -= 1;
            **cursor = '\0';
        }
    }
    return append_raw(cursor, remaining, "\"");
}

__attribute__((visibility("default")))
int ew_module_probe_v1(const char *challenge, char *out_buf, size_t out_cap) {
    if (!challenge || !out_buf || out_cap == 0) return -1;
    Dl_info info;
    memset(&info, 0, sizeof(info));
    if (dladdr((const void *)&ew_module_probe_v1, &info) == 0) return -3;

#if defined(__arm64e__)
    const char *arch = "arm64e";
#elif defined(__aarch64__)
    const char *arch = "arm64";
#else
    const char *arch = "unknown";
#endif

    char header[192];
    int n = snprintf(
        header, sizeof(header),
        "{\"protocolVersion\":1,\"modulePid\":%d,\"moduleUid\":%u,\"architecture\":\"%s\",\"dliFbase\":\"0x%" PRIxPTR "\",\"challenge\":",
        (int)getpid(), (unsigned)getuid(), arch, (uintptr_t)info.dli_fbase);
    if (n < 0 || (size_t)n >= sizeof(header)) return -2;

    char *cursor = out_buf;
    size_t remaining = out_cap;
    out_buf[0] = '\0';

    if (append_raw(&cursor, &remaining, header) != 0) return -2;
    if (append_json_string(&cursor, &remaining, challenge) != 0) return -2;
    if (append_raw(&cursor, &remaining, ",\"dliFname\":") != 0) return -2;
    if (append_json_string(&cursor, &remaining, info.dli_fname ? info.dli_fname : "") != 0) return -2;
    if (append_raw(&cursor, &remaining, ",\"dliSname\":") != 0) return -2;
    if (append_json_string(&cursor, &remaining, info.dli_sname ? info.dli_sname : "") != 0) return -2;
    if (append_raw(&cursor, &remaining, "}") != 0) return -2;
    return 0;
}
