#!/usr/bin/env python3
"""Read-only Manager verification and content/identity-aware certificate signing."""
import argparse
import hashlib
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile

MANAGER_ID = 'com.macfoundry.Manager'


class SigningError(RuntimeError):
    pass


def resolve_identity(requested, run=subprocess.run):
    if not requested or not requested.strip() or requested.strip() == '-':
        raise SigningError('Set CODESIGN_IDENTITY to an existing valid code-signing identity; ad-hoc signing is not supported')
    result = run(['/usr/bin/security', 'find-identity', '-v', '-p', 'codesigning'],
                 capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise SigningError('Cannot query valid code-signing identities from the normal keychain')
    identities = re.findall(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"\s*$', result.stdout, re.M)
    wanted = requested.strip()
    matches = [(fingerprint.upper(), name) for fingerprint, name in identities
               if fingerprint.lower() == wanted.lower() or name == wanted]
    if len(matches) != 1:
        raise SigningError('Selected code-signing identity is missing, invalid, or ambiguous; no fallback identity was selected')
    return matches[0][0]


def _manager_bundle(app):
    app = Path(app)
    if not app.is_dir() or not (app / 'Contents/Info.plist').is_file():
        raise SigningError('Existing MacFoundry Manager bundle is missing; verification never builds or signs it')
    with (app / 'Contents/Info.plist').open('rb') as source:
        identifier = plistlib.load(source).get('CFBundleIdentifier')
    if identifier != MANAGER_ID:
        raise SigningError('This tool only handles the fixed MacFoundry Manager bundle')
    return app


def verify_manager(app, run=subprocess.run):
    """Read-only: no identity selection, certificate extraction, building, signing or writes."""
    app = _manager_bundle(app)
    verified = run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)],
                   capture_output=True, text=True, timeout=15)
    if verified.returncode:
        raise SigningError(verified.stderr.strip() or 'Strict Manager signature verification failed')
    result = run(['/usr/bin/codesign', '--display', '--requirements', '-', '--verbose=4', str(app)],
                 capture_output=True, text=True, timeout=10)
    output = result.stdout + result.stderr
    match = re.search(r'^(?:#\s*)?designated => (.+)$', output, re.M)
    if result.returncode or match is None or re.search(r'\bcdhash\b', match.group(1), re.I):
        raise SigningError('Manager designated requirement is missing or still content-hash-bound')
    return output


def _leaf_identity(app, run):
    # Only public certificate DER is extracted, outside the App. No private key export or ACL changes.
    with tempfile.TemporaryDirectory(prefix='mf-public-cert-') as directory:
        prefix = str(Path(directory) / 'certificate-')
        result = run(['/usr/bin/codesign', '--display', f'--extract-certificates={prefix}', str(app)],
                     capture_output=True, text=True, timeout=10)
        leaf = Path(prefix + '0')
        if result.returncode or not leaf.is_file():
            raise SigningError(f'Cannot read the existing signed Manager leaf certificate (exit {result.returncode}): {result.stderr.strip()}')
        return hashlib.sha1(leaf.read_bytes()).hexdigest().upper()


def sign_manager(app, identity, run=subprocess.run, *, build=False):
    fingerprint = resolve_identity(identity, run)
    if build:
        # Keep the verified fingerprint local to this build, including parallel makes.
        makefile = Path(__file__).resolve().parents[1] / 'Apps/MacFoundryApp/Makefile'
        run(['make', '-f', str(makefile), f'BUILD_DIR={Path(app).parent}', '_bundle'], check=True)
    app = _manager_bundle(app)
    try:
        current = verify_manager(app, run)
    except SigningError:
        current = None
    if current is not None and _leaf_identity(app, run) == fingerprint:
        return 'Manager signature unchanged: content and selected certificate are current.\n' + current
    result = run(['/usr/bin/codesign', '--force', '--sign', fingerprint, '--timestamp=none', '--identifier', MANAGER_ID, str(app)],
                 capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise SigningError(result.stderr.strip() or 'Normal certificate signing failed')
    return verify_manager(app, run)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--identity', help='Existing valid identity fingerprint or exact name; never an ad-hoc dash')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Validate the explicit identity without signing or building')
    mode.add_argument('--verify', action='store_true', help='Only verify an existing Manager signature and actual designated requirement')
    mode.add_argument('--build-dir', type=Path, help='Build the Manager here after identity selection, then sign if needed')
    parser.add_argument('--app', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.check:
            resolve_identity(args.identity)
            return 0
        if args.build_dir is not None:
            print(sign_manager(args.build_dir / 'MacFoundry.app', args.identity, build=True), end='')
            return 0
        if args.app is None:
            parser.error('--app is required to sign or verify an existing bundle')
        print(verify_manager(args.app) if args.verify else sign_manager(args.app, args.identity), end='')
        return 0
    except (SigningError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'Manager signing/verification failed: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
