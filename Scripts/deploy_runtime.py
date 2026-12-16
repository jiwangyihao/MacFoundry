#!/usr/bin/env python3
"""Atomically update only the external MacFoundry Python runtime; never build or sign an App."""
import argparse
import ast
import os
from pathlib import Path
import sys
import tempfile


def deploy_runtime(repo_root, install_root):
    source = Path(repo_root).resolve() / 'Runtime/ew_framework'
    root = Path(install_root).resolve()
    if any(part.lower().endswith('.app') for part in root.parts):
        raise ValueError('Runtime-only deployment cannot modify a signed App bundle or its embedded resources')
    destination = root / 'Runtime/ew_framework'
    # Validate the complete code payload before touching any installed file.
    payload = {}
    for path in sorted(source.glob('*.py')):
        data = path.read_bytes()
        ast.parse(data, filename=str(path))
        payload[path.name] = data
    if not payload or '__init__.py' not in payload:
        raise ValueError('Source is not a MacFoundry Python runtime package')
    destination.mkdir(parents=True, exist_ok=True)
    priority = ('observer_identity.py', 'launchagent.py', 'app_observer_session.py', 'daemon.py', 'ewctl.py')
    names = [name for name in priority if name in payload] + [name for name in payload if name not in priority]
    changed = []
    for name in names:
        target = destination / name
        data = payload[name]
        if target.is_file() and target.read_bytes() == data:
            continue
        fd, temporary = tempfile.mkstemp(prefix=f'.{name}-', dir=destination)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        changed.append(name)
    obsolete = destination / 'observer_app.py'
    if obsolete.exists() and 'observer_app.py' not in payload:
        obsolete.unlink()
        changed.append('removed:observer_app.py')
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--install-root', type=Path, default=Path.home()/'.local/share/MacFoundry/runtime')
    args = parser.parse_args(argv)
    try:
        changed = deploy_runtime(args.repo_root, args.install_root)
    except (OSError, SyntaxError, ValueError) as exc:
        print(f'Runtime-only deployment failed: {exc}', file=sys.stderr)
        return 2
    print('External runtime updated: ' + (', '.join(changed) if changed else 'already current'))
    print('No Swift build, App signing, embedded resource, policy, admission, or LaunchAgent change was performed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
