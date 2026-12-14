// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

import MacFoundrySDK
import Foundation

// Pure Swift value-type state (zero @objc class definitions).
private final class SwiftObserverState {
    let lock = NSLock()
    var initialized = false
    var enabled = false
    var initCount: UInt64 = 0
    var enableCount: UInt64 = 0
    var disableCount: UInt64 = 0
    var configureCount: UInt64 = 0
    var unloadCount: UInt64 = 0
    var boundPid: Int32 = 0
    var boundUid: UInt32 = 0
    var boundTarget: String = ""
    var configJSON: String = "{}"
}

private let gState = SwiftObserverState()

private let kModuleId = strdup("com.macfoundry.example.swift-observer")!
private let kModuleVersion = strdup("1.0.0")!
private let kAuthor = strdup("MacFoundry")!
private let kLicense = strdup("MPL-2.0")!
private let kTargetBundle = strdup("com.extensionworkbench.ZeroSlotFixture")!
private let kDescription = strdup("Standalone Swift arm64e observer module using MacFoundry SDK v1")!

private var gManifest = ew_module_manifest_v1_t(
    abi_version: EW_MODULE_SDK_ABI_VERSION,
    struct_size: UInt32(MemoryLayout<ew_module_manifest_v1_t>.size),
    module_id: UnsafePointer(kModuleId),
    module_version: UnsafePointer(kModuleVersion),
    author: UnsafePointer(kAuthor),
    license_spdx: UnsafePointer(kLicense),
    target_bundle_id: UnsafePointer(kTargetBundle),
    capabilities: EW_CAP_OBSERVE | EW_CAP_CONFIG_IPC,
    description: UnsafePointer(kDescription)
)

private func jsonEscape(_ s: String) -> String {
    var out = ""
    out.reserveCapacity(s.count + 8)
    for ch in s.unicodeScalars {
        switch ch.value {
        case 0x22: out += "\\\""
        case 0x5c: out += "\\\\"
        case 0x0a: out += "\\n"
        case 0x0d: out += "\\r"
        case 0x09: out += "\\t"
        default:
            if ch.value < 0x20 {
                out += String(format: "\\u%04x", ch.value)
            } else {
                out.unicodeScalars.append(ch)
            }
        }
    }
    return out
}

@_cdecl("ew_module_descriptor_v1")
public func ew_module_descriptor_v1() -> UnsafePointer<ew_module_manifest_v1_t> {
    return withUnsafePointer(to: &gManifest) { $0 }
}

@_cdecl("ew_module_init_v1")
public func ew_module_init_v1(_ ctx: UnsafePointer<ew_host_context_v1_t>?) -> Int32 {
    guard let ctx = ctx else { return EW_ERR_INVALID_ARG }
    let c = ctx.pointee
    if c.abi_version != EW_MODULE_SDK_ABI_VERSION ||
       Int(c.struct_size) < MemoryLayout<ew_host_context_v1_t>.size {
        return EW_ERR_ABI_MISMATCH
    }
    guard c.host_pid > 0, let targetPtr = c.target_bundle_id else { return EW_ERR_INVALID_ARG }
    let target = String(cString: targetPtr)
    if target.isEmpty || target.contains("*") { return EW_ERR_INVALID_ARG }
    let required = gManifest.capabilities
    if (c.granted_capabilities & required) != required { return EW_ERR_CAPABILITY_DENIED }

    gState.lock.lock()
    defer { gState.lock.unlock() }
    if gState.initialized { return EW_ERR_ALREADY_INITIALIZED }
    gState.initialized = true
    gState.enabled = false
    gState.initCount += 1
    gState.boundPid = c.host_pid
    gState.boundUid = c.host_uid
    gState.boundTarget = target
    return EW_OK
}

@_cdecl("ew_module_enable_v1")
public func ew_module_enable_v1(_ configJson: UnsafePointer<CChar>?) -> Int32 {
    gState.lock.lock()
    defer { gState.lock.unlock() }
    if !gState.initialized { return EW_ERR_NOT_INITIALIZED }
    if let ptr = configJson, ptr.pointee != 0 {
        gState.configJSON = String(cString: ptr)
    }
    gState.enabled = true
    gState.enableCount += 1
    return EW_OK
}

@_cdecl("ew_module_disable_v1")
public func ew_module_disable_v1() -> Int32 {
    gState.lock.lock()
    defer { gState.lock.unlock() }
    if gState.enabled {
        gState.enabled = false
        gState.disableCount += 1
    }
    return EW_OK
}

@_cdecl("ew_module_configure_v1")
public func ew_module_configure_v1(_ configJson: UnsafePointer<CChar>?) -> Int32 {
    guard let ptr = configJson else { return EW_ERR_INVALID_ARG }
    gState.lock.lock()
    defer { gState.lock.unlock() }
    if !gState.initialized { return EW_ERR_NOT_INITIALIZED }
    gState.configJSON = String(cString: ptr)
    gState.configureCount += 1
    return EW_OK
}

@_cdecl("ew_module_status_v1")
public func ew_module_status_v1(_ outBuf: UnsafeMutablePointer<CChar>?, _ outCap: Int) -> Int32 {
    guard let outBuf = outBuf, outCap > 0 else { return EW_ERR_INVALID_ARG }
    gState.lock.lock()
    let st = !gState.initialized ? "uninitialized" : (gState.enabled ? "enabled" : "disabled")
    let inits = gState.initCount
    let enables = gState.enableCount
    let disables = gState.disableCount
    let configures = gState.configureCount
    let unloads = gState.unloadCount
    let target = gState.boundTarget
    gState.lock.unlock()

    let json = "{\"state\":\"\(st)\",\"activeHooks\":0,\"faultCount\":0,\"metrics\":{\"language\":\"swift\",\"initCount\":\(inits),\"enableCount\":\(enables),\"disableCount\":\(disables),\"configureCount\":\(configures),\"unloadCount\":\(unloads),\"boundTarget\":\"\(jsonEscape(target))\"}}"
    return json.withCString { ew_swift_write_cstr_v1($0, outBuf, outCap) }
}

@_cdecl("ew_module_probe_v1")
public func ew_module_probe_v1(_ challenge: UnsafePointer<CChar>?, _ outBuf: UnsafeMutablePointer<CChar>?, _ outCap: Int) -> Int32 {
    guard let challenge = challenge, challenge.pointee != 0, let outBuf = outBuf, outCap > 0 else {
        return EW_ERR_INVALID_ARG
    }
    var fbase: UInt64 = 0
    var fnameBuf = [CChar](repeating: 0, count: 1024)
    let symPtr = unsafeBitCast(ew_module_probe_v1 as @convention(c) (UnsafePointer<CChar>?, UnsafeMutablePointer<CChar>?, Int) -> Int32, to: UnsafeRawPointer.self)
    let rc = fnameBuf.withUnsafeMutableBufferPointer { buf in
        ew_swift_image_info_v1(symPtr, &fbase, buf.baseAddress, buf.count)
    }
    if rc != EW_OK { return rc }
    let fname = String(cString: fnameBuf)
    let chal = String(cString: challenge)

    gState.lock.lock()
    let initialized = gState.initialized
    let enabled = gState.enabled
    gState.lock.unlock()

    let pid = ew_swift_host_pid_v1()
    let uid = ew_swift_host_uid_v1()
    let fbaseHex = String(format: "0x%llx", fbase)
    let json = "{\"protocolVersion\":1,\"sdkAbiVersion\":1,\"language\":\"swift\",\"architecture\":\"arm64e\",\"initialized\":\(initialized ? "true" : "false"),\"enabled\":\(enabled ? "true" : "false"),\"modulePid\":\(pid),\"moduleUid\":\(uid),\"dliFbase\":\"\(fbaseHex)\",\"dliFname\":\"\(jsonEscape(fname))\",\"moduleId\":\"com.macfoundry.example.swift-observer\",\"challenge\":\"\(jsonEscape(chal))\"}"
    return json.withCString { ew_swift_write_cstr_v1($0, outBuf, outCap) }
}

@_cdecl("ew_module_unload_v1")
public func ew_module_unload_v1() -> Int32 {
    gState.lock.lock()
    defer { gState.lock.unlock() }
    if gState.enabled {
        gState.enabled = false
        gState.disableCount += 1
    }
    if gState.initialized {
        gState.initialized = false
        gState.unloadCount += 1
        gState.boundPid = 0
        gState.boundUid = 0
        gState.boundTarget = ""
    }
    return EW_OK
}

@_cdecl("ew_module_shutdown_v1")
public func ew_module_shutdown_v1() -> Int32 {
    return ew_module_unload_v1()
}
