"""Fail the build when a tracked file holds a secret-looking value or an internal hostname."""

import pathlib
import re
import subprocess
import sys

SECRET_PATTERNS = [
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"hvs\.[A-Za-z0-9_-]{20,}"),
    re.compile(r"br_[A-Za-z0-9_-]{43}"),
]
INTERNAL_PATTERNS = [
    re.compile(r"192\.168\.\d{1,3}\.\d{1,3}"),
    re.compile(r"\.lan\b"),
]


def tracked_files() -> list[str]:
    output = subprocess.run(["git", "ls-files"], check=True, capture_output=True, text=True)
    return output.stdout.splitlines()


def findings_in(path: str) -> list[str]:
    text = pathlib.Path(path).read_text(encoding="utf-8", errors="ignore")
    hits = []
    for pattern in SECRET_PATTERNS + INTERNAL_PATTERNS:
        if pattern.search(text):
            hits.append(f"{path}: matches {pattern.pattern}")
    return hits


def main() -> int:
    hits = [hit for path in tracked_files() if path != "scripts/check_public.py" for hit in findings_in(path)]
    for hit in hits:
        print(hit, file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
