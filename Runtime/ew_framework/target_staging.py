# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Stage an already admitted module for a single, explicit GUI target. Never load it."""
from contextlib import ExitStack
import errno
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys

from .admission import (
    ValidationError,
    sha256_file,
    validate_bundle_id,
    validate_module_id,
    validate_sha256,
)

# Legacy reference tuple kept for backward compatibility (no longer a hard allowlist).
STAGING_TARGETS = ("com.apple.TextEdit", "com.apple.Preview", "com.apple.Terminal", "com.apple.finder")
KNOWN_SANDBOXED_TARGETS = (
    "com.apple.TextEdit",
    "com.apple.Preview",
    "com.apple.QuickTimePlayerX",
    "com.apple.Stickies",
)
KNOWN_UNSANDBOXED_TARGETS = ("com.apple.Terminal", "com.apple.finder")


def _require_owner(path, info):
    if info.st_uid != os.getuid():
        raise ValidationError(f"Staging requires current-user ownership: {path}")


def _is_sandboxed_target(home, target):
    if target in KNOWN_UNSANDBOXED_TARGETS:
        return False
    if target in KNOWN_SANDBOXED_TARGETS:
        return True
    containers_dir = home / "Library" / "Containers"
    container_root = containers_dir / target
    try:
        # Never follow symlinks when probing whether a target owns a sandbox container.
        os.lstat(container_root)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _stage_directory(stack, home, target, module_id, digest):
    # Use the original sandbox Data root for sandboxed Apps (known sandboxed or with an
    # existing ~/Library/Containers/<target> entry). Unsandboxed Apps use our per-target
    # ~/Library/Application Support directory instead.
    sandboxed = _is_sandboxed_target(home, target)
    if not sandboxed:
        required = (home, "Library", "Application Support")
        private = ("MacFoundry", "Verification", target, module_id, digest)
        scope = "application_support"
    else:
        required = (home, "Library", "Containers", target, "Data")
        private = ("Library", "Application Support", "MacFoundry", "Verification", module_id, digest)
        scope = "sandbox_container"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = None
    path = home.parent
    for index, component in enumerate(required + private):
        path = path / component
        try:
            fd = os.open(component, flags, dir_fd=parent)
        except FileNotFoundError as exc:
            if index < len(required):
                raise ValidationError(f"Existing target Data directory required for {target}; missing {path}") from exc
            os.mkdir(component, 0o700, dir_fd=parent)
            fd = os.open(component, flags, dir_fd=parent)
        except OSError as exc:
            if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                raise ValidationError(f"Not a normal staging directory (symlinks refused): {path}") from exc
            raise
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        _require_owner(path, info)
        if info.st_mode & 0o022:
            raise ValidationError(f"Staging directory writable by other users: {path}")
        parent = fd
    return path, parent, scope

def _regular_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
        raise ValidationError(f"Expected a regular file without symlinks: {path}")
    _require_owner(path, info)
    return info


def _approved_digest(path, digest, label):
    actual = sha256_file(path)
    if actual != digest:
        raise ValidationError(f"{label} SHA-256 does not match the approved digest: {path}")
    return actual


def _signature(path, verify_signature):
    if verify_signature is None:
        if sys.platform == "darwin":
            raise ValidationError("Strict signature verification required for staging on macOS")
        return {"checked": False, "verified": None, "reason": "skipped_non_darwin"}
    details = verify_signature(path)
    if details.get("verified") is False or (sys.platform == "darwin" and details.get("verified") is not True):
        raise ValidationError(f"Signature verification failed for {path}")
    return details


def _copy_binary(source, source_info, temp_fd):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        if not os.path.samestat(source_info, os.fstat(src.fileno())):
            raise ValidationError(f"Installed source changed before copying: {source}")
        if sys.platform == "darwin":
            # CPython's copyfile uses COPYFILE_DATA only. Request the original stat
            # and extended attributes (including quarantine) on the same pinned fds.
            import posix
            copyfile_stat = 1 << 1  # <copyfile.h>
            copyfile_xattr = 1 << 2
            posix._fcopyfile(src.fileno(), temp_fd, posix._COPYFILE_DATA | copyfile_stat | copyfile_xattr)
        else:
            with os.fdopen(temp_fd, "wb", closefd=False) as dest:
                shutil.copyfileobj(src, dest)
            shutil.copystat(src.fileno(), temp_fd)


def _remove_temp(directory_fd, name, temp_fd):
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if os.path.samestat(info, os.fstat(temp_fd)):
            os.unlink(name, dir_fd=directory_fd)
    except FileNotFoundError:
        pass


def stage_verified_binary(source, module_id, target_bundle_id, approved_sha256, *, home=None, verify_signature=None) -> dict:
    """Copy or reuse admitted bytes in the target's sandbox Data or Application Support root; home is for tests only."""
    module_id = validate_module_id(module_id)
    target = validate_bundle_id(target_bundle_id)
    digest = validate_sha256(approved_sha256)

    source = Path(source).absolute()
    home = Path.home() if home is None else Path(home).absolute()
    try:
        source_info = _regular_file(source)
        source_sha = _approved_digest(source, digest, "Installed source")
        source_signature = _signature(source, verify_signature)
        with ExitStack() as stack:
            directory, dir_fd, staging_scope = _stage_directory(stack, home, target, module_id, digest)
            destination = directory / source.name
            try:
                original = os.stat(source.name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                candidate = directory / f".stage-{secrets.token_hex(16)}.tmp"
                temp_fd = os.open(candidate.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                  0o600, dir_fd=dir_fd)
                stack.callback(os.close, temp_fd)
                stack.callback(_remove_temp, dir_fd, candidate.name, temp_fd)
                _copy_binary(source, source_info, temp_fd)
                original = os.fstat(temp_fd)
            else:
                candidate = destination

            reused = candidate == destination
            if not os.path.samestat(original, _regular_file(candidate)):
                raise ValidationError(f"Staging candidate was replaced: {candidate}")
            label = "Existing destination" if reused else "Staged copy"
            staged_sha = _approved_digest(candidate, digest, label)
            signature = _signature(candidate, verify_signature)
            if not os.path.samestat(source_info, _regular_file(source)):
                raise ValidationError(f"Installed source changed during staging: {source}")
            _approved_digest(source, digest, "Installed source after staging")
            current = _regular_file(candidate)
            if not os.path.samestat(original, current) or original.st_ctime_ns != current.st_ctime_ns:
                raise ValidationError(f"Staging candidate changed during verification: {candidate}")
            if not reused:
                # Atomic create-if-absent: unlike replace(), never clobber a concurrent file.
                os.link(candidate.name, source.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            return {
                "stagedPath": str(destination),
                "stagingScope": staging_scope,
                "sourceSha256": source_sha,
                "stagedSha256": staged_sha,
                "reused": reused,
                "sourceCodesign": source_signature,
                "codesign": signature,
            }
    except OSError as exc:
        raise ValidationError(f"Cannot stage {module_id} for {target}: {exc}") from exc
