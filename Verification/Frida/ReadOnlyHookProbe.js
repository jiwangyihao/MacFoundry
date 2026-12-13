// Fixed read-only observation hook for live Apple Dock verification.
// Never mutates arguments, return values, UI state, or Spaces.
const TARGET_MODULE = 'HIServices';
const TARGET_SYMBOL = 'AXSerializeCFType';

const nativeGetPid = new NativeFunction(Module.getGlobalExportByName('getpid'), 'int', []);
const nativeGetUid = new NativeFunction(Module.getGlobalExportByName('getuid'), 'uint', []);
const targetModule = Process.getModuleByName(TARGET_MODULE);
const targetAddress = targetModule.getExportByName(TARGET_SYMBOL);

let hookInstalled = false;
let hookActive = false;
let detached = false;
let hitCount = 0;
let lastThreadId = null;
let lastArg0NonNull = null;
let lastHitTimestampMs = null;

Interceptor.attach(targetAddress, {
    onEnter(args) {
        if (!hookActive) {
            return;
        }
        hitCount += 1;
        lastThreadId = this.threadId;
        lastArg0NonNull = !args[0].isNull();
        lastHitTimestampMs = Date.now();
    }
});

hookInstalled = true;
hookActive = true;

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
            platform: Process.platform,
            targetModule: targetModule.name,
            targetModulePath: targetModule.path,
            targetSymbol: TARGET_SYMBOL,
            targetAddress: targetAddress.toString(),
            hookInstalled: hookInstalled,
            readOnly: true,
            mutatedArgsOrReturn: false
        };
    },
    hookStatus() {
        return {
            protocolVersion: 1,
            hookInstalled: hookInstalled,
            hookActive: hookActive,
            detached: detached,
            readOnly: true,
            mutatedArgsOrReturn: false,
            targetModule: targetModule.name,
            targetModulePath: targetModule.path,
            targetSymbol: TARGET_SYMBOL,
            targetAddress: targetAddress.toString(),
            totalHits: hitCount,
            lastThreadId: lastThreadId,
            lastArg0NonNull: lastArg0NonNull,
            lastHitTimestampMs: lastHitTimestampMs
        };
    },
    uninstallHooks() {
        hookActive = false;
        Interceptor.detachAll();
        Interceptor.flush();
        hookInstalled = false;
        detached = true;
        return {
            protocolVersion: 1,
            uninstalled: true,
            hookInstalled: hookInstalled,
            hookActive: hookActive,
            detached: detached,
            readOnly: true,
            mutatedArgsOrReturn: false,
            targetModule: targetModule.name,
            targetSymbol: TARGET_SYMBOL,
            totalHits: hitCount
        };
    }
};
