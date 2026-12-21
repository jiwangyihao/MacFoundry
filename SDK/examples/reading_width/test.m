/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

#import "window.h"
#include <assert.h>
#include <unistd.h>

static void selectors(void) {
    NSMutableDictionary *s = [@{@"app":@"TextEdit", @"pid":@1, @"path":@"/tmp/test.txt", @"width":@480} mutableCopy];
    assert(RWValidSelection(s));
    s[@"app"] = @"Preview";
    assert(!RWValidSelection(s));
    s[@"path"] = @"/tmp/test.pdf";
    s[@"app"] = @"TextEdit";
    assert(!RWValidSelection(s));
    s[@"app"] = @"Preview";
    s[@"width"] = @4096;
    assert(RWValidSelection(s));
    for (id value in @[@0, @YES, @479, @4097, @720.5, @"720", NSNull.null]) {
        s[@"width"] = value;
        assert(!RWValidSelection(s));
    }
    s[@"width"] = @720;
    for (id pid in @[@0, @(-1), @YES, @12.5, @2147483648LL, @"12", NSNull.null]) {
        s[@"pid"] = pid;
        assert(!RWValidSelection(s));
    }
    s[@"pid"] = @2147483647;
    for (id path in @[@"book.pdf", @"/tmp/book.pdf/", @"/tmp/a\0b.pdf", NSNull.null]) {
        s[@"path"] = path;
        assert(!RWValidSelection(s));
    }
    s[@"path"] = @"/tmp/book.PDF";
    assert(RWValidSelection(s));
    for (NSString *key in s.allKeys) {
        NSMutableDictionary *partial = s.mutableCopy;
        [partial removeObjectForKey:key];
        assert(!RWValidSelection(partial));
    }
    for (NSString *name in @[@"*", @"", @"preview", @"com.apple.TextEdit", @"Finder"]) {
        s[@"app"] = name;
        assert(!RWValidSelection(s));
    }
}

static void documents(void) {
    for (NSString *name in @[@"my notes.txt", @"my book.pdf"]) {
        NSString *path = [@"/tmp" stringByAppendingPathComponent:name].stringByResolvingSymlinksInPath;
        NSURL *url = [NSURL fileURLWithPath:path isDirectory:NO];
        assert(RWDocumentMatches(path, path));
        assert(RWDocumentMatches(url, path));
        assert(RWDocumentMatches(url.absoluteString, path));
        assert(!RWDocumentMatches([@"/other" stringByAppendingPathComponent:name], path));
        assert(!RWDocumentMatches(name, path));
        assert(!RWDocumentMatches([url.absoluteString stringByAppendingString:@"#other"], path));
        assert(!RWDocumentMatches([url.absoluteString stringByAppendingString:@"?other"], path));
        assert(!RWDocumentMatches([url.absoluteString stringByReplacingOccurrencesOfString:@"file:///" withString:@"file://remote/"], path));
        assert(!RWDocumentMatches(NSNull.null, path));
    }
}

static void lifecycle(void) {
    ew_host_context_v1_t ctx = {EW_MODULE_SDK_ABI_VERSION, sizeof(ctx), getpid(), getuid(), RW_HOST, NULL, RW_CAPS};
    assert(ew_module_enable_v1("{}") == EW_ERR_NOT_INITIALIZED);
    assert(ew_module_init_v1(NULL) == EW_ERR_INVALID_ARG);
    ctx.struct_size--;
    assert(ew_module_init_v1(&ctx) == EW_ERR_ABI_MISMATCH);
    ctx.struct_size++;
    ctx.target_bundle_id = "com.apple.Preview"; // Never an in-app plugin.
    assert(ew_module_init_v1(&ctx) == EW_ERR_INVALID_ARG);
    ctx.target_bundle_id = RW_HOST;
    ctx.host_pid++;
    assert(ew_module_init_v1(&ctx) == EW_ERR_INVALID_ARG);
    ctx.host_pid--;
    ctx.granted_capabilities = EW_CAP_OBSERVE;
    assert(ew_module_init_v1(&ctx) == EW_ERR_CAPABILITY_DENIED);
    ctx.granted_capabilities = RW_CAPS;
    assert(ew_module_init_v1(&ctx) == EW_OK);
    assert(ew_module_init_v1(&ctx) == EW_ERR_ALREADY_INITIALIZED);
    assert(ew_module_enable_v1(NULL) == EW_ERR_INVALID_ARG);
    assert(ew_module_enable_v1("[]") == EW_ERR_INVALID_ARG);
    assert(ew_module_enable_v1("{\"width\":720}") == EW_ERR_INVALID_ARG);
    assert(ew_module_configure_v1("{\"width\":720}") == EW_ERR_NOT_INITIALIZED);
    char out[1024];
    assert(ew_module_status_v1(out, 2) == EW_ERR_BUFFER_TOO_SMALL);
    assert(ew_module_probe_v1("", out, sizeof(out)) == EW_ERR_INVALID_ARG);
    assert(ew_module_probe_v1("a\"b", out, sizeof(out)) == EW_OK);
    NSData *data = [NSData dataWithBytes:out length:strlen(out)];
    NSDictionary *probe = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    assert([probe[@"challenge"] isEqual:@"a\"b"] && [probe[@"initialized"] boolValue] && ![probe[@"enabled"] boolValue]);
    assert(ew_module_disable_v1() == EW_OK);
    assert(ew_module_shutdown_v1() == EW_OK);
    assert(ew_module_configure_v1("{}") == EW_ERR_NOT_INITIALIZED);
    assert(ew_module_init_v1(&ctx) == EW_OK);
    assert(ew_module_unload_v1() == EW_OK);
    assert(ew_module_enable_v1("{}") == EW_ERR_NOT_INITIALIZED);
}

int main(void) {
    @autoreleasepool {
        selectors();
        documents();
        lifecycle();
        puts("Selection and ABI lifecycle rejection tests passed");
    }
}
