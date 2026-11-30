#!/usr/bin/env python3
"""Regressions for installable APM layers without losing overlay deletions."""
import ast
from email.parser import Parser
import io
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest

import apm_layer
import build_deb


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


class GraphicsTransactionTests(unittest.TestCase):
    CONTROL = ('Package: example.native\nVersion: 1\nArchitecture: amd64\n'
               'Maintainer: Test <test@example.invalid>\nDescription: Isolated graphics contract fixture\n'
               'Depends: libgbm1:i386, libdrm2:i386, libgl1-mesa-dri:i386\n')
    BASE = ('Package: libdrm2\nArchitecture: amd64\nMulti-Arch: same\n'
            'Status: install ok installed\nVersion: 1\nDescription: Installed base graphics fixture\n\n')

    def test_installed_native_graphics_versions_constrain_new_ia32_counterparts(self):
        prepared = build_deb.constrain_graphics_dependencies(self.CONTROL, self.BASE)
        build_deb.require_graphics_dependencies(prepared)
        dependencies = Parser().parsestr(prepared)['Depends'].split(', ')
        self.assertIn('libdrm2 (= 1)', dependencies)
        self.assertIn('libdrm2:i386 (= 1)', dependencies)

    def test_installed_mesa_and_loader_packages_cannot_change_either(self):
        base = self.BASE + ''.join(
            'Package: ' + package + '\nSource: ' + source + '\nArchitecture: ' + arch + '\n'
            'Status: install ok installed\nVersion: 1\n\n'
            for package, source, arch in (('libglx-mesa0', 'mesa (1)', 'amd64'),
                                           ('libdrm-common', 'libdrm', 'all'),
                                           ('libegl1', 'libglvnd', 'i386'),
                                           ('libvulkan1', 'vulkan-loader', 'amd64')))
        dependencies = Parser().parsestr(build_deb.constrain_graphics_dependencies(self.CONTROL, base))['Depends']
        for package in ('libglx-mesa0', 'libdrm-common', 'libegl1:i386', 'libvulkan1'):
            self.assertIn(package + ' (= 1)', dependencies.split(', '))
        held = self.BASE.replace('install ok installed', 'hold ok installed')
        self.assertIn('libdrm2 (= 1)', build_deb.constrain_graphics_dependencies(self.CONTROL, held))

    def test_conflicting_installed_graphics_versions_are_rejected_before_conversion(self):
        base = self.BASE + self.BASE.replace('Architecture: amd64', 'Architecture: i386').replace('Version: 1', 'Version: 2')
        with self.assertRaisesRegex(ValueError, 'different versions'):
            build_deb.constrain_graphics_dependencies(self.CONTROL, base)

    @unittest.skipUnless(shutil.which('apt-get'), 'Requires apt-get for an isolated, download-free solver simulation')
    def test_apt_refuses_newer_only_ia32_graphics_without_upgrading_the_base(self):
        self.simulate_conversion(available_version='2', succeeds=False)

    @unittest.skipUnless(shutil.which('apt-get'), 'Requires apt-get for an isolated, download-free solver simulation')
    def test_apt_accepts_matching_ia32_graphics_without_upgrading_the_base(self):
        self.simulate_conversion(available_version='1', succeeds=True)

    @unittest.skipUnless(shutil.which('apt-get'), 'Requires apt-get for an isolated, download-free solver simulation')
    def test_apt_refuses_old_matching_ia32_with_a_newer_native_candidate(self):
        # APT 3.2 refuses this mixed-candidate transaction despite the matching
        # i386 version being available. Do not loosen pins to make it install.
        self.simulate_conversion(available_version='1', succeeds=False, newer_native=True)

    def simulate_conversion(self, available_version, succeeds, newer_native=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o755)
            repo = root / 'repo'
            repo.mkdir(mode=0o755)
            repo.chmod(0o755)
            for directory in ('etc/apt/sources.list.d', 'etc/apt/apt.conf.d', 'etc/apt/preferences.d',
                              'var/lib/apt/lists', 'var/cache/apt/archives', 'var/lib/dpkg'):
                (root / directory).mkdir(parents=True, exist_ok=True)
            status = root / 'var/lib/dpkg/status'
            status.write_text(self.BASE)
            (root / 'etc/apt/sources.list').write_text('deb [trusted=yes arch=amd64,i386] file:' + str(repo) + ' ./\n')
            config = root / 'etc/apt/apt.conf'
            config.write_text('Dir "' + str(root) + '";\nDir::Etc::parts "' + str(root / 'etc/apt/apt.conf.d') + '";\n')
            prepared = build_deb.constrain_graphics_dependencies(self.CONTROL, self.BASE)
            packages = [prepared.strip() + '\nFilename: native.deb\nSize: 1\n']
            graphics = [('libdrm2', 'amd64', available_version), ('libdrm2', 'i386', available_version),
                        ('libgbm1', 'i386', '1'), ('libgl1-mesa-dri', 'i386', '1')]
            if newer_native:
                graphics.append(('libdrm2', 'amd64', '2'))
            for package, arch, version in graphics:
                packages.append('Package: ' + package + '\nVersion: ' + version + '\nArchitecture: ' + arch + '\n'
                                'Multi-Arch: same\nDescription: Available graphics fixture\n'
                                'Filename: ' + package + '_' + version + '_' + arch + '.deb\nSize: 1\n')
            (repo / 'Packages').write_text('\n'.join(packages) + '\n')
            command = ['apt-get', '-o', 'Dir=' + str(root), '-o', 'Dir::State::status=' + str(status),
                       '-o', 'Dir::Etc::main=' + str(root / 'etc/apt/apt.conf'),
                       '-o', 'Dir::Etc::parts=' + str(root / 'etc/apt/apt.conf.d'),
                       '-o', 'Dir::Etc::sourcelist=' + str(root / 'etc/apt/sources.list'),
                       '-o', 'Dir::Etc::sourceparts=' + str(root / 'etc/apt/sources.list.d'),
                       '-o', 'APT::Architecture=amd64', '-o', 'APT::Architectures::=amd64',
                       '-o', 'APT::Architectures::=i386', '-o', 'Acquire::Languages=none']
            environment = {'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C', 'LANG': 'C',
                           'APT_CONFIG': str(config)}
            updated = subprocess.run([*command, 'update'], env=environment, capture_output=True, text=True, timeout=10)
            self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
            result = subprocess.run([*command, '--simulate', 'install', 'example.native'],
                                    env=environment, capture_output=True, text=True, timeout=10)
            if succeeds:
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('Inst libdrm2:i386 (1 ', result.stdout)
                self.assertNotIn('Inst libdrm2 ', result.stdout)
                self.assertNotIn('Inst libdrm2:amd64 ', result.stdout)
            else:
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('libdrm2:i386 (= 1)', result.stdout + result.stderr)
            self.assertEqual(status.read_text(), self.BASE)


class GraphicsLayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name('build_apm.sh').read_text()
        blocks = [part.split('\nPY\n', 1)[0] for part in source.split("<<'PY'\n")[1:]]
        conversion = ast.parse(next(block for block in blocks if '\ndef resolve_layer(' in block))
        functions = ast.Module(body=[node for node in conversion.body if isinstance(node, ast.FunctionDef)],
                               type_ignores=[])
        cls.code = compile(functions, str(Path(__file__).with_name('build_apm.sh')), 'exec')

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.core, self.base = self.root / 'core', self.root / 'base'
        self.core.mkdir()
        self.base.mkdir()
        self.elf32 = b'\x7fELF\x01\x01\x01' + bytes(11) + b'\x03\x00'
        self.library_root = Path('usr/lib/i386-linux-gnu')
        for name in ('libgbm.so.1', 'libdrm.so.2', 'dri/libdril_dri.so'):
            self.put(self.base / self.library_root / name, self.elf32)
        (self.base / self.library_root / 'dri/swrast_dri.so').symlink_to(
            '/usr/lib/i386-linux-gnu/dri/libdril_dri.so')
        self.inventory = self.base / 'var/lib/dpkg/info/libgl1-mesa-dri:i386.list'
        self.put(self.inventory, b'/usr/lib/i386-linux-gnu/dri/libdril_dri.so\n'
                                 b'/usr/lib/i386-linux-gnu/dri/swrast_dri.so\n')
        self.status = self.core / 'var/lib/dpkg/status'
        status = ('Package: example.native\nArchitecture: amd64\nStatus: install ok installed\n'
                  'Version: 1\nDepends: ' + build_deb.DEPENDENCIES + '\n\n')
        for package, version in (('libgbm1', '26.1.6-1'), ('libdrm2', '2.4.124-1'),
                                 ('libgl1-mesa-dri', '26.1.6-1')):
            status += ('Package: ' + package + '\nArchitecture: i386\nStatus: install ok installed\n'
                       'Version: ' + version + '\n\n')
        self.put(self.status, status.encode())
        self.original = self.root / 'prepared'
        self.put(self.original / 'DEBIAN/control', ('Depends: ' + build_deb.DEPENDENCIES + '\n').encode())
        namespace = dict(Path=Path, PurePosixPath=PurePosixPath, Parser=Parser, os=os, stat=stat, build_deb=build_deb,
                         core=self.core, base_root=self.base, original=self.original, native_package='example.native')
        exec(self.code, namespace)
        self.verify = namespace['require_layer_graphics']
        self.resolve = namespace['resolve_layer']

    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_dependencies_resolve_across_the_container_layers(self):
        self.put(self.core / self.library_root / 'libdrm.so.2', self.elf32)
        self.verify()

    def test_converter_cannot_drop_the_native_packages_graphics_requirement(self):
        self.status.write_text(self.status.read_text().replace('libgbm1:i386', 'libgbm1:amd64'))
        with self.assertRaisesRegex(ValueError, 'mandatory ia32 graphics dependencies'):
            self.verify()

    def test_converter_cannot_drop_base_specific_version_constraints(self):
        control = self.original / 'DEBIAN/control'
        control.write_text(control.read_text().rstrip() + ', libdrm2 (= 1)\n')
        with self.assertRaisesRegex(SystemExit, 'preserve the constrained native package dependencies'):
            self.verify()

    def test_native_architecture_packages_cannot_replace_ia32_packages(self):
        self.status.write_text(self.status.read_text().replace('Architecture: i386', 'Architecture: amd64'))
        with self.assertRaisesRegex(SystemExit, 'installed ia32 graphics dependency'):
            self.verify()

    def test_unconfigured_graphics_packages_are_not_accepted(self):
        self.status.write_text(self.status.read_text().replace('Package: libgbm1\nArchitecture: i386\nStatus: install ok installed',
                                                              'Package: libgbm1\nArchitecture: i386\nStatus: install ok unpacked'))
        with self.assertRaisesRegex(SystemExit, 'installed ia32 graphics dependency'):
            self.verify()

    def test_gbm_and_dri_must_match_the_same_mesa_build(self):
        self.status.write_text(self.status.read_text().replace('Version: 26.1.6-1', 'Version: 20.3.5-1', 1))
        with self.assertRaisesRegex(SystemExit, 'same Mesa version'):
            self.verify()

    def test_outer_host_library_links_cannot_satisfy_the_container_requirement(self):
        outside = self.root / 'outer-host/libgbm.so.1'
        self.put(outside, self.elf32)
        link = self.core / self.library_root / 'libgbm.so.1'
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
            self.verify()

    def test_upper_directories_hide_lower_directory_symlinks_at_every_depth(self):
        for relative in (Path('usr'), Path('usr/lib'), self.library_root):
            with self.subTest(relative=relative):
                lower = self.base / relative
                outside = self.root / 'outer-host'
                lower.rename(outside)
                lower.symlink_to(outside)
                (self.core / relative).mkdir(parents=True)
                try:
                    self.assertIsNone(self.resolve('/usr/lib/i386-linux-gnu/libgbm.so.1'))
                    with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
                        self.verify()
                finally:
                    shutil.rmtree(self.core / 'usr')
                    lower.unlink()
                    outside.rename(lower)

    def test_hidden_lower_symlinks_cannot_supply_the_installed_package_database(self):
        outside = self.root / 'outer-host-dpkg'
        lower = self.base / 'var/lib/dpkg'
        lower.rename(outside)
        lower.symlink_to(outside)
        (outside / 'status').write_bytes(self.status.read_bytes())
        self.status.unlink()
        self.assertIsNone(self.resolve('/var/lib/dpkg/status'))
        with self.assertRaisesRegex(SystemExit, 'installed package database'):
            self.verify()

    def test_upper_file_hides_lower_directory_children(self):
        self.put(self.core / 'usr/lib', b'upper file, not a directory')
        self.assertIsNone(self.resolve('/usr/lib/i386-linux-gnu/libgbm.so.1'))
        with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
            self.verify()

    def test_visible_directory_links_resolve_within_the_container(self):
        link = self.base / 'lib'
        for destination in ('usr/lib', '/usr/lib'):
            with self.subTest(destination=destination):
                link.symlink_to(destination)
                try:
                    self.assertEqual(self.resolve('/lib/i386-linux-gnu/libgbm.so.1'),
                                     self.base / self.library_root / 'libgbm.so.1')
                finally:
                    link.unlink()

    def test_relative_link_parent_segments_restore_the_merged_directory(self):
        link = self.core / self.library_root / 'alias'
        link.parent.mkdir(parents=True)
        link.symlink_to('../i386-linux-gnu/libgbm.so.1')
        self.assertEqual(self.resolve('/usr/lib/i386-linux-gnu/alias'),
                         self.base / self.library_root / 'libgbm.so.1')

    def test_library_whiteouts_hide_base_graphics(self):
        self.put(self.core / self.library_root / '.wh.libgbm.so.1', b'')
        with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
            self.verify()

    def test_opaque_directories_hide_base_graphics(self):
        self.put(self.core / self.library_root / '.wh..wh..opq', b'')
        with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
            self.verify()

    def test_non_ia32_graphics_elf_is_rejected(self):
        for header in (self.elf32[:4] + b'\x02' + self.elf32[5:], self.elf32[:18] + b'\x28\x00'):
            with self.subTest(header=header):
                self.put(self.core / self.library_root / 'libdrm.so.2', header)
                with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
                    self.verify()

    def test_installed_dri_inventory_must_resolve_real_ia32_drivers(self):
        driver = self.base / self.library_root / 'dri/libdril_dri.so'
        driver.unlink()
        with self.assertRaisesRegex(SystemExit, 'ia32 graphics library'):
            self.verify()

    def test_empty_dri_package_cannot_satisfy_the_requirement(self):
        self.inventory.write_text('/usr/share/doc/libgl1-mesa-dri/copyright\n')
        with self.assertRaisesRegex(SystemExit, 'installed ia32 DRI drivers'):
            self.verify()


if __name__ == '__main__':
    unittest.main()
