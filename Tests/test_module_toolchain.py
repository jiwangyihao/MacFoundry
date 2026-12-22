"""Comprehensive unit & live-build tests for the MacFoundry declarative module.json toolchain.

Covers:
- Manifest v1 validation: schemaVersion, abiVersion, wildcard/empty target rejection,
  capability allowlist, conflictPolicy (allow_coexist, exclusive_per_target,
  exclusive_capability), and configSchema (integer/boolean/string/array/min/max/default,
  rejecting booleans for integer fields and unknown keys).
- ModuleRegistry + atomic 0600 config.json/state.json + live AF_UNIX ModuleIPCServer
  hot-config delivery and status query + MF_*/EW_* env variable fallback.
- Linux-only offline install conflicts: disabled/unloaded storage, enabled exclusivity,
  uncertain-state fail-closed checks, same-ID protection, and unchanged enable conflicts.
- Full Scripts/macfoundry (+ Scripts/ewctl symlink) CLI JSON contract:
  new-module -> build-module -> install-module -> list-modules -> approve ->
  toggle-module --on/--off -> module-config -> module-status -> revoke -> uninstall-module.
- Real macOS arm64e C/ObjC compilation, strict codesign verification, zero ObjC class
  sections check, and full CLI lifecycle when running on darwin.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "Runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from ew_framework.admission import AdmissionStore, ValidationError, default_store_path
from ew_framework.daemon import ActiveSession, FridaPersistentBackend, HostIdentity, ReconcileDaemon
from ew_framework.ewctl import BUILTIN_DOCK_MODULE_ID, EwctlController, run_ewctl
from ew_framework.ipc import ModuleIPCServer, default_ipc_socket_path, default_module_state, save_module_state
from ew_framework.launchagent import ServiceConfig
from ew_framework.manifest import (
    ManifestConflictError,
    ManifestValidationError,
    assert_no_manifest_conflicts,
    capabilities_bitmask,
    check_manifest_conflicts,
    validate_config,
    validate_manifest,
)
from ew_framework.probes import DOCK_ZERO_SLOT, ProbeSpec
from ew_framework.registry import ModuleRegistry, default_modules_dir
from Tests.test_ewctl_and_debounce import _FakeAppSessions, _make_fake_handle


def _sample_manifest(
    module_id="org.example.sample_mod",
    targets=None,
    capabilities=None,
    conflict_policy="allow_coexist",
    entry_dylib="build/libew_sample_arm64e.dylib",
):
    return {
        "schemaVersion": 1,
        "id": module_id,
        "name": "Sample Module",
        "version": "0.1.0",
        "license": "MPL-2.0",
        "abiVersion": 1,
        "entryDylib": entry_dylib,
        "targets": targets if targets is not None else [{"bundleId": "com.apple.TextEdit", "minOsVersion": "14.0"}],
        "capabilities": capabilities if capabilities is not None else ["observe", "config_ipc"],
        "conflictPolicy": conflict_policy,
        "configSchema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean", "default": True},
                "debounceMs": {"type": "integer", "min": 0, "max": 5000, "default": 250},
                "label": {"type": "string", "minLength": 1, "maxLength": 32, "default": "std"},
                "excludes": {"type": "array", "items": {"type": "string"}, "default": []},
            },
            "additionalProperties": False,
        },
        "defaultConfig": {"enabled": True, "debounceMs": 250, "label": "std", "excludes": []},
    }


def _run_ewctl_json(argv, controller_factory=None):
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = run_ewctl(argv, controller_factory=controller_factory)
    raw = buf.getvalue().strip()
    parsed = json.loads(raw) if raw else {}
    return rc, parsed, err.getvalue()


class ManifestValidationTests(unittest.TestCase):
    def test_valid_manifest_and_capability_aliases(self):
        mf = _sample_manifest(capabilities=["EW_CAP_OBSERVE", "hook_window", "config_ipc"])
        norm = validate_manifest(mf)
        self.assertEqual(norm["capabilities"], ["observe", "hook_window", "config_ipc"])
        self.assertEqual(norm["capabilitiesBitmask"], (1 << 0) | (1 << 3) | (1 << 4))
        self.assertEqual(capabilities_bitmask(norm["capabilities"]), norm["capabilitiesBitmask"])

    def test_rejects_wildcard_and_empty_targets(self):
        for bad_targets in (
            [],
            [{"bundleId": "*", "minOsVersion": "14.0"}],
            [{"bundleId": "com.apple.*", "minOsVersion": "14.0"}],
            [{"bundleId": "", "minOsVersion": "14.0"}],
            [{"bundleId": "nodot", "minOsVersion": "14.0"}],
            [{"bundleId": "com.apple.dock", "minOsVersion": "bad"}],
        ):
            with self.assertRaises(ValidationError):
                validate_manifest(_sample_manifest(targets=bad_targets))

    def test_rejects_bad_schema_abi_capabilities_and_path_traversal(self):
        bad_ver = _sample_manifest()
        bad_ver["schemaVersion"] = 2
        with self.assertRaises(ManifestValidationError):
            validate_manifest(bad_ver)

        bad_abi = _sample_manifest()
        bad_abi["abiVersion"] = 2
        with self.assertRaises(ManifestValidationError):
            validate_manifest(bad_abi)

        with self.assertRaises(ManifestValidationError):
            validate_manifest(_sample_manifest(capabilities=["kernel_root"]))

        with self.assertRaises(ManifestValidationError):
            validate_manifest(_sample_manifest(entry_dylib="../escape.dylib"))

        with self.assertRaises(ManifestValidationError):
            validate_manifest(_sample_manifest(entry_dylib="/tmp/abs.dylib"))

    def test_config_schema_strict_types_bounds_and_unknown_keys(self):
        schema = _sample_manifest()["configSchema"]
        ok = validate_config({"debounceMs": 400, "excludes": ["com.apple.finder"]}, schema)
        self.assertEqual(ok["debounceMs"], 400)
        self.assertEqual(ok["enabled"], True)
        self.assertEqual(ok["excludes"], ["com.apple.finder"])

        with self.assertRaises(ManifestValidationError):
            validate_config({"debounceMs": True}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"debounceMs": -1}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"debounceMs": 5001}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"enabled": "true"}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"excludes": [123]}, schema)
        with self.assertRaises(ManifestValidationError):
            validate_config({"unknownKey": 1}, schema)

    def test_conflict_policy_matrix(self):
        m_coexist = _sample_manifest("org.example.a", capabilities=["observe"], conflict_policy="allow_coexist")
        m_coexist2 = _sample_manifest("org.example.b", capabilities=["observe"], conflict_policy="allow_coexist")
        self.assertEqual(check_manifest_conflicts(m_coexist2, [m_coexist]), [])

        m_excl_target = _sample_manifest("org.example.c", capabilities=["hook_window"], conflict_policy="exclusive_per_target")
        conflicts = check_manifest_conflicts(m_excl_target, [m_coexist])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["code"], "exclusive_per_target")
        with self.assertRaises(ManifestConflictError):
            assert_no_manifest_conflicts(m_excl_target, [m_coexist])

        m_cap_layout = _sample_manifest("org.example.layout", capabilities=["hook_layout"], conflict_policy="exclusive_capability")
        m_cap_window = _sample_manifest("org.example.win", capabilities=["hook_window"], conflict_policy="exclusive_capability")
        self.assertEqual(check_manifest_conflicts(m_cap_window, [m_cap_layout]), [])
        m_cap_layout2 = _sample_manifest("org.example.layout2", capabilities=["hook_layout", "observe"], conflict_policy="allow_coexist")
        c2 = check_manifest_conflicts(m_cap_layout2, [m_cap_layout])
        self.assertEqual(len(c2), 1)
        self.assertEqual(c2[0]["code"], "exclusive_capability")
        self.assertEqual(c2[0]["sharedCapabilities"], ["hook_layout"])

        m_other_app = _sample_manifest(
            "org.example.dock_only",
            targets=[{"bundleId": "com.apple.dock", "minOsVersion": "14.0"}],
            capabilities=["hook_layout"],
            conflict_policy="exclusive_per_target",
        )
        self.assertEqual(check_manifest_conflicts(m_other_app, [m_excl_target]), [])


class OfflineInstallConflictTests(unittest.TestCase):
    def _prepare_pair(self, tmp, existing_manifest=None, candidate_manifest=None):
        registry = ModuleRegistry(
            tmp / "modules", AdmissionStore(tmp / "admission.json"), platform_name="linux"
        )
        existing_manifest = existing_manifest or _sample_manifest(
            "org.example.existing", conflict_policy="exclusive_per_target"
        )
        candidate_manifest = candidate_manifest or _sample_manifest("org.example.candidate")
        for source_name, manifest in (
            ("existing-source", existing_manifest), ("candidate-source", candidate_manifest)
        ):
            source = tmp / source_name
            source.mkdir()
            (source / "module.json").write_text(json.dumps(manifest), encoding="utf-8")
            dylib = source / manifest["entryDylib"]
            dylib.parent.mkdir(parents=True, exist_ok=True)
            dylib.write_bytes(b"offline-module-" + manifest["id"].encode("utf-8"))
        registry.install_module(tmp / "existing-source")
        state_path = registry.module_dir(existing_manifest["id"]) / "state.json"
        return registry, tmp / "candidate-source", state_path

    def test_disabled_unloaded_policy_matrix_installs_without_approval_or_enable(self):
        policies = ("allow_coexist", "exclusive_per_target", "exclusive_capability")
        cases = ((a, b, s) for a in policies for b in policies for s in ("installed", "disabled", "unloaded"))
        for existing_policy, candidate_policy, saved_state in cases:
            with self.subTest(existing=existing_policy, candidate=candidate_policy, state=saved_state), tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
                registry, source, state_path = self._prepare_pair(
                    Path(td),
                    _sample_manifest("org.example.existing", conflict_policy=existing_policy),
                    _sample_manifest("org.example.candidate", conflict_policy=candidate_policy),
                )
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["state"] = saved_state
                if saved_state != "installed":
                    state.update(instances=[], imageMapped=False, loaded=False, residentDaemon={"active": False})
                state_path.write_text(json.dumps(state), encoding="utf-8")
                original_state = state_path.read_bytes()

                installed = registry.install_module(source)
                self.assertFalse(installed["enabled"])
                self.assertFalse(installed["approved"])
                self.assertEqual(installed["runtimeState"]["state"], "installed")
                candidate_state = json.loads((registry.module_dir("org.example.candidate") / "state.json").read_text(encoding="utf-8"))
                self.assertIs(candidate_state["enabled"], False)
                self.assertEqual(candidate_state["activeHooks"], 0)
                self.assertEqual(state_path.read_bytes(), original_state)
                self.assertEqual(registry.admission_store.status()["approvals"], [])

    def test_enabled_policy_conflicts_still_block_including_force(self):
        policies = ("allow_coexist", "exclusive_per_target", "exclusive_capability")
        for existing_policy, candidate_policy, force in ((a, b, f) for a in policies for b in policies for f in (False, True)):
            if existing_policy == candidate_policy == "allow_coexist":
                continue
            with self.subTest(existing=existing_policy, candidate=candidate_policy, force=force), tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
                registry, source, state_path = self._prepare_pair(
                    Path(td),
                    _sample_manifest("org.example.existing", conflict_policy=existing_policy),
                    _sample_manifest("org.example.candidate", conflict_policy=candidate_policy),
                )
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state.update(enabled=True, state="enabled")
                state_path.write_text(json.dumps(state), encoding="utf-8")
                original_state = state_path.read_bytes()
                with self.assertRaises(ManifestConflictError) as caught:
                    registry.install_module(source, force=force)
                conflict = caught.exception.conflicts[0]
                expected = "exclusive_per_target" if "exclusive_per_target" in (existing_policy, candidate_policy) else "exclusive_capability"
                self.assertEqual(conflict["code"], expected)
                self.assertEqual(conflict["existingId"], "org.example.existing")
                self.assertFalse(registry.module_dir("org.example.candidate").exists())
                self.assertEqual(state_path.read_bytes(), original_state)

    def test_uncertain_disabled_state_keeps_exclusive_slot_fail_closed(self):
        base = default_module_state("org.example.existing")
        cases = [
            ("missing_file", None),
            ("broken_json", b'{"enabled":false'),
            ("invalid_utf8", b"\xff"),
            ("non_object", b"[]"),
        ]
        for key in ("schemaVersion", "moduleId", "enabled", "state", "activeHooks"):
            cases.append((f"missing_{key}", {k: v for k, v in base.items() if k != key}))
        for name, change in (
            ("schema_boolean", {"schemaVersion": True}),
            ("schema_unknown", {"schemaVersion": 2}),
            ("wrong_id", {"moduleId": "org.example.other"}),
            ("enabled_null", {"enabled": None}),
            ("enabled_number", {"enabled": 0}),
            ("enabled_string", {"enabled": "false"}),
            ("active_state", {"state": "active"}),
            ("error_state", {"state": "error"}),
            ("unknown_state", {"state": "unknown"}),
            ("waiting_state", {"state": "waiting_for_host"}),
            ("hooks_active", {"activeHooks": 1}),
            ("hooks_negative", {"activeHooks": -1}),
            ("hooks_boolean", {"activeHooks": False}),
            ("hooks_string", {"activeHooks": "0"}),
            ("instances_null", {"instances": None}),
            ("instances_object", {"instances": {}}),
            ("active_instance", {"instances": [{"state": "active", "activeHooks": 0}]}),
            ("unconfirmed_instance", {"instances": [{"state": "disabled", "activeHooks": 0}]}),
            ("malformed_instance", {"instances": [None]}),
            ("image_mapped", {"imageMapped": True}),
            ("image_unknown", {"imageMapped": None}),
            ("image_number", {"imageMapped": 0}),
            ("still_loaded", {"loaded": True}),
            ("loaded_unknown", {"loaded": None}),
            ("unload_pending", {"unloadPending": True}),
            ("last_error", {"lastError": "unload NACK"}),
            ("error", {"error": "status unavailable"}),
            ("active_daemon", {"residentDaemon": {"active": True}}),
            ("unknown_daemon", {"residentDaemon": {}}),
            ("malformed_daemon", {"residentDaemon": None}),
            ("manual_session", {"manualSession": {"controllerPid": 1234}}),
        ):
            cases.append((name, {**base, **change}))
        for policy, (name, state) in ((p, c) for p in ("exclusive_per_target", "exclusive_capability") for c in cases):
            with self.subTest(policy=policy, state=name), tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
                registry, source, state_path = self._prepare_pair(
                    Path(td), _sample_manifest("org.example.existing", conflict_policy=policy)
                )
                if state is None:
                    state_path.unlink()
                else:
                    raw = state if isinstance(state, bytes) else json.dumps(state).encode("utf-8")
                    state_path.write_bytes(raw)
                with self.assertRaises(ManifestConflictError) as caught:
                    registry.install_module(source)
                self.assertEqual(caught.exception.conflicts[0]["code"], policy)
                self.assertFalse(registry.module_dir("org.example.candidate").exists())

    def test_enabled_compatible_manifests_still_install(self):
        cases = (
            (_sample_manifest("org.example.existing"), _sample_manifest("org.example.candidate")),
            (_sample_manifest("org.example.existing", conflict_policy="exclusive_capability", capabilities=["hook_layout"]),
             _sample_manifest("org.example.candidate", capabilities=["hook_window"])),
            (_sample_manifest("org.example.existing", conflict_policy="exclusive_per_target"),
             _sample_manifest("org.example.candidate", targets=[{"bundleId": "com.apple.Preview", "minOsVersion": "14.0"}])),
        )
        for existing, candidate in cases:
            with self.subTest(policy=existing["conflictPolicy"]), tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
                registry, source, state_path = self._prepare_pair(Path(td), existing, candidate)
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state.update(enabled=True, state="enabled")
                state_path.write_text(json.dumps(state), encoding="utf-8")
                installed = registry.install_module(source)
                self.assertFalse(installed["enabled"])
                self.assertFalse(installed["approved"])

    def test_same_id_protection_and_force_replacement_are_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
            tmp = Path(td)
            registry, _, state_path = self._prepare_pair(tmp)
            original_state = state_path.read_bytes()
            with self.assertRaisesRegex(ManifestConflictError, "already installed"):
                registry.install_module(tmp / "existing-source")
            self.assertEqual(state_path.read_bytes(), original_state)
            replaced = registry.install_module(tmp / "existing-source", force=True)
            self.assertFalse(replaced["enabled"])
            self.assertFalse(replaced["approved"])

    def test_coinstallation_does_not_relax_enable_conflicts(self):
        with tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
            registry, source, _ = self._prepare_pair(Path(td))
            registry.install_module(source)
            candidate_state = registry.module_dir("org.example.candidate") / "state.json"
            original_state = candidate_state.read_bytes()
            with self.assertRaises(ManifestConflictError) as caught:
                registry.toggle_module("org.example.candidate", True)
            self.assertEqual(caught.exception.conflicts[0]["code"], "exclusive_per_target")
            self.assertEqual(candidate_state.read_bytes(), original_state)

    def test_corrupt_manifest_and_misplaced_directory_remain_conflicts(self):
        for corrupt_manifest in (False, True):
            with self.subTest(corrupt_manifest=corrupt_manifest), tempfile.TemporaryDirectory(prefix="mf-offline-install-") as td:
                registry, source, state_path = self._prepare_pair(Path(td))
                if corrupt_manifest:
                    (state_path.parent / "module.json").write_text("{", encoding="utf-8")
                    expected_error = ManifestValidationError
                else:
                    state_path.parent.rename(registry.modules_dir / "org.example.misplaced")
                    expected_error = ManifestConflictError
                with self.assertRaises(expected_error):
                    registry.install_module(source)
                self.assertFalse(registry.module_dir("org.example.candidate").exists())


class ModuleToolchainOfflineLifecycleTests(unittest.TestCase):
    def _make_fake_runner(self, *, codesign_ok=True):
        def _runner(argv, cwd=None, timeout=60.0):
            cmd = [str(a) for a in argv]
            if cmd[0] == "make" and cwd:
                mf = json.loads((Path(cwd) / "module.json").read_text(encoding="utf-8"))
                dylib = Path(cwd) / mf["entryDylib"]
                dylib.parent.mkdir(parents=True, exist_ok=True)
                dylib.write_bytes(b"FAKE_ARM64E_MACH_O_DYLIB_" + mf["id"].encode("utf-8"))
                return 0, "built fake dylib", ""
            if cmd[0] == "/usr/bin/codesign":
                return (0, "", "valid on disk") if codesign_ok else (1, "", "code object is not signed at all")
            if cmd[0] == "/usr/bin/file":
                return 0, "Mach-O 64-bit dynamically linked shared library arm64e", ""
            if cmd[0] == "/usr/bin/otool":
                return 0, "Load command 0\n  sectname __text\n", ""
            return 0, "", ""
        return _runner

    def _controller_factory(self, tmp, runner, platform_name="darwin"):
        store_path = tmp / "state" / "admission.json"
        policy_path = tmp / "state" / "policy.json"
        modules_dir = tmp / "modules"

        def _factory(args):
            cfg = ServiceConfig(
                repo_root=REPO_ROOT,
                launch_agents_dir=tmp / "LaunchAgents",
                log_dir=tmp / "logs",
                state_dir=tmp / "state",
                store_path=store_path,
                policy_path=policy_path,
            )
            return EwctlController(
                cfg,
                run_cmd_fn=runner,
                platform_name=platform_name,
                machine_name="arm64",
                uid_fn=lambda: 501,
                modules_dir=modules_dir,
                observer_sessions=_FakeAppSessions(),
            )
        return _factory, store_path, modules_dir

    def test_macfoundry_primary_cli_ewctl_symlink_and_mf_env_fallback(self):
        mf_bin = REPO_ROOT / "Scripts" / "macfoundry"
        ew_link = REPO_ROOT / "Scripts" / "ewctl"
        self.assertTrue(mf_bin.is_file())
        self.assertTrue(os.access(mf_bin, os.X_OK))
        self.assertTrue(ew_link.is_symlink())
        self.assertEqual(os.readlink(ew_link), "macfoundry")

        r_mf = subprocess.run([str(mf_bin), "--help"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r_mf.returncode, 0, r_mf.stderr)
        self.assertIn("MacFoundry", r_mf.stdout)
        self.assertIn("new-module", r_mf.stdout)

        r_ew = subprocess.run([str(ew_link), "--help"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r_ew.returncode, 0, r_ew.stderr)
        self.assertIn("new-module", r_ew.stdout)

        old_env = {k: os.environ.get(k) for k in ("MF_MODULES_DIR", "EW_MODULES_DIR", "MF_STATE_PATH", "EW_STATE_PATH")}
        try:
            os.environ["EW_MODULES_DIR"] = "/tmp/ew-mods-fallback"
            os.environ.pop("MF_MODULES_DIR", None)
            self.assertEqual(str(default_modules_dir()), "/tmp/ew-mods-fallback")
            os.environ["MF_MODULES_DIR"] = "/tmp/mf-mods-primary"
            self.assertEqual(str(default_modules_dir()), "/tmp/mf-mods-primary")

            os.environ["EW_STATE_PATH"] = "/tmp/ew-state.json"
            os.environ.pop("MF_STATE_PATH", None)
            self.assertEqual(str(default_store_path()), "/tmp/ew-state.json")
            os.environ["MF_STATE_PATH"] = "/tmp/mf-state.json"
            self.assertEqual(str(default_store_path()), "/tmp/mf-state.json")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_full_cli_lifecycle_with_unix_ipc_and_fail_closed_gates(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            factory, store_path, modules_dir = self._controller_factory(tmp, self._make_fake_runner())
            mod_src = tmp / "my_mod_src"
            mid = "org.example.demo_obs"

            rc, out, _ = _run_ewctl_json(
                ["new-module", mid, "--dir", str(mod_src), "--lang", "c", "--target", "com.apple.TextEdit", "--json"],
                controller_factory=factory,
            )
            self.assertEqual(rc, 0, out)
            self.assertTrue((mod_src / "module.json").is_file())
            self.assertTrue((mod_src / "src" / "module.c").is_file())
            self.assertTrue((mod_src / "Makefile").is_file())
            self.assertTrue((mod_src / "README.md").is_file())
            self.assertIn("MacFoundry", (mod_src / "README.md").read_text(encoding="utf-8"))

            for lang, expected_rel in (("objc", "src/module.m"), ("swift", "src/module.swift")):
                sub_dir = tmp / f"scaffold_{lang}"
                rc_s, out_s, _ = _run_ewctl_json(
                    ["new-module", f"org.example.demo_{lang}", "--dir", str(sub_dir), "--lang", lang, "--json"],
                    controller_factory=factory,
                )
                self.assertEqual(rc_s, 0, out_s)
                self.assertTrue((sub_dir / expected_rel).is_file())

            rc, out, _ = _run_ewctl_json(["build-module", str(mod_src), "--json"], controller_factory=factory)
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["built"])
            self.assertTrue(out["codesignVerified"])
            self.assertTrue(out["zeroObjCClassSections"])
            built_sha = out["dylibSha256"]
            self.assertEqual(len(built_sha), 64)

            rc, out, _ = _run_ewctl_json(["install-module", str(mod_src), "--json"], controller_factory=factory)
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["installed"])
            self.assertFalse(out["approved"])
            self.assertFalse(out["enabled"])
            self.assertEqual(out["dylibSha256"], built_sha)
            cfg_mode = stat.S_IMODE((modules_dir / mid / "config.json").stat().st_mode)
            self.assertEqual(cfg_mode, 0o600)

            rc, out, _ = _run_ewctl_json(["toggle-module", mid, "--on", "--json"], controller_factory=factory)
            self.assertEqual(rc, 2, out)
            self.assertEqual(out["kind"], "validation_error")

            rc, out, _ = _run_ewctl_json(["list-modules", "--json"], controller_factory=factory)
            self.assertEqual(rc, 0, out)
            self.assertEqual(out["count"], 1)
            item = out["modules"][0]
            for key in ("id", "name", "version", "targets", "capabilities", "dylibSha256", "approved", "enabled", "installedPath", "config", "runtimeState"):
                self.assertIn(key, item)
            self.assertFalse(item["approved"])
            self.assertFalse(item["enabled"])

            rc, out, _ = _run_ewctl_json(["approve", mid, "--target", "com.apple.TextEdit", "--json"], controller_factory=factory)
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["approved"])
            self.assertEqual(out["dylibSha256"], built_sha)
            self.assertEqual(AdmissionStore(store_path).status()["approvals"][0]["code_sha256"], built_sha)

            sock_path = default_ipc_socket_path(mid, modules_dir / mid)
            with ModuleIPCServer(mid, sock_path) as ipc_srv:
                ipc_srv.active_hooks = 2
                ipc_srv.metrics = {"events": 42}
                rc, out, _ = _run_ewctl_json(["toggle-module", mid, "--on", "--json"], controller_factory=factory)
                self.assertEqual(rc, 0, out)
                self.assertTrue(out["enabled"])
                self.assertEqual(out["deliveredVia"], "socket")

                rc, out, _ = _run_ewctl_json(
                    ["module-config", mid, "--set-json", '{"pollIntervalMs": 500, "tag": "hot"}', "--json"],
                    controller_factory=factory,
                )
                self.assertEqual(rc, 0, out)
                self.assertEqual(out["deliveredVia"], "socket")
                self.assertEqual(out["config"]["pollIntervalMs"], 500)
                self.assertEqual(ipc_srv.config["tag"], "hot")

                rc_bad, out_bad, _ = _run_ewctl_json(
                    ["module-config", mid, "--set-json", '{"pollIntervalMs": true}', "--json"],
                    controller_factory=factory,
                )
                self.assertEqual(rc_bad, 2, out_bad)

                rc, st, _ = _run_ewctl_json(["module-status", mid, "--json"], controller_factory=factory)
                self.assertEqual(rc, 0, st)
                self.assertTrue(st["approved"])
                self.assertTrue(st["enabled"])
                self.assertTrue(st["runtimeState"]["ipcConnected"])
                self.assertEqual(st["runtimeState"]["activeHooks"], 2)
                self.assertEqual(st["runtimeState"]["metrics"]["events"], 42)

            rc, out, _ = _run_ewctl_json(["revoke", mid, "--json"], controller_factory=factory)
            self.assertEqual(rc, 0, out)
            self.assertEqual(out["revokedCount"], 1)
            self.assertTrue(out["disabledAfterRevoke"])
            rc, st, _ = _run_ewctl_json(["module-status", mid, "--json"], controller_factory=factory)
            self.assertFalse(st["approved"])
            self.assertFalse(st["enabled"])

            rc, out, _ = _run_ewctl_json(["uninstall-module", mid, "--json"], controller_factory=factory)
            self.assertEqual(rc, 0, out)
            self.assertTrue(out["uninstalled"])
            self.assertFalse((modules_dir / mid).exists())
            rc, lm, _ = _run_ewctl_json(["list-modules", "--json"], controller_factory=factory)
            self.assertEqual(lm["count"], 0)

    def test_install_rejects_bad_codesign_and_exclusive_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad_factory, _, _ = self._controller_factory(tmp, self._make_fake_runner(codesign_ok=False))
            mod_a = tmp / "mod_a"
            _run_ewctl_json(["new-module", "org.example.mod_a", "--dir", str(mod_a), "--json"], controller_factory=bad_factory)
            mf_a = json.loads((mod_a / "module.json").read_text(encoding="utf-8"))
            (mod_a / mf_a["entryDylib"]).parent.mkdir(parents=True, exist_ok=True)
            (mod_a / mf_a["entryDylib"]).write_bytes(b"UNSIGNED_DYLIB")
            rc, out, _ = _run_ewctl_json(["install-module", str(mod_a), "--json"], controller_factory=bad_factory)
            self.assertEqual(rc, 2, out)
            self.assertIn("codesign", out["error"].lower())

            ok_factory, _, modules_dir = self._controller_factory(tmp, self._make_fake_runner(codesign_ok=True))
            mod_excl = tmp / "mod_excl"
            mod_other = tmp / "mod_other"
            _run_ewctl_json(
                ["new-module", "org.example.excl", "--dir", str(mod_excl), "--conflict-policy", "exclusive_per_target", "--json"],
                controller_factory=ok_factory,
            )
            _run_ewctl_json(["build-module", str(mod_excl), "--json"], controller_factory=ok_factory)
            rc1, out1, _ = _run_ewctl_json(["install-module", str(mod_excl), "--json"], controller_factory=ok_factory)
            self.assertEqual(rc1, 0, out1)
            state_path = modules_dir / "org.example.excl" / "state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state.update(enabled=True, state="enabled")
            state_path.write_text(json.dumps(state), encoding="utf-8")

            _run_ewctl_json(
                ["new-module", "org.example.second", "--dir", str(mod_other), "--conflict-policy", "allow_coexist", "--json"],
                controller_factory=ok_factory,
            )
            _run_ewctl_json(["build-module", str(mod_other), "--json"], controller_factory=ok_factory)
            rc2, out2, _ = _run_ewctl_json(["install-module", str(mod_other), "--json"], controller_factory=ok_factory)
            self.assertEqual(rc2, 3, out2)
            self.assertEqual(out2["kind"], "conflict_error")
            self.assertEqual(out2["conflicts"][0]["code"], "exclusive_per_target")

    def test_builtin_module_manifests_validate_cleanly(self):
        from ew_framework.manifest import load_manifest_file

        for rel in (
            "Modules/DockZeroSlot/module.json",
            "Modules/WindowEnhancer/module.json",
            "SDK/examples/minimal_observer/module.json",
            "SDK/examples/swift_observer/module.json",
        ):
            p = REPO_ROOT / rel
            if p.is_file():
                mf = load_manifest_file(p)
                self.assertEqual(mf["schemaVersion"], 1)
                self.assertEqual(mf["abiVersion"], 1)
                self.assertEqual(mf["license"], "MPL-2.0")

    def test_builtin_dock_zero_slot_install_enable_list_and_toggle_linkage(self):
        from ew_framework.launchagent import DEFAULT_SERVICE_LABEL, LaunchAgentManager

        self.assertEqual(DEFAULT_SERVICE_LABEL, "com.macfoundry.dock-watch")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            (repo / "Modules" / "DockZeroSlot").mkdir(parents=True)
            (repo / "build" / "dock-zero-slot").mkdir(parents=True)
            (repo / "build" / "dock-space-observer").mkdir(parents=True)
            (repo / "build" / "frida-verification").mkdir(parents=True)
            (repo / "Modules" / "DockZeroSlot" / "module.json").write_text(
                (REPO_ROOT / "Modules" / "DockZeroSlot" / "module.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (repo / "Modules" / "DockZeroSlot" / "DockZeroSlotProbe.js").write_text("// sdk v1 probe\n", encoding="utf-8")
            (repo / "build" / "dock-zero-slot" / "libew_dock_zero_slot_arm64e.dylib").write_bytes(b"FAKE_DZS_ARM64E")
            observer = repo / "build/dock-space-observer/MacFoundry Observer.app/Contents/MacOS/space-observer"
            observer.parent.mkdir(parents=True)
            observer.write_bytes(b"OBS")
            (repo / "build" / "ew-preflight").write_bytes(b"PF")
            (repo / "build" / "frida-verification" / "DockHealthProbe").write_bytes(b"HP")
            fake_py = tmp / "py"
            fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_py.chmod(0o755)

            loaded = {"on": False}
            cfg = ServiceConfig(
                repo_root=repo,
                python_executable=fake_py,
                launch_agents_dir=tmp / "LA",
                log_dir=tmp / "Logs",
                state_dir=tmp / "State",
            ).resolved()
            self.assertEqual(cfg.label, "com.macfoundry.dock-watch")
            self.assertTrue(str(cfg.module_path).endswith("Modules/DockZeroSlot/DockZeroSlotProbe.js"))

            def fake_lc(args, timeout=10.0):
                if args[0] == "print":
                    if loaded["on"]:
                        return 0, "state = running\npid = 9001\n", ""
                    _, uid, label = args[1].split("/")
                    return 113, "", f'Could not find service "{label}" in domain for user gui: {uid}'
                if args[0] == "bootstrap":
                    loaded["on"] = True
                    cfg.state_dir.mkdir(parents=True, exist_ok=True)
                    cfg.status_path.write_text(json.dumps({
                        "watchedDockPid": 29441,
                        "loaded": True,
                        "writerIdentity": {"pid": 9001, "uid": 501, "executable": str(fake_py), "startTime": "100.000001"},
                        "hiddenBundles": ["com.example.Idle"],
                        "hideDebounceMs": 250,
                        "restartReadmissionCount": 1,
                        "observerRestartCount": 0,
                        "daemonRssKb": 12000,
                        "nativeStatus": {"state": "enabled", "activeHooks": 1, "faultCount": 0},
                        "nativeStatusPid": 29441, "nativeStatusAgeMs": 0, "nativeStatusError": None,
                        "nativeStatusObservedUTC": datetime.now(timezone.utc).isoformat(),
                        "counters": {"reconcileCycles": 1, "restartReadmissionCount": 1, "observerRestartCount": 0},
                    }), encoding="utf-8")
                    return 0, "", ""
                if args[0] == "bootout":
                    loaded["on"] = False
                    return 0, "", ""
                return 1, "", "err"

            mgr = LaunchAgentManager(
                cfg,
                launchctl_fn=fake_lc,
                plutil_fn=lambda p: (0, "OK", ""),
                pid_alive_fn=lambda pid: loaded["on"],
                preflight_fn=lambda: {"host": {"pid": 29441}},
                health_fn=lambda pid: {"pid": pid, "axTrusted": True, "axError": 0, "responsive": True},
                caches_fn=lambda: [],
                uid_fn=lambda: 501,
            )
            ctrl = EwctlController(
                cfg,
                manager=mgr,
                run_cmd_fn=self._make_fake_runner(codesign_ok=True),
                platform_name="darwin",
                machine_name="arm64",
                uid_fn=lambda: 501,
                modules_dir=tmp / "modules",
                observer_sessions=_FakeAppSessions(),
            )

            inst = ctrl.install(skip_build=True)
            self.assertTrue(inst["installed"])
            self.assertEqual(inst["builtinModule"]["id"], BUILTIN_DOCK_MODULE_ID)
            lm1 = ctrl.list_modules()
            self.assertEqual(lm1["count"], 1)
            self.assertFalse(lm1["modules"][0]["approved"])
            self.assertFalse(lm1["modules"][0]["enabled"])
            self.assertEqual(lm1["modules"][0]["runtimeState"], "disabled")

            en = ctrl.enable(wait_ready=1.0)
            self.assertTrue(en["enabled"])
            lm2 = ctrl.list_modules()
            m_dzs = lm2["modules"][0]
            self.assertEqual(m_dzs["id"], BUILTIN_DOCK_MODULE_ID)
            self.assertTrue(m_dzs["approved"])
            self.assertTrue(m_dzs["enabled"])
            self.assertEqual(m_dzs["runtimeState"], "enabled")
            self.assertEqual(m_dzs["runtimeDetails"]["watchedDockPid"], 29441)
            self.assertEqual(m_dzs["runtimeDetails"]["hiddenBundles"], ["com.example.Idle"])
            self.assertEqual(m_dzs["runtimeDetails"]["hideDebounceMs"], 250)
            self.assertEqual(m_dzs["runtimeDetails"]["restartReadmissionCount"], 1)
            st = ctrl.status()
            self.assertEqual(st["modules"]["activeIds"], [])
            self.assertEqual(st["daemon"]["writerIdentity"], {"pid": 9001, "uid": 501, "executable": str(fake_py), "startTime": "100.000001"})

            snapshot = json.loads(cfg.status_path.read_text())
            host = dict(targetBundleId="com.apple.dock", signingIdentifier="com.apple.dock", pid=29441,
                        uid=501, startTime="101.000002", executable="/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock",
                        cdhash="a" * 40)
            observer = dict(alive=True, connected=True, launchMethod="main_app_session", backend="accessibility",
                            axTrusted=True, pid=9002, startTime="102.000003", ownerAppPid=9003, ownerAppStart="99.000001",
                            brokerPid=9004, brokerStart="100.000003", sourceGeneration=1, censusCount=2,
                            censusGeneration=1, lastCensusUTC=snapshot["nativeStatusObservedUTC"])
            with patch("ew_framework.launchagent.process_identity", return_value=snapshot["writerIdentity"]), \
                    patch("ew_framework.ewctl.process_identity", return_value=host) as current:
                def check_receipts(expected, *, requested=True, state=None, **changes):
                    cfg.status_path.write_text(json.dumps(dict(snapshot, host=host, observer=observer) | changes))
                    listed = ctrl.list_modules()["modules"][0]
                    direct = ctrl.module_status(BUILTIN_DOCK_MODULE_ID)
                    for row, details in ((listed, listed["runtimeDetails"]), (direct, direct["runtimeState"])):
                        self.assertEqual(row["enabled"], requested)
                        self.assertEqual(row["instances"], expected)
                        self.assertEqual(details["instances"], expected)
                        self.assertEqual(details["ipcConnected"], bool(expected))
                        self.assertEqual(details["state"], state or ("active" if expected else "enabled"))
                    self.assertEqual(listed["runtimeState"], direct["runtimeState"]["state"])

                check_receipts([dict(bundleId="com.apple.dock", pid=29441, processStart="101.000002", approved=True,
                                     state="active", activeHooks=1, configVersion=None, lastError=None)])
                stale = ctrl.registry.module_status(BUILTIN_DOCK_MODULE_ID)
                stale["instances"] = ctrl.list_modules()["modules"][0]["instances"]
                stale["runtimeState"].update(instances=stale["instances"], ipcConnected=True, state="active")
                with patch.object(mgr, "status", side_effect=OSError("unavailable")), \
                        patch.object(ctrl.registry, "list_modules", return_value=[stale]), \
                        patch.object(ctrl.registry, "module_status", return_value=dict(stale)):
                    check_receipts([])
                denied = mgr.status()
                denied["admission"]["env_opt_in"] = False
                with patch.object(mgr, "status", return_value=denied), \
                        patch.object(ctrl.registry, "list_modules", return_value=[stale]), \
                        patch.object(ctrl.registry, "module_status", return_value=dict(stale)):
                    check_receipts([])
                for legacy in ("active", None):
                    row = dict(stale, runtimeState=legacy)
                    with self.subTest(legacy=legacy), patch.object(ctrl.registry, "list_modules", return_value=[row]), \
                            patch.object(ctrl.registry, "module_status", return_value=dict(row)):
                        check_receipts([], state="disabled", host=None)

                old = stale["runtimeState"]
                for changes, state in ((dict(approved=False), "enabled"),
                                       (dict(approvedTargets=["com.example.Other"]), "enabled"),
                                       (dict(enabled=False), "disabled"),
                                       (dict(enabled=False, runtimeState=dict(old, unloadPending=True)), "disable_requested")):
                    row = dict(stale, **changes)
                    with self.subTest(gate=changes), patch.object(ctrl.registry, "list_modules", return_value=[row]), \
                            patch.object(ctrl.registry, "module_status", return_value=dict(row)):
                        check_receipts([], requested=row["enabled"], state=state)
                current.return_value = dict(host, startTime="105.000002")
                check_receipts([])
                current.return_value = host
                for changes in (dict(host=None), dict(host=dict(host, startTime="")), dict(host=dict(host, pid=9001)),
                                dict(host=dict(host, targetBundleId="com.example.Other")), dict(nativeStatusPid=9003),
                                dict(nativeStatusObservedUTC="2000-01-01T00:00:00Z"), dict(nativeStatusError="failed"),
                                dict(nativeStatus=dict(snapshot["nativeStatus"], faultCount=1)), dict(lastError="failed"),
                                dict(observer=dict(observer, lastCensusUTC="2000-01-01T00:00:00Z")),
                                dict(observer=dict(observer, connected=False)), dict(observer=dict(observer, lastError="failed"))):
                    with self.subTest(changes=changes):
                        check_receipts([], **changes)
            cfg.status_path.write_text(json.dumps(snapshot))

            # A stopped publisher must not keep a cached nativeStatusAgeMs=0 active forever.
            original_status = cfg.status_path.read_text()
            snapshot = json.loads(original_status)
            now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
            cases = (
                ("2026-12-14T11:59:59Z", 1000, True),
                ("2026-12-14T11:59:55Z", 5000, True),
                ("2026-12-14T11:59:54Z", 6000, False),
                ("2026-12-14T11:50:00Z", 600000, False),
                ("2026-12-14T12:00:01Z", None, False),
                ("2026-12-14T12:00:00", None, False),
                ("invalid", None, False),
                (None, None, False),
            )
            with patch("ew_framework.launchagent.datetime") as clock:
                clock.now.return_value = now
                clock.fromisoformat.side_effect = datetime.fromisoformat
                for observed, age, active in cases:
                    with self.subTest(observed=observed):
                        snapshot["nativeStatusObservedUTC"] = observed
                        cfg.status_path.write_text(json.dumps(snapshot))
                        status = ctrl.status()
                        self.assertEqual(status["daemon"]["nativeStatusAgeMs"], age)
                        module = status["modules"]["dockZeroSlot"]
                        self.assertNotEqual(module["runtimeState"], "active")
                        self.assertEqual(module["runtimeDetails"]["activeHooks"], int(active))
            cfg.status_path.write_text(original_status)

            store = AdmissionStore(cfg.store_path)
            other = "com.example.Other"
            for mid in (cfg.module_id, cfg.dylib_module_id, BUILTIN_DOCK_MODULE_ID):
                store.approve_module(mid, other, code_sha256="a" * 64)
            store.approve_module("org.example.unrelated", cfg.target_bundle_id, code_sha256="b" * 64)
            before = store.load_raw()
            policy = cfg.policy_path.read_bytes()
            observer_calls = list(ctrl.observer_sessions.calls)

            def check_scope(revoke):
                after = store.load_raw()
                for key in ("env_opt_in", "env_note", "env_updated_at"):
                    self.assertEqual(after[key], before[key])
                self.assertEqual(cfg.policy_path.read_bytes(), policy)
                self.assertTrue(loaded["on"])
                self.assertEqual(ctrl.observer_sessions.calls, observer_calls)
                for key, entry in before["approvals"].items():
                    if entry["target_bundle_id"] == other or entry["module_id"] == "org.example.unrelated":
                        self.assertEqual(after["approvals"][key], entry)
                    elif entry["module_id"] == BUILTIN_DOCK_MODULE_ID and not revoke:
                        self.assertEqual(after["approvals"][key], entry)
                    else:
                        self.assertEqual(after["approvals"][key]["status"], "revoked")

            with self.assertRaises(ValidationError):
                ctrl.revoke_module(BUILTIN_DOCK_MODULE_ID, target_bundle_id=other)
            self.assertEqual(store.load_raw(), before)
            for _ in range(2):
                t_off = ctrl.toggle_module(BUILTIN_DOCK_MODULE_ID, enabled=False)
                self.assertEqual(t_off["exitCode"], 0)
                self.assertFalse(t_off["enabled"])
                self.assertFalse(t_off["serviceStopped"])
                self.assertEqual(t_off["state"], "disable_requested")
                check_scope(revoke=False)

            # Neither a still-active report nor an old negative snapshot is an unload receipt.
            service = mgr.status()
            for active in (True, False):
                service["daemon"].update(loaded=active, windowStreamReady=active,
                                         nativeStatusAgeMs=0 if active else 60000,
                                         nativeStatus={"state": "enabled" if active else "disabled", "activeHooks": int(active)})
                with self.subTest(active=active), patch.object(mgr, "status", return_value=service):
                    item = ctrl.list_modules()["modules"][0]
                    self.assertFalse(item["enabled"])
                    self.assertEqual(item["runtimeState"], "disable_requested")
                    details = ctrl.module_status(BUILTIN_DOCK_MODULE_ID)["runtimeState"]
                    self.assertTrue(details["unloadPending"])
                    self.assertEqual(item["instances"], [])
                    self.assertEqual(details["instances"], [])
                    self.assertEqual(details["activeHooks"], int(active))
                    status = ctrl.status()
                    self.assertFalse(status["admission"]["probeAllowed"])
                    self.assertFalse(status["admission"]["dylibAllowed"])
                    self.assertEqual(status["modules"]["activeIds"], [])
                    self.assertEqual(status["modules"]["dockZeroSlot"]["runtimeState"], "disable_requested")

            t_on = ctrl.toggle_module(BUILTIN_DOCK_MODULE_ID, enabled=True)
            self.assertEqual(t_on["exitCode"], 0)
            self.assertTrue(loaded["on"])
            self.assertEqual(ctrl.list_modules()["modules"][0]["runtimeState"], "enabled")

            before = store.load_raw()
            observer_calls = list(ctrl.observer_sessions.calls)
            for target in (cfg.target_bundle_id, None):
                revoked = ctrl.revoke_module(BUILTIN_DOCK_MODULE_ID, target_bundle_id=target)
                self.assertEqual(revoked["exitCode"], 0)
                self.assertFalse(revoked["serviceStopped"])
                self.assertTrue(revoked["unloadPending"])
                check_scope(revoke=True)
                module = ctrl.module_status(BUILTIN_DOCK_MODULE_ID)
                self.assertFalse(module["enabled"])
                self.assertFalse(module["approved"])
                self.assertEqual(module["runtimeState"]["state"], "disable_requested")
            with self.assertRaises(ValidationError):
                ctrl.toggle_module(BUILTIN_DOCK_MODULE_ID, enabled=True)

            self.assertTrue(ctrl.disable(wait_stop=1.0)["disabled"])
            self.assertFalse(store.status()["env_opt_in"])
            self.assertFalse(loaded["on"])
            self.assertEqual(ctrl.list_modules()["modules"][0]["runtimeState"], "disable_requested")

    def test_dock_off_and_revoke_fail_without_global_fallback(self):
        for args in (["toggle-module", BUILTIN_DOCK_MODULE_ID, "--off"], ["revoke", BUILTIN_DOCK_MODULE_ID]):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as td:
                factory, path, modules = self._controller_factory(Path(td), self._make_fake_runner())
                ctrl = factory(None)
                store = AdmissionStore(path)
                store.env_enable(note="owner")
                for mid in (ctrl.cfg.module_id, ctrl.cfg.dylib_module_id, BUILTIN_DOCK_MODULE_ID):
                    store.approve_module(mid, ctrl.cfg.target_bundle_id, code_sha256="a" * 64)
                directory = modules / BUILTIN_DOCK_MODULE_ID
                directory.mkdir(parents=True)
                state = dict(default_module_state(BUILTIN_DOCK_MODULE_ID), enabled=True, state="active")
                state_path = directory / "state.json"
                state_path.write_text(json.dumps(state))
                original = store.load_raw()
                with patch.object(AdmissionStore, "_save_atomic", side_effect=PermissionError("admission read-only")), \
                     patch.object(ctrl.mgr, "stop", side_effect=AssertionError("global stop")):
                    rc, out, _ = _run_ewctl_json(args + ["--json"], controller_factory=lambda _: ctrl)
                self.assertNotEqual(rc, 0)
                self.assertIn("admission read-only", out["error"])
                self.assertEqual(store.load_raw(), original)
                self.assertEqual(json.loads(state_path.read_text()), state)

                state_path.write_text("not JSON")
                rc, out, _ = _run_ewctl_json(args + ["--json"], controller_factory=lambda _: ctrl)
                self.assertEqual(rc, 4, out)
                self.assertTrue(store.status()["env_opt_in"])
                for mid in (ctrl.cfg.module_id, ctrl.cfg.dylib_module_id):
                    self.assertEqual(store.evaluate(mid, ctrl.cfg.target_bundle_id, code_sha256="a" * 64).code,
                                     "module_revoked")


class DockTerminalPersistenceTests(unittest.TestCase):
    mid = BUILTIN_DOCK_MODULE_ID
    now = "2026-12-14T12:00:01Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.directory = root / "modules" / self.mid
        self.directory.mkdir(parents=True)
        self.path = self.directory / "state.json"
        self.cfg = cfg = ServiceConfig(
            repo_root=root, modules_dir=root / "modules", state_dir=root / "state",
            launch_agents_dir=root / "LA", log_dir=root / "logs",
            module_path=self.directory / "DockZeroSlotProbe.js",
            dylib_path=self.directory / "libew_dock_zero_slot_arm64e.dylib",
        ).resolved()
        (self.directory / "module.json").write_bytes((REPO_ROOT / "Modules/DockZeroSlot/module.json").read_bytes())
        cfg.module_path.write_bytes(b"offline probe")
        cfg.dylib_path.write_bytes(b"offline module")
        clock = patch("ew_framework.ewctl.datetime", wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.now.return_value = datetime(2026, 12, 14, 12, 0, 2, tzinfo=timezone.utc)
        stamp = patch("ew_framework.admission.utc_now", return_value=self.now)
        stamp.start()
        self.addCleanup(stamp.stop)
        self.store = AdmissionStore(cfg.store_path)
        self.store.env_enable()
        probe, dylib, _ = [self.store.approve_module(mid, cfg.target_bundle_id, module_path=path,
                                                     module_kind="dock_zero_slot")["code_sha256"]
                           for mid, path in ((cfg.module_id, cfg.module_path), (cfg.dylib_module_id, cfg.dylib_path),
                                             (self.mid, cfg.dylib_path))]
        self.active = dict(default_module_state(self.mid, dylib, probe), enabled=True, state="active",
                           activeHooks=1, configVersion=7)
        save_module_state(self.path, self.active)
        # Feed only the native reply through a fake handle. Use the real backend
        # result serializer and daemon JSON/JSONL writers, never its loader.
        handle = _make_fake_handle()
        data = dict(protocolVersion=1, restoredCount=1, prunedDead=0, stashedRemaining=0, tileCountAfter=5,
                    barrierOk=True, hideOps=1, restoreOps=1, dropOps=0)
        exports = handle["script"].exports_sync
        exports.uninstall = Mock(return_value=dict(
            protocolVersion=1, uninstalled=True, hooksDetached=True,
            moduleUninstall=dict(returnCode=0, raw=json.dumps(data), data=data), dlcloseAttempted=True,
            dlcloseReturn=0, dlcloseError=None, stillResidentAfterDlclose=False, postDlcloseNoloadHandle=None))
        exports.status = Mock(side_effect=RuntimeError("offline script is unloaded"))
        exports.sdk_status = Mock(return_value=dict(returnCode=0, nativePid=719, runtimePid=719,
                                                    data=dict(state="enabled", activeHooks=1, faultCount=0)))
        host = HostIdentity(cfg.target_bundle_id, 719, 501, "100.000001", "a" * 40, "/fixture/Dock", cfg.target_bundle_id)
        spec = ProbeSpec(cfg.module_id, DOCK_ZERO_SLOT, cfg.module_path, cfg.target_bundle_id,
                         dylib_module_id=cfg.dylib_module_id, dylib_path=cfg.dylib_path)
        writer = dict(pid=9001, uid=501, startTime="90.000001", executable="/fixture/watch")
        with patch("ew_framework.daemon.process_identity", return_value=writer):
            self.daemon = ReconcileDaemon(self.store, spec, None, object.__new__(FridaPersistentBackend),
                                          status_path=cfg.status_path, events_path=cfg.events_path)
        loaded_at = "2026-12-14T12:00:00Z"
        self.daemon.active = ActiveSession(host, cfg.module_id, DOCK_ZERO_SLOT, probe, dylib, loaded_at,
                                           {"loaded": True, "nativePid": host.pid}, handle)
        self.daemon.last_host = host
        self.daemon.last_decision = self.store.evaluate(cfg.module_id, cfg.target_bundle_id, module_path=cfg.module_path).to_dict()
        self.daemon.counters.update(reconcileCycles=10, loadAttempts=1, loadSuccesses=1)
        self.daemon.last_action = "loaded"
        with patch("ew_framework.daemon.utc_now", return_value=loaded_at):
            self.daemon._record_event("loaded", host, "allowed", {"codeSha256": probe, "dylibSha256": dylib,
                                                                "receipt": self.daemon.active.receipt})
            self.daemon._write_status()
        self.before = json.loads(cfg.status_path.read_text())
        self.prefix = cfg.events_path.read_text()
        self.stop = dict(stopped=True, exitCode=0, processExited=True,
                         bootoutCalled=True, bootoutExitCode=0, fridaCacheLeftovers=[])
        mgr = Mock()
        mgr.stop.return_value = self.stop
        mgr.status.return_value = {"launchctl": {"loaded": True}, "daemon": {"loaded": False},
                                   "policy": {"corrupt": False}, "admission": {"env_opt_in": True, "corrupt": False}}
        self.ctrl = EwctlController(cfg, manager=mgr, uid_fn=lambda: 501, observer_sessions=_FakeAppSessions())

    def complete_at(self, stamp):
        with patch("ew_framework.daemon.utc_now", return_value=stamp):
            self.daemon.reconcile_once()
        self.after = json.loads(self.cfg.status_path.read_text())
        self.event = json.loads(self.cfg.events_path.read_text().splitlines()[-1])

    def request(self, revoke=False, *, complete=True):
        result = self.ctrl.revoke_module(self.mid) if revoke else self.ctrl.toggle_module(self.mid, False)
        self.assertTrue(result["unloadPending"])
        self.assertFalse(result["serviceStopped"])
        state = json.loads(self.path.read_text())
        self.assertEqual((state["state"], state["activeHooks"]), ("disable_requested", 1))
        if revoke:
            self.assertFalse(result["disabledAfterRevoke"])
            self.assertEqual(result["revokedCount"], 1)
        self.pending = self.path.read_bytes()
        if complete:
            self.complete_at("2026-12-14T12:00:02Z")

    def publish(self, *events, status=None):
        self.cfg.events_path.write_text(self.prefix + "".join(json.dumps(e) + "\n" for e in events))
        self.cfg.status_path.write_text(json.dumps(self.after if status is None else status))

    def assert_disabled(self):
        state = json.loads(self.path.read_text())
        self.assertEqual((state["enabled"], state["state"], state["activeHooks"]), (False, "disabled", 0))
        self.assertFalse(state.get("unloadPending"))
        self.assertNotIn("unloadRequest", state)
        self.assertEqual(state["configVersion"], 7)

    def test_toggle_consumes_only_appended_terminal_result_once_and_isolates_other_modules(self):
        other = "org.example.other"
        folder = self.directory.parent / other
        folder.mkdir()
        (folder / "module.json").write_text(json.dumps(_sample_manifest(other, entry_dylib="other.dylib")))
        (folder / "other.dylib").write_bytes(b"other")
        path = folder / "state.json"
        save_module_state(path, dict(default_module_state(other), state="disable_requested", unloadPending=True))
        untouched = path.read_bytes()
        self.request()
        self.ctrl.toggle_module(self.mid, False)
        self.assertEqual(self.path.read_bytes(), self.pending)
        self.publish()
        self.assertEqual(self.ctrl.status()["modules"]["dockZeroSlot"]["runtimeState"], "disable_requested")
        self.assertEqual(self.path.read_bytes(), self.pending)
        self.publish(dict(self.event, moduleId=other), self.event)
        item = next(m for m in self.ctrl.list_modules()["modules"] if m["id"] == self.mid)
        self.assertEqual(item["runtimeState"], "disabled")
        self.assertTrue(item["approved"])
        self.assert_disabled()
        self.assertEqual(path.read_bytes(), untouched)
        inode = self.path.stat().st_ino
        self.ctrl.mgr.status.return_value["daemon"].update(
            loaded=True, windowStreamReady=True, watchedDockPid=719, nativeStatusPid=719,
            nativeStatusAgeMs=0, nativeStatus={"state": "enabled", "activeHooks": 1})
        self.assertEqual(self.ctrl.module_status(self.mid)["runtimeState"]["state"], "disabled")
        self.assertEqual(self.ctrl.status()["modules"]["activeIds"], [])
        self.assertEqual(self.path.stat().st_ino, inode)
        self.assertTrue(self.store.status()["env_opt_in"])
        self.ctrl.mgr.stop.assert_not_called()
        self.assertEqual(self.ctrl.observer_sessions.calls, [])

    def test_revoke_module_status_commits_later_denied_cycle_without_reapproval(self):
        self.request(revoke=True)
        self.clock.now.return_value = datetime(2026, 12, 14, 12, 1, 12, tzinfo=timezone.utc)
        with patch("ew_framework.daemon.utc_now", return_value="2026-12-14T12:01:12Z"):
            self.daemon.reconcile_once()
        module = self.ctrl.module_status(self.mid)
        self.assertFalse(module["approved"])
        self.assertEqual(module["runtimeState"]["state"], "disabled")
        self.assert_disabled()

    def test_same_second_unload_during_first_revocation_is_not_lost(self):
        revoke = AdmissionStore.revoke_module

        def complete_during_revoke(store, mid, **kwargs):
            result = revoke(store, mid, **kwargs)
            if mid == self.cfg.module_id:
                self.complete_at(self.now)
            return result

        with patch.object(AdmissionStore, "revoke_module", complete_during_revoke):
            self.request(revoke=True, complete=False)
        self.assertEqual(self.ctrl.status()["modules"]["dockZeroSlot"]["runtimeState"], "disabled")
        self.assert_disabled()
        self.ctrl.list_modules()
        self.assert_disabled()

    def test_same_second_old_event_replayed_after_new_request_is_not_a_receipt(self):
        self.request(complete=False)
        self.complete_at(self.now)
        self.prefix = self.cfg.events_path.read_text()
        # The old active snapshot and exact earlier result are both replayed.
        for mid, path in ((self.cfg.module_id, self.cfg.module_path), (self.cfg.dylib_module_id, self.cfg.dylib_path)):
            self.store.approve_module(mid, self.cfg.target_bundle_id, module_path=path, module_kind=DOCK_ZERO_SLOT)
        save_module_state(self.path, self.active)
        self.cfg.status_path.write_text(json.dumps(self.before))
        self.request(complete=False)
        self.publish(self.event)
        self.assertTrue(self.ctrl.module_status(self.mid)["runtimeState"]["unloadPending"])
        self.assertEqual(self.path.read_bytes(), self.pending)

    def test_brief_status_consumes_before_revision_without_enumerating_modules(self):
        self.request()
        self.publish(self.event)
        brief = self.ctrl.status(include_modules=False)
        self.assertNotIn("modules", brief)
        self.assert_disabled()
        self.assertEqual(brief["modulesRevision"], self.ctrl.status()["modulesRevision"])

    def test_same_pid_new_start_missing_identity_replay_and_expired_snapshot_stay_pending(self):
        self.request()
        other_host = dict(self.event["host"], startTime="101.000001")
        other_writer = dict(self.after["writerIdentity"], startTime="91.000001")
        for label, event, status in (
            ("reused Dock PID", dict(self.event, host=other_host), self.after),
            ("new Dock", self.event, dict(self.after, host=other_host)),
            ("new writer", self.event, dict(self.after, writerIdentity=other_writer)),
            ("missing start", dict(self.event, host={"pid": 719}), self.after),
            ("wrong target", dict(self.event, target="com.example.Other"), self.after),
            ("wrong reason", dict(self.event, decisionCode=None), self.after),
            ("old cycle", dict(self.event, cycle=10), self.after),
            ("future cycle", dict(self.event, cycle=12), self.after),
            ("predates revoke", dict(self.event, timestampUTC="2026-12-14T12:00:00Z"), self.after),
            ("future", dict(self.event, timestampUTC="2026-12-14T12:00:03Z"), self.after),
            ("invalid", dict(self.event, timestampUTC=None), self.after),
            ("still live", self.event, self.before),
            ("missing counter", self.event, dict(self.after, counters={})),
        ):
            with self.subTest(label=label):
                self.publish(event, status=status)
                self.assertTrue(self.ctrl.module_status(self.mid)["runtimeState"]["unloadPending"])
                self.assertEqual(self.path.read_bytes(), self.pending)
        self.publish(self.event, self.event)
        self.ctrl.status()
        self.assertEqual(self.path.read_bytes(), self.pending)
        self.clock.now.return_value = datetime(2026, 12, 14, 12, 0, 8, tzinfo=timezone.utc)
        self.publish(self.event)
        self.assertEqual(self.ctrl.list_modules()["modules"][0]["runtimeState"], "disable_requested")
        self.assertEqual(self.path.read_bytes(), self.pending)

    def test_refuses_incomplete_ambiguous_or_failed_native_results(self):
        self.request()
        for field, value in (("errors", ["failed"]), ("wasAlreadyDetached", True), ("sessionDetached", 1),
                             ("postUnloadRPCRejected", False), ("observerStopped", False), ("dlcloseReturn", False),
                             ("stillResidentAfterDlclose", True), ("uninstallResult", None),
                             ("uninstallResult.hooksDetached", False), ("uninstallResult.dlcloseReturn", 1),
                             ("uninstallResult.moduleUninstall.returnCode", -5),
                             ("uninstallResult.moduleUninstall.data.barrierOk", None),
                             ("uninstallResult.moduleUninstall.data.stashedRemaining", 1),
                             ("uninstallResult.moduleUninstall.raw", "{}"), ("restoredCount", 2)):
            with self.subTest(field=field):
                event = json.loads(json.dumps(self.event))
                part = event["details"]
                *parents, key = field.split(".")
                for parent in parents:
                    part = part[parent]
                if value is None:
                    del part[key]
                else:
                    part[key] = value
                self.publish(event)
                self.assertEqual(self.ctrl.status()["modules"]["dockZeroSlot"]["runtimeState"], "disable_requested")
                self.assertEqual(self.path.read_bytes(), self.pending)
        self.publish(self.event)
        self.cfg.events_path.write_text(self.prefix + "{broken\n")
        self.ctrl.list_modules()
        self.assertEqual(self.path.read_bytes(), self.pending)

    def test_confirmation_write_failure_leaves_retryable_record(self):
        self.request()
        self.publish(self.event)
        with patch("ew_framework.ewctl.save_module_state", side_effect=PermissionError("read-only")):
            rc, out, _ = _run_ewctl_json(["module-status", self.mid, "--json"], controller_factory=lambda _: self.ctrl)
            self.assertNotEqual(rc, 0)
            self.assertIn("read-only", out["error"])
        self.assertEqual(self.path.read_bytes(), self.pending)
        self.ctrl.status()
        self.assert_disabled()

    def test_missing_request_evidence_cannot_be_reconstructed_or_erased_by_uninstall(self):
        self.cfg.status_path.write_text(json.dumps(dict(self.before, activeSession=None)))
        self.request()
        self.publish(self.event)
        self.assertIn("missing", self.ctrl.module_status(self.mid)["runtimeState"]["reason"])
        with self.assertRaises(ValidationError):
            self.ctrl.uninstall_module(self.mid)
        self.assertEqual(self.path.read_bytes(), self.pending)

    def test_old_consumer_cannot_overwrite_new_intent_or_reapproved_gate(self):
        self.request()
        self.publish(self.event)
        real = self.ctrl._dock_unload_confirmed

        def concurrent_enable(state):
            verified = real(state)
            save_module_state(self.path, self.active)
            return verified

        with patch.object(self.ctrl, "_dock_unload_confirmed", side_effect=concurrent_enable):
            self.assertTrue(self.ctrl.module_status(self.mid)["enabled"])
        self.assertEqual(json.loads(self.path.read_text())["state"], "active")
        self.path.write_bytes(self.pending)
        self.store.approve_module(self.cfg.module_id, self.cfg.target_bundle_id, module_path=self.cfg.module_path)
        self.ctrl.status()
        self.assertEqual(self.path.read_bytes(), self.pending)

    def test_reapproval_between_verification_and_commit_keeps_pending(self):
        self.request(revoke=True)
        real = self.ctrl._dock_unload_confirmed

        def concurrent_approval(state):
            verified = real(state)
            self.assertTrue(verified)
            self.store.approve_module(self.cfg.module_id, self.cfg.target_bundle_id, module_path=self.cfg.module_path)
            return verified

        with patch.object(self.ctrl, "_dock_unload_confirmed", side_effect=concurrent_approval):
            self.assertTrue(self.ctrl.module_status(self.mid)["runtimeState"]["unloadPending"])
        self.assertEqual(self.path.read_bytes(), self.pending)
        self.assertTrue(self.store.evaluate(self.cfg.module_id, self.cfg.target_bundle_id, module_path=self.cfg.module_path).allowed)

    def test_partial_revoke_preserves_unconfirmed_state_and_hooks(self):
        revoke = AdmissionStore.revoke_module

        def partial(store, mid, **kwargs):
            if mid == self.cfg.dylib_module_id:
                raise PermissionError("second binding denied")
            return revoke(store, mid, **kwargs)

        with patch.object(AdmissionStore, "revoke_module", partial):
            with self.assertRaisesRegex(RuntimeError, "second binding denied"):
                self.ctrl.revoke_module(self.mid)
        self.complete_at(self.now)
        self.assertTrue(self.ctrl.module_status(self.mid)["runtimeState"]["unloadPending"])
        self.assertEqual(json.loads(self.path.read_text())["activeHooks"], 1)

    def test_global_disable_requires_every_step_but_cannot_confirm_module_unload(self):
        self.request(complete=False)
        for target, name, outcome in (
            (AdmissionStore, "env_disable", PermissionError("gate denied")),
            (AdmissionStore, "env_disable", {"env_opt_in": False, "corrupt": True}),
            (self.ctrl.mgr, "stop", OSError("service stop failed")),
            (self.ctrl.mgr, "stop", dict(self.stop, stopped=False)),
            (self.ctrl.mgr, "stop", dict(self.stop, exitCode=1)),
            (self.ctrl.mgr, "stop", dict(self.stop, processExited=False)),
            (self.ctrl.mgr, "stop", dict(self.stop, bootoutExitCode=1)),
            (self.ctrl.mgr, "stop", {"stopped": True}),
            (self.ctrl.observer_sessions, "stop", {"stopped": 1}),
            (self.ctrl.observer_sessions, "stop", {"stopped": False}),
            (self.ctrl.observer_sessions, "stop", OSError("observer stop failed")),
        ):
            behavior = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
            with self.subTest(outcome=outcome), patch.object(target, name, **behavior):
                rc, out, _ = _run_ewctl_json(["disable", "--json"], controller_factory=lambda _: self.ctrl)
                self.assertNotEqual(rc, 0)
                self.assertFalse(out["disabled"])
                self.assertNotIn("disabledAtUTC", out)
                self.assertEqual(self.path.read_bytes(), self.pending)
        result = self.ctrl.disable()
        self.assertTrue(result["disabled"], result)
        self.assertEqual(result["exitCode"], 0)
        self.assertTrue(result["unloadPending"])
        self.assertEqual(self.path.read_bytes(), self.pending)

    def test_global_stop_with_active_hooks_records_only_pending_or_reports_write_failure(self):
        original = self.path.read_bytes()
        with patch("ew_framework.ewctl.save_module_state", side_effect=PermissionError("read-only")):
            failed = self.ctrl.disable()
            self.assertFalse(failed["disabled"])
            self.assertIn("read-only", failed["error"])
            self.assertEqual(self.path.read_bytes(), original)
        result = self.ctrl.disable()
        self.assertTrue(result["disabled"], result)
        self.assertEqual(result["exitCode"], 0)
        state = json.loads(self.path.read_text())
        self.assertEqual((state["state"], state["unloadPending"], state["activeHooks"]), ("disable_requested", True, 1))

    def test_stale_global_stop_cannot_clobber_new_enable(self):
        self.request(complete=False)

        def stop(**kwargs):
            save_module_state(self.path, self.active)
            return self.stop

        self.ctrl.mgr.stop.side_effect = stop
        self.assertFalse(self.ctrl.disable()["disabled"])
        self.assertTrue(json.loads(self.path.read_text())["enabled"])

    def test_rollback_and_uninstall_propagate_nested_stop_failure(self):
        self.request(complete=False)
        self.store.env_disable()
        failed = dict(self.stop, exitCode=1, fridaCacheLeftovers=["leftover"])
        self.ctrl.mgr.rollback.return_value = dict(rolledBack=True, envOptInAfter=False, daemonExited=True,
            plistRemoved=True, exitCode=0, steps=[dict(step="stop_daemon", ok=True, result=failed)])
        self.ctrl.mgr.uninstall.return_value = dict(uninstalled=True, exitCode=0, plistRemoved=True, stop=failed)
        for method, flag in ((self.ctrl.rollback, "rolledBack"), (self.ctrl.uninstall, "uninstalled")):
            with self.subTest(flag=flag):
                result = method()
                self.assertFalse(result[flag])
                self.assertNotEqual(result["exitCode"], 0)
                self.assertEqual(self.path.read_bytes(), self.pending)
        self.ctrl.mgr.rollback.return_value = dict(rolledBack=True, envOptInAfter=False, daemonExited=True,
            plistRemoved=True, exitCode=0, steps=[dict(step="stop_daemon", ok=True, result=self.stop)])
        self.ctrl.mgr.uninstall.return_value = dict(uninstalled=True, exitCode=0, plistRemoved=True, stop=self.stop)
        for method, flag in ((self.ctrl.rollback, "rolledBack"), (self.ctrl.uninstall, "uninstalled")):
            with self.subTest(success=flag):
                result = method()
                self.assertTrue(result[flag], result)
                self.assertTrue(result["unloadPending"])
                self.assertEqual(self.path.read_bytes(), self.pending)


@unittest.skipUnless(sys.platform == "darwin", "Real arm64e clang/codesign toolchain verification runs on macOS")
class MacRealModuleToolchainTests(unittest.TestCase):
    def test_real_c_objc_swift_scaffold_build_sign_install_approve_uninstall(self):
        cli_bin = str(REPO_ROOT / "Scripts" / "macfoundry")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store = tmp / "admission.json"
            mods = tmp / "modules"
            common = ["--store", str(store), "--modules-dir", str(mods), "--json"]

            def _cli(*args):
                proc = subprocess.run([cli_bin, *args, *common], capture_output=True, text=True, timeout=120)
                payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
                return proc.returncode, payload, proc.stderr

            for lang in ("c", "objc", "swift"):
                mid = f"org.macfoundry.test.live_{lang}"
                mdir = tmp / f"src_{lang}"
                rc, out, err = _cli("new-module", mid, "--dir", str(mdir), "--lang", lang, "--target", "com.apple.TextEdit")
                self.assertEqual(rc, 0, (out, err))

                rc, out, err = _cli("build-module", str(mdir))
                self.assertEqual(rc, 0, (out, err))
                self.assertTrue(out["built"])
                self.assertTrue(out["codesignVerified"])
                self.assertTrue(out["zeroObjCClassSections"])
                self.assertIn("arm64e", out["fileInfo"] or "")
                sha = out["dylibSha256"]

                rc, out, err = _cli("install-module", str(mdir))
                self.assertEqual(rc, 0, (out, err))
                self.assertFalse(out["approved"])
                self.assertFalse(out["enabled"])

                rc, out, err = _cli("approve", mid)
                self.assertEqual(rc, 0, (out, err))
                self.assertEqual(out["dylibSha256"], sha)

                rc, out, err = _cli("toggle-module", mid, "--on")
                self.assertEqual(rc, 0, (out, err))
                self.assertTrue(out["enabled"])

                rc, out, err = _cli("module-config", mid, "--set-json", '{"pollIntervalMs": 333}')
                self.assertEqual(rc, 0, (out, err))
                self.assertEqual(out["config"]["pollIntervalMs"], 333)

                rc, out, err = _cli("module-status", mid)
                self.assertEqual(rc, 0, (out, err))
                self.assertTrue(out["approved"])
                self.assertTrue(out["enabled"])

                rc, out, err = _cli("revoke", mid)
                self.assertEqual(rc, 0, (out, err))
                self.assertEqual(out["revokedCount"], 1)

                rc, out, err = _cli("uninstall-module", mid)
                self.assertEqual(rc, 0, (out, err))
                self.assertTrue(out["uninstalled"])


if __name__ == "__main__":
    unittest.main()
