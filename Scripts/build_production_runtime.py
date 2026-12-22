#!/usr/bin/env python3
"""Build a new CLI-SDK from the extracted signed Manager source revision on Apple Silicon.

Run this tool from the packaging checkout, not from the archived source tree.
The output directory must not exist. Manager build and signing are never invoked.
"""
import argparse
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
import build_ecosystem_modules
import check_release_catalog as release
import package_release as package


def build(source, output):
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise RuntimeError('Production CLI-SDK requires native Apple Silicon macOS and Xcode')
    source = release._directory(source.resolve(strict=True))
    output = output.parent.resolve(strict=True) / output.name
    if output.exists() or output.is_symlink():
        raise FileExistsError(f'Output already exists: {output}')
    if output.is_relative_to(source) or any(part.lower().endswith('.app') for part in output.parts):
        raise ValueError('Choose a destination outside the source and App bundles')

    # Never reuse build products, virtual environments or an installed runtime.
    # The repository makefiles use unquoted CURDIR, so keep the build path simple.
    with tempfile.TemporaryDirectory(dir='/private/tmp', suffix='.noindex') as work:
        root = Path(work)
        package.stage_release_tree(source, root, binaries=())
        if release._source_digest(root) != package.PRODUCTION_SOURCE_SHA256:
            raise ValueError(f'Expected unmodified release sources from {package.PRODUCTION_COMMIT}')
        subprocess.run(['make', 'catalog', 'preflight', 'dock-observer', 'dock-zero-slot',
                        'window-enhancer', 'frida-probes'], cwd=root, check=True)
        index = build_ecosystem_modules.build_modules(root, source_commit=package.PRODUCTION_COMMIT)
        # Bind the other make outputs to this same clean build before copying.
        index['runtimeSHA256'] = {name: package.sha256_file(root / name)
                                  for name in package.OPTIONAL_BUILD_ARTIFACTS if (root / name).is_file()}
        (root / release.INDEX).write_text(json.dumps(index, indent=2) + '\n', encoding='utf-8')
        with tempfile.TemporaryDirectory(dir=output.parent, suffix='.noindex') as staging:
            pending = Path(staging) / 'CLI-SDK'
            package.stage_release_tree(root, pending)
            package.check_production_runtime(pending)
            pending.rename(output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--source-root', type=Path, required=True,
                        help=f'Extracted git archive of {package.PRODUCTION_COMMIT}')
    parser.add_argument('--output-dir', type=Path, required=True, help='New CLI-SDK directory')
    args = parser.parse_args()
    try:
        output = build(args.source_root, args.output_dir)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(f'Production CLI-SDK: {output}')


if __name__ == '__main__':
    main()
