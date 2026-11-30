#!/usr/bin/env python3
"""Synthetic host-graphics policy regressions; no app, SDK, or image build."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import assemble_app as assembly


def elf_bytes(soname=None, needed=(), payload=b""):
    """Small, non-runnable ELF32 metadata fixture inspected by real readelf."""
    strings = bytearray(b"\0")

    def string(value):
        offset = len(strings)
        strings.extend(value.encode() + b"\0")
        return offset

    entries = [(29, string("$ORIGIN/runtime"))]
    if soname:
        entries.append((14, string(soname)))
    entries.extend((1, string(name)) for name in needed)
    string_offset = 52 + 2 * 32
    dynamic_offset = (string_offset + len(strings) + 3) & ~3
    entries = [(5, string_offset), (10, len(strings)), *entries, (0, 0)]
    dynamic = b"".join(struct.pack("<iI", *entry) for entry in entries)
    section_names = b"\0.dynstr\0.dynamic\0.shstrtab\0"
    names_offset = dynamic_offset + len(dynamic)
    section_offset = (names_offset + len(section_names) + len(payload) + 3) & ~3
    size = section_offset + 4 * 40
    ident = b"\x7fELF\x01\x01\x01" + b"\0" * 9
    header = struct.pack("<16sHHIIIIIHHHHHH", ident, 3, 3, 1, 0, 52,
                         section_offset, 0, 52, 32, 2, 40, 4, 3)
    segments = struct.pack("<8I", 1, 0, 0, 0, size, size, 4, 4096)
    segments += struct.pack("<8I", 2, dynamic_offset, dynamic_offset, dynamic_offset,
                            len(dynamic), len(dynamic), 4, 4)
    body = (header + segments + strings).ljust(dynamic_offset, b"\0")
    body = (body + dynamic + section_names + payload).ljust(section_offset, b"\0")
    sections = bytes(40)
    sections += struct.pack("<10I", 1, 3, 2, string_offset, string_offset, len(strings), 0, 0, 1, 0)
    sections += struct.pack("<10I", 9, 6, 2, dynamic_offset, dynamic_offset, len(dynamic), 1, 0, 4, 8)
    sections += struct.pack("<10I", 18, 3, 0, 0, names_offset, len(section_names), 0, 0, 1, 0)
    return body + sections


def write_elf(path, **kwargs):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(elf_bytes(**kwargs))
    path.chmod(0o755)
    return path


class GraphicsPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.image, self.app = self.image_layout("image")

    def image_layout(self, name):
        image = self.root / name
        app = image / "resources/app"
        app.mkdir(parents=True)
        return image, app

    def provider(self, name="provider"):
        root = self.root / name
        return assembly.Provider(name, root, [root / "lib"])

    def test_graphics_are_exact_separate_and_never_selected(self):
        self.assertEqual(assembly.HOST_GRAPHICS, {"libgbm.so.1", "libdrm.so.2"})
        self.assertFalse(assembly.HOST_GRAPHICS & assembly.HOST_GLIBC)
        self.assertEqual(assembly.GRAPHICS_RUNTIME_POLICY, "host-gbm-drm-v1")
        electron = write_elf(self.image / "electron", needed=(
            "libgbm.so.1", "libdrm.so.2", "libother.so.1", "libc.so.6"))
        for name in assembly.HOST_GRAPHICS:
            write_elf(self.root / "provider/lib" / name, soname=name,
                      needed=("lib-build-only-driver.so.1",))
        write_elf(self.root / "provider/lib/libother.so.1", soname="libother.so.1",
                  needed=("libpthread.so.0",))
        selected, host_glibc, host_graphics, versions = assembly.install_closure(
            self.image, self.app, [(electron, "Electron")], [self.provider()], ())
        self.assertEqual(set(selected), {"libother.so.1"})
        self.assertEqual(host_glibc, ["libc.so.6", "libpthread.so.0"])
        self.assertEqual(host_graphics, ["libdrm.so.2", "libgbm.so.1"])
        self.assertEqual(versions, [])
        self.assertEqual(selected["libother.so.1"]["neededBy"], ["electron"])
        self.assertEqual({p.name for p in (self.app / "native/lib/runtime").iterdir()}, {"libother.so.1"})

    def test_graphics_contract_does_not_depend_on_incidental_needed_entries(self):
        selected, host_glibc, host_graphics, _ = assembly.install_closure(
            self.image, self.app, [], [], ("libgbm.so.1",))
        self.assertEqual(selected, {})
        self.assertEqual(host_glibc, [])
        self.assertEqual(host_graphics, sorted(assembly.HOST_GRAPHICS))

    def test_other_missing_dependencies_still_fail_closed(self):
        electron = write_elf(self.image / "electron", needed=("libmissing.so.1",))
        with self.assertRaisesRegex(assembly.AssemblyError, r"Missing ia32 runtime DSOs \(no host fallback\)"):
            assembly.install_closure(self.image, self.app, [(electron, "Electron")], [], ())

    def test_provider_aliases_of_host_libraries_are_rejected(self):
        for index, soname in enumerate((*sorted(assembly.HOST_GRAPHICS), "libc.so.6")):
            with self.subTest(soname=soname):
                image, app = self.image_layout("provider-alias-" + str(index))
                prefix = "provider-" + str(index)
                write_elf(self.root / prefix / "lib/libalias.so.1", soname=soname)
                with self.assertRaisesRegex(assembly.AssemblyError, "Refusing to bundle .* library or alias"):
                    assembly.install_closure(image, app, [], [self.provider(prefix)], ("libalias.so.1",))
                self.assertFalse((app / "native/lib/runtime/libalias.so.1").exists())

    def test_root_and_prebundled_aliases_are_rejected(self):
        for index, soname in enumerate(sorted(assembly.HOST_GRAPHICS)):
            for kind in ("root", "prebundled"):
                with self.subTest(soname=soname, kind=kind):
                    image, app = self.image_layout(kind + str(index))
                    alias = write_elf(image / "libalias.so.1", soname=soname)
                    roots = [(alias, "native root")] if kind == "root" else []
                    dlopen = ("libalias.so.1",) if kind == "prebundled" else ()
                    with self.assertRaisesRegex(assembly.AssemblyError, "Refusing to bundle host graphics"):
                        assembly.install_closure(image, app, roots, [], dlopen)

    def test_unreferenced_distribution_shadow_is_rejected(self):
        write_elf(self.image / "libgbm.so.1", soname="libgbm.so.1")
        with self.assertRaisesRegex(assembly.AssemblyError, "Refusing to bundle host graphics"):
            assembly.install_closure(self.image, self.app, [], [], ())

    def test_inventory_rejects_nested_files_links_and_unreferenced_aliases(self):
        for index, soname in enumerate(sorted(assembly.HOST_GRAPHICS)):
            for kind in ("file", "link", "alias"):
                with self.subTest(soname=soname, kind=kind):
                    image, app = self.image_layout("inventory-" + kind + str(index))
                    directory = app / "vendor/deep"
                    directory.mkdir(parents=True)
                    if kind == "link":
                        (directory / soname).symlink_to("missing-target")
                    else:
                        write_elf(directory / ("renamed-payload" if kind == "alias" else soname), soname=soname)
                    with self.assertRaisesRegex(assembly.AssemblyError, "Refusing to bundle host graphics"):
                        assembly.inventory(image)

    def test_inventory_preserves_other_libraries_and_portable_links(self):
        write_elf(self.app / "vendor/libother.so.1", soname="libother.so.1")
        (self.app / "vendor/libother.so").symlink_to("libother.so.1")
        records = assembly.inventory(self.image)
        self.assertEqual(records["resources/app/vendor/libother.so"], {"link": "libother.so.1"})
        self.assertIn("sha256", records["resources/app/vendor/libother.so.1"])

    def finalization_fixture(self, needed=(), metadata_change=None):
        (self.app / "native/lib/runtime").mkdir(parents=True)
        metadata = {
            "hostGlibcLibraries": ["libc.so.6"], "requiredGlibcVersions": [], "runtimeLibraries": {},
            "graphicsRuntimePolicy": assembly.GRAPHICS_RUNTIME_POLICY,
            "hostGraphicsLibraries": sorted(assembly.HOST_GRAPHICS),
        }
        if metadata_change:
            metadata_change(metadata)
        assembly.write_new(self.app / "native/build.json", assembly.json_bytes(metadata))
        records = assembly.inventory(self.image)
        assets = {name.removeprefix("resources/app/"): item["sha256"] for name, item in records.items()}
        identity = "graphics-regression:sha256:" + hashlib.sha256(assembly.json_bytes(assets)).hexdigest()
        manifest = self.root / "manifest"
        manifest.mkdir()
        header = assembly.manifest_header(assets, identity)
        assembly.write_new(manifest / "native_integrity_manifest.h", header)
        state = {
            "format": assembly.FORMAT, "phase": "prepared", "identity": identity, "build": "graphics-regression",
            "image": str(self.image), "checker": assembly.CHECKER, "assets": assets, "files": records,
            "headerSha256": hashlib.sha256(header).hexdigest(), "sourceDateEpoch": 0,
        }
        assembly.write_new(manifest / "assembly-state.json", assembly.json_bytes(state))
        payload = identity.encode() + b"\0"
        for name, sha in assets.items():
            payload += name.encode() + b"\0" + sha.encode() + b"\0"
        checker = write_elf(self.root / "checker.so", soname="sqlite_plugin.dll.so", needed=needed, payload=payload)
        args = SimpleNamespace(output=self.image, manifest_dir=manifest, checker=checker)
        # Export validation is independent of the finalization policy under test;
        # these metadata-only fixtures intentionally have no executable functions.
        checked = mock.patch.object(assembly, "native_elf", return_value=assembly.elf_info(checker))
        return args, checked

    def test_finalize_accepts_declared_host_graphics_without_bundling(self):
        args, checked = self.finalization_fixture(needed=("libgbm.so.1", "libdrm.so.2", "libc.so.6"))
        with checked, contextlib.redirect_stdout(io.StringIO()):
            assembly.finalize_locked(args)
        self.assertEqual(assembly.load_json(args.manifest_dir / "assembly-state.json")["phase"], "finalized")
        self.assertTrue((self.app / assembly.CHECKER).is_file())
        self.assertEqual(list((self.app / "native/lib/runtime").iterdir()), [])

    def test_finalize_resumes_verified_elf_magic_prefix(self):
        args, checked = self.finalization_fixture(needed=("libgbm.so.1", "libdrm.so.2"))
        data = args.checker.read_bytes()
        target = self.app / assembly.CHECKER
        staging = target.with_name("." + target.name + ".finalize-" + assembly.digest(args.checker))
        staging.write_bytes(data[:4])
        with checked, contextlib.redirect_stdout(io.StringIO()):
            assembly.finalize_locked(args)
        self.assertEqual(target.read_bytes(), data)
        self.assertFalse(staging.exists())
        self.assertEqual(assembly.load_json(args.manifest_dir / "assembly-state.json")["phase"], "finalized")

    def test_partial_checker_does_not_exempt_other_elf_files(self):
        args, checked = self.finalization_fixture()
        target = self.app / assembly.CHECKER
        staging = target.with_name("." + target.name + ".finalize-" + assembly.digest(args.checker))
        staging.write_bytes(args.checker.read_bytes()[:4])
        unrelated = self.image / "unrelated-truncated-elf"
        unrelated.write_bytes(b"\x7fELF")
        with checked, self.assertRaises(subprocess.CalledProcessError) as failure:
            assembly.finalize_locked(args)
        self.assertEqual(failure.exception.cmd[-1], str(unrelated))
        self.assertFalse(target.exists())

    def test_finalize_rejects_unverified_partial_checker(self):
        args, checked = self.finalization_fixture()
        target = self.app / assembly.CHECKER
        staging = target.with_name("." + target.name + ".finalize-" + assembly.digest(args.checker))
        staging.write_bytes(b"\x7fELFwrong-prefix")
        with checked, self.assertRaisesRegex(assembly.AssemblyError, "differs from the verified bytes"):
            assembly.finalize_locked(args)
        self.assertFalse(target.exists())

    def test_finalize_rejects_other_unassembled_dependencies(self):
        args, checked = self.finalization_fixture(needed=("libmissing.so.1",))
        with checked, self.assertRaisesRegex(assembly.AssemblyError, "Checker introduces unassembled runtime dependencies"):
            assembly.finalize_locked(args)
        self.assertFalse((self.app / assembly.CHECKER).exists())

    def test_finalize_rejects_old_or_ambiguous_policy_metadata(self):
        changes = [
            lambda value: value.pop("graphicsRuntimePolicy"),
            lambda value: value.update(hostGraphicsLibraries=["libgbm.so.1"]),
            lambda value: value.update(hostGraphicsLibraries=["libgbm.so.1", "libdrm.so.2"]),
            lambda value: value["hostGlibcLibraries"].append("libgbm.so.1"),
            lambda value: value["runtimeLibraries"].update({"libdrm.so.2": {}}),
        ]
        for index, change in enumerate(changes):
            with self.subTest(index=index), tempfile.TemporaryDirectory(dir=self.root) as directory:
                original_root = self.root
                self.root = Path(directory)
                self.image, self.app = self.image_layout("image")
                try:
                    args, checked = self.finalization_fixture(metadata_change=change)
                    with checked, self.assertRaisesRegex(assembly.AssemblyError, "Prepared image"):
                        assembly.finalize_locked(args)
                    self.assertFalse((self.app / assembly.CHECKER).exists())
                finally:
                    self.root = original_root


class GraphicsLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.image = self.root / "image"
        self.runtime = self.image / "resources/app/native/lib/runtime"
        self.runtime.mkdir(parents=True)
        self.host = {name: write_elf(self.root / "host" / name, soname=name) for name in assembly.HOST_GRAPHICS}

    def loader_output(self, libraries=None):
        return "".join("\t" + name + " => " + str(path) + " (0xf1234000)\n"
                       for name, path in sorted((self.host if libraries is None else libraries).items()))

    def run_preflight(self, result=None, error=None):
        stderr = io.StringIO()
        result = result or subprocess.CompletedProcess([], 0, self.loader_output(), "")
        with mock.patch.object(sys, "argv", ["graphics-preflight", str(self.image)]), \
                mock.patch.object(subprocess, "run", return_value=result, side_effect=error) as loader, \
                contextlib.redirect_stderr(stderr):
            try:
                exec(compile(assembly.HOST_GRAPHICS_PREFLIGHT, "graphics-preflight", "exec"), {})
                status = 0
            except SystemExit as failure:
                status = failure.code
        return status, stderr.getvalue(), loader

    def test_preflight_uses_list_only_and_exact_application_library_path(self):
        status, stderr, loader = self.run_preflight()
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(loader.call_args.args[0], ["/lib/ld-linux.so.2", "--list", str(self.image / "electron")])
        self.assertEqual(loader.call_args.kwargs["env"]["LD_LIBRARY_PATH"], str(self.image) + ":" + str(self.runtime))
        self.assertEqual(loader.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_missing_loader_or_graphics_fail_clearly(self):
        cases = [
            (subprocess.CompletedProcess([], 127, "", "libgbm.so.1: cannot open shared object file"), None),
            (subprocess.CompletedProcess([], 0, self.loader_output({"libdrm.so.2": self.host["libdrm.so.2"]}), ""), None),
            (None, FileNotFoundError("/lib/ld-linux.so.2")),
        ]
        for result, error in cases:
            with self.subTest(result=result, error=error):
                status, stderr, _ = self.run_preflight(result, error)
                self.assertEqual(status, 1)
                self.assertIn("Host ia32 graphics preflight failed", stderr)
                self.assertIn("matching host/container i386 libgbm1, libdrm2 and libgl1-mesa-dri", stderr)

    def test_exact_shadow_including_dangling_symlink_fails_before_loader(self):
        (self.runtime / "libgbm.so.1").symlink_to("missing")
        status, stderr, loader = self.run_preflight()
        self.assertEqual(status, 1)
        self.assertIn("immutable image shadows libgbm.so.1", stderr)
        loader.assert_not_called()

    def test_resolved_alias_back_into_image_is_rejected(self):
        alias = write_elf(self.image / "renamed-graphics", soname="libgbm.so.1")
        link = self.root / "host/alias.so"
        link.symlink_to(alias)
        libraries = dict(self.host, **{"libgbm.so.1": link})
        status, stderr, _ = self.run_preflight(subprocess.CompletedProcess([], 0, self.loader_output(libraries), ""))
        self.assertEqual(status, 1)
        self.assertIn("immutable image shadows libgbm.so.1", stderr)

    def test_wrong_architecture_is_rejected(self):
        library = self.host["libgbm.so.1"]
        data = bytearray(library.read_bytes())
        data[4] = 2
        data[18:20] = b"\x3e\x00"
        library.write_bytes(data)
        status, stderr, _ = self.run_preflight()
        self.assertEqual(status, 1)
        self.assertIn("not a little-endian ia32 ELF library", stderr)

    def test_launcher_clears_inherited_loader_and_driver_overrides(self):
        overrides = {name: "caller-value" for name in (
            "LD_CALLER_CONTROLLED", "GBM_BACKEND", "GBM_BACKENDS_PATH", "GBM_DRIVERS_PATH", "LIBGL_DRIVERS_PATH", "DRI_DRIVER",
            "MESA_LOADER_DRIVER_OVERRIDE", "__EGL_VENDOR_LIBRARY_FILENAMES", "__EGL_VENDOR_LIBRARY_DIRS",
            "NODE_OPTIONS", "NODE_PATH", "ELECTRON_RUN_AS_NODE", "PYTHONPATH", "PYTHONHOME")}
        overrides.update(LD_LIBRARY_PATH="/caller/override", LD_PRELOAD="", LD_AUDIT="", GLIBC_TUNABLES="")
        prefix = assembly.LAUNCHER.split("SELF=", 1)[0]
        script = prefix + "/usr/bin/python3 -I -c 'import json,os; print(json.dumps(dict(os.environ)))'\n"
        result = subprocess.run(["/bin/bash", "-c", script], env=dict(os.environ, **overrides),
                                text=True, capture_output=True, check=True)
        environment = json.loads(result.stdout)
        self.assertFalse(set(overrides) & environment.keys())

    def test_original_launcher_refuses_shadow_without_profile_or_app_changes(self):
        native = self.image / "resources/app/native"
        (native / "lib/sqlite_plugin.dll.so").write_bytes(b"checker fixture")
        marker = self.root / "app-started"
        electron = self.image / "electron"
        electron.write_text("#!/bin/sh\nprintf started > '" + str(marker) + "'\n")
        electron.chmod(0o755)
        (self.image / "libgbm.so.1").symlink_to("missing")
        launcher = native / "launch-welink"
        launcher.write_text(assembly.LAUNCHER.replace("@NATIVE_PACKAGE@", "welink-native"))
        launcher.chmod(0o755)
        profile = self.root / "profile"
        profile.mkdir(mode=0o700)
        sentinel = profile / "existing-account-state"
        sentinel.write_bytes(b"unchanged")
        before = sentinel.stat()
        result = subprocess.run([str(launcher)], env=dict(os.environ, WELINK_NATIVE_PROFILE_DIR=str(profile)),
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Host ia32 graphics preflight failed", result.stderr)
        self.assertIn("immutable image shadows libgbm.so.1", result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(list(profile.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"unchanged")
        self.assertEqual(sentinel.stat().st_mtime_ns, before.st_mtime_ns)

    def test_generated_launcher_is_valid_bash(self):
        result = subprocess.run(["/bin/bash", "-n"], input=assembly.LAUNCHER, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
