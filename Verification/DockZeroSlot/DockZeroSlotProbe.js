// Frida bridge for the approved arm64e DockZeroSlotModule dylib + read-only layout observer hook.
const RTLD_NOW = 0x2;
const RTLD_LOCAL = 0x4;
const RTLD_NOLOAD = 0x10;

const nativeGetPid = new NativeFunction(Module.getGlobalExportByName('getpid'), 'int', []);
const nativeGetUid = new NativeFunction(Module.getGlobalExportByName('getuid'), 'uint', []);
const nativeDlopen = new NativeFunction(Module.getGlobalExportByName('dlopen'), 'pointer', ['pointer', 'int']);
const nativeDlsym = new NativeFunction(Module.getGlobalExportByName('dlsym'), 'pointer', ['pointer', 'pointer']);
const nativeDlclose = new NativeFunction(Module.getGlobalExportByName('dlclose'), 'int', ['pointer']);
const nativeDlerror = new NativeFunction(Module.getGlobalExportByName('dlerror'), 'pointer', []);
const objc_getClass = new NativeFunction(Module.getGlobalExportByName('objc_getClass'), 'pointer', ['pointer']);
const sel_registerName = new NativeFunction(Module.getGlobalExportByName('sel_registerName'), 'pointer', ['pointer']);
const class_getInstanceMethod = new NativeFunction(Module.getGlobalExportByName('class_getInstanceMethod'), 'pointer', ['pointer', 'pointer']);
const method_getImplementation = new NativeFunction(Module.getGlobalExportByName('method_getImplementation'), 'pointer', ['pointer']);

let dylibHandle = null;
let dylibPathLoaded = null;
let fnProbe = null;
let fnStatus = null;
let fnApply = null;
let fnDropDead = null;
let fnUninstall = null;

let hookInstalled = false;
let hookActive = false;
let layoutPassHits = 0;
let hookedSelector = null;
let hookedAddress = null;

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

function installLayoutObserverHook() {
    if (hookInstalled) return;
    const dockBarCls = objc_getClass(Memory.allocUtf8String('DockBar'));
    if (dockBarCls.isNull()) {
        throw new Error('DockBar class not found in host');
    }
    const selName = 'updateWithContext:showDockWindow:transaction:';
    const meth = class_getInstanceMethod(dockBarCls, sel_registerName(Memory.allocUtf8String(selName)));
    if (meth.isNull()) {
        throw new Error('DockBar method not found: ' + selName);
    }
    const imp = method_getImplementation(meth);
    if (imp.isNull()) {
        throw new Error('DockBar IMP is NULL: ' + selName);
    }
    Interceptor.attach(imp, {
        onEnter() {
            if (hookActive) {
                layoutPassHits += 1;
            }
        }
    });
    hookInstalled = true;
    hookActive = true;
    hookedSelector = '-[DockBar ' + selName + ']';
    hookedAddress = imp.toString();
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
        if (dylibHandle !== null) {
            throw new Error('Module already loaded');
        }
        const pathBuf = Memory.allocUtf8String(dylibPath);
        readDlerror();
        const handle = nativeDlopen(pathBuf, RTLD_NOW | RTLD_LOCAL);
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
        fnProbe = new NativeFunction(resolveSym(handle, 'ew_dzs_probe_v1'), 'int', ['pointer', 'pointer', 'size_t']);
        fnStatus = new NativeFunction(resolveSym(handle, 'ew_dzs_status_v1'), 'int', ['pointer', 'size_t']);
        fnApply = new NativeFunction(resolveSym(handle, 'ew_dzs_apply_decision_v1'), 'int', ['pointer', 'pointer', 'pointer', 'pointer', 'size_t']);
        fnDropDead = new NativeFunction(resolveSym(handle, 'ew_dzs_drop_dead_v1'), 'int', ['pointer', 'pointer', 'size_t']);
        fnUninstall = new NativeFunction(resolveSym(handle, 'ew_dzs_uninstall_v1'), 'int', ['pointer', 'size_t']);
        installLayoutObserverHook();

        const chalBuf = Memory.allocUtf8String(challenge);
        const probeRes = callJsonBuf((buf, cap) => fnProbe(chalBuf, buf, cap));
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
            hookInstalled: hookInstalled,
            hookedSelector: hookedSelector,
            hookedAddress: hookedAddress,
            moduleProbeReturnCode: probeRes.returnCode,
            moduleProbe: probeRes.data
        };
    },
    applyDecision(bundleId, decision, targetFilter) {
        if (!fnApply) throw new Error('Module not loaded');
        const bBuf = Memory.allocUtf8String(bundleId);
        const dBuf = Memory.allocUtf8String(decision);
        const fBuf = Memory.allocUtf8String(targetFilter || '');
        const res = callJsonBuf((buf, cap) => fnApply(bBuf, dBuf, fBuf, buf, cap));
        return { ...res, layoutPassHits: layoutPassHits };
    },
    dropDead(bundleId) {
        if (!fnDropDead) throw new Error('Module not loaded');
        const bBuf = Memory.allocUtf8String(bundleId);
        return callJsonBuf((buf, cap) => fnDropDead(bBuf, buf, cap));
    },
    status() {
        if (!fnStatus) throw new Error('Module not loaded');
        const res = callJsonBuf((buf, cap) => fnStatus(buf, cap));
        return {
            ...res,
            hookInstalled: hookInstalled,
            hookActive: hookActive,
            hookedSelector: hookedSelector,
            layoutPassHits: layoutPassHits
        };
    },
    uninstall() {
        let moduleUninstall = null;
        if (fnUninstall) {
            moduleUninstall = callJsonBuf((buf, cap) => fnUninstall(buf, cap));
        }
        hookActive = false;
        Interceptor.detachAll();
        Interceptor.flush();
        hookInstalled = false;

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
            if (dlcloseReturn !== 0) {
                dlcloseError = readDlerror();
            }
            dylibHandle = null;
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
            hooksDetached: !hookInstalled,
            layoutPassHitsTotal: layoutPassHits,
            moduleUninstall: moduleUninstall,
            dlcloseAttempted: dlcloseAttempted,
            dlcloseReturn: dlcloseReturn,
            dlcloseError: dlcloseError,
            stillResidentAfterDlclose: stillResidentAfterDlclose,
            postDlcloseNoloadHandle: postDlcloseNoloadHandle
        };
    }
};
