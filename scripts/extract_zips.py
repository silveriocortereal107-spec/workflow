#!/usr/bin/env python3
"""Safely extract ZIP files added or updated by the triggering push."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

REPO = Path.cwd().resolve()
OUTPUT_ROOT = REPO / "unzipped"
MAX_ENTRIES = 10_000
MAX_UNCOMPRESSED_BYTES = 1_000_000_000


def changed_zip_paths(event_path: Path) -> list[Path]:
    event = json.loads(event_path.read_text(encoding="utf-8"))
    before = event.get("before", "")
    after = event.get("after", "")
    if not re.fullmatch(r"[0-9a-f]{40}", after):
        raise ValueError("Push event does not contain a valid 'after' commit SHA")

    if before and set(before) != {"0"}:
        if not re.fullmatch(r"[0-9a-f]{40}", before):
            raise ValueError("Push event contains an invalid 'before' commit SHA")
        command = ["git", "diff", "--name-only", "-z", "--diff-filter=AM", before, after, "--"]
    else:
        command = [
            "git", "diff-tree", "--root", "--no-commit-id", "-r", "--name-only",
            "-z", "--diff-filter=AM", after, "--",
        ]

    result = subprocess.run(command, check=True, capture_output=True)
    paths = []
    for raw_path in result.stdout.split(b"\0"):
        if not raw_path:
            continue
        path = Path(os.fsdecode(raw_path))
        if path.suffix.lower() != ".zip" or path.parts[0] == "unzipped":
            continue
        paths.append(path)
    return paths


def safe_member_path(name: str) -> PurePosixPath:
    if not name or "\\" in name or name.startswith("/"):
        raise ValueError(f"Unsafe ZIP member path: {name!r}")
    parts = name.rstrip("/").split("/")
    if not parts or any(part in ("", ".", "..") for part in parts) or ":" in parts[0]:
        raise ValueError(f"Unsafe ZIP member path: {name!r}")
    return PurePosixPath(*parts)


def extract_archive(archive_path: Path) -> None:
    if archive_path.is_symlink():
        raise ValueError(f"ZIP path must not be a symlink: {archive_path}")
    source = (REPO / archive_path).resolve(strict=True)
    if not source.is_relative_to(REPO) or not source.is_file():
        raise ValueError(f"ZIP path is not a regular file inside the repository: {archive_path}")

    archive_stem = archive_path.with_suffix("")
    if not archive_stem.parts or archive_stem == Path("."):
        raise ValueError(f"ZIP filename does not provide a safe output directory: {archive_path}")
    relative_output = Path("unzipped") / archive_stem
    target = REPO / relative_output
    OUTPUT_ROOT.mkdir(exist_ok=True)
    if OUTPUT_ROOT.is_symlink():
        raise ValueError("The unzipped output directory must not be a symlink")

    current = OUTPUT_ROOT
    for part in relative_output.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Output path contains a symlink: {current}")
    if not target.resolve(strict=False).is_relative_to(OUTPUT_ROOT.resolve()):
        raise ValueError(f"Output path escapes unzipped/: {archive_path}")

    with zipfile.ZipFile(source) as archive:
        members = []
        seen = set()
        total_size = 0
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ValueError(f"ZIP has more than {MAX_ENTRIES} entries: {archive_path}")
        for info in infos:
            member = safe_member_path(info.filename)
            if member in seen:
                raise ValueError(f"ZIP contains duplicate paths: {info.filename!r}")
            seen.add(member)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError(f"ZIP contains a link or special file: {info.filename!r}")
            total_size += info.file_size
            if total_size > MAX_UNCOMPRESSED_BYTES:
                raise ValueError(f"ZIP expands beyond {MAX_UNCOMPRESSED_BYTES} bytes: {archive_path}")
            members.append((info, member))

        with tempfile.TemporaryDirectory(prefix=".extract-", dir=OUTPUT_ROOT) as temp_dir:
            staging = Path(temp_dir) / "payload"
            staging.mkdir()
            for info, member in members:
                destination = staging.joinpath(*member.parts)
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source_file, destination.open("wb") as output_file:
                    shutil.copyfileobj(source_file, output_file)

            if target.is_symlink():
                raise ValueError(f"Output target must not be a symlink: {target}")
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging, target)

    print(f"Extracted {archive_path} to {relative_output}")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: extract_zips.py <push-event.json>")
    for path in changed_zip_paths(Path(sys.argv[1])):
        extract_archive(path)


if __name__ == "__main__":
    main()
