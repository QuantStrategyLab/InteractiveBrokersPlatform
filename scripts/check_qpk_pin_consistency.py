#!/usr/bin/env python3
"""Check QuantStrategyLab direct git dependency pins.

Guards two failure modes:
- QuantPlatformKit refs, including qsl.toml, must match the expected QPK_PIN.
- Any QuantStrategyLab git dependency appearing in multiple dependency files
  must use one consistent ref across requirements/constraints/pyproject.

Usage: python scripts/check_qpk_pin_consistency.py [--fix] [--from-qsl]
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

QPK_PIN_URL = "https://raw.githubusercontent.com/QuantStrategyLab/QuantPlatformKit/main/QPK_PIN"
QPK_REF_RE = re.compile(r"QuantPlatformKit\.git@([a-f0-9]{40})")
QSL_REF_RE = re.compile(r"github\.com/QuantStrategyLab/([A-Za-z0-9_.-]+)\.git@([A-Za-z0-9._/-]+)")
PINNED_FILE_GLOBS = ("**/requirements*.txt", "**/constraints*.txt", "**/pyproject.toml")


def _extract_pin(raw: str) -> str:
    sha = raw.strip().split()[0]
    if re.fullmatch(r"[a-f0-9]{40}", sha):
        return sha
    raise RuntimeError(f"Invalid QPK_PIN: {sha}")


def read_qsl_pin(root: Path | None = None) -> str:
    qsl_path = (root or Path.cwd()) / "qsl.toml"
    if not qsl_path.is_file():
        raise RuntimeError(f"Missing qsl.toml: {qsl_path}")
    try:
        qsl_sha = tomllib.loads(qsl_path.read_text(encoding="utf-8"))["qsl"]["requires"][
            "quant_platform_kit"
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Invalid qsl.toml QPK pin: {exc}") from exc
    if not isinstance(qsl_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", qsl_sha):
        raise RuntimeError("Invalid qsl.toml QPK pin: expected a 40-character lowercase hex SHA")
    return qsl_sha


def fetch_pin(*, from_qsl: bool = False) -> str:
    if from_qsl:
        return read_qsl_pin()

    configured = os.getenv("QPK_EXPECTED_PIN")
    if configured:
        return _extract_pin(configured)

    errors: list[str] = []
    try:
        with urllib.request.urlopen(QPK_PIN_URL, timeout=10) as response:
            return _extract_pin(response.read().decode())
    except Exception as exc:  # pragma: no cover - fallback path depends on host certs
        errors.append(f"urllib: {exc}")

    try:
        output = subprocess.check_output(["curl", "-fsSL", QPK_PIN_URL], text=True, timeout=10)
        return _extract_pin(output)
    except Exception as exc:
        errors.append(f"curl: {exc}")

    raise RuntimeError("Unable to fetch QPK_PIN: " + "; ".join(errors))


def iter_pinned_files() -> list[Path]:
    paths: dict[str, Path] = {}
    for pattern in PINNED_FILE_GLOBS:
        for path in Path.cwd().glob(pattern):
            if "external" in path.parts:
                continue
            paths[str(path)] = path
    return [paths[name] for name in sorted(paths)]


def main() -> int:
    fix = "--fix" in sys.argv
    from_qsl = "--from-qsl" in sys.argv
    try:
        target = read_qsl_pin() if from_qsl else fetch_pin()
    except RuntimeError as exc:
        if from_qsl:
            print(f"  ❌ {exc}")
            return 1
        raise
    print(f"QPK_PIN: {target[:12]}...")
    errors = 0
    qsl_refs: dict[str, list[tuple[Path, int, str]]] = {}

    for path in iter_pinned_files():
        content = path.read_text(encoding="utf-8")
        updated = content
        for line_no, line in enumerate(content.splitlines(), start=1):
            for repo, ref in QSL_REF_RE.findall(line):
                qsl_refs.setdefault(repo, []).append((path, line_no, ref))
        for match in QPK_REF_RE.finditer(content):
            sha = match.group(1)
            if sha != target:
                errors += 1
                print(f"  ❌ {path}: QPK@{sha[:12]} (expected {target[:12]})")
                if fix:
                    updated = updated.replace(f"QuantPlatformKit.git@{sha}", f"QuantPlatformKit.git@{target}")
                    print("     → fixed")
        if fix and updated != content:
            path.write_text(updated, encoding="utf-8")

    qsl_path = Path.cwd() / "qsl.toml"
    if qsl_path.is_file():
        try:
            qsl_text = qsl_path.read_text(encoding="utf-8")
            qsl_sha = tomllib.loads(qsl_text)["qsl"]["requires"]["quant_platform_kit"]
            if not isinstance(qsl_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", qsl_sha):
                raise ValueError("expected a 40-character QPK SHA")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors += 1
            print(f"  ❌ qsl.toml: invalid QPK pin: {exc}")
        else:
            if qsl_sha != target:
                errors += 1
                print(f"  ❌ qsl.toml: QPK@{qsl_sha[:12]} (expected {target[:12]})")
                if fix:
                    pattern = r'(?ms)(^\[qsl\.requires\][^\[]*?^\s*quant_platform_kit\s*=\s*")' + re.escape(qsl_sha) + r'(")'
                    updated, count = re.subn(pattern, lambda match: match[1] + target + match[2], qsl_text)
                    if count != 1:
                        print("     → unable to safely fix qsl.toml")
                    else:
                        qsl_path.write_text(updated, encoding="utf-8")
                        print("     → fixed")

    for repo, matches in sorted(qsl_refs.items()):
        refs = sorted({ref for _, _, ref in matches})
        if len(refs) <= 1:
            continue
        errors += 1
        print(f"  ❌ inconsistent QuantStrategyLab dependency pin for {repo}:")
        for path, line_no, ref in matches:
            print(f"     {path}:{line_no}: {ref}")

    if errors:
        print(f"\n{errors} dependency pin mismatch(es). Run with --fix to auto-fix QPK refs only.")
        return 1
    print("✅ QuantStrategyLab dependency pins are consistent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
