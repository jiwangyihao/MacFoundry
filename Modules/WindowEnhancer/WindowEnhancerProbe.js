// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
// Frida RPC bridge for the universal arm64/arm64e WindowEnhancer SDK v1 plugin.
const RTLD_NOW = 0x2;
const RTLD_LOCAL = 0x4;
const RTLD_NOLOAD = 0x10;

const nativeGetPid = new NativeFunction(Module.getGlobalExportByName('getpid'), 'int', []);
const nativeGetUid = new NativeFunction(Module.getGlobalExportByName('getuid'), 'uint', []);
const nativeDlopen = new NativeFunction(Module.getGlobalExportByName('dlopen'), 'pointer', ['pointer', 'int']);
const nativeDlsym = new NativeFunction(Module.getGlobalExportByName('dlsym'), 'pointer', ['pointer', 'pointer']);
const nativeDlclose = new NativeFunction(Module.getGlobalExportByName('dlclose'), 'int', ['pointer']);
const nativeDlerror = new NativeFunction(Module.getGlobalExportByName('dlerror'), 'pointer', []);

let dylibHandle = null;
let dylibPathLoaded = null;
let fnDesc = null;
let fnInit = null;
let fnEnable = null;
let fnDisable = null;
let fnConfigure = null;
let fnStatus = null;
let fnProbe = null;
let fnFaultSelftest = null;
let fnUnload = null;

function readDlerror() {
    const p = nativeDlerror();
    return p.isNull() ? null : p.readUtf8String();
}

function resolveSym(handle, name) {
    readDlerror();
    const sym = nativeDlsym(handle, Memory.allocUtf8String(name));
    if (sym.isNull()) {
        throw new Error('dlsym failed for ' + name + ': ' + (readDlerror() || 'NULL'));
    }
    return sym;
}

function callJsonBuf(fnCall) {
    const cap = 4096;
    const buf = Memory.alloc(cap);
    const rc = fnCall(buf, cap);
    const raw = buf.readUtf8String();
    let data = null;
    if (rc === 0 && raw) {
        data = JSON.parse(raw);
    }
    return { returnCode: rc, raw: raw, data: data };
}

function readManifest(ptr) {
    if (ptr.isNull()) return null;
    // struct ew_module_manifest_v1: u32 abi, u32 size, 5*char*, u64 caps, char* desc
    return {
        abiVersion: ptr.readU32(),
        structSize: ptr.add(4).readU32(),
        moduleId: ptr.add(8).readPointer().readUtf8String(),
        moduleVersion: ptr.add(16).readPointer().readUtf8String(),
        author: ptr.add(24).readPointer().readUtf8String(),
        licenseSpdx: ptr.add(32).readPointer().readUtf8String(),
        targetBundleId: ptr.add(40).readPointer().readUtf8String(),
        capabilities: ptr.add(48).readU64().toNumber(),
        description: ptr.add(56).readPointer().readUtf8String()
    };
}

rpc.exports = {
    loadAndInit(dylibPath, targetBundleId, challenge, grantedCaps) {
        if (dylibHandle !== null) throw new Error('Module already loaded');
        readDlerror();
        const handle = nativeDlopen(Memory.allocUtf8String(dylibPath), RTLD_NOW | RTLD_LOCAL);
        if (handle.isNull()) {
            return {
                loaded: false,
                dlerror: readDlerror(),
                runtimePid: Process.id,
                nativePid: nativeGetPid()
            };
        }
        dylibHandle = handle;
        dylibPathLoaded = dylibPath;
        fnDesc = new NativeFunction(resolveSym(handle, 'ew_module_descriptor_v1'), 'pointer', []);
        fnInit = new NativeFunction(resolveSym(handle, 'ew_module_init_v1'), 'int', ['pointer']);
        fnEnable = new NativeFunction(resolveSym(handle, 'ew_module_enable_v1'), 'int', ['pointer']);
        fnDisable = new NativeFunction(resolveSym(handle, 'ew_module_disable_v1'), 'int', []);
        fnConfigure = new NativeFunction(resolveSym(handle, 'ew_module_configure_v1'), 'int', ['pointer']);
        fnStatus = new NativeFunction(resolveSym(handle, 'ew_module_status_v1'), 'int', ['pointer', 'size_t']);
        fnProbe = new NativeFunction(resolveSym(handle, 'ew_module_probe_v1'), 'int', ['pointer', 'pointer', 'size_t']);
        fnUnload = new NativeFunction(resolveSym(handle, 'ew_module_unload_v1'), 'int', []);

        const manifest = readManifest(fnDesc());
        // Build ew_host_context_v1_t (40 bytes on 64-bit)
        const ctx = Memory.alloc(40);
        const bidBuf = Memory.allocUtf8String(targetBundleId);
        const exeBuf = Memory.allocUtf8String(Process.mainModule.path);
        ctx.writeU32(1);                  // abi_version
        ctx.add(4).writeU32(40);          // struct_size
        ctx.add(8).writeS32(nativeGetPid());
        ctx.add(12).writeU32(nativeGetUid());
        ctx.add(16).writePointer(bidBuf);
        ctx.add(24).writePointer(exeBuf);
        ctx.add(32).writeU64(uint64(grantedCaps));
        const initRc = fnInit(ctx);
        const chalBuf = Memory.allocUtf8String(challenge);
        const probeRes = callJsonBuf((buf, cap) => fnProbe(chalBuf, buf, cap));
        return {
            loaded: true,
            handle: handle.toString(),
            runtimePid: Process.id,
            nativePid: nativeGetPid(),
            nativeUid: nativeGetUid(),
            executable: Process.mainModule.path,
            manifest: manifest,
            initReturnCode: initRc,
            probeReturnCode: probeRes.returnCode,
            probe: probeRes.data
        };
    },
    enable(configJson) {
        if (!fnEnable) throw new Error('Module not loaded');
        const rc = fnEnable(Memory.allocUtf8String(configJson || '{}'));
        return { returnCode: rc };
    },
    configure(configJson) {
        if (!fnConfigure) throw new Error('Module not loaded');
        const rc = fnConfigure(Memory.allocUtf8String(configJson || '{}'));
        return { returnCode: rc };
    },
    disable() {
        if (!fnDisable) throw new Error('Module not loaded');
        const rc = fnDisable();
        return { returnCode: rc };
    },
    status() {
        if (!fnStatus) throw new Error('Module not loaded');
        return callJsonBuf((buf, cap) => fnStatus(buf, cap));
    },
    faultSelftest() {
        if (dylibHandle === null) throw new Error('Module not loaded');
        if (!fnFaultSelftest) {
            fnFaultSelftest = new NativeFunction(resolveSym(dylibHandle, 'ew_window_enhancer_fault_selftest_v1'), 'int', ['pointer', 'size_t']);
        }
        return callJsonBuf((buf, cap) => fnFaultSelftest(buf, cap));
    },
    unload() {
        let unloadRc = null;
        if (fnUnload) {
            unloadRc = fnUnload();
            if (unloadRc !== 0) {
                return {
                    uninstalled: false,
                    unloadReturnCode: unloadRc,
                    dlcloseAttempted: false,
                    dlcloseReturn: null,
                    dlcloseError: null
                };
            }
        }
        let dlcloseAttempted = false;
        let dlcloseReturn = null;
        let dlcloseError = null;
        let stillResidentAfterDlclose = false;
        let postDlcloseNoloadHandle = null;
        const savedPath = dylibPathLoaded;
        if (dylibHandle !== null) {
            dlcloseAttempted = true;
            readDlerror();
            dlcloseReturn = nativeDlclose(dylibHandle);
            if (dlcloseReturn !== 0) dlcloseError = readDlerror();
            dylibHandle = null;
            fnDesc = fnInit = fnEnable = fnDisable = fnConfigure = fnStatus = fnProbe = fnFaultSelftest = fnUnload = null;
            if (savedPath) {
                const nl = nativeDlopen(Memory.allocUtf8String(savedPath), RTLD_NOLOAD | RTLD_LOCAL);
                if (!nl.isNull()) {
                    stillResidentAfterDlclose = true;
                    postDlcloseNoloadHandle = nl.toString();
                    nativeDlclose(nl);
                }
            }
        }
        return {
            uninstalled: true,
            unloadReturnCode: unloadRc,
            dlcloseAttempted: dlcloseAttempted,
            dlcloseReturn: dlcloseReturn,
            dlcloseError: dlcloseError,
            stillResidentAfterDlclose: stillResidentAfterDlclose,
            postDlcloseNoloadHandle: postDlcloseNoloadHandle
        };
    }
};
