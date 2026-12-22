#!/usr/bin/env python3
"""Stage an existing signed Manager/Finder Sync without rebuilding or signing.

The default output contains only MacFoundry.app, not an installable replacement
pair. Supply the full --cli-sdk from build_production_runtime.py to stage a pair.
The printed inventory digest is not replacement approval.
"""
import argparse
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
import check_release_catalog as release
import replace_manager as manager
import sign_manager as signing

ROOT = Path(__file__).resolve().parents[1]
VERSION = 'v' + (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
BUILD = '9'


def check_inputs(app, cli_sdk, fingerprint):
    release._release_version(ROOT, app, VERSION)
    host = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    resources = ROOT / 'Apps/MacFoundryApp/Resources'
    finder = plistlib.loads((ROOT / 'Apps/FinderSync/Info.plist').read_bytes())
    if host.get('CFBundleVersion') != BUILD or host != plistlib.loads((resources / 'Info.plist').read_bytes()):
        raise ValueError(f'Expected formal Manager {VERSION} ({BUILD}) metadata')
    finder.update({key: host[key] for key in ('CFBundleVersion', 'CFBundleShortVersionString', 'LSMinimumSystemVersion')})
    nested = app / signing.FINDER_PATH / 'Contents/Info.plist'
    if plistlib.loads(release._regular_file(nested).read_bytes()) != finder:
        raise ValueError('Unexpected Finder Sync release metadata')
    if cli_sdk is not None:
        return manager.check_pair(app, cli_sdk, fingerprint)

    tree = release._tree_inventory(app)
    files = {'Contents/Resources/EcosystemCatalog.json', 'Contents/Resources/MacFoundry.icns'}
    for bundle, info in ((app, host), (app / signing.FINDER_PATH, finder)):
        contents = bundle / 'Contents'
        binary = contents / 'MacOS' / info['CFBundleExecutable']
        manager.executable(binary)
        files.update(str(path.relative_to(app)) for path in
                     (binary, contents / 'Info.plist', contents / '_CodeSignature/CodeResources'))
    if {name for name, item in tree.items() if item[0] != 'directory'} != files or 'Contents/Resources/runtime' in tree:
        raise ValueError('Incomplete Manager or additional bundled components')
    for name in files:
        if not release._regular_file(app / name).stat().st_size:
            raise ValueError(f'Empty bundle file: {name}')
    if (app / 'Contents/Resources/EcosystemCatalog.json').read_bytes() != (ROOT / release.RESOURCE).read_bytes():
        raise ValueError('Wrong Manager catalog')
    signing.verify_manager(app, fingerprint=fingerprint)
    return [tree]


def stage(app, output, fingerprint, cli_sdk=None):
    app = release._directory(app.absolute())
    if cli_sdk is not None:
        cli_sdk = release._directory(cli_sdk.absolute())
    output = output.absolute()
    release._directory(output.parent)
    if output.exists() or output.is_symlink():
        raise FileExistsError(f'Output already exists: {output}')
    sources = {'MacFoundry.app': app}
    if cli_sdk is not None:
        sources['CLI-SDK'] = cli_sdk
    if any(output.is_relative_to(path) for path in sources.values()):
        raise ValueError('Output must be outside staging inputs')
    original = check_inputs(app, cli_sdk, fingerprint)
    with tempfile.TemporaryDirectory(dir=output.parent, suffix='.noindex') as temp:
        pending = Path(temp) / 'release'
        pending.mkdir()
        for name, source in sources.items():
            manager.copy(source, pending / name)
        staged = check_inputs(pending / 'MacFoundry.app', pending / 'CLI-SDK' if cli_sdk else None, fingerprint)
        if staged != original:
            raise ValueError('Staged release differs from verified inputs')
        pending.rename(output)
    return manager.digest(staged)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--app', required=True, type=Path)
    parser.add_argument('--identity', required=True, help='Approved 40-hex leaf certificate fingerprint')
    parser.add_argument('--cli-sdk', type=Path, help='Complete production CLI-SDK matching the signed Manager')
    parser.add_argument('--output-dir', required=True, type=Path, help='New directory under an existing parent')
    args = parser.parse_args(argv)
    try:
        digest = stage(args.app, args.output_dir, args.identity, args.cli_sdk)
    except (OSError, ValueError, RuntimeError, SyntaxError, plistlib.InvalidFileException, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    label = 'Production pair' if args.cli_sdk else 'App only'
    print(f'{label} inventory SHA-256: {digest}')


if __name__ == '__main__':
    main()
