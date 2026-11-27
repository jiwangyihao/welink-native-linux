#!/usr/bin/env python3
"""Safely unpack the packed ASAR format used by the pinned ordinary WeLink app.

Only directories and packed regular files are supported. Links, unpacked files
and unfamiliar entry metadata fail closed rather than producing a partial app.
No Electron, Node.js or vendor code is loaded.
"""
import json
import os
from pathlib import Path
import re
import stat
import struct
import tempfile


MAX_HEADER_SIZE = 16 * 1024 * 1024
MAX_ENTRIES = 100_000
MAX_DEPTH = 64


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate ASAR header key: {key!r}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"Invalid ASAR JSON constant: {value}")


def read_header(source, archive_size):
    prefix = source.read(16)
    if len(prefix) != 16:
        raise ValueError("Truncated ASAR pickle header")
    size_payload, header_size, header_payload, json_size = struct.unpack("<4I", prefix)
    if (size_payload != 4 or not 8 <= header_size <= MAX_HEADER_SIZE or header_size % 4
            or header_payload != header_size - 4 or not 2 <= json_size <= header_size - 8
            or header_size - 8 - json_size > 3 or 8 + header_size > archive_size):
        raise ValueError("Invalid or oversized ASAR pickle lengths")
    encoded = source.read(header_size - 8)
    if len(encoded) != header_size - 8 or any(encoded[json_size:]):
        raise ValueError("Truncated ASAR header or invalid pickle padding")
    try:
        header = json.loads(encoded[:json_size].decode("utf-8"), object_pairs_hook=unique_object,
                            parse_constant=reject_constant)
    except (UnicodeError, RecursionError) as error:
        raise ValueError("Invalid or excessively nested ASAR JSON header") from error
    if not isinstance(header, dict) or set(header) != {"files"} or not isinstance(header["files"], dict):
        raise ValueError("ASAR header must contain a directory tree")
    return header, 8 + header_size


def entry_name(name):
    if (not isinstance(name, str) or not name or name in (".", "..")
            or any(character in name for character in ("/", "\\", ":"))
            or any(ord(character) < 32 or ord(character) == 127 for character in name)):
        raise ValueError(f"Unsafe ASAR path component: {name!r}")
    try:
        length = len(name.encode("utf-8"))
    except UnicodeError as error:
        raise ValueError("Invalid Unicode in ASAR filename") from error
    if length > 255:
        raise ValueError("ASAR path component exceeds filesystem limits")
    return name


def plan_entries(header, data_size):
    directories = []
    files = []
    pending = [((), header)]
    count = 0
    while pending:
        parts, entry = pending.pop()
        count += 1
        if count > MAX_ENTRIES or len(parts) > MAX_DEPTH:
            raise ValueError("ASAR entry count or depth exceeds limits")
        if len("/".join(parts).encode("utf-8")) > 4095:
            raise ValueError("ASAR path exceeds filesystem limits")
        if not isinstance(entry, dict):
            raise ValueError("Invalid ASAR entry")
        relative = Path(*parts)
        if set(entry) == {"files"} and isinstance(entry["files"], dict):
            if parts:
                directories.append(relative)
            for name, child in entry["files"].items():
                pending.append(((*parts, entry_name(name)), child))
            if len(pending) + count > MAX_ENTRIES:
                raise ValueError("ASAR entry count exceeds limits")
            continue
        if not {"size", "offset"} <= set(entry) <= {"size", "offset", "executable"}:
            raise ValueError(f"Unsupported ASAR entry (only packed regular files/directories): {relative}")
        size = entry["size"]
        offset = entry["offset"]
        executable = entry.get("executable", False)
        if (type(size) is not int or size < 0 or type(executable) is not bool
                or not isinstance(offset, str) or re.fullmatch(r"0|[1-9][0-9]{0,19}", offset) is None):
            raise ValueError(f"Invalid ASAR file metadata: {relative}")
        offset = int(offset)
        if offset > data_size or size > data_size - offset:
            raise ValueError(f"ASAR file is outside the packed payload: {relative}")
        files.append((relative, offset, size, executable))
    # Reject overlapping extents and unaccounted data, not just out-of-bounds
    # reads. The pinned format packs all file bytes contiguously without holes.
    end = 0
    for offset, size in sorted((offset, size) for _, offset, size, _ in files if size):
        if offset != end:
            raise ValueError("ASAR packed files overlap or leave unaccounted data")
        end = offset + size
    if end != data_size:
        raise ValueError("ASAR has unaccounted trailing payload")
    return directories, files


def extract_asar(archive, output):
    """Validate every entry, then atomically publish a complete new directory."""
    archive = Path(archive)
    output = Path(output).absolute()
    if archive.is_symlink() or not archive.is_file():
        raise ValueError("ASAR input must be a regular file, not a symlink")
    if output.exists() or output.is_symlink():
        raise ValueError(f"Refusing to overwrite ASAR output: {output}")
    with archive.open("rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("ASAR input must be a regular file")
        header, data_offset = read_header(source, info.st_size)
        directories, files = plan_entries(header, info.st_size - data_offset)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".asar-") as temporary:
            staging = Path(temporary) / "app"
            staging.mkdir(mode=0o700)
            for relative in directories:
                (staging / relative).mkdir()
            for relative, offset, size, executable in files:
                destination = staging / relative
                source.seek(data_offset + offset)
                with destination.open("xb") as target:
                    remaining = size
                    while remaining:
                        chunk = source.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError(f"Truncated ASAR file: {relative}")
                        target.write(chunk)
                        remaining -= len(chunk)
                destination.chmod(0o755 if executable else 0o644)
            if output.exists() or output.is_symlink():
                raise ValueError(f"ASAR output appeared during extraction: {output}")
            staging.rename(output)
