"""Installed module registry with fail-closed conflict checks, codesign verification, and IPC.

Default install directory: ~/.local/share/ExtensionWorkbench/modules/<module_id>/
(overridable via EW_MODULES_DIR environment variable or explicit modules_dir argument).

Security invariants:
- Every install validates module.json v1, checks conflictPolicy against installed modules
  except other IDs explicitly disabled and unloaded, verifies strict macOS codesign (when
  on darwin or enabled), and installs in fail-closed unapproved/disabled state.
- Enabling a module requires an active Gate 2 approval in AdmissionStore matching the live
  on-disk dylib SHA-256.
- Revoking or uninstalling immediately disables the module and revokes its approvals.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from .admission import (
    AdmissionStore,
    ValidationError,
    sha256_file,
    validate_bundle_id,
    validate_module_id,
    validate_sha256,
)
from .ipc import (
    IPCCorruptionError,
    STATE_SCHEMA_VERSION,
    ModuleIPCClient,
    atomic_write_json,
    default_ipc_socket_path,
    default_module_state,
    load_module_state,
    read_json_file,
    save_module_state,
    utc_now,
)
from .manifest import (
    ManifestConflictError,
    ManifestValidationError,
    assert_no_manifest_conflicts,
    load_manifest_file,
    validate_config,
    validate_manifest,
)
from .manual_sdk import supported_targets
from .target_staging import stage_verified_binary

PRIMARY_MODULES_ENV = "MF_MODULES_DIR"
DEFAULT_MODULES_ENV = "EW_MODULES_DIR"
DEFAULT_MODULES_DIR = Path.home() / ".local" / "share" / "MacFoundry" / "modules"
DEFAULT_INSTALLED_MODULE_KIND = "native_dylib_probe"
RESIDENT_DAEMON_STATUS_MAX_AGE_SECONDS = 30.0


def _pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _resident_daemon_live(resident):
    if not isinstance(resident, dict):
        return False
    pid = resident.get("pid")
    if not _pid_alive(pid):
        return False
    writer = resident.get("writerIdentity")
    if isinstance(writer, dict) and writer.get("pid") is not None and writer.get("pid") != pid:
        return False
    updated = resident.get("updatedAtUTC")
    if not isinstance(updated, str) or not updated:
        return False
    try:
        at = datetime.fromisoformat(updated.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        return False
    age = (datetime.now(timezone.utc) - at).total_seconds()
    return 0.0 <= age <= RESIDENT_DAEMON_STATUS_MAX_AGE_SECONDS
def default_modules_dir():
    override = os.environ.get(PRIMARY_MODULES_ENV, "").strip() or os.environ.get(DEFAULT_MODULES_ENV, "").strip()
    return Path(override) if override else DEFAULT_MODULES_DIR


def _default_run_cmd(argv, cwd=None, timeout=30.0):
    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"


class ModuleRegistry:
    """Manages installed ExtensionWorkbench modules, configs, states, and conflict checks."""

    def __init__(
        self,
        modules_dir=None,
        admission_store=None,
        ipc_client=None,
        run_cmd_fn=None,
        platform_name=None,
    ):
        self.modules_dir = Path(modules_dir) if modules_dir is not None else default_modules_dir()
        self.admission_store = admission_store if admission_store is not None else AdmissionStore()
        self.ipc_client = ipc_client if ipc_client is not None else ModuleIPCClient()
        self._run = run_cmd_fn or _default_run_cmd
        self._platform = platform_name if platform_name is not None else sys.platform

    def module_dir(self, module_id):
        mid = validate_module_id(module_id)
        return self.modules_dir / mid

    def _load_installed_entry(self, mod_dir):
        manifest = load_manifest_file(mod_dir / "module.json")
        if manifest["id"] != mod_dir.name:
            raise ManifestValidationError(
                f"Installed directory name {mod_dir.name!r} does not match manifest id {manifest['id']!r}"
            )
        dylib_path = mod_dir / manifest["entryDylib"]
        probe_path = (mod_dir / manifest["entryProbe"]) if manifest["entryProbe"] else None
        config_path = mod_dir / "config.json"
        state_path = mod_dir / "state.json"
        return manifest, dylib_path, probe_path, config_path, state_path

    def _disabled_and_unloaded_for_install(self, mod_dir, module_id):
        if mod_dir.name != module_id:
            return False
        try:
            # Missing state must not become the loader's default disabled state.
            state = read_json_file(mod_dir / "state.json")
        except IPCCorruptionError:
            return False
        if (
            state is None
            or type(state.get("schemaVersion")) is not int
            or state["schemaVersion"] != STATE_SCHEMA_VERSION
            or state.get("moduleId") != module_id
            or state.get("enabled") is not False
            or state.get("state") not in ("installed", "disabled", "unloaded")
            or type(state.get("activeHooks")) is not int
            or state["activeHooks"] != 0
            or state.get("imageMapped", False) is not False
            or state.get("loaded", False) is not False
            or state.get("unloadPending", False) is not False
            or state.get("lastError") not in (None, "")
            or state.get("error") not in (None, "")
            or "manualSession" in state
        ):
            return False
        # Clean daemon teardown removes its instance receipt; retained rows are not unload proof.
        if "instances" in state and (not isinstance(state["instances"], list) or state["instances"]):
            return False
        if "residentDaemon" in state:
            resident = state["residentDaemon"]
            if not isinstance(resident, dict) or resident.get("active") is not False:
                return False
        return True

    def _all_installed_manifests(self, *, installing_module_id=None):
        if not self.modules_dir.exists():
            return []
        manifests = []
        for child in sorted(self.modules_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            mf_path = child / "module.json"
            if not mf_path.is_file():
                continue
            manifest = load_manifest_file(mf_path)
            if (
                installing_module_id is not None
                and manifest["id"] != installing_module_id
                and self._disabled_and_unloaded_for_install(child, manifest["id"])
            ):
                continue
            manifests.append(manifest)
        return manifests

    def _approval_summary(self, manifest, dylib_path):
        mid = manifest["id"]
        live_sha = sha256_file(dylib_path) if dylib_path.is_file() else ""
        st = self.admission_store.status()
        gate1 = bool(st.get("env_opt_in")) and not bool(st.get("corrupt"))
        approved_targets = []
        per_target = {}
        for t in manifest["targets"]:
            bid = t["bundleId"]
            dec = self.admission_store.evaluate(
                mid,
                bid,
                code_sha256=live_sha if live_sha else None,
            )
            per_target[bid] = {
                "gate2Approved": dec.gate2_module_approved,
                "allowed": dec.allowed,
                "code": dec.code,
                "approvalStatus": dec.approval_status,
                "approvedSha256": dec.approved_sha256 or None,
                "actualSha256": dec.actual_sha256 or None,
            }
            if dec.gate2_module_approved:
                approved_targets.append(bid)
        return {
            "dylibSha256": live_sha,
            "gate1EnvOptIn": gate1,
            "storeCorrupt": bool(st.get("corrupt")),
            "approvedTargets": approved_targets,
            "approved": len(approved_targets) > 0,
            "allTargetsApproved": len(approved_targets) == len(manifest["targets"]) and len(approved_targets) > 0,
            "perTarget": per_target,
        }

    def _verify_dylib_codesign(self, dylib_path, verify_codesign):
        should_verify = (self._platform == "darwin") if verify_codesign is None else bool(verify_codesign)
        if not should_verify:
            return {"checked": False, "verified": None, "reason": "skipped_non_darwin"}
        rc, out, err = self._run(["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(dylib_path)], timeout=20)
        if rc != 0:
            raise ManifestValidationError(
                f"Strict codesign verification failed for {dylib_path} (exit {rc}): {(err or out).strip()[:300]}"
            )
        return {"checked": True, "verified": True, "output": (err or out).strip()}

    def install_module(self, source_dir, *, verify_codesign=None, force=False):
        src = Path(source_dir).resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"Module directory not found: {src}")
        manifest = load_manifest_file(src / "module.json")
        mid = manifest["id"]

        src_dylib = (src / manifest["entryDylib"]).resolve()
        try:
            src_dylib.relative_to(src)
        except ValueError as exc:
            raise ManifestValidationError(f"entryDylib escapes module directory: {manifest['entryDylib']!r}") from exc
        if not src_dylib.is_file():
            raise FileNotFoundError(
                f"Built entryDylib not found: {src_dylib} (run 'ewctl build-module {src}' first)"
            )

        src_probe = None
        if manifest["entryProbe"]:
            src_probe = (src / manifest["entryProbe"]).resolve()
            try:
                src_probe.relative_to(src)
            except ValueError as exc:
                raise ManifestValidationError(f"entryProbe escapes module directory: {manifest['entryProbe']!r}") from exc
            if not src_probe.is_file():
                raise FileNotFoundError(f"Declared entryProbe not found: {src_probe}")

        codesign_info = self._verify_dylib_codesign(src_dylib, verify_codesign)

        dest = self.module_dir(mid)
        if dest.exists() and not force:
            raise ManifestConflictError(
                f"Module {mid!r} is already installed at {dest}; pass --force or uninstall-module first"
            )

        existing = self._all_installed_manifests(installing_module_id=mid)
        assert_no_manifest_conflicts(manifest, existing, ignore_module_id=mid if force else None)

        self.modules_dir.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=f".install-{mid}-", dir=str(self.modules_dir)))
        try:
            dest_dylib = stage / manifest["entryDylib"]
            dest_dylib.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_dylib, dest_dylib)
            dylib_sha = sha256_file(dest_dylib)
            if manifest.get("native") and manifest["native"]["binarySHA256"] != dylib_sha:
                raise ValidationError("Built native manifest does not match the installed dylib")

            probe_sha = None
            if src_probe is not None:
                dest_probe = stage / manifest["entryProbe"]
                dest_probe.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_probe, dest_probe)
                probe_sha = sha256_file(dest_probe)

            atomic_write_json(stage / "module.json", manifest, mode=0o644)
            init_config = validate_config({}, manifest["configSchema"], manifest["defaultConfig"], apply_defaults=True)
            atomic_write_json(stage / "config.json", init_config, mode=0o600)
            init_state = default_module_state(mid, dylib_sha256=dylib_sha, probe_sha256=probe_sha)
            save_module_state(stage / "state.json", init_state)

            if dest.exists():
                backup = Path(tempfile.mkdtemp(prefix=f".backup-{mid}-", dir=str(self.modules_dir)))
                backup_target = backup / mid
                try:
                    os.replace(dest, backup_target)
                    os.replace(stage, dest)
                except BaseException:
                    if backup_target.exists() and not dest.exists():
                        os.replace(backup_target, dest)
                    raise
                finally:
                    shutil.rmtree(backup, ignore_errors=True)
            else:
                os.replace(stage, dest)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise

        approval = self._approval_summary(manifest, dest / manifest["entryDylib"])
        return {
            "id": mid,
            "name": manifest["name"],
            "version": manifest["version"],
            "targets": manifest["targets"],
            "capabilities": manifest["capabilities"],
            "conflictPolicy": manifest["conflictPolicy"],
            "dylibSha256": dylib_sha,
            "probeSha256": probe_sha,
            "codesign": codesign_info,
            "approved": approval["approved"],
            "enabled": False,
            "installedPath": str(dest),
            "config": init_config,
            "runtimeState": init_state,
        }

    def list_modules(self):
        if not self.modules_dir.exists():
            return []
        items = []
        for child in sorted(self.modules_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if not (child / "module.json").is_file():
                continue
            manifest, dylib_path, probe_path, config_path, state_path = self._load_installed_entry(child)
            raw_cfg = read_json_file(config_path, default={})
            config = validate_config(raw_cfg, manifest["configSchema"], manifest["defaultConfig"], apply_defaults=True)
            state = load_module_state(state_path, manifest["id"])
            live_ipc = self._query_live_state(child, manifest["id"], state)
            approval = self._approval_summary(manifest, dylib_path)
            probe_sha = sha256_file(probe_path) if (probe_path and probe_path.is_file()) else None
            items.append({
                "id": manifest["id"],
                "name": manifest["name"],
                "version": manifest["version"],
                "license": manifest["license"],
                "abiVersion": manifest["abiVersion"],
                "targets": manifest["targets"],
                "capabilities": manifest["capabilities"],
                "conflictPolicy": manifest["conflictPolicy"],
                "dylibSha256": approval["dylibSha256"],
                "probeSha256": probe_sha,
                "approved": approval["approved"],
                "approvedTargets": approval["approvedTargets"],
                "allTargetsApproved": approval["allTargetsApproved"],
                "enabled": bool(state["enabled"]),
                "installedPath": str(child),
                "config": config,
                "runtimeState": live_ipc,
                "instances": live_ipc.get("instances", []),
                "manualSessionTargets": supported_targets(manifest),
                "stagingTargets": supported_targets(manifest),
            })
        return items

    def _query_live_state(self, mod_dir, module_id, state):
        merged = dict(state)
        # state.json records intent, never evidence of a resident module unless backed by a live daemon or IPC.
        merged.update(ipcConnected=False, activeHooks=0, metrics={}, instances=[])
        for key in ("hostPid", "targetBundleId", "windows", "imageMapped", "reason", "runtimeSource"):
            merged.pop(key, None)
        if state['enabled']:
            merged.update(state='waiting_for_host', reason='No live host response')
            if state.get("manualSession"):
                merged.update(state="disconnected", reason="Manual SDK session unavailable; select the current instance explicitly to reconnect")
        elif state.get('state') != 'installed':
            merged['state'] = 'disabled'
        sock_path = state.get("socketPath") or str(default_ipc_socket_path(module_id, mod_dir))
        live = self.ipc_client.query_status(sock_path)
        if live is not None:
            if live.get("moduleId") != module_id or type(live.get("ok")) is not bool or not live.get("state"):
                merged.update(state="error", reason=live.get("error") or "Invalid host status")
                return merged
            merged.update(ipcConnected=True, socketPath=sock_path)
            merged.pop("reason", None)
            for k in ("state", "enabled", "activeHooks", "faultCount", "configVersion", "metrics",
                      "targetBundleId", "hostPid", "reason", "windows", "dylibSha256", "imageMapped", "instances"):
                if k in live:
                    merged[k] = live[k]
            if live["ok"] is False:
                merged.update(state="error", reason=live.get("error") or live.get("reason") or "Host rejected the operation")
            return merged
        resident = state.get("residentDaemon")
        if _resident_daemon_live(resident):
            instances = list(state.get("instances") or [])
            merged.update(
                ipcConnected=True,
                runtimeSource="resident_daemon",
                state=str(state.get("state") or "waiting_for_host"),
                activeHooks=int(state.get("activeHooks", 0)),
                faultCount=int(state.get("faultCount", 0)),
                configVersion=state.get("configVersion", 1),
                metrics=dict(state.get("metrics") or {}),
                instances=instances,
                lastError=state.get("lastError"),
            )
            if state.get("lastError"):
                merged["reason"] = state["lastError"]
            else:
                merged.pop("reason", None)
            active_inst = next((i for i in instances if isinstance(i, dict) and i.get("state") == "active"), None)
            if active_inst is not None:
                merged["hostPid"] = active_inst.get("pid")
                merged["targetBundleId"] = active_inst.get("bundleId")
        return merged
    def approve_module(self, module_id, target_bundle_id=None, note=None, expected_sha256=None):
        mid = validate_module_id(module_id)
        mod_dir = self.module_dir(mid)
        if not mod_dir.is_dir():
            raise FileNotFoundError(f"Module {mid!r} is not installed in {self.modules_dir}")
        manifest, dylib_path, _, _, state_path = self._load_installed_entry(mod_dir)
        if not dylib_path.is_file():
            raise FileNotFoundError(f"Installed dylib missing for {mid!r}: {dylib_path}")
        declared = [t["bundleId"] for t in manifest["targets"]]
        if target_bundle_id is not None:
            tid = validate_bundle_id(target_bundle_id)
            if tid not in declared:
                raise ValidationError(
                    f"Target {tid!r} is not declared in module {mid!r} manifest targets {declared}"
                )
            targets = [tid]
        elif len(declared) > 1:
            raise ValidationError("Multiple declared targets; choose one with --target")
        else:
            targets = declared

        live_sha = sha256_file(dylib_path)
        if manifest.get("native") and live_sha != manifest["native"]["binarySHA256"]:
            raise ValidationError("Native module changed since its verified build; rebuild and reinstall before approval")
        if expected_sha256 is not None and validate_sha256(expected_sha256) != live_sha:
            raise ValidationError("Installed SHA-256 changed; refresh and review the module again")
        records = []
        reason = note or f"ewctl approve {mid}"
        for tid in targets:
            rec = self.admission_store.approve_module(
                module_id=mid,
                target_bundle_id=tid,
                code_sha256=live_sha,
                module_path=dylib_path,
                module_kind=DEFAULT_INSTALLED_MODULE_KIND,
                note=reason,
            )
            records.append(rec)
        state = load_module_state(state_path, mid)
        state["dylibSha256"] = live_sha
        save_module_state(state_path, state)
        return {
            "id": mid,
            "dylibSha256": live_sha,
            "approvedTargets": targets,
            "records": records,
            "approved": True,
            "enabled": bool(state["enabled"]),
        }

    def stage_module(self, module_id, target_bundle_id, expected_sha256=None, *, home_dir=None):
        mid = validate_module_id(module_id)
        target = validate_bundle_id(target_bundle_id)
        directory = self.module_dir(mid)
        manifest, source, _, _, _ = self._load_installed_entry(directory)
        if target not in supported_targets(manifest):
            raise ValidationError("This installed GUI module does not declare a supported staging target")
        source = source.resolve(strict=True)
        try:
            source.relative_to(directory.resolve())
        except ValueError as exc:
            raise ValidationError("Installed module entry escapes its directory") from exc
        digest = sha256_file(source)
        if manifest.get("native") and digest != manifest["native"]["binarySHA256"]:
            raise ValidationError("Native module changed since its verified build; rebuild and reinstall before staging")
        if expected_sha256 is None or validate_sha256(expected_sha256) != digest:
            raise ValidationError("Reviewed SHA-256 changed or was not supplied")
        decision = self.admission_store.evaluate(mid, target, code_sha256=digest)
        if not decision.allowed:
            raise ValidationError(decision.reason)
        result = stage_verified_binary(
            source, mid, target, digest, home=home_dir,
            verify_signature=lambda path: self._verify_dylib_codesign(path, None),
        )
        return {"id": mid, "targetBundleId": target, "staged": True, "loaded": False,
                "securitySettingsChanged": False, **result}

    def revoke_module(self, module_id, target_bundle_id=None, note=None):
        mid = validate_module_id(module_id)
        mod_dir = self.module_dir(mid)
        reason = note or f"ewctl revoke {mid}"
        if target_bundle_id is not None:
            tid = validate_bundle_id(target_bundle_id)
            rev = self.admission_store.revoke_module(mid, target_bundle_id=tid, all_targets=False, note=reason)
        else:
            rev = self.admission_store.revoke_module(mid, all_targets=True, note=reason)

        ipc_resp = None
        disabled_after = False
        if mod_dir.is_dir() and (mod_dir / "state.json").is_file():
            state_path = mod_dir / "state.json"
            state = load_module_state(state_path, mid)
            sock_path = state.get("socketPath") or str(default_ipc_socket_path(mid, mod_dir))
            remaining_approved = []
            if target_bundle_id is not None and (mod_dir / "module.json").is_file():
                try:
                    manifest, dylib_path, _, _, _ = self._load_installed_entry(mod_dir)
                    remaining_approved = self._approval_summary(manifest, dylib_path)["approvedTargets"]
                except Exception:
                    remaining_approved = []
            if not remaining_approved:
                state["enabled"] = False
                state["state"] = "disabled"
                state["activeHooks"] = 0
                save_module_state(state_path, state)
                ipc_resp = self.ipc_client.push_toggle(sock_path, False)
                disabled_after = True
        return {
            "id": mid,
            "revokedCount": rev["revokedCount"],
            "revoked": rev["revoked"],
            "disabledAfterRevoke": disabled_after,
            "ipcResponse": ipc_resp,
        }

    def toggle_module(self, module_id, enabled):
        mid = validate_module_id(module_id)
        mod_dir = self.module_dir(mid)
        if not mod_dir.is_dir():
            raise FileNotFoundError(f"Module {mid!r} is not installed in {self.modules_dir}")
        manifest, dylib_path, _, _, state_path = self._load_installed_entry(mod_dir)
        state = load_module_state(state_path, mid)
        want = bool(enabled)
        if want:
            existing = self._all_installed_manifests()
            assert_no_manifest_conflicts(manifest, existing, ignore_module_id=mid)
            approval = self._approval_summary(manifest, dylib_path)
            if approval["storeCorrupt"]:
                raise ValidationError("Admission store is corrupt; cannot enable module")
            if not approval["approved"]:
                raise ValidationError(
                    f"Module {mid!r} is not approved for its current disk SHA-256 ({approval['dylibSha256']}); "
                    f"run 'macfoundry approve {mid} --target <bundle-id>' first"
                )
            state["dylibSha256"] = approval["dylibSha256"]
            state["enabled"] = True
            state["state"] = "enabled"
        else:
            state["enabled"] = False
            state["state"] = "disabled"

        sock_path = state.get("socketPath") or str(default_ipc_socket_path(mid, mod_dir))
        state["activeHooks"] = 0
        saved = save_module_state(state_path, state)
        ipc_resp = self.ipc_client.push_toggle(sock_path, want)
        delivered = "file" if ipc_resp is None else ("socket" if ipc_resp.get("ok") is True else "socket-rejected")
        runtime = self._query_live_state(mod_dir, mid, saved)
        return {
            "id": mid,
            "enabled": saved["enabled"],
            "state": runtime["state"],
            "deliveredVia": delivered,
            "ipcResponse": ipc_resp,
            "runtimeState": runtime,
        }

    def module_config(self, module_id, set_config=None, replace=False):
        mid = validate_module_id(module_id)
        mod_dir = self.module_dir(mid)
        if not mod_dir.is_dir():
            raise FileNotFoundError(f"Module {mid!r} is not installed in {self.modules_dir}")
        manifest, _, _, config_path, state_path = self._load_installed_entry(mod_dir)
        current_raw = read_json_file(config_path, default={})
        current = validate_config(
            current_raw,
            manifest["configSchema"],
            manifest["defaultConfig"],
            apply_defaults=True,
        )
        if set_config is None:
            return {
                "id": mid,
                "action": "show",
                "configPath": str(config_path),
                "config": current,
                "configSchema": manifest["configSchema"],
                "defaultConfig": manifest["defaultConfig"],
            }

        if not isinstance(set_config, dict):
            raise ManifestValidationError("set_config payload must be a JSON object")
        candidate = dict(set_config) if replace else {**current, **set_config}
        validated = validate_config(
            candidate,
            manifest["configSchema"],
            manifest["defaultConfig"],
            apply_defaults=True,
        )
        atomic_write_json(config_path, validated, mode=0o600)
        state = load_module_state(state_path, mid)
        state["configVersion"] = int(state.get("configVersion", 1)) + 1
        state["lastConfigPushAt"] = utc_now()
        sock_path = state.get("socketPath") or str(default_ipc_socket_path(mid, mod_dir))
        ipc_resp = self.ipc_client.push_config(sock_path, validated)
        delivered = "file" if ipc_resp is None else ("socket" if ipc_resp.get("ok") is True else "socket-rejected")
        state["lastConfigDeliveredVia"] = delivered
        saved_state = save_module_state(state_path, state)
        return {
            "id": mid,
            "action": "set",
            "configPath": str(config_path),
            "config": validated,
            "configVersion": saved_state["configVersion"],
            "deliveredVia": delivered,
            "ipcResponse": ipc_resp,
        }

    def module_status(self, module_id):
        mid = validate_module_id(module_id)
        mod_dir = self.module_dir(mid)
        if not mod_dir.is_dir():
            raise FileNotFoundError(f"Module {mid!r} is not installed in {self.modules_dir}")
        manifest, dylib_path, probe_path, config_path, state_path = self._load_installed_entry(mod_dir)
        raw_cfg = read_json_file(config_path, default={})
        config = validate_config(raw_cfg, manifest["configSchema"], manifest["defaultConfig"], apply_defaults=True)
        state = load_module_state(state_path, mid)
        runtime_state = self._query_live_state(mod_dir, mid, state)
        approval = self._approval_summary(manifest, dylib_path)
        probe_sha = sha256_file(probe_path) if (probe_path and probe_path.is_file()) else None
        return {
            "id": mid,
            "name": manifest["name"],
            "version": manifest["version"],
            "license": manifest["license"],
            "abiVersion": manifest["abiVersion"],
            "targets": manifest["targets"],
            "capabilities": manifest["capabilities"],
            "conflictPolicy": manifest["conflictPolicy"],
            "installedPath": str(mod_dir),
            "dylibPath": str(dylib_path),
            "dylibExists": dylib_path.is_file(),
            "dylibSha256": approval["dylibSha256"],
            "probeSha256": probe_sha,
            "approved": approval["approved"],
            "approvedTargets": approval["approvedTargets"],
            "allTargetsApproved": approval["allTargetsApproved"],
            "gate1EnvOptIn": approval["gate1EnvOptIn"],
            "admission": approval["perTarget"],
            "enabled": state["enabled"],
            "config": config,
            "runtimeState": runtime_state,
            "instances": runtime_state.get("instances", []),
            "manualSessionTargets": supported_targets(manifest),
            "stagingTargets": supported_targets(manifest),
        }

    def uninstall_module(self, module_id):
        mid = validate_module_id(module_id)
        mod_dir = self.module_dir(mid)
        if not mod_dir.is_dir():
            raise FileNotFoundError(f"Module {mid!r} is not installed in {self.modules_dir}")
        response = self.toggle_module(mid, enabled=False)["ipcResponse"]
        if response is not None and response.get("ok") is not True:
            raise ValidationError(response.get("error") or "Host refused module teardown")
        rev = self.admission_store.revoke_module(mid, all_targets=True, note=f"ewctl uninstall-module {mid}")
        shutil.rmtree(mod_dir)
        return {
            "id": mid,
            "uninstalled": True,
            "removedPath": str(mod_dir),
            "revokedCount": rev["revokedCount"],
        }
