#!/usr/bin/env python3
"""Consumer-visible recipe integrity and redistribution boundary regressions."""
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import shlex
import stat
import sys
import tarfile
import tempfile
import time
import unittest
import subprocess

import seed
import build_deb
import package_install


class SeedTests(unittest.TestCase):
    PRODUCT = "hit"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.image = self.root / "sealed"
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.product = seed.PRODUCTS[self.PRODUCT]
        shutil.copyfile(seed.TOOLS / self.product["inputLock"], self.inputs / "image-inputs.lock.json")
        package = json.dumps({"productName": self.product["vendorProduct"], "version": self.product["vendorVersion"]}).encode()
        self.put(self.inputs / "vendor-app/package.json", package)
        self.put(self.image / "resources/app/package.json", package)
        self.vendor = b"function original(){return 'lawfully supplied fixture';}\n" * 250
        self.target = self.vendor + b"// native integration\n"
        self.put(self.inputs / "vendor-app/pedestal/code.js", self.vendor)
        self.put(self.image / "resources/app/pedestal/code.js", self.target)
        self.put(self.inputs / "providers/provider.js", b"private provider fixture")
        self.put(self.image / "resources/app/native/vendor/provider.js", b"private provider fixture")
        self.search_dictionary = b"PRIVATE_SEARCH_DICTIONARY_FIXTURE\x00\xff"
        self.search_dictionary_name = "resources/app/native/vendor/globalSearch/data/pinyin.txt"
        self.put(self.inputs / "providers/globalSearch/data/pinyin.txt", self.search_dictionary)
        self.put(self.image / self.search_dictionary_name, self.search_dictionary)
        self.put(self.image / "resources/app/native/build.json", json.dumps({
            "build": self.product["buildPrefix"] + f"-r{self.product['versionMajor']}.14",
            "platform": "linux", "arch": "ia32", "product": self.PRODUCT,
            "graphicsRuntimePolicy": "host-gbm-drm-v1",
            "hostGraphicsLibraries": ["libdrm.so.2", "libgbm.so.1"],
            "upstream": {"product": self.product["vendorProduct"], "version": self.product["vendorVersion"]}}).encode())
        self.put(self.image / "resources/app/native/launch-welink", b"#!/bin/sh\nexit 0\n", 0o755)
        self.put(self.image / "resources/app/native/lib/fixture.so", b"first-party fixture bytes")
        self.put(self.image / "resources/app/native/vendor/management/node_modules/agent-base/LICENSE", b"MIT license fixture")
        self.put(self.image / "chrome-sandbox", b"sandbox fixture", 0o755)
        (self.image / "launch-welink").symlink_to("resources/app/native/launch-welink")
        self.output = self.root / "package"

    def put(self, path, content, mode=0o644):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def package(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return seed.create(self.image, self.inputs, self.output, "a" * 40)

    def materialize(self, manifest):
        destination = self.root / "installed"
        def sandbox(source, directory, expected):
            shutil.copyfile(source, directory / "chrome-sandbox")
            (directory / "chrome-sandbox").chmod(0o755)
        seed.materialize(self.output, self.inputs, destination, manifest, sandbox,
                         lambda _: None, namespace_sandbox=True)
        return destination

    def complete_image(self):
        self.put(self.image / "electron", b"runtime", 0o755)
        self.put(self.image / "LICENSE", b"runtime terms")
        self.put(self.image / "LICENSES.chromium.html", b"Chromium notices")
        self.put(self.image / "resources/app/native/licenses/NOTICE", b"native terms")
        (self.image / "resources/app/native/licenses").chmod(0o700)

    def test_bundled_deb_is_complete_and_needs_no_installer(self):
        self.complete_image()
        mode = 0o4755 if self.PRODUCT == "hit" else 0o755
        (self.image / "chrome-sandbox").chmod(mode)
        subprocess.run([sys.executable, build_deb.__file__, "--bundle-image", "--image", self.image,
                        "--product", self.PRODUCT, "--output", self.output, "--source-commit", "a" * 40],
                       check=True, stdout=subprocess.PIPE)
        self.assertEqual(stat.S_IMODE((self.image / "chrome-sandbox").stat().st_mode), mode)
        deb, = self.output.glob("*.deb")
        package = self.product["packageName"]
        files = f"./opt/apps/{package}/files"
        control = subprocess.check_output(["dpkg-deb", "-f", deb], text=True)
        build_deb.require_graphics_dependencies(control)
        self.assertNotRegex(control, "sudo|pkexec|innoextract|7zip|bootstrap")
        data = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", deb])
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            for source in self.image.rglob("*"):
                entry = archive.getmember(f"{files}/image/{source.relative_to(self.image)}")
                self.assertEqual((entry.uid, entry.gid), (0, 0))
                if source.is_symlink():
                    self.assertEqual(entry.linkname, os.readlink(source))
                elif source.is_dir():
                    self.assertEqual(entry.mode, 0o755)
                else:
                    self.assertEqual(archive.extractfile(entry).read(), source.read_bytes())
                    expected = 0o4755 if source.name == "chrome-sandbox" else stat.S_IMODE(source.stat().st_mode)
                    self.assertEqual(entry.mode, expected)
            for name in ("seed.json", "payload", "bin/setup", "tools/acquire.py", "chrome-sandbox"):
                self.assertNotIn(f"{files}/{name}", archive.getnames())
            desktop = archive.extractfile(f"./opt/apps/{package}/entries/applications/{package}.desktop").read().decode()
            self.assertIn(f"Exec={files[1:]}/bin/launch %u\n", desktop)
            self.assertEqual(archive.getmember(f"{files}/bin/launch").mode, 0o755)
        postinst = subprocess.check_output(["dpkg-deb", "-I", deb, "postinst"], text=True)
        self.assertIn(f"chmod 4755 {files[1:]}/image/chrome-sandbox", postinst)

    def test_bundle_rejects_symlinked_sandbox_and_missing_notices(self):
        self.complete_image()
        sandbox = self.image / "chrome-sandbox"
        sandbox.unlink()
        sandbox.symlink_to("electron")
        with self.assertRaisesRegex(ValueError, "chrome-sandbox"):
            seed.bundle_image(self.image, self.output, "a" * 40)
        sandbox.unlink()
        self.put(sandbox, b"sandbox", 0o755)
        (self.image / "LICENSE").unlink()
        with self.assertRaisesRegex(ValueError, "LICENSE"):
            seed.bundle_image(self.image, self.output, "a" * 40)

    def test_private_inputs_reconstruct_exact_usable_files(self):
        self.package()
        installed = self.materialize(seed.load(self.output))
        self.assertEqual((installed / "resources/app/pedestal/code.js").read_bytes(), self.target)
        self.assertEqual((installed / "resources/app/native/vendor/provider.js").read_bytes(), b"private provider fixture")
        self.assertEqual((installed / self.search_dictionary_name).read_bytes(), self.search_dictionary)
        self.assertFalse((self.output / "payload" / self.search_dictionary_name).exists())
        self.assertEqual((installed / "resources/app/native/lib/fixture.so").read_bytes(), b"first-party fixture bytes")
        self.assertEqual((installed / "resources/app/native/vendor/management/node_modules/agent-base/LICENSE").read_bytes(), b"MIT license fixture")
        self.assertTrue(os.access(installed / "launch-welink", os.X_OK))
        self.assertEqual((installed / "launch-welink").readlink(), Path("resources/app/native/launch-welink"))

    def test_sdk_log_catalog_references_private_messages_and_tags(self):
        origin = json.loads((self.inputs / "image-inputs.lock.json").read_bytes())["hrtc"]["archive"]
        self.put(self.inputs / "providers" / origin, br'"SdkTag";"Example\uff1a3, test message"')
        catalog = 'const events = [{"tags":["SdkTag"],"text":"Example：3, test message"},];\n'.encode()
        self.put(self.image / seed.SDK_LOG_CATALOG, catalog)
        self.package()
        manifest = seed.load(self.output)
        self.assertFalse((self.output / "payload" / seed.SDK_LOG_CATALOG).exists())
        operations = manifest["files"][seed.SDK_LOG_CATALOG]["operations"]
        literals = b"".join(base64.b64decode(op[1]) for op in operations if op[0] == "data")
        for text in (b"SdkTag", b"Example", b"test message"):
            self.assertNotIn(text, literals)
        self.assertEqual((self.materialize(manifest) / seed.SDK_LOG_CATALOG).read_bytes(), catalog)

    def test_search_dictionary_requires_private_input(self):
        manifest = self.package()
        (self.inputs / "providers/globalSearch/data/pinyin.txt").unlink()
        self.assertFalse((self.output / "payload" / self.search_dictionary_name).exists())
        with self.assertRaisesRegex(ValueError, "Missing regular package input"):
            self.materialize(manifest)

    def test_changed_private_base_is_not_accepted(self):
        manifest = self.package()
        (self.inputs / "vendor-app/pedestal/code.js").write_bytes(self.vendor + b"unexpected")
        with self.assertRaisesRegex(ValueError, "Input bytes differ"):
            self.materialize(manifest)

    def test_changed_shipped_native_payload_is_not_accepted(self):
        manifest = self.package()
        (self.output / "payload/resources/app/native/lib/fixture.so").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "Input bytes differ"):
            self.materialize(manifest)

    def test_complete_vendor_replacement_cannot_be_published(self):
        (self.image / "resources/app/pedestal/code.js").write_bytes(b"wholly unrelated proprietary bytes\n" * 500)
        with self.assertRaisesRegex(ValueError, "Too much upstream literal data"):
            self.package()

    def test_changed_proprietary_bytecode_cannot_be_published(self):
        self.put(self.inputs / "vendor-app/main.jsc", b"original bytecode")
        self.put(self.image / "resources/app/main.jsc", b"different bytecode")
        with self.assertRaisesRegex(ValueError, "Changed proprietary executable"):
            self.package()

    def test_manifest_cannot_escape_installation(self):
        manifest = self.package()
        manifest["files"]["../outside"] = manifest["files"].pop("resources/app/native/lib/fixture.so")
        (self.output / "seed.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "Unsafe image-relative path"):
            seed.load(self.output)
        self.assertFalse((self.root / "outside").exists())

    def test_symlink_cannot_escape_installation(self):
        manifest = self.package()
        manifest["files"]["launch-welink"] = {"link": "../outside"}
        (self.output / "seed.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "symlink escapes"):
            seed.load(self.output)

    def test_changed_installed_execution_mode_is_rejected(self):
        manifest = self.package()
        installed = self.materialize(manifest)
        (installed / "resources/app/native/launch-welink").chmod(0o644)
        with self.assertRaisesRegex(ValueError, "permissions differ"):
            seed.verify(installed, manifest, namespace_sandbox=True)


    def test_symlinked_public_commands_preserve_first_run_consent(self):
        self.package()
        sources = Path(__file__).resolve().parent
        for name in ("seed.py", "package_install.py", "sandbox_helper.py"):
            shutil.copyfile(sources / name, self.output / name)
        tools = self.output / "tools"
        tools.mkdir()
        for name in ("acquire.py", "acquire_image_inputs.py", "extract_asar.py", "delta.py", "derived.py", "install_desktop.py",
                     "image-inputs.lock.json", "image-inputs.welink.lock.json", "custom-background.integrity.json"):
            shutil.copyfile(seed.TOOLS / name, tools / name)
        for name in ("native_product.py", "native_products.json"):
            shutil.copyfile(sources.parent / "NativeIntegration" / name, tools / name)
        self.put(self.output / "bin/launch", build_deb.LAUNCH.encode(), 0o755)
        self.put(self.output / "bin/setup", build_deb.SETUP.encode(), 0o755)
        aliases = self.root / "command aliases"
        aliases.mkdir()
        for name in ("launch", "setup"):
            (aliases / name).symlink_to(self.output / "bin" / name)
        home = self.root / "desktop user home"
        home.mkdir(mode=0o700)
        environment = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        for name in ("launch", "setup"):
            result = subprocess.run([str(aliases / name)], env=environment,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("sudo" if os.geteuid() == 0 else "--accept-vendor-terms", result.stderr)
            self.assertFalse((home / ".local/share" / self.product["stateName"] / "profile").exists())
            self.assertFalse((home / ".cache" / self.product["stateName"] / "archives").exists())
        help_result = subprocess.run([str(aliases / "setup"), "--help"], env=environment,
                                     capture_output=True, text=True, timeout=10)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--vendor-installer", help_result.stdout)
        self.assertIn("--no-launch", help_result.stdout)


    def test_packaging_rejects_missing_or_mismatched_graphics_policy(self):
        path = self.image / "resources/app/native/build.json"
        original = json.loads(path.read_bytes())
        for field, invalid in (("graphicsRuntimePolicy", None), ("graphicsRuntimePolicy", "bundled"),
                               ("hostGraphicsLibraries", None), ("hostGraphicsLibraries", ["libgbm.so.1"]),
                               ("hostGraphicsLibraries", ["libgbm.so.1", "libdrm.so.2"]),
                               ("hostGraphicsLibraries", ["libc.so.6", "libdrm.so.2", "libgbm.so.1"])):
            with self.subTest(field=field, invalid=invalid):
                changed = dict(original)
                if invalid is None:
                    del changed[field]
                else:
                    changed[field] = invalid
                path.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, "exact host GBM/DRM graphics policy"):
                    self.package()
                self.assertFalse(self.output.exists())

    def test_recipe_cannot_relabel_an_old_graphics_policy(self):
        manifest = self.package()
        name = "resources/app/native/build.json"
        path = self.output / "payload" / name
        metadata = json.loads(path.read_bytes())
        del metadata["graphicsRuntimePolicy"]
        path.write_text(json.dumps(metadata))
        manifest["files"][name].update(size=path.stat().st_size, sha256=seed.digest(path))
        (self.output / "seed.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "exact host GBM/DRM graphics policy"):
            seed.load(self.output)

    def test_bundled_graphics_files_and_links_cannot_be_packaged(self):
        for index, name in enumerate(("libgbm.so.1", "resources/app/native/lib/libdrm.so.2.4.0",
                                      "resources/app/native/lib/libgbm.so")):
            with self.subTest(name=name):
                path = self.image / name
                if index == 2:
                    path.symlink_to("fixture.so")
                else:
                    self.put(path, b"bundled graphics fixture")
                with self.assertRaisesRegex(ValueError, "must not be bundled"):
                    seed.create(self.image, self.inputs, self.output.with_name("package-" + str(index)), "a" * 40)
                path.unlink()

    def test_recipe_cannot_add_a_bundled_graphics_library(self):
        manifest = self.package()
        manifest["files"]["resources/app/native/lib/libgbm.so.1"] = {"link": "fixture.so"}
        (self.output / "seed.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "must not be bundled"):
            seed.load(self.output)


    def test_selected_product_must_match_image(self):
        with self.assertRaisesRegex(ValueError, "Selected product"):
            seed.create(self.image, self.inputs, self.output, "a" * 40, "welink" if self.PRODUCT == "hit" else "hit")
        self.assertFalse(self.output.exists())

    def test_build_cannot_relabel_other_vendor(self):
        other = seed.PRODUCTS["welink" if self.PRODUCT == "hit" else "hit"]
        self.put(self.image / "resources/app/package.json", json.dumps({"productName": other["vendorProduct"], "version": other["vendorVersion"]}).encode())
        with self.assertRaisesRegex(ValueError, "product"):
            self.package()

    def test_seed_cannot_cross_product_family(self):
        manifest = self.package()
        manifest["product"] = "welink" if self.PRODUCT == "hit" else "hit"
        (self.output / "seed.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "product/version"):
            seed.load(self.output)

    def test_identity_helpers_are_exact_public_exceptions(self):
        for name in ("native_product.js", "native_product.py", "native_products.json"):
            self.assertTrue(seed.public_literal("resources/app/" + name))
        self.assertFalse(seed.public_literal("resources/app/vendor-secret.js"))
        self.assertFalse(seed.public_literal("resources/app/pedestal/logo.png"))


class OrdinarySeedTests(SeedTests):
    PRODUCT = "welink"

    def test_language_bundle_rebuilt_from_private_files_before_verification(self):
        lines = [b"const desktopLanguages = {}, wifiLanguages = {};"]
        for variable, base in [("desktopLanguages", "pedestal"), ("wifiLanguages", "plugin/OneWIFI/dist")]:
            for code in ("1033", "2052"):
                lines.append(f"{variable}[{code}] = () => Object.assign({{}},".encode())
                for filename in ("a.js", "z.js"):
                    path = f"{base}/resources/language/{code}/{filename}"
                    data = f"module.exports = 'PRIVATE_LANGUAGE_{code}_{filename}';\r\n".encode()
                    self.put(self.inputs / "vendor-app" / path, data)
                    self.put(self.image / "resources/app" / path, data)
                    lines.append(b"((module)=>{\n" + data.replace(b"\r\n", b"\n") +
                                 b"\nreturn module.exports;})({exports:{}}),")
                lines.append(b");")
        name = "resources/app/native/desktop_languages.js"
        expected = b"\n".join(lines)
        self.put(self.image / name, expected)
        self.package()
        self.assertFalse((self.output / "payload" / name).exists())
        self.assertNotIn(b"PRIVATE_LANGUAGE", (self.output / "seed.json").read_bytes())
        manifest = seed.load(self.output)
        self.assertEqual((self.materialize(manifest) / name).read_bytes(), expected)
        manifest["files"][name]["source"] = "payload"
        (self.output / "seed.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "Invalid renderer recipe"):
            seed.load(self.output)


class GraphicsDependencyTests(unittest.TestCase):
    def test_native_package_declares_all_mandatory_ia32_graphics_packages(self):
        control = "Depends: " + build_deb.DEPENDENCIES + "\n"
        build_deb.require_graphics_dependencies(control)
        for dependency in ("libgbm1:i386", "libdrm2:i386", "libgl1-mesa-dri:i386"):
            self.assertIn(dependency, build_deb.DEPENDENCIES.split(", "))
            for replacement in (dependency.split(":")[0], dependency.replace(":i386", ":amd64"),
                                dependency + " | some-other-package", "some-other-package"):
                with self.subTest(dependency=dependency, replacement=replacement):
                    with self.assertRaisesRegex(ValueError, "mandatory ia32 graphics dependencies"):
                        build_deb.require_graphics_dependencies(control.replace(dependency, replacement))

    def test_folded_versioned_dependencies_retain_the_same_requirement(self):
        build_deb.require_graphics_dependencies("Depends: libgbm1:i386 (>= 20.3.5),\n"
                                                " libdrm2:i386, libgl1-mesa-dri:i386\n")


class PackageActivationTests(unittest.TestCase):
    """Real installer/settings transactions in disposable homes, without Electron.

    The launch probe is a copied Python executable that reports its own executable,
    selected build and profile. Requires node, gio, xprop and systemd-run on PATH.
    """

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="welink-package-activation-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "desktop home"
        self.home.mkdir(mode=0o700)
        self.package = self.root / "package"
        self.package.mkdir()
        sources = Path(__file__).resolve().parent
        self.integration = sources.parent / "NativeIntegration"
        for name in ("seed.py", "package_install.py"):
            shutil.copyfile(sources / name, self.package / name)
        tools = self.package / "tools"
        tools.mkdir()
        for name in ("acquire.py", "acquire_image_inputs.py", "extract_asar.py", "delta.py", "derived.py", "install_desktop.py",
                     "image-inputs.lock.json", "image-inputs.welink.lock.json", "custom-background.integrity.json"):
            shutil.copyfile(seed.TOOLS / name, tools / name)
        for name in ("native_product.py", "native_products.json"):
            shutil.copyfile(self.integration / name, tools / name)
        self.environment = {"HOME": str(self.home), "PATH": os.environ.get("PATH", os.defpath),
                            "LANG": "C.UTF-8", "XDG_CONFIG_HOME": str(self.root / "desktop config"),
                            "XDG_DATA_HOME": str(self.home / ".local/share")}

    def put(self, path, content, mode=0o600):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def snapshot(self, path):
        return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)

    def settings(self, image, operation="get"):
        result = subprocess.run(["node", "-e", r'''
const [source, home, profile, appRoot, operation] = process.argv.slice(1);
const settings = require(source).createAutostart({
  app: { getPath: name => {
    if (name !== 'home') throw new Error('Unexpected application path: ' + name);
    return home;
  }, getName: () => 'WeLink activation fixture' },
  profileRoot: profile, appRoot, execPath: require('path').join(appRoot, 'native/launch-welink')
});
if (operation !== 'get') settings.set(operation === 'enable');
console.log(JSON.stringify({ filename: settings.filename, enabled: settings.get() }));
''', str(self.integration / "platform_settings.js"), str(self.home), str(self.profile),
            str(image / "resources/app"), operation], env=self.environment, text=True,
            capture_output=True, check=True, timeout=15)
        return json.loads(result.stdout)

    def prepare(self, disabled=None, apm=False, absent=False, default_config=False, product="hit", revisions=(1, 2)):
        self.product = seed.PRODUCTS[product]
        self.apm = self.product["packageName"] + ".apm" if apm else ""
        name = self.product["stateName"] + ("-apm" if apm else "")
        major = self.product["versionMajor"]
        if apm:
            self.environment.update(WELINK_NATIVE_APM_PACKAGE=self.apm, APM_PKG_NAME=self.apm, IS_ACE_ENV="1")
        if default_config:
            del self.environment["XDG_CONFIG_HOME"]
        self.config = Path(self.environment.get("XDG_CONFIG_HOME", self.home / ".config"))
        self.install = self.home / ".local/opt" / name if apm else self.home / ".local/opt"
        self.profile = self.home / ".local/share" / name / "profile"
        self.profile.mkdir(parents=True, mode=0o700)
        self.put(self.profile / ".native-product.json", json.dumps({"format": 1, "product": product, "apmPackage": self.apm or None}).encode())
        self.put(self.profile / "sentinel", b"existing profile state\n")
        self.launcher = self.home / ".local/bin" / name
        self.desktop = self.home / ".local/share/applications" / ((self.apm or self.product["packageName"]) + ".desktop")
        versions = [f"r{major}.{revision}" for revision in revisions]
        self.base, self.target = [self.install / (self.product["stateName"] + "-" + version) / "image" for version in versions]
        for image, version in zip((self.base, self.target), versions):
            native = image / "resources/app/native"
            native.mkdir(parents=True)
            shutil.copyfile(self.integration / "update_supervisor.py", native / "update_supervisor.py")
            for filename in ("native_product.py", "native_products.json"):
                shutil.copyfile(self.integration / filename, native / filename)
            self.put(image / "resources/app/package.json", json.dumps({
                "productName": self.product["vendorProduct"], "version": self.product["vendorVersion"]}).encode())
            shutil.copyfile(Path(sys.executable).resolve(), image / "electron")
            (image / "electron").chmod(0o755)
            self.put(native / "build.json", json.dumps({"build": self.product["buildPrefix"] + "-" + version,
                "platform": "linux", "arch": "ia32", "product": product,
                "upstream": {"product": self.product["vendorProduct"], "version": self.product["vendorVersion"]}}).encode())
            self.put(native / "activation_probe.py", b'''import json, os, sys
from pathlib import Path
receipt = Path(os.environ["PACKAGE_ACTIVATION_RECEIPT"])
temporary = receipt.with_suffix(".tmp")
temporary.write_text(json.dumps({
    "executable": os.readlink("/proc/self/exe"),
    "build": json.loads(Path(__file__).with_name("build.json").read_text())["build"],
    "profile": os.environ.get("WELINK_NATIVE_PROFILE_DIR"),
    "arguments": sys.argv[1:]
}))
temporary.replace(receipt)
''')
            self.put(native / "launch-welink", ("#!/bin/sh\nset -eu\nexec " +
                shlex.quote(str(image / "electron")) + " -I " + shlex.quote(str(native / "activation_probe.py")) +
                ' "$@"\n').encode(), 0o755)
            (image / "launch-welink").symlink_to("resources/app/native/launch-welink")
            self.put(image / "resources/app/pedestal/resources/icon/app.ico", b"synthetic product icon fixture")
        command = [sys.executable, "-I", str(self.package / "tools/install_desktop.py"),
                   "--image", str(self.base), "--home", str(self.home), "--profile", str(self.profile),
                   "--preserve-defaults"]
        if apm:
            command += ["--apm-package", self.apm]
        subprocess.run(command, env=self.environment, capture_output=True, text=True, check=True, timeout=15)
        setting = self.settings(self.base, "get" if absent else "enable")
        self.autostart = Path(setting["filename"])
        if disabled == "hidden":
            self.settings(self.base, "disable")
        if not absent:
            extra = b"# Retain desktop preferences\nX-GNOME-Autostart-Delay=13\n"
            if disabled == "gnome":
                extra += b"X-GNOME-Autostart-enabled=false\n"
            self.put(self.autostart, self.autostart.read_bytes() + extra, 0o640)
        inactive = self.home / ".config" if not default_config else self.root / "inactive config"
        retained = {
            self.config / "mimeapps.list": b"[Default Applications]\nx-scheme-handler/hwwelink=other-app.desktop;\n",
            inactive / "mimeapps.list": b"[Default Applications]\ntext/plain=editor.desktop;\n",
            self.config / "autostart/other-app.desktop": b"[Desktop Entry]\nType=Application\nExec=/bin/false\n",
            inactive / "autostart" / self.autostart.name: self.autostart.read_bytes() if not absent else b"unrelated entry\n",
        }
        for path, content in retained.items():
            self.put(path, content)
        self.retained = {path: self.snapshot(path) for path in (*retained, self.profile / "sentinel",
                                                              self.profile / ".native-product.json")}
        paths = [self.launcher, self.desktop] + ([] if absent else [self.autostart])
        self.before = {path: self.snapshot(path) for path in paths}

    def activate(self, succeeds=True):
        result = subprocess.run([sys.executable, "-I", "-c", '''import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import package_install
home, profile, launcher, image, install = map(Path, sys.argv[2:7])
target = package_install.seed.image_identity(image)
product = target["product"]
previous = package_install.installed_image(launcher, install, product, target=target, profile=profile, apm=sys.argv[7] or None)
package_install.activate(home, profile, launcher, image, sys.argv[7], previous, product)
if package_install.installed_image(launcher, install, product)[0] != image:
    raise RuntimeError("Package activation did not select the requested image")
''', str(self.package), str(self.home), str(self.profile), str(self.launcher), str(self.target),
            str(self.install), self.apm], env=self.environment, capture_output=True, text=True, timeout=30)
        if succeeds:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def assert_retained(self):
        for path, before in self.retained.items():
            self.assertEqual(self.snapshot(path), before, str(path))

    def assert_backup(self):
        backups = list((self.profile.parent / "package-backups").glob("before-*/integration.json"))
        self.assertEqual(len(backups), 1)
        journal = json.loads(backups[0].read_text())
        self.assertEqual(set(journal), {str(path) for path in self.before})
        for path, snapshot in self.before.items():
            if snapshot is None:
                self.assertIsNone(journal[str(path)])
                continue
            data, mode = snapshot
            self.assertEqual(base64.b64decode(journal[str(path)]["data"]), data)
            self.assertEqual(journal[str(path)]["mode"], mode)
        self.assertEqual((backups[0].parent / "profile/sentinel").read_bytes(), (self.profile / "sentinel").read_bytes())

    def assert_launches(self, image):
        # A visible copy exercises the retained command even when the owned entry
        # is disabled; the user's actual entry and preference remain untouched.
        entry = self.root / "launch probe.desktop"
        self.put(entry, b"\n".join(line for line in self.autostart.read_bytes().splitlines()
                                  if line not in (b"Hidden=true", b"X-GNOME-Autostart-enabled=false")) + b"\n")
        receipt = self.root / "launch-receipt.json"
        receipt.unlink(missing_ok=True)
        subprocess.run(["gio", "launch", str(entry)], env=dict(self.environment, PACKAGE_ACTIVATION_RECEIPT=str(receipt)),
                       capture_output=True, text=True, check=True, timeout=15)
        deadline = time.monotonic() + 5
        while not receipt.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(receipt.is_file(), "The desktop entry did not launch the image probe")
        self.assertEqual(json.loads(receipt.read_text()), {
            "executable": str(image / "electron"),
            "build": json.loads((image / "resources/app/native/build.json").read_text())["build"],
            "profile": str(self.profile), "arguments": [str(image / "resources/app")],
        })

    def assert_migrated(self, enabled):
        self.assertEqual(self.settings(self.target)["enabled"], enabled)
        old, mode = self.before[self.autostart]
        current = self.autostart.read_bytes()
        preferences = lambda data: [line for line in data.splitlines() if not line.startswith((b"Exec=", b"TryExec="))]
        self.assertEqual(preferences(current), preferences(old))
        self.assertEqual(stat.S_IMODE(self.autostart.stat().st_mode), mode)
        self.assert_retained()
        self.assert_backup()
        self.assert_launches(self.target)

    def test_enabled_autostart_launches_new_package_from_actual_xdg_config(self):
        self.prepare()
        self.assertTrue(self.settings(self.base)["enabled"])
        self.assert_launches(self.base)
        self.activate()
        self.assert_migrated(True)

    def test_hidden_autostart_migrates_without_enabling(self):
        self.prepare(disabled="hidden")
        self.activate()
        self.assert_migrated(False)

    def test_gnome_disabled_autostart_migrates_in_default_config(self):
        self.prepare(disabled="gnome", default_config=True)
        self.activate()
        self.assert_migrated(False)

    def test_absent_autostart_is_not_created(self):
        self.prepare(absent=True)
        self.activate()
        self.assertFalse(self.autostart.exists())
        self.assertFalse(self.settings(self.target)["enabled"])
        self.assert_retained()
        self.assert_backup()

    def test_unrelated_entry_at_owned_filename_is_not_overwritten(self):
        self.prepare()
        self.put(self.autostart, b"[Desktop Entry]\nType=Application\nExec=/bin/false\n")
        self.before[self.autostart] = self.snapshot(self.autostart)
        self.activate(succeeds=False)
        for path, before in self.before.items():
            self.assertEqual(self.snapshot(path), before)
        self.assert_retained()

    def test_apm_autostart_retains_stable_launcher(self):
        self.prepare(apm=True)
        self.activate()
        self.assertTrue(self.settings(self.target)["enabled"])
        self.assertEqual(self.snapshot(self.autostart), self.before[self.autostart])
        self.assert_retained()
        self.assert_backup()

    def test_ordinary_autostart_and_profile_stay_isolated(self):
        self.prepare(product="welink")
        hit = self.home / ".local/share/hit-welink-native/profile/sentinel"
        self.put(hit, b"retained HIT profile")
        self.activate()
        self.assert_migrated(True)
        self.assertEqual(hit.read_bytes(), b"retained HIT profile")
        self.assertFalse((self.home / ".local/bin/hit-welink-native").exists())

    def test_ordinary_apm_activation_preserves_host_profile(self):
        self.prepare(product="welink", apm=True)
        self.activate()
        self.assertEqual(self.snapshot(self.autostart), self.before[self.autostart])
        self.assert_retained()
        self.assert_backup()

    def test_ordinary_rejects_hit_previous_image(self):
        self.prepare(product="welink")
        self.put(self.base / "resources/app/native/build.json", json.dumps({
            "build": "hit-native-linux-ia32-r45.1", "platform": "linux", "arch": "ia32"}).encode())
        self.put(self.base / "resources/app/package.json", json.dumps({"productName": "HIT APP", "version": "7.47.6"}).encode())
        self.activate(succeeds=False)
        for path, before in self.before.items():
            self.assertEqual(self.snapshot(path), before)

    def test_ordinary_apm_rejects_hit_package_context(self):
        self.prepare(product="welink", apm=True)
        command = [sys.executable, "-I", str(self.package / "tools/install_desktop.py"),
                   "--image", str(self.target), "--home", str(self.home), "--apm-package", "cn.edu.hit.welink.native.apm",
                   "--preserve-defaults", "--plan"]
        result = subprocess.run(command, env=self.environment, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("APM package does not match", result.stderr)


    def recipe(self):
        metadata_path = self.target / "resources/app/native/build.json"
        metadata = json.loads(metadata_path.read_bytes())
        metadata.update(graphicsRuntimePolicy=seed.GRAPHICS_RUNTIME_POLICY,
                        hostGraphicsLibraries=list(seed.HOST_GRAPHICS_LIBRARIES))
        self.put(metadata_path, json.dumps(metadata).encode())
        inputs = self.root / "recipe-inputs"
        inputs.mkdir()
        shutil.copyfile(seed.TOOLS / self.product["inputLock"], inputs / "image-inputs.lock.json")
        for name in ("package.json", "pedestal/resources/icon/app.ico"):
            target = inputs / "vendor-app" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.target / "resources/app" / name, target)
        for path in self.target.rglob("*"):
            if path.is_file() and not path.is_symlink():
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        with contextlib.redirect_stdout(io.StringIO()):
            manifest = seed.create(self.target, inputs, self.root / "retry-recipe", "a" * 40)
        return manifest

    def test_failed_profile_gate_preserves_seed_inventory_for_retry(self):
        self.prepare(product="welink")
        manifest = self.recipe()
        directory = self.profile.parent / ".welink-native-profile-gates"
        directory.mkdir(mode=0o700, exist_ok=True)
        filename = directory / (hashlib.sha256(os.fsencode(self.profile)).hexdigest() + ".lock")
        with filename.open("wb") as gate:
            os.fchmod(gate.fileno(), 0o600)
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.activate(succeeds=False)
            self.assertIn("正常退出", result.stderr)
        # A failed activation must not add a supervisor/helper bytecode cache to
        # the sealed image. The next setup attempt uses this exact inventory.
        self.assertFalse(list(self.target.rglob("__pycache__")))
        seed.verify(self.target, manifest, namespace_sandbox=True)
        self.activate()
        seed.verify(self.target, manifest, namespace_sandbox=True)
        self.assert_migrated(True)


    def missing_hit(self):
        self.prepare(disabled="hidden", revisions=(23, 24))
        # Reproduce the pre-catalog r45.23 launcher without the later guard.
        text = self.launcher.read_bytes()
        start = text.index(b'for argument in "$@"; do\n')
        end = text.index(b'done\n', start) + len(b'done\n')
        lines = (text[:start] + text[end:]).splitlines(keepends=True)
        lines[2] = b"# HIT native desktop integration r45.8; generated by install_desktop.py.\n"
        lines[14] = b'        "$release_root"/hit-welink-native-r*/image/electron) image=${running%/electron} ;;\n'
        self.put(self.launcher, b"".join(lines), 0o755)
        self.before[self.launcher] = self.snapshot(self.launcher)
        self.desktop.unlink()  # No user override on the affected system.
        self.before[self.desktop] = None
        shutil.rmtree(self.base.parent)

    def test_missing_hit_r45_23_activates_r45_24_without_reenabling_autostart(self):
        self.missing_hit()
        self.activate()
        self.assert_migrated(False)
        self.assertFalse(self.base.parent.exists())

    def test_missing_ordinary_release_keeps_its_own_profile(self):
        self.prepare(product="welink", revisions=(3, 4))
        shutil.rmtree(self.base.parent)
        self.activate()
        self.assert_migrated(True)
        self.assertFalse((self.home / ".local/bin/hit-welink-native").exists())

    def test_missing_release_rejects_downgrade_custom_and_noncanonical_pointers(self):
        self.missing_hit()
        def select(version="r45.24"):
            return package_install.package_image(self.launcher, self.install, self.profile, "", self.product,
                {"build": self.product["buildPrefix"] + "-" + version})
        with self.assertRaisesRegex(ValueError, "拒绝降级"):
            select("r45.18")
        self.assertFalse(select("r45.23")[1])
        original = self.launcher.read_bytes()
        for invalid in (original.replace(b"integration r45.8;", b"integration;"),
                        original.replace(b"-r*/image", b"-r45.*/image"), original + b"exit 1\n",
                        original.replace(b"/profile'", b"/other'"), original.replace(b"# HIT", b"# WeLink"),
                        original.replace(b"r45.23", b"r45.023"), original.replace(b"r45.23", b"r46.3"),
                        original.replace(b"hit-welink-native-r45.23", b"welink-native-r46.3"),
                        original.replace(b"/opt/", b"/opt/../elsewhere/"), original + b"image=/tmp/other\n"):
            with self.subTest(pointer=invalid.splitlines()[4]), self.assertRaises((ValueError, RuntimeError)):
                self.put(self.launcher, invalid, 0o755)
                select()
        self.put(self.launcher, original, 0o755)
        self.base.parent.symlink_to(self.root / "missing")
        with self.assertRaises((ValueError, RuntimeError)):
            select()
        self.base.parent.unlink()
        self.base.mkdir(parents=True)  # Partial release: no build.json.
        with self.assertRaisesRegex(RuntimeError, "不完整"):
            select()
        self.launcher.unlink()
        self.launcher.symlink_to(self.root / "missing-launcher")
        with self.assertRaises(RuntimeError):
            select()
        self.assert_retained()
        self.assertFalse((self.profile.parent / "package-backups").exists())

    @unittest.skipIf(os.geteuid() == 0, "The package entry requires an unprivileged desktop user")
    def test_missing_release_requires_consent_and_install_lock_before_reconstruction(self):
        from PIL import Image
        self.missing_hit()
        # Pin a synthetic ICO in the disposable package only. No vendor bytes or network.
        icon = self.target / "resources/app/pedestal/resources/icon/app.ico"
        size = self.product["vendorIconSize"]
        Image.new("RGBA", (size, size), "red").save(icon, sizes=[(size, size)])
        catalog = self.package / "tools/native_products.json"
        products = json.loads(catalog.read_bytes())
        products["hit"]["vendorIconSha256"] = seed.digest(icon)
        catalog.write_text(json.dumps(products))
        manifest = self.recipe()
        for item in (self.root / "retry-recipe").iterdir():
            item.rename(self.package / item.name)
        shutil.rmtree(self.target.parent)
        # Only the external acquisition boundary supplies fixture inputs. The
        # real entry, recipe, verification, publication and activation all run.
        command = [sys.executable, "-I", "-c", '''import shutil, sys
from pathlib import Path
root = Path(sys.argv.pop(1))
sys.path.insert(0, str(root / "package"))
import package_install
def inputs(args):
    if not args.accept_vendor_terms:
        raise AssertionError("Unauthorized acquisition")
    return shutil.copytree(root / "recipe-inputs", args.output)
package_install.prepare_image_inputs = inputs
sys.exit(package_install.main())
''', str(self.root), "--no-launch"]
        def run(*options, **env):
            return subprocess.run([*command, *options], env=dict(self.environment, **env),
                                  capture_output=True, text=True, timeout=10)
        self.assertIn("--accept-vendor-terms", run("--no-gui").stderr)
        self.put(self.root / "zenity", b'#!/bin/sh\ntest "$1" = --question && exit 1\nexit 2\n', 0o755)
        canceled = run(DISPLAY="fixture", PATH=str(self.root) + os.pathsep + self.environment["PATH"])
        self.assertEqual(canceled.returncode, 130, canceled.stderr)
        with (self.install / ".native-image-install.lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotEqual(run("--no-gui", "--accept-vendor-terms").returncode, 0)
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(self.snapshot(self.launcher), self.before[self.launcher])
        self.assert_retained()
        repaired = run("--no-gui", "--accept-vendor-terms")
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        seed.verify(self.target, manifest)
        after = self.snapshot(self.launcher)
        self.assertEqual(run("--no-gui").returncode, 0)
        self.assertEqual(self.snapshot(self.launcher), after)
        self.assert_migrated(False)

    def fail_after_integration(self, external_edit=False):
        # Fault injection happens only after the real installer has completed its
        # writes. Planning and activation still use the production implementation.
        installer = self.package / "tools/install_desktop.py"
        real_installer = installer.with_name("real_install_desktop.py")
        installer.rename(real_installer)
        edit = ""
        if external_edit:
            edit = (f"    entry = Path({str(self.autostart)!r})\n"
                    "    entry.write_bytes(entry.read_bytes() + b'# Subsequent user edit\\n')\n"
                    f"    Path({str(self.root / 'external-edit.desktop')!r}).write_bytes(entry.read_bytes())\n")
        self.put(installer, ("import runpy, sys\nfrom pathlib import Path\n" +
            f"runpy.run_path({str(real_installer)!r}, run_name='__main__')\n" +
            "if '--plan' not in sys.argv:\n" + edit +
            "    raise RuntimeError('Injected failure after real integration writes')\n").encode())

    def test_failed_activation_restores_owned_autostart_and_launcher(self):
        self.prepare()
        self.fail_after_integration()
        result = self.activate(succeeds=False)
        self.assertIn("Injected failure after real integration writes", result.stderr)
        for path, before in self.before.items():
            self.assertEqual(self.snapshot(path), before)
        self.assert_retained()
        self.assert_backup()
        self.assert_launches(self.base)

    def test_failed_activation_does_not_overwrite_subsequent_autostart_edit(self):
        self.prepare()
        self.fail_after_integration(external_edit=True)
        result = self.activate(succeeds=False)
        self.assertIn("Injected failure after real integration writes", result.stderr)
        self.assertEqual(self.autostart.read_bytes(), (self.root / "external-edit.desktop").read_bytes())
        for path in (self.launcher, self.desktop):
            self.assertEqual(self.snapshot(path), self.before[path])
        self.assert_retained()
        self.assert_backup()


if __name__ == "__main__":
    unittest.main()
