# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Exercise existing, signed batch-three images in our unordered AppKit fixture."""
import hashlib
import json
from pathlib import Path
import tempfile

from run import HERE, HOST, NAMES, OUT, app, run


def verify():
    hashes = {}
    for name in NAMES:
        package = OUT / name
        manifest = json.loads((package / 'module.json').read_text())
        if HOST not in {t['bundleId'] for t in manifest['targets']}:
            raise ValueError(f'{name} does not declare {HOST}')
        image = package / f'lib{name}.dylib'
        if manifest['entryDylib'] != image.name:
            raise ValueError(f'Unexpected image for {name}')
        run('codesign', '--verify', '--strict', image)
        hashes[manifest['id']] = hashlib.sha256(image.read_bytes()).hexdigest()
    evidence = Path(tempfile.mkdtemp(prefix='offscreen-', dir=OUT))
    print(f'Evidence: {evidence}', flush=True)
    for arch in ('arm64', 'arm64e'):
        dest = evidence / arch
        dest.mkdir()
        fixture = app('BatchThreeOffscreen', arch, HERE / 'Fixture.m')
        result = json.loads(run(fixture, '--offscreen', OUT, dest))
        if result['hostBundleId'] != HOST or result['architecture'] != arch:
            raise RuntimeError('Wrong host or architecture')
        if (dest / 'batch3-scratch.txt').exists():
            raise RuntimeError('Scratch document was not removed')
        result['sha256'] = hashes
        (dest / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(arch, 'actions:', result['actions'], 'samples:', len(result['trace']), result['trace'][-1], flush=True)


if __name__ == '__main__':
    verify()
