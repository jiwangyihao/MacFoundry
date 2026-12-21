#!/usr/bin/env python3
"""Read-only Manager verification and content/identity-aware certificate signing."""
import argparse
import hashlib
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile

MANAGER_ID = 'com.macfoundry.Manager'
FINDER_ID = MANAGER_ID + '.FinderSync'
FINDER_PATH = Path('Contents/PlugIns/MacFoundryFinderSync.appex')
FINDER_ENTITLEMENTS = Path(__file__).resolve().parents[1] / 'Apps/FinderSync/FinderSync.entitlements'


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
        host = plistlib.load(source)
    if host.get('CFBundleIdentifier') != MANAGER_ID:
        raise SigningError('This tool only handles the fixed MacFoundry Manager bundle')
    info = app / FINDER_PATH / 'Contents/Info.plist'
    if not info.is_file():
        raise SigningError('Missing embedded Finder Sync extension')
    extension = plistlib.loads(info.read_bytes())
    if (extension.get('CFBundleIdentifier') != FINDER_ID or
            extension.get('NSExtension', {}).get('NSExtensionPointIdentifier') != 'com.apple.FinderSync' or
            any(not host.get(k) or extension.get(k) != host[k] for k in ('CFBundleVersion', 'CFBundleShortVersionString'))):
        raise SigningError('Unexpected Finder Sync identity, extension point or version')
    return app


def _requirement_arg(identifier, fingerprint):
    requirement = f'identifier "{identifier}"'
    if fingerprint is not None:
        if not re.fullmatch(r'[0-9A-Fa-f]{40}', fingerprint):
            raise SigningError('Read-only identity verification requires a 40-hex leaf certificate fingerprint')
        requirement += f' and certificate leaf = H"{fingerprint.upper()}"'
    return f'-R={requirement}'


def _verify_code(app, identifier, run, fingerprint=None):
    requirement = _requirement_arg(identifier, fingerprint)
    verified = run(['/usr/bin/codesign', '--verify', '--deep', '--strict', requirement, str(app)],
                   capture_output=True, text=True, timeout=15)
    if verified.returncode:
        raise SigningError(f'Strict signature verification failed for {app}: {verified.stderr.strip() or requirement}')
    result = run(['/usr/bin/codesign', '--display', '--requirements', '-', '--verbose=4', str(app)],
                 capture_output=True, text=True, timeout=10)
    output = result.stdout + result.stderr
    match = re.search(r'^(?:#\s*)?designated => (.+)$', output, re.M)
    if result.returncode or match is None or re.search(r'\bcdhash\b', match.group(1), re.I):
        raise SigningError(f'{identifier} designated requirement is missing or still content-hash-bound')
    if identifier == FINDER_ID:
        entitlements = run(['/usr/bin/codesign', '--display', '--entitlements', '-', '--xml', str(app)],
                           capture_output=True, timeout=10)
        if (entitlements.returncode or not entitlements.stdout or
                plistlib.loads(entitlements.stdout) != plistlib.loads(FINDER_ENTITLEMENTS.read_bytes())):
            raise SigningError('Finder Sync sandbox entitlements are missing or out of date')
    return output


def verify_manager(app, run=subprocess.run, *, fingerprint=None):
    """Read-only: no identity selection, certificate extraction, building, signing or writes."""
    app = _manager_bundle(app)
    _verify_code(app / FINDER_PATH, FINDER_ID, run, fingerprint)
    return _verify_code(app, MANAGER_ID, run, fingerprint)


def _verify_installed(installed, candidate, fingerprint, run):
    if not fingerprint:
        raise SigningError('Installed Manager comparison requires an explicit leaf certificate fingerprint')
    if installed.resolve() == candidate.resolve():
        raise SigningError('Installed Manager and candidate must be distinct bundles')
    # Only an absent PlugIns directory or appex permits a pre-Finder Sync host.
    extension = installed / FINDER_PATH
    for path in (extension.parent, extension):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            _verify_code(installed, MANAGER_ID, run, fingerprint)
            return
        if not stat.S_ISDIR(mode):
            raise SigningError(f'Invalid installed Finder Sync bundle path: {path}')
    verify_manager(installed, run, fingerprint=fingerprint)


def _leaf_identity(app, run):
    # Only public certificate DER is extracted, outside the App. No private key export or ACL changes.
    with tempfile.TemporaryDirectory(prefix='mf-public-cert-') as directory:
        prefix = str(Path(directory) / 'certificate-')
        result = run(['/usr/bin/codesign', '--display', f'--extract-certificates={prefix}', str(app)],
                     capture_output=True, text=True, timeout=10)
        leaf = Path(prefix + '0')
        if result.returncode or not leaf.is_file():
            raise SigningError(f'Cannot read the existing {app.name} leaf certificate (exit {result.returncode}): {result.stderr.strip()}')
        return hashlib.sha1(leaf.read_bytes()).hexdigest().upper()


def _current_signature(app, identifier, fingerprint, run):
    try:
        current = _verify_code(app, identifier, run)
    except SigningError:
        return None
    return current if _leaf_identity(app, run) == fingerprint else None


def _sign(app, identifier, fingerprint, run):
    command = ['/usr/bin/codesign', '--force', '--sign', fingerprint, '--timestamp=none', '--identifier', identifier]
    if identifier == FINDER_ID:
        command.extend(['--entitlements', str(FINDER_ENTITLEMENTS)])
    result = run([*command, str(app)], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise SigningError(result.stderr.strip() or f'{identifier} certificate signing failed')


def sign_manager(app, identity, run=subprocess.run, *, build=False, installed=None):
    fingerprint = resolve_identity(identity, run)
    if installed is not None:
        _verify_installed(installed, app, fingerprint, run)
    if build:
        # Keep the verified fingerprint local to this build, including parallel makes.
        makefile = Path(__file__).resolve().parents[1] / 'Apps/MacFoundryApp/Makefile'
        run(['make', '-f', str(makefile), f'BUILD_DIR={Path(app).parent}', '_bundle'], check=True)
    app = _manager_bundle(app)
    extension = app / FINDER_PATH
    if not _current_signature(extension, FINDER_ID, fingerprint, run):
        _sign(extension, FINDER_ID, fingerprint, run)
    else:
        current = _current_signature(app, MANAGER_ID, fingerprint, run)
        if current:
            return 'Manager signature unchanged: content and selected certificate are current.\n' + current
    _sign(app, MANAGER_ID, fingerprint, run)
    return verify_manager(app, run, fingerprint=fingerprint)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--identity', help='Existing valid identity fingerprint or exact name; never an ad-hoc dash')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Validate the explicit identity without signing or building')
    mode.add_argument('--verify', action='store_true', help='Only verify an existing Manager signature and actual designated requirement')
    mode.add_argument('--build-dir', type=Path, help='Build the Manager here after identity selection, then sign if needed')
    parser.add_argument('--app', type=Path)
    parser.add_argument('--installed-app', type=Path, help='Compare against the installed Manager and its Finder Sync extension if present; --verify requires a SHA-1 fingerprint in --identity')
    args = parser.parse_args(argv)
    try:
        if args.check:
            if args.installed_app is not None:
                parser.error('--installed-app requires a candidate bundle')
            resolve_identity(args.identity)
            return 0
        app = args.build_dir / 'MacFoundry.app' if args.build_dir is not None else args.app
        if app is None:
            parser.error('--app is required to sign or verify an existing bundle')
        if args.verify:
            if args.installed_app is not None:
                _verify_installed(args.installed_app, app, args.identity, subprocess.run)
            result = verify_manager(app, fingerprint=args.identity)
        else:
            result = sign_manager(app, args.identity, build=args.build_dir is not None, installed=args.installed_app)
        if args.installed_app is not None:
            print('Manager and Finder Sync match the installed Manager leaf certificate.')
        print(result, end='')
        return 0
    except (SigningError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'Manager signing/verification failed: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
