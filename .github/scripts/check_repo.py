"""Repository guard: required files, canonical license, plain-ASCII docs.

Runs in CI with no network access and no third-party packages.
"""

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CANONICAL_APACHE_BLOB = "d645695673349e3947e8e5ae42332d0ac3164cd7"
REQUIRED = [
    "README.md",
    "LICENSE",
    "NOTICE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "SUPPORT.md",
    "CHANGELOG.md",
    "CITATION.cff",
    "ROADMAP.md",
    "docs/framework.md",
    ".github/CODEOWNERS",
    "AGENTS.md",
]
TEXT_SUFFIXES = {".md", ".yml", ".yaml", ".cff", ".py", ".json", ".tf", ".toml"}


def blob_sha(data: bytes) -> str:
    data = data.replace(b"\r\n", b"\n")
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [ROOT / line for line in out.stdout.splitlines() if line]


def main() -> int:
    errors = []
    for rel in REQUIRED:
        if not (ROOT / rel).is_file():
            errors.append(f"missing required file: {rel}")
    license_path = ROOT / "LICENSE"
    if license_path.is_file():
        sha = blob_sha(license_path.read_bytes())
        if sha != CANONICAL_APACHE_BLOB:
            errors.append(f"LICENSE is not the canonical Apache-2.0 text (blob {sha})")
    for path in tracked_files():
        if path.suffix not in TEXT_SUFFIXES or not path.is_file():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            bad = [c for c in line if ord(c) > 127]
            if bad:
                errors.append(f"{path.relative_to(ROOT)}:{lineno}: non-ASCII {bad[0]!r}")
    for e in errors:
        print(f"ERROR {e}")
    print(f"checked {len(REQUIRED)} required files and the license; {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
