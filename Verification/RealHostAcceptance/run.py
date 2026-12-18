#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Owned real-App acceptance through the fixed-host SDK worker.

Supports both interactive and non-activating (MF_NO_ACTIVATE=1) execution across
TextEdit, Preview, Terminal, and Finder without disturbing user foreground.

Read-only Batch 7 selection: run.py batch7 ROOT TARGET [PACKAGE].
This mode only inspects existing evidence; it never runs the SDK or host helpers.
"""
import argparse
import importlib.util
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]


def _load_execution_dependencies():
    # Keep offline evidence selection independent of runtime imports/constants.
    global AdmissionStore, digest, ModuleIPCClient, atomic_write_json
    global default_ipc_socket_path, ModuleRegistry, manual_sdk, _native_menu_execution_verified
    sys.path.insert(0, str(REPO / "Runtime"))
    from ew_framework.admission import AdmissionStore, sha256_file as digest
    from ew_framework.ipc import ModuleIPCClient, atomic_write_json, default_ipc_socket_path
    from ew_framework.registry import ModuleRegistry
    from ew_framework import manual_sdk
    from menu_semantics import _native_menu_execution_verified

PACKAGES = (
    "MEMiniMe", "StopStoplightLight", "LessWidgets", "WinBuddy",
    "Afloat", "AfloatX", "MoreMenu", "MenuFinder",
    "PreviewNoSidebar", "TerminalCopyOnSelect", "FinderSidebar",
)
BATCH2 = PACKAGES[:4]
BATCH3 = PACKAGES[4:8]


def no_activate():
    return os.environ.get("MF_NO_ACTIVATE") == "1"


def document_digest(path):
    path = Path(path)
    if path.is_file():
        return digest(path)
    import hashlib
    value = hashlib.sha256()
    for child in sorted(path.rglob("*")):
        value.update(os.fsencode(child.relative_to(path)))
        if child.is_file():
            value.update(bytes.fromhex(digest(child)))
    return value.hexdigest()


def checked(argv, **kwargs):
    result = subprocess.run([str(x) for x in argv], capture_output=True, text=True, timeout=60, **kwargs)
    if result.returncode:
        raise RuntimeError(f"exit {result.returncode}: {argv[0]}: {result.stderr.strip()} {result.stdout.strip()}")
    return json.loads(result.stdout) if result.stdout.strip().startswith("{") else result.stdout


def helper(root, target, mode, label=None):
    command = [root / "OwnedWindow", mode, root, target]
    if label is not None:
        command.append(label)
    environment = dict(os.environ, MF_REPO_ROOT=str(REPO), MF_VENV_PYTHON=sys.executable)
    return checked(command, env=environment)


def scoped(root, target, package):
    root = root.resolve()
    if root.parent != Path("/tmp/macforge-3261").resolve() or not root.name.startswith("MF-"):
        raise ValueError("Use this round's dedicated /tmp/macforge-3261/MF-* root")
    if target not in manual_sdk.TARGET_APPS or package not in PACKAGES:
        raise ValueError("Only the explicitly approved hosts and ecosystem packages are accepted")
    return root


def registry_for(root, target):
    state = root / target / "state"
    return ModuleRegistry(state / "modules", AdmissionStore(state / "admission.json"), ipc_client=ModuleIPCClient(timeout=12))


def terminal_bg_drag(root, target, package, drag_spec):
    """Dispatch real NSEvent mouseDown/Dragged/Up to our owned Terminal NSWindow without activating."""
    root = scoped(root, target, package)
    if target != "com.apple.Terminal" or package != "TerminalCopyOnSelect":
        raise ValueError("terminal-drag is restricted to owned TerminalCopyOnSelect")
    host = json.loads((root / target / "host.json").read_text())
    parts = [float(x) for x in drag_spec.split(",")]
    if len(parts) != 5:
        raise ValueError("drag spec must be winNum,x1,y1,x2,y2")
    win_num, x1, y1, x2, y2 = int(parts[0]), parts[1], parts[2], parts[3], parts[4]
    cache_path = REPO / "Verification/Frida/frida_cache.py"
    spec = importlib.util.spec_from_file_location("mf_drag_frida_cache", cache_path)
    cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cache)
    js = r'''
    const sel_registerName = new NativeFunction(Module.getGlobalExportByName('sel_registerName'), 'pointer', ['pointer']);
    const objc_getClass = new NativeFunction(Module.getGlobalExportByName('objc_getClass'), 'pointer', ['pointer']);
    const objc_msgSend = Module.getGlobalExportByName('objc_msgSend');
    const dispatch_sync_f = new NativeFunction(Module.getGlobalExportByName('dispatch_sync_f'), 'void', ['pointer', 'pointer', 'pointer']);
    const mainQ = Module.getGlobalExportByName('_dispatch_main_q');
    const msg0 = new NativeFunction(objc_msgSend, 'pointer', ['pointer', 'pointer']);
    const msg1_ptr = new NativeFunction(objc_msgSend, 'pointer', ['pointer', 'pointer', 'pointer']);
    const msg1_int = new NativeFunction(objc_msgSend, 'int64', ['pointer', 'pointer']);
    const msg1_idx = new NativeFunction(objc_msgSend, 'pointer', ['pointer', 'pointer', 'uint64']);
    const msg_sendEvent = new NativeFunction(objc_msgSend, 'void', ['pointer', 'pointer', 'pointer']);
    const msg_postEvent = new NativeFunction(objc_msgSend, 'void', ['pointer', 'pointer', 'pointer', 'int8']);
    const msg_double = new NativeFunction(objc_msgSend, 'double', ['pointer', 'pointer']);
    const msg_bool_ptr = new NativeFunction(objc_msgSend, 'int8', ['pointer', 'pointer', 'pointer']);
    const msg_hitTest = new NativeFunction(objc_msgSend, 'pointer', ['pointer', 'pointer', ['double', 'double']]);
    const classNameFn = new NativeFunction(Module.getGlobalExportByName('object_getClassName'), 'pointer', ['pointer']);
    const msg_mouseEvent = new NativeFunction(
        objc_msgSend, 'pointer',
        ['pointer', 'pointer', 'uint64', ['double', 'double'], 'uint64', 'double', 'int64', 'pointer', 'int64', 'int64', 'float']
    );
    const S = name => sel_registerName(Memory.allocUtf8String(name));
    const C = name => objc_getClass(Memory.allocUtf8String(name));
    rpc.exports = {
        drag(winNum, x1, y1, x2, y2) {
            let outcome = { ok: false, error: 'not-run' };
            const cb = new NativeCallback(function (_ctx) {
                try {
                    const nsApp = msg0(C('NSApplication'), S('sharedApplication'));
                    const wins = msg0(nsApp, S('windows'));
                    const count = Number(msg1_int(wins, S('count')));
                    let targetWin = null;
                    for (let i = 0; i < count; i++) {
                        const w = msg1_idx(wins, S('objectAtIndex:'), i);
                        const num = Number(msg1_int(w, S('windowNumber')));
                        if (num === winNum) { targetWin = w; break; }
                    }
                    if (!targetWin) { outcome = { ok: false, error: 'window-not-found' }; return; }
                    const evCls = C('NSEvent');
                    const makeEv = S('mouseEventWithType:location:modifierFlags:timestamp:windowNumber:context:eventNumber:clickCount:pressure:');
                    const procInfo = msg0(C('NSProcessInfo'), S('processInfo'));
                    const ts = msg_double(procInfo, S('systemUptime'));
                    // NSEventTypeLeftMouseDown=1, LeftMouseUp=2, LeftMouseDragged=6
                    const evDown = msg_mouseEvent(evCls, makeEv, 1, [x1, y1], 0, ts, winNum, ptr(0), 1001, 1, 1.0);
                    const midX = (x1 + x2) / 2.0;
                    const evDrag1 = msg_mouseEvent(evCls, makeEv, 6, [midX, y1], 0, ts + 0.01, winNum, ptr(0), 1002, 1, 1.0);
                    const evDrag2 = msg_mouseEvent(evCls, makeEv, 6, [x2, y2], 0, ts + 0.02, winNum, ptr(0), 1003, 1, 1.0);
                    const evUp = msg_mouseEvent(evCls, makeEv, 2, [x2, y2], 0, ts + 0.03, winNum, ptr(0), 1004, 1, 0.0);
                    const contentView = msg0(targetWin, S('contentView'));
                    const hitView = msg_hitTest(contentView, S('hitTest:'), [x1, y1]);
                    const hitCls = hitView.isNull() ? 'null' : classNameFn(hitView).readUtf8String();
                    const acceptsFirst = hitView.isNull() ? -1 : msg_bool_ptr(hitView, S('acceptsFirstMouse:'), evDown);
                    const objGetClass = new NativeFunction(Module.getGlobalExportByName('object_getClass'), 'pointer', ['pointer']);
                    const clsGetMethod = new NativeFunction(Module.getGlobalExportByName('class_getInstanceMethod'), 'pointer', ['pointer', 'pointer']);
                    const methodSetImp = new NativeFunction(Module.getGlobalExportByName('method_setImplementation'), 'pointer', ['pointer', 'pointer']);
                    let origImp = ptr(0);
                    let afmMethod = ptr(0);
                    const alwaysYes = new NativeCallback(function (_self, _cmd, _ev) { return 1; }, 'int8', ['pointer', 'pointer', 'pointer']);
                    try {
                        if (!hitView.isNull() && acceptsFirst === 0) {
                            afmMethod = clsGetMethod(objGetClass(hitView), S('acceptsFirstMouse:'));
                            if (!afmMethod.isNull()) { origImp = methodSetImp(afmMethod, alwaysYes); }
                        }
                        msg_postEvent(nsApp, S('postEvent:atStart:'), evDrag1, 0);
                        msg_postEvent(nsApp, S('postEvent:atStart:'), evDrag2, 0);
                        msg_postEvent(nsApp, S('postEvent:atStart:'), evUp, 0);
                        msg_sendEvent(targetWin, S('sendEvent:'), evDown);
                    } finally {
                        if (!afmMethod.isNull() && !origImp.isNull()) { methodSetImp(afmMethod, origImp); }
                    }
                    outcome = { ok: true, winNum: winNum, ts: ts, hitCls: hitCls, acceptsFirst: acceptsFirst, x1: x1, y1: y1, x2: x2, y2: y2 };
                } catch (e) {
                    outcome = { ok: false, error: String(e) };
                }
            }, 'void', ['pointer']);
            dispatch_sync_f(mainQ, ptr(0), cb);
            return outcome;
        }
    };
    '''
    with cache.short_frida_cache() as info:
        os.environ["XDG_CACHE_HOME"] = info["shortRuntimeCache"]
        import frida
        sess = frida.get_local_device().attach(host["pid"])
        try:
            sc = sess.create_script(js, name="mf-bg-terminal-drag", runtime="qjs")
            sc.load()
            res = sc.exports_sync.drag(win_num, x1, y1, x2, y2)
            sc.unload()
        finally:
            sess.detach()
    print(json.dumps(res))
    return 0 if res.get("ok") else 1


def record_worker(root, target, package):
    root = scoped(root, target, package)
    host = json.loads((root / target / "host.json").read_text())
    if host["runID"] != root.name or host["bundleId"] != target:
        raise ValueError("Owned launch receipt does not belong to this run")
    registry = registry_for(root, target)
    manifest = json.loads((root / "packages" / package / "module.json").read_text())
    mid = manifest["id"]
    directory = root / target / package
    directory.mkdir(exist_ok=True)
    metadata = {"runID": root.name, "host": host, "moduleId": mid,
                "binarySHA256": digest(registry.module_dir(mid) / manifest["entryDylib"])}
    original = manual_sdk.ManualSDKSession

    class RecordingRPC:
        def __init__(self, rpc):
            self.rpc = rpc
            self.index = 0

        def call(self, name, *args):
            response = getattr(self.rpc, name)(*args)
            self.index += 1
            row = {**metadata, "operation": name, "response": response}
            atomic_write_json(directory / f"rpc-{self.index:03}-{name}.json", row)
            if name in ("enable", "configure", "disable", "unload"):
                label = f"{package}-{self.index:03}-{name}"
                try:
                    row["window"] = helper(root, target, "capture", label)
                except RuntimeError as error:
                    row["captureError"] = str(error)
                atomic_write_json(directory / f"rpc-{self.index:03}-{name}.json", row)
            return response

        def load_and_init(self, *args): return self.call("load_and_init", *args)
        def enable(self, *args): return self.call("enable", *args)
        def configure(self, *args): return self.call("configure", *args)
        def status(self, *args): return self.call("status", *args)
        def disable(self, *args): return self.call("disable", *args)
        def unload(self, *args): return self.call("unload", *args)

    class RecordingSession(original):
        def __init__(self, registry, module_id, target, identity, rpc, **kwargs):
            super().__init__(registry, module_id, target, identity, RecordingRPC(rpc), **kwargs)

    manual_sdk.ManualSDKSession = RecordingSession
    args = SimpleNamespace(repo_root=REPO, modules_dir=registry.modules_dir,
                           store=registry.admission_store.path, module_id=mid, target=target,
                           pid=host["pid"], process_start=str(host["processStart"]),
                           sha256=metadata["binarySHA256"])
    return manual_sdk.run_worker(args)


def configs(package, window):
    if package == "MEMiniMe":
        return [{"compact": False}, {"compact": True}]
    if package == "StopStoplightLight":
        return [{"hideButtons": False}, {"hideButtons": True}]
    if package == "LessWidgets":
        return [dict(zip(("hideClose", "hideMinimize", "hideZoom"), values))
                for values in itertools.product((False, True), repeat=3)]
    if package == "WinBuddy":
        return [{"hideShadow": False}, {"hideShadow": True, "border": True},
                {"hideTitleBar": True}, {"hideTitleBar": False},
                {"hideMenuBarWhenActive": True, "hideDockWhenActive": True},
                {"hideMenuBarWhenActive": False, "hideDockWhenActive": False},
                {"border": True, "hideShadow": True}]
    if package in ("Afloat", "AfloatX"):
        return [{"windowNumber": window, "opacity": 0.6, "alwaysOnTop": True, "allSpaces": True},
                {"clickThrough": True}, {"clickThrough": False}]
    if package == "MoreMenu":
        return [{"collapsed": False}, {"collapsed": True}, {"collapsed": False}, {"collapsed": True}]
    return []


def run_package(root, target, package):
    root = scoped(root, target, package)
    bg = no_activate()
    host = json.loads((root / target / "host.json").read_text())
    registry = registry_for(root, target)
    source = root / "packages" / package
    manifest = json.loads((source / "module.json").read_text())
    mid = manifest["id"]
    directory = root / target / package
    directory.mkdir(exist_ok=True)
    result = {"runID": root.name, "package": package, "moduleId": mid, "host": host,
              "noActivate": bg,
              "binarySHA256": digest(source / manifest["entryDylib"]),
              "manifestSHA256": digest(source / "module.json"), "steps": [],
              "lifecyclePassed": False}
    doc = Path(host["documentPath"])
    result["documentSHA256Before"] = document_digest(doc)
    process = None
    sock = None
    try:
        if package in ("Afloat", "AfloatX") and not bg and not host.get("spaceControlWindowNumber"):
            control = helper(root, target, "new-control")
            if control["windowNumber"] == host["windowNumber"]:
                raise AssertionError("The Space control opened as a tab, not a separate owned window")
            host["spaceControlWindowNumber"] = control["windowNumber"]
            host["spaceControlDocumentPath"] = control["documentPath"]
            result["spaceControlDocumentSHA256"] = digest(control["documentPath"])
            atomic_write_json(root / target / "host.json", host)
        if host.get("spaceControlDocumentPath") and "spaceControlDocumentSHA256" not in result:
            result["spaceControlDocumentSHA256"] = digest(host["spaceControlDocumentPath"])
        helper(root, target, "activate")
        if package in ("MoreMenu", "MenuFinder", "WinBuddy"):
            result["menusBefore"] = helper(root, target, "menus")
        if package in ("Afloat", "AfloatX") and bg:
            result["spacesBefore"] = helper(root, target, "window-spaces")
        if package == "PreviewNoSidebar":
            secondary = helper(root, target, "new-document")
            helper(root, target, "preview-show-sidebar")
            result["sidebarBaseline"] = helper(root, target, "capture", package + "-before")
            result["secondaryDocument"] = secondary["documentPath"]
            result["secondarySHA256Before"] = digest(secondary["documentPath"])
            helper(root, target, "close-document")
            atomic_write_json(root / target / "host.json", host)
        result["baseline"] = helper(root, target, "capture", package + "-baseline")
        result["install"] = registry.install_module(source, force=True)
        registry.admission_store.env_enable(note=root.name + " isolated real-host acceptance")
        result["approval"] = registry.approve_module(mid, target, note=root.name,
                                                     expected_sha256=result["binarySHA256"])
        if package == "FinderSidebar":
            selected = registry.module_config(mid, set_config={"windowNumber": host["windowNumber"]})
            result["preloadWindowSelection"] = selected
            if selected["config"].get("windowNumber") != host["windowNumber"] or host["windowNumber"] <= 0:
                raise AssertionError("Finder must select our exact positive window before any load")
        sock = default_ipc_socket_path(mid, registry.module_dir(mid))
        log = (directory / "worker.log").open("wb")
        process = subprocess.Popen([sys.executable, str(Path(__file__)), "worker", str(root), target, package],
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        client = ModuleIPCClient(timeout=10)
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            response = client.query_status(sock)
            if response and response.get("state") != "initializing":
                break
            if process.poll() is not None:
                raise RuntimeError("Managed worker exited: " + (directory / "worker.log").read_text())
            time.sleep(0.05)
        else:
            raise RuntimeError("Managed worker did not become ready")
        result["steps"].append({"operation": "enable", "response": response})
        if not response.get("ok") or response.get("state") != "active":
            raise RuntimeError("Managed SDK did not confirm active: " + json.dumps(response))
        if package == "PreviewNoSidebar":
            result["newDocument"] = helper(root, target, "new-document")
            result["newDocumentEnabled"] = helper(root, target, "capture", package + "-after")
            state = client.query_status(sock)
            result["sidebarEnabledState"] = state
            if not state or state.get("metrics", {}).get("effectCount", 0) < 1:
                raise AssertionError("Real newly opened PDF did not report a sidebar collapse")
        if package == "FinderSidebar":
            state = client.query_status(sock)
            result["finderEnabledState"] = state
            if not state or state.get("metrics", {}).get("effectCount", 0) < 1:
                raise AssertionError("FinderSidebar did not color standard sidebar icons on our owned window")
        for config in configs(package, host["windowNumber"]):
            applied = registry.module_config(mid, set_config=config)
            response = applied["ipcResponse"]
            result["steps"].append({"operation": "configure", "config": config,
                                    "registryConfig": applied["config"], "response": response})
            if not response or not response.get("ok"):
                raise RuntimeError("Real configure failed: " + json.dumps(response))
            if package == "LessWidgets":
                actual = next((row for row in response.get("metrics", {}).get("windows", [])
                               if row.get("windowNumber") == host["windowNumber"]), None)
                if not actual:
                    raise AssertionError("Native traffic-light geometry missing")
                proxy = actual["proxyRect"]
                if actual["proxyVisible"] and proxy[2] > 0:
                    for button in actual["buttons"]:
                        rect = button["rect"]
                        if not button["hidden"] and not (rect[0]+rect[2] <= proxy[0] or proxy[0]+proxy[2] <= rect[0]
                                                        or rect[1]+rect[3] <= proxy[1] or proxy[1]+proxy[3] <= rect[1]):
                            raise AssertionError("Visible traffic light overlaps the real document proxy")
            if package == "MoreMenu":
                menus_now = helper(root, target, "menus")
                result["steps"][-1]["nativeMenus"] = menus_now
                if config.get("collapsed") is True:
                    if "More" not in menus_now["topMenus"] or len(menus_now["topMenus"]) >= len(result["menusBefore"]["topMenus"]):
                        raise AssertionError(f"MoreMenu collapsed did not fold topMenus: {menus_now['topMenus']}")
                else:
                    if "More" not in menus_now["topMenus"] or len(menus_now["topMenus"]) < len(result["menusBefore"]["topMenus"]):
                        raise AssertionError(f"MoreMenu expanded did not restore topMenus: {menus_now['topMenus']}")
            if package in ("Afloat", "AfloatX"):
                rows = response.get("metrics", {}).get("windows", [])
                actual = next((row for row in rows if row.get("windowNumber") == host["windowNumber"]), None)
                if actual is None or ("clickThrough" in config and actual["clickThrough"] != config["clickThrough"]):
                    raise AssertionError("Real window did not reflect the click-through configuration")
                if "opacity" in config and abs(actual["opacity"] - config["opacity"]) > 0.01:
                    raise AssertionError("Real window opacity did not change")
                if config.get("alwaysOnTop") and actual.get("level", 0) <= 0:
                    raise AssertionError("Real window level did not become floating")
                if config.get("allSpaces") and not actual.get("allSpaces"):
                    raise AssertionError("Real window did not set NSWindowCollectionBehaviorCanJoinAllSpaces")
            if package == "WinBuddy" and config.get("hideMenuBarWhenActive"):
                metrics = response.get("metrics", {})
                if not bg:
                    if not metrics.get("appActive") or metrics.get("presentationOptions", 0) & 10 != 10:
                        raise AssertionError("Real active host did not enter the requested presentation mode")
        if package == "WinBuddy":
            menus_active = helper(root, target, "menus")
            result["menusActive"] = menus_active
            if bg and not any("WinBuddy" in item or "Hide Window Shadow" in item for item in menus_active.get("windowMenuItems", [])):
                raise AssertionError(f"WinBuddy menu absent from Window menu: {menus_active.get('windowMenuItems')}")
        if package == "LessWidgets":
            # Leave a visually distinct partial state (close visible, minimize+zoom hidden) for the after capture
            applied = registry.module_config(mid, set_config={"hideClose": False, "hideMinimize": True, "hideZoom": True})
            result["steps"].append({"operation": "configure-visual", "response": applied["ipcResponse"]})
        if package == "TerminalCopyOnSelect":
            result["nativeSelection"] = helper(root, target, "terminal-selection")
            if not all(result["nativeSelection"].get(key) is True for key in
                       ("enabledCanaryMatched", "disabledClipboardUnchanged", "clipboardRestored")):
                raise AssertionError("Real Terminal selection/copy switch did not satisfy its native observations")
        if package == "MenuFinder":
            if bg:
                result["menusActive"] = helper(root, target, "menus")
                result["bgMenuFinder"] = helper(root, target, "menu-finder-bg")
                state = client.query_status(sock)
                result["afterBgTrigger"] = state
                if not result["bgMenuFinder"].get("launcherFound") or result["bgMenuFinder"].get("axPressError") != 0:
                    raise AssertionError("MenuFinder launcher not found or AXPress rejected in background")
                if not state or not state.get("metrics", {}).get("installed") or state.get("metrics", {}).get("resultCount", 0) < 1:
                    raise AssertionError(f"MenuFinder did not index live menus on trigger: {state}")
            else:
                result["nativeSearch"] = helper(root, target, "menu-search")
                state = client.query_status(sock)
                result["afterNativeCommand"] = state
                if not _native_menu_execution_verified(target, result["nativeSearch"], state):
                    raise AssertionError("Native exact query/safe command/one execution/panel dismissal was not confirmed")
        if package == "AfloatX":
            if bg:
                result["spacesActive"] = helper(root, target, "window-spaces")
                if not result["spacesActive"].get("available") or not result["spacesActive"].get("coversAllSpaces"):
                    raise AssertionError(f"WindowServer did not confirm all-Spaces binding: {result['spacesActive']}")
            else:
                from spaces import verify_spaces
                result["spaceProof"] = verify_spaces(
                    REPO, root, target, host,
                    lambda: client.query_status(sock) or {}, lambda label: helper(root, target, "capture", label))
                helper(root, target, "activate")
        if package == "Afloat":
            result["combinedAfloatX"] = run_package(root, target, "AfloatX")
            if result["combinedAfloatX"]["exitCode"]:
                raise AssertionError("AfloatX failed while Afloat was also enabled")
            result["afterInnerUnload"] = client.query_status(sock)
            result["outerWindowStillActive"] = helper(root, target, "capture", "Afloat-after-AfloatX-unload")
            if abs(result["outerWindowStillActive"]["alpha"] - 0.6) > 0.01:
                raise AssertionError("Unloading AfloatX removed Afloat's independent opacity claim")
        if package != "PreviewNoSidebar":
            result["after"] = helper(root, target, "capture", package + "-after")
        response = client.push_toggle(sock, False)
        result["steps"].append({"operation": "disable-and-unload", "response": response})
        if not response or not response.get("ok") or response.get("imageMapped") is not False:
            raise RuntimeError("Managed teardown did not confirm unmapped image: " + json.dumps(response))
        result["workerExitCode"] = process.wait(timeout=8)
        if result["workerExitCode"]:
            raise RuntimeError("Managed worker exited unsuccessfully")
        if host.get("spaceControlDocumentPath"):
            result["spaceControlDocumentSHA256After"] = digest(host["spaceControlDocumentPath"])
            if result["spaceControlDocumentSHA256After"] != result["spaceControlDocumentSHA256"]:
                raise AssertionError("Owned Space control document digest did not restore")
        result["restored"] = helper(root, target, "capture", package + "-uninstall")
        result["documentSHA256After"] = document_digest(doc)
        if result["documentSHA256After"] != result["documentSHA256Before"]:
            raise AssertionError("Owned document digest changed")
        bounds_before = result.get("newDocumentEnabled", result["baseline"])["bounds"]
        if bounds_before != result["restored"]["bounds"]:
            raise AssertionError("Owned window bounds did not restore")
        if result["baseline"]["toolbarCount"] != result["restored"]["toolbarCount"]:
            raise AssertionError("Owned host toolbar was lost during titlebar reconstruction")
        if package in ("MoreMenu", "MenuFinder", "WinBuddy"):
            result["menusAfter"] = helper(root, target, "menus")
            if result["menusBefore"]["topMenus"] != result["menusAfter"]["topMenus"]:
                raise AssertionError("Native top-level menu order did not restore")
        if package == "PreviewNoSidebar":
            result["secondarySHA256After"] = digest(result["secondaryDocument"])
            if result["secondarySHA256After"] != result["secondarySHA256Before"]:
                raise AssertionError("Owned secondary PDF digest did not restore")
            result["secondaryRestored"] = helper(root, target, "capture", package + "-visible-restored")
        receipts = [json.loads(path.read_text()) for path in sorted(directory.glob("rpc-*.json"))]
        captures = [row for row in receipts if row["operation"] in ("enable", "disable", "unload")]
        if {row["operation"] for row in captures} != {"enable", "disable", "unload"} or any("captureError" in row for row in receipts):
            raise AssertionError("Three-stage own-window capture was incomplete")
        unload = next(row["response"] for row in reversed(receipts) if row["operation"] == "unload")
        if not (unload.get("uninstalled") is True and unload.get("dlcloseReturn") == 0
                and unload.get("dlcloseAttempted") is True and unload.get("stillResidentAfterDlclose") is False):
            raise AssertionError("SDK did not prove true image unmapping")
        result["lifecyclePassed"] = True
        if package == "MEMiniMe" and target == "com.apple.Preview" and result["baseline"]["toolbarCount"] == 0:
            result["effectFailure"] = "Actual Preview host window has no AX toolbar; no visible compaction established"
        result["exitCode"] = 1 if result.get("effectFailure") else 0
    except Exception as error:
        result["failure"] = str(error)
        result["traceback"] = traceback.format_exc()
        result["exitCode"] = 1
    finally:
        if process is not None and process.poll() is None and sock is not None:
            cleanup = ModuleIPCClient(timeout=15).push_toggle(sock, False)
            result["cleanup"] = cleanup
            if cleanup and cleanup.get("ok") and cleanup.get("imageMapped") is False:
                result["workerExitCode"] = process.wait(timeout=8)
            else:
                result["retainedForCleanup"] = True
        result["documentSHA256Final"] = document_digest(doc)
        atomic_write_json(directory / "result.json", result)
        print(json.dumps({key: result.get(key) for key in ("runID", "package", "lifecyclePassed", "exitCode", "failure", "effectFailure")}))
    return result


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["batch7"]:
        sys.dont_write_bytecode = True
        from batch7_evidence import main as evidence_main
        return evidence_main(argv[1:])
    _load_execution_dependencies()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("worker", "batch2", "batch3", "package", "status", "copy-on", "copy-off", "terminal-drag"))
    parser.add_argument("root", type=Path)
    parser.add_argument("target", choices=tuple(manual_sdk.TARGET_APPS))
    parser.add_argument("package", nargs="?", choices=PACKAGES)
    parser.add_argument("--drag", default=None)
    args = parser.parse_args(argv)
    if args.mode == "worker":
        return record_worker(args.root, args.target, args.package)
    if args.mode == "terminal-drag":
        return terminal_bg_drag(args.root, args.target, args.package, args.drag)
    if args.mode in ("status", "copy-on", "copy-off"):
        root = scoped(args.root, args.target, args.package)
        registry = registry_for(root, args.target)
        manifest = json.loads((root / "packages" / args.package / "module.json").read_text())
        if args.mode == "status":
            print(json.dumps(registry.module_status(manifest["id"])))
            return 0
        if args.target != "com.apple.Terminal" or args.package != "TerminalCopyOnSelect":
            raise ValueError("Selection switch is restricted to the owned Terminal module")
        result = registry.module_config(manifest["id"], set_config={"copyOnSelect": args.mode == "copy-on"})
        print(json.dumps(result))
        return 0 if (result.get("ipcResponse") or {}).get("ok") is True else 1
    if args.mode == "batch2":
        packages = BATCH2
    elif args.mode == "batch3":
        packages = ("MoreMenu", "MenuFinder", "Afloat")
    else:
        packages = (args.package,)
    results = [run_package(args.root, args.target, package) for package in packages]
    atomic_write_json(args.root / args.target / (args.mode + "-result.json"),
                      {"runID": args.root.name, "target": args.target, "results": results,
                       "exitCode": int(any(row["exitCode"] for row in results))})
    return int(any(row["exitCode"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
