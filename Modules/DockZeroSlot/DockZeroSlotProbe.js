// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
// Frida bridge for the SDK v1 arm64e DockZeroSlotModule dylib.
// Supports full SDK v1 lifecycle (init/enable/configure/disable/status/probe/unload)
// plus backward-compatible DockZeroSlot RPCs (loadAndProbe/applyDecision/dropDead/status/uninstall).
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
let fnSdkStatus = null;
let fnSdkProbe = null;
let fnUnload = null;
let fnProbe = null;
let fnStatus = null;
let fnApply = null;
let fnDropDead = null;
let fnUninstall = null;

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
    const cap = 8192;
    const buf = Memory.alloc(cap);
    const rc = fnCall(buf, cap);
    const raw = buf.readUtf8String();
    let parsed = null;
    if (rc === 0 && raw) {
        parsed = JSON.parse(raw);
    }
    return { returnCode: rc, raw: raw, data: parsed };
}

rpc.exports = {
    loadAndProbe(dylibPath, challenge) {
        if (dylibHandle !== null) throw new Error('Module already loaded');
        readDlerror();
        const handle = nativeDlopen(Memory.allocUtf8String(dylibPath), RTLD_NOW | RTLD_LOCAL);
        if (handle.isNull()) {
            return {
                protocolVersion: 1,
                loaded: false,
                dlerror: readDlerror(),
                runtimePid: Process.id,
                nativePid: nativeGetPid(),
                nativeUid: nativeGetUid(),
                executable: Process.mainModule.path
            };
        }
        dylibHandle = handle;
        dylibPathLoaded = dylibPath;
        fnDesc = new NativeFunction(resolveSym(handle, 'ew_module_descriptor_v1'), 'pointer', []);
        fnInit = new NativeFunction(resolveSym(handle, 'ew_module_init_v1'), 'int', ['pointer']);
        fnEnable = new NativeFunction(resolveSym(handle, 'ew_module_enable_v1'), 'int', ['pointer']);
        fnDisable = new NativeFunction(resolveSym(handle, 'ew_module_disable_v1'), 'int', []);
        fnConfigure = new NativeFunction(resolveSym(handle, 'ew_module_configure_v1'), 'int', ['pointer']);
        fnSdkStatus = new NativeFunction(resolveSym(handle, 'ew_module_status_v1'), 'int', ['pointer', 'size_t']);
        fnSdkProbe = new NativeFunction(resolveSym(handle, 'ew_module_probe_v1'), 'int', ['pointer', 'pointer', 'size_t']);
        fnUnload = new NativeFunction(resolveSym(handle, 'ew_module_unload_v1'), 'int', []);
        fnProbe = new NativeFunction(resolveSym(handle, 'ew_dzs_probe_v1'), 'int', ['pointer', 'pointer', 'size_t']);
        fnStatus = new NativeFunction(resolveSym(handle, 'ew_dzs_status_v1'), 'int', ['pointer', 'size_t']);
        fnApply = new NativeFunction(resolveSym(handle, 'ew_dzs_apply_decision_v1'), 'int', ['pointer', 'pointer', 'pointer', 'pointer', 'size_t']);
        fnDropDead = new NativeFunction(resolveSym(handle, 'ew_dzs_drop_dead_v1'), 'int', ['pointer', 'pointer', 'size_t']);
        fnUninstall = new NativeFunction(resolveSym(handle, 'ew_dzs_uninstall_v1'), 'int', ['pointer', 'size_t']);

        const ctx = Memory.alloc(40);
        const bidBuf = Memory.allocUtf8String('com.apple.dock');
        const exeBuf = Memory.allocUtf8String(Process.mainModule.path);
        ctx.writeU32(1);
        ctx.add(4).writeU32(40);
        ctx.add(8).writeS32(nativeGetPid());
        ctx.add(12).writeU32(nativeGetUid());
        ctx.add(16).writePointer(bidBuf);
        ctx.add(24).writePointer(exeBuf);
        ctx.add(32).writeU64(uint64((1 << 0) | (1 << 1) | (1 << 2) | (1 << 4)));
        const sdkInitRc = fnInit(ctx);
        const sdkEnableRc = (sdkInitRc === 0) ? fnEnable(Memory.allocUtf8String('{}')) : -1;

        const chalBuf = Memory.allocUtf8String(challenge);
        const probeRes = callJsonBuf((buf, cap) => fnProbe(chalBuf, buf, cap));
        const sdkSt = callJsonBuf((buf, cap) => fnSdkStatus(buf, cap));
        return {
            protocolVersion: 1,
            loaded: true,
            handle: handle.toString(),
            runtimePid: Process.id,
            nativePid: nativeGetPid(),
            nativeUid: nativeGetUid(),
            executable: Process.mainModule.path,
            architecture: Process.arch,
            platform: Process.platform,
            hookInstalled: sdkEnableRc === 0,
            hookedSelector: '-[DockBar setNeedUpdate:]',
            sdkInitReturnCode: sdkInitRc,
            sdkEnableReturnCode: sdkEnableRc,
            sdkStatus: sdkSt.data,
            moduleProbeReturnCode: probeRes.returnCode,
            moduleProbe: probeRes.data
        };
    },
    sdkConfigure(configJson) {
        if (!fnConfigure) throw new Error('Module not loaded');
        return { returnCode: fnConfigure(Memory.allocUtf8String(configJson || '{}')) };
    },
    sdkDisable() {
        if (!fnDisable) throw new Error('Module not loaded');
        return { returnCode: fnDisable() };
    },
    sdkStatus() {
        if (!fnSdkStatus) throw new Error('Module not loaded');
        const result = callJsonBuf((buf, cap) => fnSdkStatus(buf, cap));
        result.runtimePid = Process.id;
        result.nativePid = nativeGetPid();
        result.nativeUid = nativeGetUid();
        return result;
    },
    applyDecision(bundleId, decision, targetFilter) {
        if (!fnApply) throw new Error('Module not loaded');
        const bBuf = Memory.allocUtf8String(bundleId);
        const dBuf = Memory.allocUtf8String(decision);
        const fBuf = Memory.allocUtf8String(targetFilter || '');
        return callJsonBuf((buf, cap) => fnApply(bBuf, dBuf, fBuf, buf, cap));
    },
    dropDead(bundleId) {
        if (!fnDropDead) throw new Error('Module not loaded');
        const bBuf = Memory.allocUtf8String(bundleId);
        return callJsonBuf((buf, cap) => fnDropDead(bBuf, buf, cap));
    },
    status() {
        if (!fnStatus) throw new Error('Module not loaded');
        return callJsonBuf((buf, cap) => fnStatus(buf, cap));
    },
    uninstall() {
        let moduleUninstall = null;
        if (fnUninstall) {
            moduleUninstall = callJsonBuf((buf, cap) => fnUninstall(buf, cap));
        }
        let sdkStatusAfter = null;
        if (fnSdkStatus) {
            sdkStatusAfter = callJsonBuf((buf, cap) => fnSdkStatus(buf, cap));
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
            fnDesc = fnInit = fnEnable = fnDisable = fnConfigure = fnSdkStatus = fnSdkProbe = fnUnload = null;
            fnProbe = fnStatus = fnApply = fnDropDead = fnUninstall = null;
            if (savedPath) {
                const noload = nativeDlopen(Memory.allocUtf8String(savedPath), RTLD_NOLOAD | RTLD_LOCAL);
                if (!noload.isNull()) {
                    stillResidentAfterDlclose = true;
                    postDlcloseNoloadHandle = noload.toString();
                    nativeDlclose(noload);
                }
            }
        }
        return {
            protocolVersion: 1,
            uninstalled: true,
            hooksDetached: !sdkStatusAfter || !sdkStatusAfter.data || sdkStatusAfter.data.activeHooks === 0,
            moduleUninstall: moduleUninstall,
            dlcloseAttempted: dlcloseAttempted,
            dlcloseReturn: dlcloseReturn,
            dlcloseError: dlcloseError,
            stillResidentAfterDlclose: stillResidentAfterDlclose,
            postDlcloseNoloadHandle: postDlcloseNoloadHandle
        };
    }
};
