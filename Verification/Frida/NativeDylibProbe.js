// Bounded in-process probe for testing dlopen/dlsym/dlclose of an arm64e dylib.
// Zero hooks, zero host state mutation.
const RTLD_NOW = 0x2;
const RTLD_LOCAL = 0x4;
const RTLD_NOLOAD = 0x10;

const nativeGetPid = new NativeFunction(Module.getGlobalExportByName('getpid'), 'int', []);
const nativeGetUid = new NativeFunction(Module.getGlobalExportByName('getuid'), 'uint', []);
const nativeDlopen = new NativeFunction(Module.getGlobalExportByName('dlopen'), 'pointer', ['pointer', 'int']);
const nativeDlsym = new NativeFunction(Module.getGlobalExportByName('dlsym'), 'pointer', ['pointer', 'pointer']);
const nativeDlclose = new NativeFunction(Module.getGlobalExportByName('dlclose'), 'int', ['pointer']);
const nativeDlerror = new NativeFunction(Module.getGlobalExportByName('dlerror'), 'pointer', []);

function readDlerror() {
    const ptr = nativeDlerror();
    return ptr.isNull() ? null : ptr.readUtf8String();
}

rpc.exports = {
    probeIdentity(challenge) {
        return {
            protocolVersion: 1,
            challenge: challenge,
            runtimePid: Process.id,
            nativePid: nativeGetPid(),
            nativeUid: nativeGetUid(),
            executable: Process.mainModule.path,
            architecture: Process.arch,
            platform: Process.platform
        };
    },
    attemptDylibProbe(dylibPath, challenge) {
        const pathBuf = Memory.allocUtf8String(dylibPath);
        const flags = RTLD_NOW | RTLD_LOCAL;
        readDlerror();
        const handle = nativeDlopen(pathBuf, flags);
        if (handle.isNull()) {
            return {
                protocolVersion: 1,
                dylibPath: dylibPath,
                dlopenFlags: flags,
                loaded: false,
                handle: null,
                dlerror: readDlerror(),
                symbolAddress: null,
                moduleReturnCode: null,
                moduleReceiptRaw: null,
                moduleReceipt: null,
                dlcloseAttempted: false,
                dlcloseReturn: null,
                dlcloseError: null,
                postDlcloseNoloadHandle: null,
                stillResidentAfterDlclose: false
            };
        }

        let symbolAddress = null;
        let symbolError = null;
        let moduleReturnCode = null;
        let moduleReceiptRaw = null;
        let moduleReceipt = null;
        let parseError = null;
        let dlcloseReturn = null;
        let dlcloseError = null;
        let postDlcloseNoloadHandle = null;
        let stillResidentAfterDlclose = false;

        try {
            const symName = Memory.allocUtf8String('ew_module_probe_v1');
            readDlerror();
            const symPtr = nativeDlsym(handle, symName);
            if (symPtr.isNull()) {
                symbolError = readDlerror() || 'dlsym returned NULL';
            } else {
                symbolAddress = symPtr.toString();
                const probeFn = new NativeFunction(symPtr, 'int', ['pointer', 'pointer', 'size_t']);
                const challengeBuf = Memory.allocUtf8String(challenge);
                const outCap = 4096;
                const outBuf = Memory.alloc(outCap);
                moduleReturnCode = probeFn(challengeBuf, outBuf, outCap);
                moduleReceiptRaw = outBuf.readUtf8String();
                if (moduleReturnCode === 0 && moduleReceiptRaw) {
                    try {
                        moduleReceipt = JSON.parse(moduleReceiptRaw);
                    } catch (err) {
                        parseError = String(err);
                    }
                }
            }
        } finally {
            readDlerror();
            dlcloseReturn = nativeDlclose(handle);
            if (dlcloseReturn !== 0) {
                dlcloseError = readDlerror();
            }
            const noloadHandle = nativeDlopen(pathBuf, RTLD_NOLOAD | RTLD_LOCAL);
            if (!noloadHandle.isNull()) {
                stillResidentAfterDlclose = true;
                postDlcloseNoloadHandle = noloadHandle.toString();
                nativeDlclose(noloadHandle);
            }
        }

        return {
            protocolVersion: 1,
            dylibPath: dylibPath,
            dlopenFlags: flags,
            loaded: true,
            handle: handle.toString(),
            dlerror: null,
            symbolAddress: symbolAddress,
            symbolError: symbolError,
            moduleReturnCode: moduleReturnCode,
            moduleReceiptRaw: moduleReceiptRaw,
            moduleReceipt: moduleReceipt,
            parseError: parseError,
            dlcloseAttempted: true,
            dlcloseReturn: dlcloseReturn,
            dlcloseError: dlcloseError,
            postDlcloseNoloadHandle: postDlcloseNoloadHandle,
            stillResidentAfterDlclose: stillResidentAfterDlclose
        };
    }
};
