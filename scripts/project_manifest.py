"""Deterministic SHA-256 manifest and external snapshot for the project.

Usage::

    python scripts/project_manifest.py manifest --out diagnostics/manifest.json
    python scripts/project_manifest.py snapshot --dest <external dir>
    python scripts/project_manifest.py verify --manifest <file>

Excluded from both manifest and snapshot: ``.venv``, ``.git``, ``.freebuff``,
``__pycache__``, ``.pytest_cache``, ``.rollback`` (snapshots live there) and
byte-code/cache artefacts.  Everything else (source, tests, docs, config,
state, datasets, reports, web UI, packaging) is covered.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_DIRS = {
    ".venv",
    "venv",
    ".git",
    ".freebuff",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".rollback",
    "node_modules",
    "build",
    "dist",
    "dist_tmp",
}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}
EXCLUDED_NAMES = {"webui.log", "wheel_webui.log"}


def iter_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # ``build/`` and ``dist*`` are packaging output; they are never part of
        # the audited project state.
        dirnames[:] = sorted(
            name for name in dirnames if name not in EXCLUDED_DIRS
        )
        for name in sorted(filenames):
            if name in EXCLUDED_NAMES:
                continue
            path = Path(dirpath) / name
            if path.suffix in EXCLUDED_SUFFIXES:
                continue
            found.append(path)
    return sorted(found, key=lambda item: item.relative_to(root).as_posix())


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(root: Path) -> dict[str, object]:
    files = []
    for path in iter_files(root):
        stat = path.stat()
        files.append(
            {
                "path": path.relative_to(root).as_posix(),
                "bytes": stat.st_size,
                "sha256": sha256_file(path),
            }
        )
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "root": root.as_posix(),
        "file_count": len(files),
        "manifest_sha256": hashlib.sha256(canonical).hexdigest(),
        "excluded_dirs": sorted(EXCLUDED_DIRS),
        "files": files,
    }


def write_manifest(root: Path, out: Path) -> dict[str, object]:
    manifest = build_manifest(root)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def snapshot(root: Path, dest: Path) -> dict[str, object]:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for path in iter_files(root):
        relative = path.relative_to(root)
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copied += 1
    manifest = write_manifest(dest, dest / "SNAPSHOT_MANIFEST.json")
    source_manifest = write_manifest(root, root / "diagnostics" / "manifest_at_snapshot.json")
    return {
        "snapshot_dir": dest.as_posix(),
        "copied_files": copied,
        "snapshot_file_count": manifest["file_count"],
        "snapshot_manifest_sha256": manifest["manifest_sha256"],
        "source_manifest_sha256": source_manifest["manifest_sha256"],
        "source_file_count": source_manifest["file_count"],
    }


def verify(root: Path, manifest_path: Path) -> int:
    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems: list[str] = []
    for entry in recorded["files"]:
        path = root / entry["path"]
        if not path.is_file():
            problems.append(f"MISSING {entry['path']}")
            continue
        if sha256_file(path) != entry["sha256"]:
            problems.append(f"CHANGED {entry['path']}")
    current = build_manifest(root)
    recorded_paths = {entry["path"] for entry in recorded["files"]}
    for entry in current["files"]:
        if entry["path"] not in recorded_paths:
            problems.append(f"ADDED   {entry['path']}")
    if problems:
        print("\n".join(problems))
        print(f"VERIFY FAILED: {len(problems)} difference(s)")
        return 1
    print(
        f"VERIFY OK: {recorded['file_count']} files match "
        f"({recorded['manifest_sha256']})"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(PROJECT_ROOT))
    sub = parser.add_subparsers(dest="command", required=True)

    manifest_cmd = sub.add_parser("manifest")
    manifest_cmd.add_argument("--out", required=True)

    snapshot_cmd = sub.add_parser("snapshot")
    snapshot_cmd.add_argument("--dest", required=True)

    verify_cmd = sub.add_parser("verify")
    verify_cmd.add_argument("--manifest", required=True)

    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    if args.command == "manifest":
        manifest = write_manifest(root, Path(args.out))
        print(
            f"manifest: {manifest['file_count']} files, "
            f"sha256 {manifest['manifest_sha256']}"
        )
        return 0
    if args.command == "snapshot":
        result = snapshot(root, Path(args.dest).resolve())
        print(json.dumps(result, indent=2))
        return 0
    return verify(root, Path(args.manifest))


if __name__ == "__main__":
    sys.exit(main())
