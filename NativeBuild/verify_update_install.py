#!/usr/bin/env python3
"""Regression for native SUID and APM namespace-sandbox update/desktop modes.

Run as root in a development environment with gio/xprop/systemd-run installed.
Only fresh synthetic HOME/image directories are written. No application starts.
"""
import importlib.util
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from unittest.mock import patch
ROOT = Path(__file__).resolve().parent
PRODUCT_SPEC = importlib.util.spec_from_file_location('fixture_native_product', ROOT.parent / 'NativeIntegration/native_product.py')
PRODUCTS = importlib.util.module_from_spec(PRODUCT_SPEC)
PRODUCT_SPEC.loader.exec_module(PRODUCTS)


def verify_product(product):
    if os.geteuid() != 0:
        raise SystemExit('Root is needed for the synthetic SUID-hardlink fixture')
    with tempfile.TemporaryDirectory(prefix='welink-update-modes-') as tmp:
        home = Path(tmp) / 'home with %'
        base_version, target_version = 'r' + str(product['versionMajor']) + '.7', 'r' + str(product['versionMajor']) + '.8'
        base = home / '.local/opt' / (product['stateName'] + '-' + base_version) / 'image'
        target = home / '.local/opt' / (product['stateName'] + '-' + target_version) / 'image'
        new = Path(tmp) / 'new'
        for image, version in ((base, base_version), (new, target_version)):
            (image / 'resources/app/native').mkdir(parents=True)
            (image / 'resources/app/native/build.json').write_text(json.dumps({'build': product['buildPrefix'] + '-' + version, 'platform': 'linux', 'arch': 'ia32',
                **({'product': product['id'], 'upstream': {'product': product['vendorProduct'], 'version': product['vendorVersion']}} if product['id'] == 'welink' else {})}))
            (image / 'resources/app/package.json').write_text(json.dumps({'productName': product['vendorProduct'], 'version': product['vendorVersion']}))
            if image == new or product['id'] == 'welink':
                for name in ('native_product.py', 'native_product.js', 'native_products.json'):
                    shutil.copyfile(ROOT.parent / 'NativeIntegration' / name, image / 'resources/app/native' / name)
            checker = image / 'resources/app/native/lib/sqlite_plugin.dll.so'
            checker.parent.mkdir()
            checker.write_bytes(('synthetic checker identity: ' + version).encode())
            for filename in ('LICENSE', 'electron', 'launch-welink', 'chrome-sandbox'):
                (image / filename).write_text('synthetic installer input: ' + filename)
                (image / filename).chmod(0o644 if filename == 'LICENSE' else 0o755)
            (image / 'chrome-sandbox').chmod(0o4755)
            icon = image / 'resources/app/pedestal/resources/icon/app.ico'
            icon.parent.mkdir(parents=True)
            icon.write_bytes(b'synthetic icon metadata fixture')
        (base / 'LICENSE').chmod(0o600)
        (base / 'electron').chmod(0o700)
        profile = home / '.local/share' / product['stateName'] / 'profile'
        profile.mkdir(parents=True)
        PRODUCTS.assert_profile_product(profile, product, home=home, claim=True)
        (profile / 'sentinel').write_bytes(b'unchanged account fixture')
        installer = Path(tmp) / ('install-' + target_version + '-from-' + base_version + '.py')
        integration = Path(tmp) / 'install_desktop.py'
        shutil.copyfile(ROOT / 'install_desktop.py', integration)
        private_key = Path(tmp) / 'fixture-key.pem'
        public_key = base / 'resources/app/native/update_public_key.pem'
        subprocess.run(['/usr/bin/openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(private_key)], check=True, capture_output=True)
        subprocess.run(['/usr/bin/openssl', 'pkey', '-in', str(private_key), '-pubout', '-out', str(public_key)], check=True, capture_output=True)
        shutil.copyfile(public_key, new / 'resources/app/native/update_public_key.pem')
        subprocess.run([sys.executable, str(ROOT / 'package_update.py'), '--base-image', str(base), '--image', str(new),
                        '--output', str(installer), '--desktop-installer', str(ROOT / 'install_desktop.py')], check=True)
        subprocess.run(['node', str(ROOT / 'sign_update.js'), '--version', target_version, '--source-commit', 'a' * 40,
                        '--private-key', str(private_key), '--public-key', str(public_key), '--output', tmp,
                        '--integration', str(integration), '--installer', str(installer)], check=True)
        spec = importlib.util.spec_from_file_location('signed_installer_supervisor', ROOT.parent / 'NativeIntegration/update_supervisor.py')
        supervisor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(supervisor)
        with patch.object(supervisor, 'installed_image', return_value=base):
            manifest, selected = supervisor.signed_manifest(Path(tmp))
            assert manifest['build'] == product['buildPrefix'] + '-' + target_version and selected['asset'] == installer.name
        signature_file = Path(tmp) / 'native-update.sig'
        signature = signature_file.read_bytes()
        signature_file.write_bytes(base64.b64encode(b'\0' * 64))
        with patch.object(supervisor, 'installed_image', return_value=base):
            try:
                supervisor.signed_manifest(Path(tmp))
            except subprocess.CalledProcessError:
                pass
            else:
                raise AssertionError('Changed publisher signature was accepted')
        signature_file.write_bytes(signature)
        manifest_file = Path(tmp) / 'native-update.json'
        original_manifest = manifest_file.read_bytes()
        foreign_product = PRODUCTS.PRODUCTS['welink' if product['id'] == 'hit' else 'hit']
        foreign_version = 'r' + str(foreign_product['versionMajor']) + '.8'
        foreign_manifest = dict(manifest, version=foreign_version, build=foreign_product['buildPrefix'] + '-' + foreign_version)
        manifest_file.write_text(json.dumps(foreign_manifest))
        signature_binary = Path(tmp) / 'foreign-signature.bin'
        subprocess.run(['/usr/bin/openssl', 'pkeyutl', '-sign', '-rawin', '-inkey', str(private_key),
                        '-in', str(manifest_file), '-out', str(signature_binary)], check=True, capture_output=True)
        signature_file.write_bytes(base64.b64encode(signature_binary.read_bytes()))
        with patch.object(supervisor, 'installed_image', return_value=base):
            try:
                supervisor.signed_manifest(Path(tmp))
            except RuntimeError as error:
                assert 'cross-product' in str(error)
            else:
                raise AssertionError('A valid signature authorized another native product')
        manifest_file.write_bytes(original_manifest)
        signature_file.write_bytes(signature)
        other = PRODUCTS.PRODUCTS['welink' if product['id'] == 'hit' else 'hit']
        build_file = base / 'resources/app/native/build.json'
        baseline_metadata = build_file.read_bytes()
        build_file.write_text(json.dumps({'build': other['buildPrefix'] + '-r' + str(other['versionMajor']) + '.7', 'platform': 'linux', 'arch': 'ia32'}))
        cross = subprocess.run([sys.executable, str(installer), '--base-image', str(base)], env=dict(os.environ, HOME=str(home)), capture_output=True)
        assert cross.returncode != 0 and b'Baseline build differs' in cross.stderr
        rejected = subprocess.run([sys.executable, str(ROOT / 'package_update.py'), '--base-image', str(base), '--image', str(new),
                                   '--output', str(Path(tmp) / 'cross.py'), '--desktop-installer', str(integration)], capture_output=True)
        assert rejected.returncode != 0 and b'same native product' in rejected.stderr
        build_file.write_bytes(baseline_metadata)
        subprocess.run([sys.executable, str(installer)], env=dict(os.environ, HOME=str(home)), check=True)
        descriptor = supervisor.sealed_asset(Path(tmp), manifest['integration'])
        try:
            plan = json.loads(subprocess.check_output([sys.executable, '-I', '/proc/self/fd/' + str(descriptor),
                '--image', str(target), '--home', str(home), '--profile', str(profile), '--preserve-defaults', '--plan'], pass_fds=[descriptor]))
        finally:
            os.close(descriptor)
        assert plan[0]['path'] == str(home / '.local/bin' / product['stateName'])
        assert not (target / 'resources/app/native/__pycache__').exists(), 'Sealed FD integration must not mutate the image with bytecode caches'
        assert stat.S_IMODE((base / 'LICENSE').stat().st_mode) == 0o600
        assert stat.S_IMODE((base / 'electron').stat().st_mode) == 0o700
        assert stat.S_IMODE((target / 'LICENSE').stat().st_mode) == 0o644
        assert stat.S_IMODE((target / 'electron').stat().st_mode) == 0o755
        assert (target / 'chrome-sandbox').samefile(base / 'chrome-sandbox')
        assert stat.S_IMODE((target / 'chrome-sandbox').stat().st_mode) == 0o4755
        assert (profile / 'sentinel').read_bytes() == b'unchanged account fixture'

        apm_root = home / '.local/opt' / (product['stateName'] + '-apm')
        apm_base = apm_root / base.parent.name / 'image'
        apm_target = apm_root / target.parent.name / 'image'
        shutil.copytree(base, apm_base)
        (apm_base / 'chrome-sandbox').chmod(0o755)
        apm_package = product['packageName'] + '.apm'
        apm_environment = dict(os.environ, HOME=str(home), WELINK_NATIVE_APM_PACKAGE=apm_package,
                               APM_PKG_NAME=apm_package, IS_ACE_ENV='1')
        command = [sys.executable, str(installer), '--base-image', str(apm_base), '--install-root', str(apm_root)]
        missing_backend = subprocess.run(command, env=apm_environment, capture_output=True)
        assert missing_backend.returncode != 0 and b'explicit --namespace-sandbox' in missing_backend.stderr
        assert not apm_target.exists()
        wrong_context = subprocess.run([*command, '--namespace-sandbox'], env=dict(apm_environment, APM_PKG_NAME='other.package'), capture_output=True)
        assert wrong_context.returncode != 0 and b'matching Amber PM' in wrong_context.stderr
        subprocess.run([*command, '--namespace-sandbox'], env=apm_environment, check=True)
        sandbox = apm_target / 'chrome-sandbox'
        assert sandbox.read_bytes() == (target / 'chrome-sandbox').read_bytes()
        assert not sandbox.samefile(apm_base / 'chrome-sandbox')
        assert sandbox.stat().st_uid == os.getuid() and stat.S_IMODE(sandbox.stat().st_mode) == 0o755
        sandbox.chmod(0o4755)
        wrong_mode = subprocess.run([*command, '--namespace-sandbox'], env=apm_environment, capture_output=True)
        assert wrong_mode.returncode != 0 and b'owner/mode differs' in wrong_mode.stderr
        sandbox.chmod(0o755)
        assert stat.S_IMODE((target / 'chrome-sandbox').stat().st_mode) == 0o4755

        spec = importlib.util.spec_from_file_location('desktop', ROOT / 'install_desktop.py')
        desktop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(desktop)
        legacy_id = product['desktopIds'][0]
        entry = home / '.local/share/applications' / legacy_id
        entry.parent.mkdir(parents=True)
        launcher = home / '.local/bin' / product['stateName']
        legacy_name = 'WeLink (HIT Native)' if product['id'] == 'hit' else 'WeLink Native'
        entry.write_text('[Desktop Entry]\nType=Application\nName=' + legacy_name + '\nStartupWMClass=' + product['vendorProduct'] + '\nTryExec=' + str(launcher) + '\nExec=' + str(launcher) + '\n')
        config = home / '.config'
        config.mkdir()
        (config / 'mimeapps.list').write_text('[Default Applications]\ntext/plain=keep-editor.desktop;\n')
        _, installed = desktop.install(target, home)
        assert installed == entry, (installed, entry)
        fields = installed.read_text().splitlines()
        assert 'Name=' + product['vendorProduct'] in fields
        assert 'Name[zh_CN]=' + product['vendorProduct'] in fields
        assert 'Icon=' + desktop.desktop_value(str(target / 'resources/app/pedestal/resources/icon/app.ico')) in fields
        for alternative in product['desktopIds'][1:]:
            assert not (entry.parent / alternative).exists()
        assert 'text/plain=keep-editor.desktop;' in (config / 'mimeapps.list').read_text()
        environment = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / '.local/share'), XDG_CONFIG_HOME=str(config), LC_ALL='C')
        for scheme in desktop.SCHEMES:
            result = subprocess.check_output(['gio', 'mime', 'x-scheme-handler/' + scheme], env=environment, text=True)
            assert 'Default application for “x-scheme-handler/' + scheme + '”: ' + legacy_id in result or result.splitlines()[0].endswith(': ' + legacy_id)
        native_launcher = launcher.read_bytes()
        native_entry = entry.read_bytes()
        defaults = (config / 'mimeapps.list').read_bytes()
        apm_profile = home / '.local/share' / (product['stateName'] + '-apm') / 'profile'
        apm_launcher, apm_entry = desktop.install(apm_target, home, apm_package=apm_package)
        assert apm_launcher == home / '.local/bin' / (product['stateName'] + '-apm')
        assert apm_entry.name == apm_package + '.desktop'
        assert launcher.read_bytes() == native_launcher and entry.read_bytes() == native_entry
        assert (config / 'mimeapps.list').read_bytes() == defaults
        try:
            desktop.install(apm_target, home, profile=profile, apm_package=apm_package)
        except ValueError as error:
            assert 'share' in str(error)
        else:
            raise AssertionError('APM accepted the native host profile')
        autostart_id = apm_package + '-' + hashlib.sha256(os.fsencode(apm_profile)).hexdigest()[:16]
        autostart = config / 'autostart' / (autostart_id + '.desktop')
        autostart.parent.mkdir()
        autostart.write_text('[Desktop Entry]\nType=Application\nExec=/bin/bash -- ' +
            desktop.exec_argument(str(apm_launcher)) + '\nTryExec=' + desktop.desktop_value(str(apm_launcher)) +
            '\nX-WeLink-Native-Owner=' + autostart_id +
            '\nX-WeLink-Native-Profile=' + desktop.desktop_value(str(apm_profile)) +
            '\nX-WeLink-Native-APM-Package=' + apm_package + '\nHidden=true\n')
        plan = desktop.install(apm_target, home, previous_image=apm_base, autostart_file=autostart,
                               apm_package=apm_package, plan_only=True)
        assert [item['path'] for item in plan] == [str(apm_launcher), str(apm_entry), str(autostart)]
        assert base64.b64decode(plan[-1]['data']) == autostart.read_bytes()
        print(json.dumps({'passed': True, 'product': product['id'], 'signatureAuthenticated': True, 'crossProductRejected': True,
                          'legacyModesNormalizedOnlyInNewImage': True,
                          'suidHardlinkPreserved': True, 'namespaceSandboxBytesAndModeVerified': True,
                          'apmContextRequired': True, 'apmDesktopAndProfileIsolated': True,
                          'apmAutostartPreserved': True, 'profileUnchanged': True,
                          'desktopIdentityRetained': legacy_id, 'unrelatedDefaultPreserved': True}))


if __name__ == '__main__':
    for product in PRODUCTS.PRODUCTS.values():
        verify_product(product)
