#!/usr/bin/env python3
"""Atomic rollback of harness/base.yaml from harness/committed/."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write to a temp file in the same directory, then atomically replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".rollback_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def load_manifest(committed_dir: Path) -> dict[str, Any]:
    manifest_path = committed_dir / "manifest.json"
    if manifest_path.exists():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    files = sorted(committed_dir.glob("*.yaml"))
    return {
        "active_version": None,
        "history": [{"version": f.stem, "file": f.name} for f in files],
    }


def resolve_version(committed_dir: Path, version: str | None) -> tuple[str, Path, dict[str, Any]]:
    manifest = load_manifest(committed_dir)
    history = manifest.get("history", [])
    if not history:
        raise FileNotFoundError(f"No committed versions found in {committed_dir}")

    if version is None or version == "previous":
        active = manifest.get("active_version")
        active_idx = next((i for i, h in enumerate(history) if h["version"] == active), len(history) - 1)
        if active_idx <= 0:
            raise ValueError("No previous committed version available to roll back to.")
        entry = history[active_idx - 1]
    else:
        entry = next((h for h in history if h["version"] == version), None)
        if entry is None:
            raise FileNotFoundError(f"Version '{version}' not found in committed history.")

    src = committed_dir / entry["file"]
    if not src.is_file():
        raise FileNotFoundError(f"Committed snapshot missing: {src}")
    return entry["version"], src, manifest


def rollback(version: str | None = None, root: Path = ROOT) -> dict[str, Any]:
    base_yaml = root / "harness" / "base.yaml"
    committed_dir = root / "harness" / "committed"
    sha_before = sha256_file(base_yaml) if base_yaml.exists() else None

    # Any resolution/IO failure above or before atomic_write leaves base.yaml unchanged.
    version_id, src_path, manifest = resolve_version(committed_dir, version)
    src_bytes = src_path.read_bytes()
    expected_sha = sha256_bytes(src_bytes)

    atomic_write_bytes(base_yaml, src_bytes)
    sha_after = sha256_file(base_yaml)
    if sha_after != expected_sha:
        raise IOError(f"Post-rollback hash mismatch: {sha_after} != {expected_sha}")

    # Update manifest active_version atomically as well.
    manifest["active_version"] = version_id
    atomic_write_bytes(
        committed_dir / "manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )

    return {
        "rolled_back": True,
        "restored_version": version_id,
        "source_file": str(src_path.relative_to(root)),
        "sha256_before": sha_before,
        "sha256_after": sha_after,
        "sha256_source": expected_sha,
        "matches_source": sha_after == expected_sha,
        "changed_from_before": sha_after != sha_before,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Atomically roll back harness/base.yaml")
    parser.add_argument("version", nargs="?", default=None, help="Version id to restore (default: previous)")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root directory")
    args = parser.parse_args()

    try:
        result = rollback(args.version, args.root.resolve())
    except Exception as exc:
        print(json.dumps({"rolled_back": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
