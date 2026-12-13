"""Automated open-source hygiene guard for ExtensionWorkbench.

Scans all tracked repository files (via `git ls-files`, or clean directory walk when
running inside a synced mirror without `.git`) and fails immediately if any personal
username path, private dev hostname, internal workspace path, private IPv4 address,
or secret token pattern appears.
"""
import os
from pathlib import Path
import re
import subprocess
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Allowed generic placeholder usernames for documentation and test fixtures.
ALLOWED_USERS_PLACEHOLDERS = frozenset({
    "example", "user", "username", "yourname", "youruser", "alice", "bob", "runner", "Shared",
})

SKIP_DIRS = frozenset({".git", "build", "__pycache__", ".venv", "node_modules"})
SKIP_EXTS = frozenset({"pyc", "o", "d", "dylib", "png", "jpg", "zip", "tar", "gz", "xz"})


def _join(*parts):
    return "".join(parts)


# Construct literal checks dynamically so this test file does not trigger itself.
FORBIDDEN_PATTERNS = (
    ("personal_user_token", re.compile(_join("jw", "yh"), re.I)),
    ("private_dev_host", re.compile(_join("wa", "wa", "-dev"), re.I)),
    ("private_server_path", re.compile(_join("/ro", "ot/dev"))),
    ("private_mac_hostname", re.compile(_join("MacBook-", "Air\\.local"), re.I)),
    ("internal_orchestrator_dir", re.compile(_join("omp-", "managers") + "|" + _join("M17-", "mac-xposed") + "|" + _join("/\\.o", "mp/"))),
    ("bridge_client_id", re.compile(_join("cli", "ent_[0-9a-f]{16,}"), re.I)),
    (
        "private_ipv4",
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    (
        "secret_token_pattern",
        re.compile(
            _join("gh", "p_[A-Za-z0-9]{20,}")
            + "|" + _join("github_", "pat_[A-Za-z0-9_]{20,}")
            + "|" + _join("sk", "-[A-Za-z0-9]{20,}")
            + "|" + _join("AK", "IA[0-9A-Z]{16}")
            + "|" + _join("BEGIN ", "(?:RSA |EC |OPENSSH )?PRIVATE KEY")
        ),
    ),
)

USERS_PATH_RE = re.compile(r"/Users/([A-Za-z0-9._-]+)")


def iter_repo_files(root: Path):
    if (root / ".git").exists():
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            timeout=15,
        )
        if proc.returncode == 0:
            out = []
            for raw in proc.stdout.split(b"\x00"):
                if not raw:
                    continue
                rel = raw.decode("utf-8", errors="replace")
                p = root / rel
                if p.is_file():
                    out.append((rel, p))
            return sorted(out)
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            if ext in SKIP_EXTS:
                continue
            p = Path(dirpath) / fn
            if p.is_file():
                out.append((str(p.relative_to(root)), p))
    return out


class OpenSourceHygieneTests(unittest.TestCase):
    def test_zero_personal_paths_hostnames_private_ips_or_secrets(self):
        files = iter_repo_files(REPO_ROOT)
        self.assertGreater(len(files), 20, "Expected tracked repository files to scan")
        violations = []
        for rel, path in files:
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="ignore")
            for rule_name, rx in FORBIDDEN_PATTERNS:
                for m in rx.finditer(text):
                    line_no = text.count("\n", 0, m.start()) + 1
                    violations.append(f"{rel}:{line_no}: [{rule_name}] {m.group(0)!r}")
            for m in USERS_PATH_RE.finditer(text):
                username = m.group(1)
                if username not in ALLOWED_USERS_PLACEHOLDERS:
                    line_no = text.count("\n", 0, m.start()) + 1
                    violations.append(f"{rel}:{line_no}: [non_placeholder_users_path] /Users/{username}")
        self.assertEqual(
            violations,
            [],
            "Open-source hygiene violations detected:\n" + "\n".join(violations[:40]),
        )

    def test_license_is_intact_mpl_2_0(self):
        lic = REPO_ROOT / "LICENSE"
        self.assertTrue(lic.is_file(), "Root LICENSE file missing")
        text = lic.read_text(encoding="utf-8")
        self.assertIn("Mozilla Public License Version 2.0", text)
        self.assertIn("Exhibit B", text)
        self.assertGreater(len(text.splitlines()), 350)


if __name__ == "__main__":
    unittest.main()
