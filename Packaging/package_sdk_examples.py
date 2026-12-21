# This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
"""Build the standalone SDK examples archive, independent of App packaging."""

import gzip
import io
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SHARED = {"LICENSE", "SDK/include/ew_module_sdk.h"}
EXAMPLES = {
    "reading_width": {"Makefile", "README.md", "host.m", "plugin.m", "window.h", "window.m", "test.m"},
    "dock_observer": {"Makefile", "host.c", "plugin.c", "observer.h", "dock.m"},
}
FIXTURE = {"build.mk", "ZeroSlotFixture.m", "Info.plist", "InfoB.plist"}


def collect_sources():
    sources = {}
    for example, files in EXAMPLES.items():
        directory = f"SDK/examples/{example}"
        subprocess.run(["make", "-C", directory, "source-kit"], cwd=ROOT, check=True, stdout=sys.stderr)
        kit = ROOT / directory / "build" / (example.replace("_", "-") + "-source.tar.gz")
        remaining = SHARED | {f"{directory}/{name}" for name in files}
        if example == "dock_observer":
            remaining.update(f"Verification/ZeroSlotFixture/{name}" for name in FIXTURE)
        with tarfile.open(kit, "r:gz") as archive:
            for member in archive:
                name = member.name
                if not member.isfile() or name not in remaining:
                    raise ValueError(f"{kit}: unexpected member {name}")
                remaining.remove(name)
                with archive.extractfile(member) as source:
                    data = source.read()
                if sources.setdefault(name, data) != data:
                    raise ValueError(f"source kits disagree on {name}")
        if remaining:
            raise ValueError(f"{kit}: missing {sorted(remaining)}")
    return sources


def main():
    version = (ROOT / "VERSION").read_text().strip()
    info = plistlib.loads((ROOT / "Apps/MacFoundryApp/Resources/Info.plist").read_bytes())
    if version != info["CFBundleShortVersionString"]:
        raise ValueError("VERSION does not match App CFBundleShortVersionString")
    build = info["CFBundleVersion"]
    if not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value) for value in (version, build)):
        raise ValueError("Invalid SDK archive version or build number")
    output = ROOT / "build" / f"MacFoundry-SDK-Examples-{version}-{build}.tar.gz"

    sources = collect_sources()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        path = Path(tmp) / output.name
        with path.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
                for name in sorted(sources):
                    member = tarfile.TarInfo(name)
                    member.size = len(sources[name])
                    archive.addfile(member, io.BytesIO(sources[name]))
        path.replace(output)
    print(output)


if __name__ == "__main__":
    main()
