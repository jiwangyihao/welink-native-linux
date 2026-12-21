#!/usr/bin/env python3
"""Build a Spark-compatible bootstrap or a self-contained native image DEB."""
import argparse
from email.parser import Parser
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import seed

HOST_GRAPHICS_PACKAGES = ("libgbm1:i386", "libdrm2:i386", "libgl1-mesa-dri:i386")
RUNTIME_DEPENDENCIES = ("bash, python3 (>= 3.11), python3-pil, libc6-i386 (>= 2.41), "
                f"{', '.join(HOST_GRAPHICS_PACKAGES)}, "
                "ca-certificates, zenity, x11-utils, xdg-utils, wmctrl, libglib2.0-bin, "
                "dbus-user-session, coreutils, desktop-file-utils, util-linux")
DEPENDENCIES = RUNTIME_DEPENDENCIES + ", pkexec, sudo"
LAUNCH = '''#!/bin/bash
set -euo pipefail
self=$(readlink -f -- "${BASH_SOURCE[0]}")
root=$(cd -- "$(dirname -- "$self")/.." && pwd -P)
exec /usr/bin/python3 -I "$root/package_install.py" -- "$@"
'''
SETUP = '''#!/bin/bash
set -euo pipefail
self=$(readlink -f -- "${BASH_SOURCE[0]}")
root=$(cd -- "$(dirname -- "$self")/.." && pwd -P)
exec /usr/bin/python3 -I "$root/package_install.py" "$@"
'''


def require_graphics_dependencies(control):
    dependencies = Parser().parsestr(control).get("Depends", "")
    required = {group.split()[0] for group in dependencies.split(",") if group.strip() and "|" not in group}
    missing = set(HOST_GRAPHICS_PACKAGES) - required
    if missing:
        raise ValueError("Missing mandatory ia32 graphics dependencies: " + ", ".join(sorted(missing)))


def constrain_graphics_dependencies(control, base_status):
    """Keep the converter's apt transaction from changing installed graphics."""
    require_graphics_dependencies(control)
    control_fields = Parser().parsestr(control)
    native_architecture = control_fields.get("Architecture")
    required_names = {name.split(":")[0] for name in HOST_GRAPHICS_PACKAGES}
    constraints = {}
    for paragraph in base_status.split("\n\n"):
        fields = Parser().parsestr(paragraph)
        if not fields.get("Status", "").endswith(" ok installed"):
            continue
        package = fields.get("Package", "")
        source = fields.get("Source", package).split()[0]
        if package not in required_names and source not in ("mesa", "libdrm", "libglvnd", "vulkan-loader"):
            continue
        architecture, version = fields.get("Architecture"), fields.get("Version")
        if not architecture or not version:
            raise ValueError("Incomplete installed graphics package metadata: " + package)
        names = [package if architecture in ("all", native_architecture) else package + ":" + architecture]
        if package in required_names:
            names.append(package + ":i386")
        for name in names:
            if constraints.get(name, version) != version:
                raise ValueError("Installed graphics architectures have different versions: " + package)
            constraints[name] = version
    if not constraints:
        return control
    # Exact Depends also prevents removals/downgrades and survives the upstream
    # converter's index refresh. An unavailable matching i386 version is an
    # unsatisfiable transaction, not permission to upgrade its amd64 counterpart.
    pins = {name: name + " (= " + version + ")" for name, version in sorted(constraints.items())}
    dependencies = [" ".join(group.split()) for group in control_fields["Depends"].split(",")]
    dependencies = [pins.pop(group, group) for group in dependencies]
    control_fields.replace_header("Depends", ", ".join([*dependencies, *pins.values()]))
    return str(control_fields)


def put(root, relative, content, mode=0o644):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)
    return path


def link(root, relative, target):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


def build(args):
    os.umask(0o022)
    product = seed.image_identity(args.image, args.product)["product"]
    PACKAGE = product["packageName"]
    APPROOT = Path("opt/apps") / PACKAGE
    command = "welink-native" if product["id"] == "hit" else "welink-native-standard"
    title = product["vendorProduct"]
    bundled = args.bundle_image
    if bundled:
        dependencies = RUNTIME_DEPENDENCIES
        sandbox = "image/chrome-sandbox"
        comment = "Unofficial Linux port with bundled native image"
    else:
        extractor = "innoextract (>= 1.9)" if product["id"] == "hit" else "7zip | p7zip-full"
        dependencies = f"{DEPENDENCIES}, {extractor}"
        sandbox = "chrome-sandbox"
        comment = "Unofficial Linux port; verifies upstream inputs at first launch"
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".welink-deb-", dir=args.output) as temporary:
        tree = Path(temporary) / "package"
        app = tree / APPROOT
        app.mkdir(parents=True)
        files = app / "files"
        if bundled:
            manifest = seed.bundle_image(args.image, files, args.source_commit, product["id"])
        else:
            manifest = seed.create(args.image, args.inputs, files, args.source_commit, product["id"])
        version = manifest["version"].removeprefix("r") + "-1"
        destination = args.output / f"{PACKAGE}_{version}_amd64.deb"
        if destination.exists() or destination.is_symlink():
            raise ValueError("Refusing to replace an existing release package")
        scripts = ["seed.py", "package_install.py"]
        if not bundled:
            scripts.append("sandbox_helper.py")
        for name in scripts:
            shutil.copyfile(HERE / name, files / name)
            (files / name).chmod(0o755)
        tools = files / "tools"
        tools.mkdir()
        helpers = ["delta.py", "install_desktop.py"]
        if not bundled:
            helpers.extend(("derived.py", "acquire.py", "acquire_image_inputs.py", "extract_asar.py",
                            "image-inputs.lock.json", "image-inputs.welink.lock.json",
                            "custom-background.integrity.json"))
        for name in helpers:
            shutil.copyfile(REPO / "NativeBuild" / name, tools / name)
            (tools / name).chmod(0o644)
        for name in ("native_product.py", "native_products.json"):
            shutil.copyfile(REPO / "NativeIntegration" / name, tools / name)
            (tools / name).chmod(0o644)
        (files / sandbox).chmod(0o4755)
        put(tree, APPROOT / "files/bin/launch", LAUNCH, 0o755)
        if not bundled:
            put(tree, APPROOT / "files/bin/setup", SETUP, 0o755)
        info = {"appid": PACKAGE, "name": title, "version": version,
                "arch": ["amd64"], "sourceCommit": args.source_commit, "product": product["id"]}
        put(tree, APPROOT / "info", json.dumps(info, indent=2) + "\n")
        desktop = (f"[Desktop Entry]\nType=Application\nVersion=1.0\nName={title}\n"
                   f"Name[zh_CN]={title}\n"
                   f"Comment={comment}\n"
                   f"Exec=/{APPROOT}/files/bin/launch %u\nTryExec=/{APPROOT}/files/bin/launch\n"
                   f"Icon={PACKAGE}\nTerminal=false\nCategories=Network;InstantMessaging;\n"
                   f"StartupWMClass={product['vendorProduct']}\nMimeType=x-scheme-handler/hwwelink;x-scheme-handler/hwwemeeting;x-scheme-handler/cloudlink;\n")
        desktop_path = APPROOT / "entries/applications" / (PACKAGE + ".desktop")
        # The first-user installer obtains the actual logo from the verified
        # vendor image. Never publish a substitute or embed proprietary art.
        put(tree, desktop_path, desktop)
        link(tree, "usr/share/applications/" + PACKAGE + ".desktop", "/" + str(desktop_path))
        link(tree, "usr/bin/" + command, "/" + str(APPROOT / "files/bin/launch"))
        if not bundled:
            link(tree, "usr/bin/" + command + "-setup", "/" + str(APPROOT / "files/bin/setup"))
        documentation = Path("usr/share/doc") / PACKAGE
        for source, target in (("LICENSE", "LICENSE.MPL-2.0"), ("PUBLICATION_SCOPE.md", "PUBLICATION_SCOPE.md")):
            path = tree / documentation / target
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / source, path)
        content = "image" if bundled else "payload"
        if bundled:
            notice = ("Files: bundled client, providers and models\n"
                      "Copyright: Respective upstream owners\nLicense: Proprietary\n"
                      " Use and redistribution remain subject to the applicable vendor terms.\n")
            setup = "The native image is included. Launch directly as a desktop user.\n"
            offline = ""
            description = (f"Unofficial native Linux {title} with bundled image\n"
                           " Includes the client and runtime. No first-launch download is needed.\n")
        else:
            notice = ("Comment: No complete proprietary client, provider bundle, model or user data is shipped.\n"
                      " Upstream resources are acquired only after explicit user consent and hash verification.\n")
            setup = ("First launch asks authorization before fetching exact upstream inputs; no compilation is performed.\n"
                     "The package manages bootstrap/public components; signed native updates manage private user images.\n")
            offline = (f"Offline setup: {command}-setup --accept-vendor-terms --vendor-installer FILE\n"
                       "  --hrtc-bundle FILE --background-archive FILE --background-license FILE\n")
            description = ("Unofficial native Linux WeLink interoperability bootstrap\n"
                           " Precompiled native implementation and verified first-user installation for\n"
                           f" the pinned {product['vendorProduct']} frontend. Proprietary inputs are not bundled. First launch\n"
                           " requires authorization and network access or exact lawful offline inputs.\n"
                           " User images and profiles remain private; Wine is not used.\n")
        put(tree, documentation / "copyright", (
            "Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n"
            "Upstream-Name: WeLink Native for Linux (unofficial)\n"
            "Source: https://github.com/jiwangyihao/welink-native-linux\n\n"
            "Files: first-party integration, package bootstrap and native implementation\n"
            "Copyright: WeLink Native contributors\nLicense: MPL-2.0\n"
            " See LICENSE.MPL-2.0 and PUBLICATION_SCOPE.md.\n\n"
            "Files: open-source runtime, native dependency closure and FFI\n"
            "Copyright: Respective upstream authors\nLicense: assorted-upstream-licenses\n"
            f" Original notices are included under /{APPROOT}/files/{content}/resources/app/native/licenses/\n"
            f" and /{APPROOT}/files/{content}/LICENSE and LICENSES.chromium.html.\n"
            " Pinned source URLs and build recipes are in the corresponding public source tree.\n\n"
            f"{notice}"))
        put(tree, documentation / "README.Debian", (
            f"Launch {title} from the application menu or run {command}.\n"
            f"{setup}"
            "Do not run the app as root. No profile/default associations are changed by dpkg scripts.\n"
            "Existing running sessions are never terminated by installation.\n"
            "Removing/purging this package retains user profiles, backups and user-installed native images.\n"
            "Use the native application's normal settings to manage desktop and autostart integration.\n"
            f"{offline}"))
        size = sum(p.stat().st_size for p in tree.rglob("*") if p.is_file() and not p.is_symlink())
        control = (f"Package: {PACKAGE}\nVersion: {version}\nArchitecture: amd64\n"
                   f"Section: {'non-free' if bundled else 'contrib'}/net\nPriority: optional\n"
                   "Maintainer: WeLink Native contributors <jiwangyihao@users.noreply.github.com>\n"
                   "Homepage: https://github.com/jiwangyihao/welink-native-linux\n"
                   f"Installed-Size: {(size + 1023) // 1024}\nDepends: {dependencies}\n"
                   f"Description: {description}")
        put(tree, "DEBIAN/control", control)
        put(tree, "DEBIAN/postinst", "#!/bin/sh\nset -e\nif [ \"$1\" = configure ]; then\n"
            f"  chown 0:0 /{APPROOT}/files/{sandbox}\n"
            f"  chmod 4755 /{APPROOT}/files/{sandbox}\n"
            "  update-desktop-database /usr/share/applications\nfi\n", 0o755)
        put(tree, "DEBIAN/postrm", "#!/bin/sh\nset -e\nif command -v update-desktop-database >/dev/null 2>&1; then\n"
            "  update-desktop-database /usr/share/applications\nfi\n", 0o755)
        epoch = int(os.environ.get("SOURCE_DATE_EPOCH", "1609459200"))
        for path in sorted(tree.rglob("*"), reverse=True):
            os.utime(path, (epoch, epoch), follow_symlinks=False)
        os.utime(tree, (epoch, epoch))
        subprocess.run(["dpkg-deb", "--root-owner-group", "--uniform-compression", "-Zxz", "-z6",
                        "--build", str(tree), str(destination)], check=True)
        print(json.dumps({"deb": str(destination), "version": version, "build": manifest["build"],
                          "sourceCommit": args.source_commit, "sha256": seed.digest(destination),
                          "size": destination.stat().st_size}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, required=True, help="finalized native image")
    parser.add_argument("--product", choices=tuple(seed.PRODUCTS), help="Require this product; otherwise derive from the image/vendor identity")
    parser.add_argument("--bundle-image", action="store_true", help="include the full image; requires distribution rights")
    parser.add_argument("--inputs", type=Path, help="verified full-build image-inputs directory (bootstrap only)")
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.bundle_image and args.inputs is None:
        parser.error("--inputs is required unless --bundle-image is selected")
    build(args)


if __name__ == "__main__":
    main()
