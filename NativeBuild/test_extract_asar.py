#!/usr/bin/env python3
"""Synthetic regression coverage for packed ASAR extraction; no vendor assets."""
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
import unittest

from extract_asar import MAX_DEPTH, MAX_HEADER_SIZE, extract_asar


def encoded_archive(header_json, payload=b""):
    padding = b"\0" * (-len(header_json) % 4)
    header_size = 8 + len(header_json) + len(padding)
    return (struct.pack("<4I", 4, header_size, header_size - 4, len(header_json))
            + header_json + padding + payload)


def archive_bytes(header, payload=b""):
    return encoded_archive(json.dumps(header, separators=(",", ":")).encode("utf-8"), payload)


class AsarSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.archive = self.root / "app.asar"
        self.output = self.root / "app"

    def tearDown(self):
        self.temporary.cleanup()

    def reject_bytes(self, data):
        self.archive.write_bytes(data)
        with self.assertRaises(ValueError):
            extract_asar(self.archive, self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.output.is_symlink())
        self.assertEqual(set(self.root.iterdir()), {self.archive})

    def test_complete_tree_and_modes(self):
        header = {"files": {
            "first": {"size": 1, "offset": "0"},
            "nested": {"files": {"run": {"size": 3, "offset": "1", "executable": True}}},
            "empty": {"size": 0, "offset": "4"},
            "empty-directory": {"files": {}},
        }}
        self.archive.write_bytes(archive_bytes(header, b"abcd"))
        extract_asar(self.archive, self.output)
        self.assertEqual({p.relative_to(self.output).as_posix() for p in self.output.rglob("*")},
                         {"first", "nested", "nested/run", "empty", "empty-directory"})
        self.assertEqual((self.output / "first").read_bytes(), b"a")
        self.assertEqual((self.output / "nested/run").read_bytes(), b"bcd")
        self.assertEqual((self.output / "empty").read_bytes(), b"")
        self.assertTrue((self.output / "empty-directory").is_dir())
        self.assertEqual(stat.S_IMODE((self.output / "first").stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.output / "nested/run").stat().st_mode), 0o755)

    def test_reject_unsafe_paths(self):
        for name in ("", ".", "..", "/absolute", "../outside", "a/b", "a\\b", "C:drive",
                     "nul\0byte", "new\nline", "\ud800", "a" * 256):
            with self.subTest(name=name):
                self.reject_bytes(archive_bytes({"files": {name: {"size": 0, "offset": "0"}}}))

    def test_reject_links_unpacked_special_and_unknown_entries(self):
        entries = [
            {"link": "../outside"},
            {"size": 1, "unpacked": True},
            {"size": 0, "offset": "0", "unpacked": False},
            {"size": 0, "offset": "0", "mode": stat.S_IFCHR},
            {"size": 0, "offset": "0", "unknown": True},
            {"files": {}, "size": 0, "offset": "0"},
            {"files": []},
            [],
            None,
        ]
        for entry in entries:
            with self.subTest(entry=entry):
                self.reject_bytes(archive_bytes({"files": {"entry": entry}}))

    def test_reject_duplicate_json_keys(self):
        headers = [
            b'{"files":{"a":{"size":1,"offset":"0"},"a":{"size":1,"offset":"1"}}}',
            b'{"files":{"a":{"size":1,"size":2,"offset":"0"}}}',
            b'{"files":{},"files":{}}',
        ]
        for header in headers:
            with self.subTest(header=header):
                self.reject_bytes(encoded_archive(header, b"ab"))

    def test_reject_invalid_file_metadata(self):
        entries = [{"size": size, "offset": "0"} for size in (-1, True, 0.5, None, 2 ** 80)]
        entries += [{"size": 0, "offset": offset}
                    for offset in (0, True, "-1", "+1", "1.0", "1e0", "00", "1" * 21)]
        entries += [{"size": 0, "offset": "0", "executable": value} for value in (1, "true", None)]
        for entry in entries:
            with self.subTest(entry=entry):
                self.reject_bytes(archive_bytes({"files": {"file": entry}}))

    def test_reject_out_of_bounds_overlapping_and_missing_payload(self):
        cases = [
            ({"file": {"size": 2, "offset": "0"}}, b"a"),
            ({"file": {"size": 0, "offset": "1"}}, b""),
            ({"file": {"size": 1, "offset": "1"}}, b"a"),
            ({"file": {"size": 1, "offset": "1"}}, b"ab"),
            ({"file": {"size": 1, "offset": "0"}}, b"ab"),
            ({"a": {"size": 1, "offset": "0"}, "b": {"size": 1, "offset": "0"}}, b"a"),
            ({}, b"unclaimed"),
        ]
        for files, payload in cases:
            with self.subTest(files=files, payload=payload):
                self.reject_bytes(archive_bytes({"files": files}, payload))

    def test_reject_invalid_pickle_lengths_and_truncation(self):
        valid = archive_bytes({"files": {}})
        size_payload, header_size, header_payload, json_size = struct.unpack("<4I", valid[:16])
        prefixes = [
            (8, header_size, header_payload, json_size),
            (size_payload, 4, 0, 0),
            (size_payload, MAX_HEADER_SIZE + 4, MAX_HEADER_SIZE, json_size),
            (size_payload, header_size + 1, header_payload + 1, json_size),
            (size_payload, header_size, header_payload - 4, json_size),
            (size_payload, header_size, header_payload, header_size),
            (size_payload, header_size, header_payload, 0),
            (size_payload, header_size, header_payload, json_size - 4),
        ]
        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                self.reject_bytes(struct.pack("<4I", *prefix) + valid[16:])
        for data in (b"", valid[:15], valid[:16], valid[:-1]):
            with self.subTest(data=data):
                self.reject_bytes(data)
        padded = encoded_archive(b'{"files": {}}')
        self.reject_bytes(padded[:-1] + b"x")

    def test_reject_invalid_json_and_root(self):
        for header in (b"{", b"[]", b'{"files":[]}', b'{"files":{},"link":"x"}',
                       b'{"files":{"x":NaN}}', b'{"files":{"\xff":{}}}'):
            with self.subTest(header=header):
                self.reject_bytes(encoded_archive(header))

    def test_reject_excessive_directory_depth(self):
        header = {"files": {}}
        for _ in range(MAX_DEPTH + 1):
            header = {"files": {"d": header}}
        self.reject_bytes(archive_bytes(header))

    def test_refuse_existing_output_without_changes(self):
        self.archive.write_bytes(archive_bytes({"files": {}}))
        self.output.mkdir()
        sentinel = self.output / "keep"
        sentinel.write_bytes(b"unchanged")
        with self.assertRaises(ValueError):
            extract_asar(self.archive, self.output)
        self.assertEqual(sentinel.read_bytes(), b"unchanged")

    def test_refuse_dangling_output_link(self):
        self.archive.write_bytes(archive_bytes({"files": {}}))
        self.output.symlink_to(self.root / "outside", target_is_directory=True)
        with self.assertRaises(ValueError):
            extract_asar(self.archive, self.output)
        self.assertTrue(self.output.is_symlink())
        self.assertFalse((self.root / "outside").exists())

    def test_refuse_linked_or_special_input(self):
        regular = self.root / "regular.asar"
        regular.write_bytes(archive_bytes({"files": {}}))
        self.archive.symlink_to(regular)
        with self.assertRaises(ValueError):
            extract_asar(self.archive, self.output)
        self.archive.unlink()
        self.archive.mkdir()
        with self.assertRaises(ValueError):
            extract_asar(self.archive, self.output)
        self.archive.rmdir()
        os.mkfifo(self.archive)
        with self.assertRaises(ValueError):
            extract_asar(self.archive, self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
