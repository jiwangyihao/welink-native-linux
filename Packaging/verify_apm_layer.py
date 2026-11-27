#!/usr/bin/env python3
"""Regressions for installable APM layers without losing overlay deletions."""
import io
import tarfile
import unittest

import apm_layer


CORE = 'var/lib/apm/example.native.apm/files/core'


def entry(name, data=b'', kind=tarfile.REGTYPE, link='', device=(0, 0), mode=0o644, pax=None):
    info = tarfile.TarInfo(name)
    info.type, info.mode = kind, mode
    info.linkname = link
    info.devmajor, info.devminor = device
    info.size = len(data) if info.isreg() else 0
    info.pax_headers = pax or {}
    return info, data


def archive(items):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode='w', format=tarfile.PAX_FORMAT) as output:
        for info, data in items:
            output.addfile(info, io.BytesIO(data) if info.isreg() else None)
    result.seek(0)
    return result


def converted(items):
    result = io.BytesIO()
    apm_layer.normalize(archive(items), result, CORE)
    result.seek(0)
    return tarfile.open(fileobj=result, mode='r:')


class LayerTests(unittest.TestCase):
    def test_deleted_files_and_opaque_directories_preserve_payload_and_links(self):
        payload = bytes(range(256)) * 257
        with converted([
            entry(CORE + '/run', payload, mode=0o755),
            entry(CORE + '/alias', kind=tarfile.SYMTYPE, link='run'),
            entry(CORE + '/hardlink', kind=tarfile.LNKTYPE, link=CORE + '/run'),
            entry(CORE + '/removed', kind=tarfile.CHRTYPE),
            entry(CORE + '/opaque', kind=tarfile.DIRTYPE, mode=0o755),
            entry(CORE + '/opaque/.wh..opq', kind=tarfile.CHRTYPE),
            entry(CORE + '/opaque/.wh..wh..opq'),
            entry(CORE + '/opaque/new', b'retained layer content'),
        ]) as output:
            self.assertEqual(output.extractfile(CORE + '/run').read(), payload)
            self.assertEqual(output.getmember(CORE + '/run').mode, 0o755)
            self.assertEqual(output.getmember(CORE + '/alias').linkname, 'run')
            self.assertEqual(output.extractfile(CORE + '/hardlink').read(), payload)
            self.assertEqual(output.extractfile(CORE + '/opaque/new').read(), b'retained layer content')
            self.assertNotIn(CORE + '/removed', output.getnames())
            self.assertNotIn(CORE + '/opaque/.wh..opq', output.getnames())
            for name in (CORE + '/.wh.removed', CORE + '/opaque/.wh..wh..opq'):
                marker = output.getmember(name)
                self.assertTrue(marker.isreg())
                self.assertEqual(marker.size, 0)
                self.assertEqual(output.getnames().count(name), 1)
            self.assertFalse(any(item.isdev() for item in output))

    def test_existing_empty_marker_is_preserved_in_either_archive_order(self):
        whiteout = entry(CORE + '/gone', kind=tarfile.CHRTYPE)
        marker = entry('./' + CORE + '/.wh.gone')
        for items in ([whiteout, marker], [marker, whiteout]):
            with self.subTest(items=items), converted(items) as output:
                self.assertEqual(len(output.getmembers()), 1)
                self.assertEqual(output.getmembers()[0].name.removeprefix('./'), CORE + '/.wh.gone')
                self.assertEqual(output.extractfile(output.getmembers()[0]).read(), b'')

    def test_converted_marker_does_not_retain_a_path_overriding_pax_header(self):
        with converted([entry(CORE + '/old-name', kind=tarfile.CHRTYPE,
                              pax={'path': CORE + '/gone'})]) as output:
            self.assertEqual(output.getnames(), [CORE + '/.wh.gone'])

    def test_whiteouts_do_not_overwrite_data_or_marker_symlinks(self):
        whiteout = entry(CORE + '/gone', kind=tarfile.CHRTYPE)
        for conflicting in (entry(CORE + '/.wh.gone', b'must not discard'),
                            entry(CORE + '/.wh.gone', kind=tarfile.SYMTYPE, link='outside')):
            for items in ([whiteout, conflicting], [conflicting, whiteout]):
                with self.subTest(items=items), self.assertRaises(ValueError):
                    converted(items)

    def test_unexpected_devices_and_foreign_whiteouts_are_rejected(self):
        for item in (entry('var/lib/apm/other/files/core/gone', kind=tarfile.CHRTYPE),
                     entry(CORE, kind=tarfile.CHRTYPE),
                     entry(CORE + '/device', kind=tarfile.CHRTYPE, device=(1, 3)),
                     entry(CORE + '/device', kind=tarfile.BLKTYPE),
                     entry(CORE + '/pipe', kind=tarfile.FIFOTYPE)):
            with self.subTest(item=item), self.assertRaises(ValueError):
                converted([item])

    def test_archive_and_hardlink_paths_cannot_escape_the_extraction_root(self):
        for path in ('/escape', '../escape', CORE + '/../../escape'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                converted([entry(path, b'not allowed')])
        for target in ('/escape', '../escape'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                converted([entry(CORE + '/link', kind=tarfile.LNKTYPE, link=target)])


if __name__ == '__main__':
    unittest.main()
