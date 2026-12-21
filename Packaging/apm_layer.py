#!/usr/bin/env python3
"""Stream kernel overlay whiteouts as portable OCI marker entries."""
import argparse
from pathlib import PurePosixPath
import sys
import tarfile


def relative(name):
    path = PurePosixPath(name)
    if not name or path.is_absolute() or '..' in path.parts or '\\' in name:
        raise ValueError('Unsafe layer archive path: ' + name)
    return path


def normalize(source, destination, core):
    core = relative(core)
    if not core.parts:
        raise ValueError('A specific package core directory is required')
    seen = {}
    converted = set()
    count = 0
    with tarfile.open(fileobj=source, mode='r|') as incoming, \
            tarfile.open(fileobj=destination, mode='w|', format=tarfile.PAX_FORMAT) as outgoing:
        for entry in incoming:
            name = relative(entry.name)
            if entry.ischr() and entry.devmajor == 0 and entry.devminor == 0:
                try:
                    local = name.relative_to(core)
                except ValueError:
                    raise ValueError('Whiteout outside the package core: ' + entry.name) from None
                if not local.parts:
                    raise ValueError('The package core cannot itself be a whiteout')
                marker = str(name.with_name('.wh.' + name.name))
                count += 1
                if marker in seen:
                    if not seen[marker]:
                        raise ValueError('Whiteout marker collides with content: ' + marker)
                    converted.add(marker)
                    continue
                # A fresh header cannot retain device or path-overriding PAX data.
                portable = tarfile.TarInfo(marker)
                portable.mode = 0o644
                portable.uid, portable.gid = entry.uid, entry.gid
                portable.mtime = entry.mtime
                outgoing.addfile(portable)
                seen[marker] = True
                converted.add(marker)
                continue
            if not (entry.isreg() or entry.isdir() or entry.issym() or entry.islnk()):
                raise ValueError('Unsupported special file in APM layer: ' + entry.name)
            if entry.islnk():
                relative(entry.linkname)
            key = str(name)
            empty_file = entry.isreg() and entry.size == 0
            if key in converted:
                if not empty_file:
                    raise ValueError('Whiteout marker collides with content: ' + key)
                continue
            seen[key] = empty_file
            if entry.isreg():
                with incoming.extractfile(entry) as payload:
                    outgoing.addfile(entry, payload)
            else:
                outgoing.addfile(entry)
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core', required=True, help='archive-relative APM package core directory')
    args = parser.parse_args()
    try:
        count = normalize(sys.stdin.buffer, sys.stdout.buffer, args.core)
        # tarfile stops at the first end marker. Let dpkg-deb finish writing
        # record padding and report its decompression status through pipefail.
        while sys.stdin.buffer.read(65536):
            pass
    except (ValueError, tarfile.TarError) as error:
        parser.error(str(error))
    print('Normalized APM whiteouts: ' + str(count), file=sys.stderr)


if __name__ == '__main__':
    main()
