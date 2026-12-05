#!/usr/bin/env python3
"""Derive requirements-patchright.lock from uv.lock and requirements-login.lock.

Keeping patchright and its transitive dependencies in a dedicated hash-locked file lets
Dockerfile.login cache the Chromium browser installation ahead of unrelated Python
dependency updates.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def patchright_closure(uv_lock: Path) -> set[str]:
    data = tomllib.loads(uv_lock.read_text(encoding="utf-8"))
    packages: dict[str, list[dict]] = {}
    for entry in data.get("package", []):
        packages.setdefault(normalize(entry["name"]), []).append(entry)
    if "patchright" not in packages:
        raise ValueError(f"patchright not found in {uv_lock}")

    seen: set[str] = set()
    stack = ["patchright"]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for entry in packages.get(current, []):
            for dep in entry.get("dependencies", []):
                dep_name = normalize(dep["name"])
                if dep_name not in seen:
                    stack.append(dep_name)
    return seen


def parse_lock_blocks(login_lock: Path) -> dict[str, tuple[str, list[str]]]:
    blocks: dict[str, tuple[str, list[str]]] = {}
    current_name: str | None = None
    current_spec: str = ""
    current_hashes: list[str] = []

    def flush() -> None:
        nonlocal current_name, current_spec, current_hashes
        if current_name is not None:
            if current_name in blocks:
                raise ValueError(f"Duplicate package entry for {current_name} in {login_lock}")
            blocks[current_name] = (current_spec, current_hashes)
            current_name = None
            current_spec = ""
            current_hashes = []

    for raw in login_lock.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():
            flush()
            spec = stripped.rstrip("\\").strip()
            match = re.match(r"^([A-Za-z0-9_.-]+)==", spec)
            if not match:
                raise ValueError(f"Unexpected requirement line in {login_lock}: {raw!r}")
            current_name = normalize(match.group(1))
            current_spec = spec
            current_hashes = []
        elif stripped.startswith("--hash="):
            if current_name is None:
                raise ValueError(f"Orphan hash line in {login_lock}: {raw!r}")
            current_hashes.append(stripped.rstrip("\\").strip())
    flush()
    return blocks


def render_patchright_lock(uv_lock: Path, login_lock: Path) -> str:
    closure = patchright_closure(uv_lock)
    blocks = parse_lock_blocks(login_lock)
    missing = sorted(closure - blocks.keys())
    if missing:
        raise ValueError(f"Packages missing from {login_lock}: {', '.join(missing)}")

    lines: list[str] = []
    for name in sorted(closure):
        spec, hashes = blocks[name]
        if not hashes:
            raise ValueError(f"Package {name} has no --hash entries in {login_lock}")
        lines.append(f"{spec} \\")
        for idx, h in enumerate(hashes):
            suffix = " \\" if idx < len(hashes) - 1 else ""
            lines.append(f"    {h}{suffix}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uv-lock", type=Path, default=ROOT / "uv.lock")
    parser.add_argument("--login-lock", type=Path, default=ROOT / "requirements-login.lock")
    parser.add_argument("-o", "--output", type=Path)
    args = parser.parse_args(argv)

    rendered = render_patchright_lock(args.uv_lock, args.login_lock)
    if args.output is not None:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
