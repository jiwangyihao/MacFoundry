// No hooks or mutations. The reply is generated inside the attached process.
const nativeGetPid = new NativeFunction(Module.getGlobalExportByName('getpid'), 'int', []);
const nativeGetUid = new NativeFunction(Module.getGlobalExportByName('getuid'), 'uint', []);

rpc.exports = {
    identity(challenge) {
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
    }
};
