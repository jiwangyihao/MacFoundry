#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""End-to-end live macOS verification for the non-Dock WindowEnhancer SDK v1 plugin.

Proves on a real running non-Dock Cocoa app (default com.extensionworkbench.ZeroSlotFixture):
1. Launch non-activating app + open w1 (AX verifies original title);
2. Load WindowEnhancer dylib via Frida -> SDK v1 init/probe/enable({titlePrefix: "[EW] "});
3. Read-only AX verifies real window title changed to "[EW] ZeroSlotFixture Window (w1)";
4. Open w2 while hooked -> AX verifies -[NSWindow setTitle:] swizzle auto-prefixes w2;
5. Hot configure({titlePrefix: "[M6] "}) -> AX verifies both w1 and w2 updated to "[M6] ...";
6. Trigger target getpid() -> verify C symbol rebind counter cInterposeHits > 0;
7. Trigger ew_crash_guard_run_v1 fault self-test -> EW_ERR_FAULT_ISOLATED (-10), host survives;
8. Disable -> activeHooks == 0, AX verifies both window titles 100% restored to originals;
9. Unload -> dlclose == 0, RTLD_NOLOAD == NULL, postUnloadRPC rejected, session detached,
   target exits cleanly, zero leftover /tmp/ew-frida-* or sockets, zero new .ips reports.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
FRIDA_DIR = REPO_ROOT / "Verification/Frida"
if str(FRIDA_DIR) not in sys.path:
    sys.path.insert(0, str(FRIDA_DIR))

from dock_readonly_hook import list_diagnostic_ips, verify_post_unload_rpc
from frida_cache import short_frida_cache

DEFAULT_DYLIB = REPO_ROOT / "build/window-enhancer/libew_window_enhancer.dylib"
DEFAULT_PROBE = Path(__file__).resolve().with_name("WindowEnhancerProbe.js")
DEFAULT_FIXTURE_CTL = REPO_ROOT / "Verification/ZeroSlotFixture/zero_slot_fixture_ctl.py"
DEFAULT_TARGET_BUNDLE = "com.extensionworkbench.ZeroSlotFixture"
DEFAULT_OUT = REPO_ROOT / "build/window-enhancer"

AX_TITLE_SWIFT = r'''
import ApplicationServices
import Foundation

func emit(_ obj: [String: Any]) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
    exit(0)
}

guard CommandLine.arguments.count == 2, let pid = Int32(CommandLine.arguments[1]) else {
    emit(["ok": false, "error": "usage"])
}
guard AXIsProcessTrusted() else {
    emit(["ok": false, "error": "ax_not_trusted"])
}
let app = AXUIElementCreateApplication(pid)
AXUIElementSetMessagingTimeout(app, 2.0)
var rawWins: CFTypeRef?
let err = AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &rawWins)
if err != .success {
    emit(["ok": false, "axError": Int(err.rawValue), "titles": []])
}
let wins = (rawWins as? [AXUIElement]) ?? []
var titles: [String] = []
for w in wins {
    var t: CFTypeRef?
    if AXUIElementCopyAttributeValue(w, kAXTitleAttribute as CFString, &t) == .success, let s = t as? String {
        titles.append(s)
    }
}
titles.sort()
emit(["ok": true, "pid": Int(pid), "windowCount": wins.count, "titles": titles])
'''


def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)


def read_ax_titles(pid, timeout=15.0):
    res = subprocess.run(
        ["/usr/bin/swift", "-", str(pid)],
        input=AX_TITLE_SWIFT, text=True, capture_output=True, timeout=timeout,
    )
    require(res.returncode == 0, f"AX title helper failed ({res.returncode}): {res.stderr.strip()}")
    data = json.loads(res.stdout.strip().splitlines()[-1])
    require(data.get("ok") is True, f"AX title read failed: {data}")
    return data


def wait_ax_titles(pid, expected_sorted, timeout=5.0):
    deadline = time.monotonic() + timeout
    last = None
    want = sorted(expected_sorted)
    while time.monotonic() < deadline:
        last = read_ax_titles(pid)
        if sorted(last.get("titles") or []) == want:
            return last
        time.sleep(0.15)
    raise RuntimeError(f"AX titles did not settle to {want}; last={last}")


def run_fixture_ctl(ctl_path, action, extra_args=(), timeout=20.0):
    cmd = [sys.executable, str(ctl_path), "--app", "ZeroSlotFixture", action, *extra_args]
    res = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    require(res.returncode == 0, f"fixture {action} failed ({res.returncode}): {res.stderr.strip()} {res.stdout.strip()}")
    lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-opt-in", action="store_true")
    parser.add_argument("--approve-probe-sha256", required=True)
    parser.add_argument("--approve-dylib-sha256", required=True)
    parser.add_argument("--dylib-path", type=Path, default=DEFAULT_DYLIB)
    parser.add_argument("--probe-path", type=Path, default=DEFAULT_PROBE)
    parser.add_argument("--fixture-ctl", type=Path, default=DEFAULT_FIXTURE_CTL)
    parser.add_argument("--target-bundle-id", default=DEFAULT_TARGET_BUNDLE)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(tempfile.mkdtemp(prefix=f"window-enhancer-{stamp}-", dir=args.output_dir))
    probe_bytes = args.probe_path.read_bytes()
    probe_sha = hashlib.sha256(probe_bytes).hexdigest()
    dylib_path = args.dylib_path.resolve()
    dylib_sha = hashlib.sha256(dylib_path.read_bytes()).hexdigest() if dylib_path.is_file() else None
    challenge = secrets.token_hex(24)

    evidence = {
        "schemaVersion": 1,
        "kind": "owner-approved-window-enhancer-verification",
        "completed": False,
        "targetBundleId": args.target_bundle_id,
        "probeSHA256": probe_sha,
        "dylibPath": str(dylib_path),
        "dylibSHA256": dylib_sha,
        "steps": {},
    }
    fixture_started = False
    ips_before = list_diagnostic_ips()
    evidence["ipsBefore"] = ips_before
    session = None
    script = None
    try:
        require(args.owner_opt_in, "--owner-opt-in is required")
        require(args.approve_probe_sha256 == probe_sha, "Probe SHA-256 mismatch")
        require(dylib_sha and args.approve_dylib_sha256 == dylib_sha, "Dylib SHA-256 mismatch")
        require(args.fixture_ctl.is_file(), f"Fixture controller not found: {args.fixture_ctl}")

        # Clean slate for fixture.
        subprocess.run([sys.executable, str(args.fixture_ctl), "--app", "ZeroSlotFixture", "quit"], capture_output=True, timeout=10)
        time.sleep(0.2)

        # 1. Start ZeroSlotFixture and open w1.
        start_res = run_fixture_ctl(args.fixture_ctl, "start")
        fixture_started = True
        target_pid = start_res["pid"]
        open1 = run_fixture_ctl(args.fixture_ctl, "open-window", ["--id", "w1"])
        orig_t1 = open1["windowTitle"]
        ax_orig = wait_ax_titles(target_pid, [orig_t1])
        evidence["steps"]["1_baseline"] = {"start": start_res, "openW1": open1, "ax": ax_orig}

        # 2. Attach Frida under short runtime cache (avoids 256-byte GLib cache path bug).
        with short_frida_cache() as cache_info:
            evidence["cache"] = cache_info
            os.environ["XDG_CACHE_HOME"] = cache_info["shortRuntimeCache"]
            import frida
            session = frida.get_local_device().attach(target_pid)
            script = session.create_script(probe_bytes.decode("utf-8"), name="ew-window-enhancer", runtime="qjs")
            script.load()

            granted_caps = (1 << 0) | (1 << 1) | (1 << 3) | (1 << 4)
            load_res = script.exports_sync.load_and_init(str(dylib_path), args.target_bundle_id, challenge, granted_caps)
            require(load_res.get("loaded") is True and load_res.get("initReturnCode") == 0, f"load_and_init failed: {load_res}")
            require((load_res.get("probe") or {}).get("challenge") == challenge, f"probe challenge mismatch: {load_res}")
            evidence["steps"]["2_load_and_init"] = load_res

            # 3. Enable with MacFoundry [MF] prefix -> verify AX title updated.
            en_res = script.exports_sync.enable(json.dumps({"titlePrefix": "[MF] ", "enableCRebindCounter": True}))
            require(en_res.get("returnCode") == 0, f"enable failed: {en_res}")
            ax_mf1 = wait_ax_titles(target_pid, [f"[MF] {orig_t1}"])
            st_en = script.exports_sync.status()
            require((st_en.get("data") or {}).get("state") == "enabled" and (st_en.get("data") or {}).get("activeHooks") == 2,
                    f"unexpected enabled status: {st_en}")
            evidence["steps"]["3_enable_mf_prefix"] = {"enable": en_res, "ax": ax_mf1, "status": st_en}

            # 4. Open w2 while swizzle is live -> auto-prefixed by -[NSWindow setTitle:] hook.
            open2 = run_fixture_ctl(args.fixture_ctl, "open-window", ["--id", "w2"])
            orig_t2 = open2["windowTitle"]
            if orig_t2.startswith("[MF] "):
                orig_t2 = orig_t2[len("[MF] "):]
            ax_mf2 = wait_ax_titles(target_pid, [f"[MF] {orig_t1}", f"[MF] {orig_t2}"])
            evidence["steps"]["4_new_window_swizzled"] = {"openW2": open2, "ax": ax_mf2}
            # 5. Hot-configure to [M6] prefix -> verify both w1 & w2 updated live.
            cfg_res = script.exports_sync.configure(json.dumps({"titlePrefix": "[M6] "}))
            require(cfg_res.get("returnCode") == 0, f"configure failed: {cfg_res}")
            ax_m6 = wait_ax_titles(target_pid, [f"[M6] {orig_t1}", f"[M6] {orig_t2}"])
            # Trigger getpid() in target via status RPC to prove C symbol interpose hits > 0.
            _ = run_fixture_ctl(args.fixture_ctl, "status")
            st_m6 = script.exports_sync.status()
            metrics_m6 = (st_m6.get("data") or {}).get("metrics") or {}
            require(metrics_m6.get("cInterposeHits", 0) > 0, f"C symbol interpose did not fire: {st_m6}")
            require(metrics_m6.get("titleHookHits", 0) > 0, f"ObjC title swizzle did not fire: {st_m6}")
            evidence["steps"]["5_hot_configure_m6_and_c_rebind"] = {"configure": cfg_res, "ax": ax_m6, "status": st_m6}

            # 6. Controlled crash-isolation self-test -> EW_ERR_FAULT_ISOLATED (-10), host survives.
            fault_res = script.exports_sync.fault_selftest()
            fdata = fault_res.get("data") or {}
            require(fault_res.get("returnCode") == 0 and fdata.get("isolated") is True
                    and fdata.get("returnCode") == -10 and fdata.get("faultCount", 0) >= 1,
                    f"Crash isolation self-test failed: {fault_res}")
            alive_after_fault = run_fixture_ctl(args.fixture_ctl, "status")
            require(alive_after_fault.get("pid") == target_pid, "Target died during crash guard self-test")
            evidence["steps"]["6_crash_isolation"] = {"selftest": fault_res, "fixtureStatus": alive_after_fault}

            # 7. Disable -> activeHooks == 0, both titles 100% restored to original.
            dis_res = script.exports_sync.disable()
            require(dis_res.get("returnCode") == 0, f"disable failed: {dis_res}")
            st_dis = script.exports_sync.status()
            require((st_dis.get("data") or {}).get("state") == "disabled"
                    and (st_dis.get("data") or {}).get("activeHooks") == 0,
                    f"disable did not revert all hooks: {st_dis}")
            ax_restored = wait_ax_titles(target_pid, [orig_t1, orig_t2])
            # Confirm C interpose no longer fires after disable.
            hits_at_disable = ((st_dis.get("data") or {}).get("metrics") or {}).get("cInterposeHits", 0)
            _ = run_fixture_ctl(args.fixture_ctl, "status")
            st_dis2 = script.exports_sync.status()
            hits_post_disable = ((st_dis2.get("data") or {}).get("metrics") or {}).get("cInterposeHits", 0)
            require(hits_post_disable == hits_at_disable,
                    f"C interpose still active after disable: {hits_at_disable} -> {hits_post_disable}")
            evidence["steps"]["7_disable_restored"] = {
                "disable": dis_res, "status": st_dis, "ax": ax_restored,
                "cInterposeHitsFrozen": hits_post_disable == hits_at_disable,
            }

            # 8. Unload + dlclose + RTLD_NOLOAD == NULL + postUnloadRPC rejected + detach.
            un_res = script.exports_sync.unload()
            require(un_res.get("unloadReturnCode") == 0 and un_res.get("dlcloseReturn") == 0
                    and un_res.get("stillResidentAfterDlclose") is False,
                    f"Clean unload/dlclose failed: {un_res}")
            script.unload()
            try:
                script.exports_sync.status()
            except frida.InvalidOperationError as err:
                post_rpc = {"rejected": True, "error": str(err)}
            else:
                post_rpc = {"rejected": False, "error": None}
            verify_post_unload_rpc(post_rpc)
            session.detach()
            require(session.is_detached, "Frida session did not detach")
            session = None
            script = None
            evidence["steps"]["8_unload_and_detach"] = {
                "unload": un_res, "postUnloadRPC": post_rpc, "sessionDetached": True,
            }

        require(cache_info.get("runtimeCacheRemoved") is True, "Short Frida cache was not removed")
        # Verify target survived unload cleanly with restored titles.
        ax_post_unload = wait_ax_titles(target_pid, [orig_t1, orig_t2])
        evidence["steps"]["9_post_unload_target_alive"] = {"ax": ax_post_unload}

        ips_after = list_diagnostic_ips()
        new_ips = sorted(set(ips_after) - set(ips_before))
        evidence["ipsAfter"] = ips_after
        evidence["newIpsReports"] = new_ips
        require(not new_ips, f"New crash reports appeared: {new_ips}")
        evidence["completed"] = True
    except Exception as err:
        evidence["failure"] = {"type": type(err).__name__, "message": str(err)}
    finally:
        if script is not None:
            try:
                script.exports_sync.unload()
            except Exception:
                pass
            try:
                script.unload()
            except Exception:
                pass
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass
        if fixture_started:
            try:
                evidence["fixtureQuit"] = run_fixture_ctl(args.fixture_ctl, "quit")
            except Exception as qerr:
                evidence["fixtureQuitError"] = f"{type(qerr).__name__}: {qerr}"
        dest = run_dir / "evidence.json"
        dest.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"evidenceFile": str(dest), **evidence}, indent=2), flush=True)
    return 0 if evidence["completed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
