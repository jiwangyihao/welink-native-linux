#!/usr/bin/env python3
"""Isolated installer/namespace contract tests; no network or package installation."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'NativeIntegration'))
from native_product import PRODUCTS


class InstallerFixture(unittest.TestCase):
    PRODUCT = 'hit'

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='.welink-install-test.', dir=Path.home())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.fixtures = self.root / 'fixtures'
        self.fixtures.mkdir()
        self.key = key = self.root / 'test-key.pem'
        self.public = public = self.root / 'test-public.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(key)], check=True, capture_output=True)
        subprocess.run(['openssl', 'pkey', '-in', str(key), '-pubout', '-out', str(public)], check=True, capture_output=True)
        self.script = self.root / 'install.sh'
        source = (ROOT / 'install.sh').read_text()
        source = source.replace((ROOT / 'NativeIntegration/update_public_key.pem').read_text().strip(), public.read_text().strip())
        self.script.write_text(source)
        self.product = PRODUCTS[self.PRODUCT]
        self.version = f"r{self.product['versionMajor']}.123"
        self.packages = []
        self.trees = {}
        self.seed_paths = {}
        for kind in ('deb', 'apm'):
            package = self.product['packageName'] + ('.apm' if kind == 'apm' else '')
            version = self.version[1:] + '-1' + ('-apm' if kind == 'apm' else '')
            name = package + '_' + version + '_amd64.deb'
            tree = self.root / kind
            control = tree / 'DEBIAN/control'
            control.parent.mkdir(parents=True)
            # dpkg rejects a 0700 control directory produced by a private umask.
            # Keep the enclosing fixture private, but set actual package modes.
            control.parent.chmod(0o755)
            control.write_text(f'Package: {package}\nVersion: {version}\nArchitecture: amd64\nMaintainer: Test <test@example.invalid>\nDescription: Isolated recipe contract fixture\n')
            control.chmod(0o644)
            base = tree / ('var/lib/apm/' + package + '/files/core' if kind == 'apm' else '')
            bootstrap = base / 'opt/apps' / self.product['packageName'] / 'files'
            native = bootstrap / 'payload/resources/app/native'
            native.mkdir(parents=True)
            build = self.product['buildPrefix'] + '-' + self.version
            content = json.dumps({'build': build, 'platform': 'linux', 'arch': 'ia32', 'product': self.PRODUCT,
                                  'upstream': {'product': self.product['vendorProduct'], 'version': self.product['vendorVersion']}}).encode()
            (native / 'build.json').write_bytes(content)
            seed = {'format': 1, 'product': self.PRODUCT, 'version': self.version, 'build': build,
                    'sourceCommit': 'a' * 40, 'files': {'resources/app/native/build.json': {
                        'source': 'payload', 'size': len(content), 'mode': 420, 'sha256': hashlib.sha256(content).hexdigest()}}}
            self.seed_paths[kind] = bootstrap / 'seed.json'
            self.seed_paths[kind].write_text(json.dumps(seed))
            (bootstrap / 'tools').mkdir()
            shutil.copyfile(ROOT / 'NativeBuild' / self.product['inputLock'], bootstrap / 'tools' / self.product['inputLock'])
            self.trees[kind] = tree
            self.packages.append({'kind': kind, 'architecture': 'amd64', 'asset': name})
            self.rebuild(kind)
        self.resign()
        channel = {'format': 1, 'version': self.version, 'build': self.product['buildPrefix'] + '-' + self.version,
                   'sourceCommit': 'a' * 40, 'installers': [{'base': self.product['buildPrefix'] + f"-r{self.product['versionMajor']}.122",
                     'asset': f"install-{self.version}-from-r{self.product['versionMajor']}.122.py", 'size': 1,
                     'sha256': 'b' * 64, 'baseCheckerSha256': 'c' * 64}],
                   'integration': {'asset': 'install_desktop.py', 'size': 1, 'sha256': 'd' * 64}}
        (self.fixtures / 'native-update.json').write_text(json.dumps(channel))
        self.sign('native-update')
        self.executable('curl', """#!/usr/bin/python3 -I
import os,pathlib,shutil,sys
args=sys.argv[1:];target=pathlib.Path(args[args.index('--output')+1])
headers=pathlib.Path(args[args.index('--dump-header')+1]);url=args[-1]
with open(os.environ['REQUEST_LOG'],'a') as stream:stream.write(url+'\\n')
if os.environ.get('REDIRECT_URL') and url.endswith('native-packages.json'):
    headers.write_text('HTTP/1.1 302 Found\\r\\nLocation: '+os.environ['REDIRECT_URL']+'\\r\\n\\r\\n')
    target.write_bytes(b'')
else:
    headers.write_bytes(b'HTTP/1.1 200 OK\\r\\n\\r\\n')
    shutil.copyfile(pathlib.Path(os.environ['FIXTURES'])/url.rsplit('/',1)[-1],target)
with open(os.environ['DOWNLOAD_LOG'],'a') as stream:stream.write(str(target.parent)+'\\n')
""")
        self.executable('apm', '#!/bin/sh\nexit 97\n')
        self.executable('sudo', """#!/usr/bin/python3 -I
import json,os,pathlib,stat,sys
args=sys.argv[1:]
if args[:3]!=['--','apm','install'] or len(args)!=4:sys.exit(98)
package=pathlib.Path(args[3]);home=pathlib.Path(os.environ['HOME'])
package.read_bytes()
pathlib.Path(os.environ['MANAGER_LOG']).write_text(json.dumps({'path':str(package)}))
if not package.is_relative_to(home) or not package.is_relative_to('/home'):sys.exit(100)
if stat.S_IMODE(package.parent.stat().st_mode)!=0o700:sys.exit(101)
sys.exit(int(os.environ.get('MANAGER_STATUS','0')))
""")
        self.manager_log = self.root / 'manager.json'
        self.download_log = self.root / 'downloads'
        self.request_log = self.root / 'requests'
        self.env = {'HOME': str(self.home), 'PATH': str(self.bin) + ':/usr/bin:/bin', 'LANG': 'C.UTF-8',
                    'FIXTURES': str(self.fixtures), 'MANAGER_LOG': str(self.manager_log),
                    'DOWNLOAD_LOG': str(self.download_log), 'REQUEST_LOG': str(self.request_log)}

    def rebuild(self, kind):
        item = next(item for item in self.packages if item['kind'] == kind)
        output = self.fixtures / item['asset']
        result = subprocess.run(['dpkg-deb', '--root-owner-group', '--build', str(self.trees[kind]), str(output)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, f"dpkg-deb failed while building the {kind} fixture:\n" +
                         result.stdout + result.stderr)
        data = output.read_bytes()
        item.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())

    def sign(self, stem):
        signature = self.root / 'signature.bin'
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-rawin', '-inkey', str(self.key),
                        '-in', str(self.fixtures / (stem + '.json')), '-out', str(signature)], check=True, capture_output=True)
        (self.fixtures / (stem + '.sig')).write_bytes(base64.b64encode(signature.read_bytes()) + b'\n')

    def resign(self):
        (self.fixtures / 'native-packages.json').write_text(json.dumps({
            'format': 1, 'version': self.version, 'sourceCommit': 'a' * 40, 'packages': self.packages}))
        self.sign('native-packages')

    def executable(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def run_installer(self, *arguments, **environment):
        return subprocess.run(['bash', str(self.script), *arguments],
                              env=dict(self.env, **environment), capture_output=True, text=True, timeout=20)

    def assert_download_cleanup(self):
        for name in self.download_log.read_text().splitlines():
            self.assertFalse(Path(name).exists(), 'Verified download staging must be cleaned')


@unittest.skipIf(os.getuid() == 0 or not Path.home().resolve().is_relative_to('/home'),
                 'Run installation-mode regressions as a desktop user beneath /home')
class InstallerVisibility(InstallerFixture):
    def run_installer(self, **environment):
        return super().run_installer('--apm', '--version', self.version, **environment)

    def test_package_is_visible_and_private_then_cleaned(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        package = Path(json.loads(self.manager_log.read_text())['path'])
        self.assertFalse(package.parent.exists(), 'Visible package staging must be removed after installation')
        self.assert_download_cleanup()

    def test_manager_failure_is_preserved_and_both_stages_are_cleaned(self):
        result = self.run_installer(MANAGER_STATUS='42')
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        package = Path(json.loads(self.manager_log.read_text())['path'])
        self.assertFalse(package.parent.exists())
        self.assert_download_cleanup()

    def test_writable_home_never_reaches_privileged_consumer(self):
        self.home.chmod(0o777)
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.manager_log.exists())
        self.assert_download_cleanup()


class InstallerAuthentication(InstallerFixture):
    def test_exact_product_release_authenticates_without_installation(self):
        for kind in ('deb', 'apm'):
            result = self.run_installer('--version', self.version, '--verify-only', *(['--apm'] if kind == 'apm' else []))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.manager_log.exists())
        self.assert_download_cleanup()

    def test_cross_product_flag_is_rejected_before_download(self):
        other = 'welink' if self.PRODUCT == 'hit' else 'hit'
        result = self.run_installer('--product', other, '--version', self.version, '--verify-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.request_log.exists())

    def test_signed_package_cannot_hide_another_product_seed(self):
        path = self.seed_paths['deb']
        seed = json.loads(path.read_bytes())
        seed['product'] = 'welink' if self.PRODUCT == 'hit' else 'hit'
        path.write_text(json.dumps(seed))
        self.rebuild('deb')
        self.resign()
        result = self.run_installer('--version', self.version, '--verify-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('recipe does not match', result.stderr)
        self.assertFalse(self.manager_log.exists())
        self.assert_download_cleanup()

    def test_signed_package_rejects_wrong_native_platform(self):
        path = self.seed_paths['deb']
        seed = json.loads(path.read_bytes())
        build_path = path.parent / 'payload/resources/app/native/build.json'
        build = json.loads(build_path.read_bytes())
        build['arch'] = 'amd64'
        content = json.dumps(build).encode()
        build_path.write_bytes(content)
        seed['files']['resources/app/native/build.json'].update(
            size=len(content), sha256=hashlib.sha256(content).hexdigest())
        path.write_text(json.dumps(seed))
        self.rebuild('deb')
        self.resign()
        result = self.run_installer('--version', self.version, '--verify-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('platform/product metadata', result.stderr)
        self.assertFalse(self.manager_log.exists())
        self.assert_download_cleanup()


    def test_unsigned_manifest_change_is_rejected(self):
        path = self.fixtures / 'native-packages.json'
        path.write_bytes(path.read_bytes() + b' ')
        result = self.run_installer('--version', self.version, '--verify-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('signature verification failed', result.stderr)
        self.assertFalse(self.manager_log.exists())

    def test_redirect_cannot_escape_exact_repository(self):
        for url in ('https://example.invalid/payload',
                    'https://github.com/other/project/releases/download/' + self.version + '/native-packages.json'):
            result = self.run_installer('--version', self.version, '--verify-only', REDIRECT_URL=url)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('redirected outside', result.stderr)
            self.assertNotIn(url, self.request_log.read_text().splitlines())

    def test_signer_checks_actual_recipe_identity(self):
        output = self.root / 'signed'
        output.mkdir()
        command = ['node', str(ROOT / 'NativeBuild/sign_packages.js'), '--version', self.version,
                   '--product', self.PRODUCT, '--source-commit', 'a' * 40,
                   '--private-key', str(self.key), '--public-key', str(self.public), '--output', str(output)]
        for item in self.packages:
            command += ['--' + item['kind'], str(self.fixtures / item['asset'])]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads((output / 'native-packages.json').read_bytes())['version'], self.version)
        bad = json.loads(self.seed_paths['apm'].read_bytes())
        bad['product'] = 'welink' if self.PRODUCT == 'hit' else 'hit'
        self.seed_paths['apm'].write_text(json.dumps(bad))
        self.rebuild('apm')
        (output / 'native-packages.json').unlink()
        (output / 'native-packages.sig').unlink()
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((output / 'native-packages.json').exists())


class OrdinaryInstallerAuthentication(InstallerAuthentication):
    PRODUCT = 'welink'

    def test_default_ordinary_selection_uses_dedicated_signed_channel(self):
        result = self.run_installer('--product', 'welink', '--verify-only')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        requests = self.request_log.read_text().splitlines()
        self.assertEqual(requests[:2], [
            'https://github.com/jiwangyihao/welink-native-linux/releases/download/welink-native-channel/native-update.' + suffix
            for suffix in ('json', 'sig')])
        self.assertTrue(all('/latest/' not in url for url in requests))
        self.assertFalse(self.manager_log.exists())

    def test_signed_hit_channel_is_not_ordinary_authority(self):
        path = self.fixtures / 'native-update.json'
        value = json.loads(path.read_bytes())
        value.update(version='r45.999', build='hit-native-linux-ia32-r45.999')
        path.write_text(json.dumps(value))
        self.sign('native-update')
        result = self.run_installer('--product', 'welink', '--verify-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('canonical ordinary', result.stderr)
        self.assertEqual(len(self.request_log.read_text().splitlines()), 2)


if __name__ == '__main__':
    unittest.main()
