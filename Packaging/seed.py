#!/usr/bin/env python3
"""Standalone image recipes: public binaries plus references to lawful private inputs."""
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / "tools" if (ROOT / "tools").is_dir() else ROOT.parent / "NativeBuild"
sys.path.insert(0, str(TOOLS))
if not (TOOLS / "native_product.py").is_file():
    sys.path.insert(0, str(ROOT.parent / "NativeIntegration"))
from native_product import PRODUCTS, for_vendor, parse_build, parse_metadata
from delta import apply_patch, literal_size, make_patch
from derived import DERIVED, derive

HASH = re.compile(r"[0-9a-f]{64}\Z")
ELECTRON = frozenset(("electron", "chrome_crashpad_handler", "chrome_100_percent.pak",
    "chrome_200_percent.pak", "resources.pak", "icudtl.dat", "snapshot_blob.bin",
    "v8_context_snapshot.bin", "libEGL.so", "libGLESv2.so", "libffmpeg.so",
    "libvk_swiftshader.so", "libvulkan.so.1", "vk_swiftshader_icd.json", "version",
    "LICENSE", "LICENSES.chromium.html"))
SDK_LOG_CATALOG = "resources/app/native/meeting_sdk_log_catalog.js"
GRAPHICS_RUNTIME_POLICY = "host-gbm-drm-v1"
HOST_GRAPHICS_LIBRARIES = ("libdrm.so.2", "libgbm.so.1")


def require_graphics_policy(metadata):
    if (metadata.get("graphicsRuntimePolicy") != GRAPHICS_RUNTIME_POLICY or
            metadata.get("hostGraphicsLibraries") != list(HOST_GRAPHICS_LIBRARIES)):
        raise ValueError("Native image must declare the exact host GBM/DRM graphics policy")


def _reject_bundled_graphics(name):
    basename = PurePosixPath(name).name
    if any(basename == stem or basename.startswith(stem + ".") for stem in ("libgbm.so", "libdrm.so")):
        raise ValueError("Host graphics libraries must not be bundled in the image: " + name)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative(value):
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        raise ValueError("Invalid image-relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in ("", ".", "..") for p in value.split("/")):
        raise ValueError("Unsafe image-relative path: " + value)
    return Path(value)


def link_target(name, value):
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise ValueError("Invalid image symlink")
    target = os.path.normpath(str(relative(name).parent / value))
    if Path(value).is_absolute() or target == ".." or target.startswith("../"):
        raise ValueError("Image symlink escapes image: " + name)
    return value


def _catalog_patch(provider, catalog):
    # The JS wrapper and event protocol are ours. Reference the SDK's messages
    # and tags by offset, including messages whose punctuation is JS-escaped.
    array = catalog.split(b"const events = ", 1)[-1].split(b";\n", 1)[0]
    events = json.loads(re.sub(rb",\s*\]$", b"]", array))
    operations = []
    cursor = 0
    for event in events:
        for value in [*event["tags"], event["text"]]:
            quoted = json.dumps(value, ensure_ascii=False).encode()
            start = catalog.index(quoted, cursor) + 1
            # HRTC spells the full-width colon as a JS Unicode escape.
            for part in quoted[1:-1].split("：".encode()):
                offset = provider.find(part)
                if offset < 0:
                    raise ValueError("Diagnostic text not found in the supplied HRTC bundle")
                literal = catalog[cursor:start]
                operations.append(["data", base64.b64encode(literal).decode("ascii")])
                operations.append(["copy", offset, len(part)])
                cursor = start + len(part)
                start = cursor + len("：".encode())
    operations.append(["data", base64.b64encode(catalog[cursor:]).decode("ascii")])
    if not events or apply_patch(provider, operations, len(catalog)) != catalog:
        raise ValueError("Invalid SDK diagnostic catalog recipe")
    return operations


def public_literal(name):
    if name in DERIVED:
        return False
    if name in ELECTRON or (name.startswith("locales/") and name.endswith(".pak")):
        return True
    if name.startswith("resources/app/native/vendor/management/"):
        return True  # Hash-locked ws/proxy dependencies with original open-source notices.
    return (name.startswith("resources/app/native/") and
            not name.startswith("resources/app/native/vendor/")) or name.startswith(
                "resources/app/libraries/node_extends/node-ffi/") or name in (
                "resources/app/shared/meeting_link_admission.js",
                "resources/app/native_product.js", "resources/app/native_product.py",
                "resources/app/native_products.json")


def image_identity(image, selected=None):
    image = Path(image)
    identity = json.loads((image / "resources/app/native/build.json").read_bytes())
    parsed = parse_metadata(identity, json.loads((image / "resources/app/package.json").read_bytes()))
    product = parsed["product"]
    if selected is not None and selected != product["id"]:
        raise ValueError("Selected product does not match the native image/vendor identity")
    return parsed


def bundle_image(image, output, source_commit, product=None):
    """Stage a finalized image without changing the publisher's files or modes."""
    image = Path(image).resolve()
    target = Path(output) / "image"
    if target.resolve().is_relative_to(image):
        raise ValueError("Package output must be outside the input image")
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("Require the committed public source identity")
    parsed = image_identity(image, product)
    require_graphics_policy(json.loads((image / "resources/app/native/build.json").read_bytes()))
    for name in ("chrome-sandbox", "electron", "resources/app/native/launch-welink",
                 "LICENSE", "LICENSES.chromium.html"):
        path = image / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError("Missing or invalid native image file: " + name)
    if not any(p.is_file() for p in (image / "resources/app/native/licenses").rglob("*")):
        raise ValueError("Missing native license notices")
    target.mkdir(parents=True)
    for source in image.rglob("*"):
        name = source.relative_to(image).as_posix()
        dest = target / relative(name)
        _reject_bundled_graphics(name)
        if source.is_symlink():
            link = link_target(name, os.readlink(source))
            if not source.resolve(strict=True).is_relative_to(image):
                raise ValueError("Image symlink escapes image: " + name)
            dest.symlink_to(link)
        elif source.is_dir():
            dest.mkdir(mode=0o755)
        elif source.is_file():
            mode = stat.S_IMODE(source.stat().st_mode)
            if mode not in (0o644, 0o755) and not (name == "chrome-sandbox" and mode == 0o4755):
                raise ValueError("Unexpected image permissions: " + name)
            shutil.copyfile(source, dest)
            dest.chmod(mode)
        else:
            raise ValueError("Special image entry: " + name)
    for name in ("electron", "launch-welink", "chrome-sandbox"):
        if not (target / name).is_file() or not (target / name).stat().st_mode & stat.S_IXUSR:
            raise ValueError("Missing native executable: " + name)
    return {"version": parsed["version"], "build": parsed["product"]["buildPrefix"] + "-" + parsed["version"]}


def create(image, inputs, output, source_commit, product=None):
    """Only a publisher runs this; output contains no complete proprietary inputs."""
    image, inputs, output = (Path(p).resolve() for p in (image, inputs, output))
    if output.exists():
        raise ValueError("Refusing existing seed directory")
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("Require the committed public source identity")
    parsed = image_identity(image, product)
    require_graphics_policy(json.loads((image / "resources/app/native/build.json").read_bytes()))
    product = parsed["product"]
    build = product["buildPrefix"] + "-" + parsed["version"]
    if for_vendor(json.loads((inputs / "vendor-app/package.json").read_bytes())) != product:
        raise ValueError("Input vendor identity differs from the native image")
    if (inputs / "image-inputs.lock.json").read_bytes() != (TOOLS / product["inputLock"]).read_bytes():
        raise ValueError("Image inputs differ from the published acquisition lock")
    output.mkdir(mode=0o755)
    payload = output / "payload"
    records = {}
    copied = patched = literal_bytes = 0
    for source in sorted(image.rglob("*")):
        name = source.relative_to(image).as_posix()
        relative(name)
        _reject_bundled_graphics(name)
        if source.is_symlink():
            records[name] = {"link": link_target(name, source.readlink().as_posix())}
            continue
        if source.is_dir():
            continue
        if not source.is_file():
            raise ValueError("Special image entry: " + name)
        mode = stat.S_IMODE(source.stat().st_mode)
        if name != "chrome-sandbox" and mode not in (0o644, 0o755):
            raise ValueError("Unexpected image permissions: " + name)
        item = {"sha256": digest(source), "size": source.stat().st_size,
                "mode": 0o755 if name == "chrome-sandbox" else mode}
        if name == "chrome-sandbox":
            item["source"] = "sandbox"
            shutil.copyfile(source, output / "chrome-sandbox")
            (output / "chrome-sandbox").chmod(0o755)
        elif name in DERIVED:
            if product["id"] not in ("welink", "hit") or derive(image, name) != source.read_bytes():
                raise ValueError("Unexpected renderer asset: " + name)
            item["source"] = "derived"
        elif name == SDK_LOG_CATALOG:
            # Older seeds carry this as payload; keep accepting them in load().
            origin = json.loads((inputs / "image-inputs.lock.json").read_bytes())["hrtc"]["archive"]
            base = inputs / "providers" / relative(origin)
            provider = base.read_bytes()
            item.update(source="providers", path=origin, baseSha256=hashlib.sha256(provider).hexdigest(),
                        operations=_catalog_patch(provider, source.read_bytes()))
        elif name.startswith("resources/app/native/vendor/") and not public_literal(name):
            origin = name.removeprefix("resources/app/native/vendor/")
            base = inputs / "providers" / relative(origin)
            if not base.is_file() or base.is_symlink() or digest(base) != item["sha256"]:
                raise ValueError("Provider bytes must be unmodified private inputs: " + name)
            item.update(source="providers", path=origin, baseSha256=item["sha256"])
            copied += 1
        elif public_literal(name):
            target = payload / relative(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(mode)
            item["source"] = "payload"
        else:
            if not name.startswith("resources/app/"):
                raise ValueError("Unclassified public package bytes: " + name)
            origin = name.removeprefix("resources/app/")
            base = inputs / "vendor-app" / relative(origin)
            if not base.is_file() or base.is_symlink():
                raise ValueError("No lawful vendor base for: " + name)
            item.update(source="vendor", path=origin, baseSha256=digest(base))
            if item["baseSha256"] != item["sha256"]:
                if source.suffix.lower() in (".jsc", ".exe", ".dll", ".node"):
                    raise ValueError("Changed proprietary executable cannot be published: " + name)
                before, after = base.read_bytes(), source.read_bytes()
                operations = make_patch(before, after)
                amount = literal_size(operations)
                if amount > max(4096, len(after) // 10):
                    raise ValueError("Too much upstream literal data in public recipe: " + name)
                if apply_patch(before, operations, len(after)) != after:
                    raise ValueError("Invalid image recipe: " + name)
                item["operations"] = operations
                patched += 1
                literal_bytes += amount
            else:
                copied += 1
        records[name] = item
    manifest = {"format": 1, "build": build, "version": parsed["version"],
                "product": product["id"], "sourceCommit": source_commit, "files": records}
    (output / "seed.json").write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n")
    print(json.dumps({"seed": str(output), "build": build, "files": len(records),
                      "privateInputCopies": copied, "vendorPatches": patched,
                      "vendorLiteralBytes": literal_bytes}), flush=True)
    return manifest


def load(root):
    value = json.loads((Path(root) / "seed.json").read_bytes())
    parsed = parse_build(value.get("build"))
    if value.get("format") != 1 or not parsed:
        raise ValueError("Unsupported package seed")
    if value.get("version") != parsed["version"] or value.get("product", parsed["product"]["id"]) != parsed["product"]["id"]:
        raise ValueError("Inconsistent package product/version")
    files = value.get("files")
    if not isinstance(files, dict) or not 0 < len(files) <= 20000:
        raise ValueError("Invalid package inventory")
    for name, item in files.items():
        relative(name)
        _reject_bundled_graphics(name)
        if not isinstance(item, dict):
            raise ValueError("Invalid image descriptor")
        if "link" in item:
            if set(item) != {"link"}:
                raise ValueError("Ambiguous image symlink")
            link_target(name, item["link"])
            continue
        if not HASH.fullmatch(item.get("sha256", "")) or type(item.get("size")) is not int or not 0 <= item["size"] <= 512 * 1024 * 1024:
            raise ValueError("Invalid image digest or size")
        if item.get("mode") not in (0o644, 0o755):
            raise ValueError("Unsafe image permissions")
        source = item.get("source")
        if source == "derived" or name in DERIVED:
            if (source != "derived" or name not in DERIVED or parsed["product"]["id"] not in ("welink", "hit") or
                    set(item) != {"source", "sha256", "size", "mode"}):
                raise ValueError("Invalid renderer recipe: " + name)
            continue
        if source == "sandbox":
            if name != "chrome-sandbox":
                raise ValueError("Invalid privileged image entry")
        elif source == "payload":
            if not public_literal(name):
                raise ValueError("Undeclared public payload")
        elif source in ("vendor", "providers"):
            relative(item.get("path"))
            if not HASH.fullmatch(item.get("baseSha256", "")):
                raise ValueError("Invalid input digest")
        else:
            raise ValueError("Unsupported image source")
    name = "resources/app/native/build.json"
    record = files.get(name, {})
    path = Path(root) / "payload" / name
    if (record.get("source") != "payload" or path.is_symlink() or not path.is_file() or
            path.stat().st_size != record.get("size") or digest(path) != record.get("sha256")):
        raise ValueError("Package build metadata does not match its recipe")
    product = parsed["product"]
    identity = json.loads(path.read_bytes())
    require_graphics_policy(identity)
    metadata = parse_metadata(identity,
        {"productName": product["vendorProduct"], "version": product["vendorVersion"]})
    if metadata != parsed:
        raise ValueError("Package build metadata does not match its product/version")
    return value


def verify(image, manifest, namespace_sandbox=False):
    image = Path(image)
    parsed = image_identity(image)
    if (manifest["build"] != parsed["product"]["buildPrefix"] + "-" + parsed["version"] or
            manifest["version"] != parsed["version"]):
        raise ValueError("Installed image product/version differs from the package seed")
    actual = {p.relative_to(image).as_posix() for p in image.rglob("*") if not p.is_dir() or p.is_symlink()}
    if actual != set(manifest["files"]):
        raise ValueError("Installed image differs from package file set")
    for name, item in manifest["files"].items():
        target = image / relative(name)
        if "link" in item:
            if not target.is_symlink() or target.readlink().as_posix() != item["link"]:
                raise ValueError("Image symlink mismatch: " + name)
            continue
        if target.is_symlink() or not target.is_file() or target.stat().st_size != item["size"] or digest(target) != item["sha256"]:
            raise ValueError("Image bytes differ: " + name)
        info = target.stat()
        sandbox_mode = 0o755 if namespace_sandbox else 0o4755
        expected = sandbox_mode if name == "chrome-sandbox" else item["mode"]
        owner = os.getuid() if namespace_sandbox else 0
        if stat.S_IMODE(info.st_mode) != expected or (name == "chrome-sandbox" and info.st_uid != owner):
            raise ValueError("Image permissions differ: " + name)


def materialize(root, inputs, image, manifest, sandbox, progress=print, namespace_sandbox=False):
    root, inputs, image = map(Path, (root, inputs, image))
    image.mkdir(mode=0o700)
    total = len(manifest["files"])
    files = manifest["files"]
    # JSON object order is immaterial; the conference bundle consumes both
    # earlier derivations and several patched files from the ordinary pass.
    def ordered_names():
        yield from (name for name in files if name not in DERIVED)
        yield from (name for name in DERIVED if name in files)

    for index, name in enumerate(ordered_names(), 1):
        item = files[name]
        target = image / relative(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.resolve() != target.parent:
            raise ValueError("Image parent traverses a symlink")
        if "link" in item:
            target.symlink_to(item["link"])
        elif item["source"] == "sandbox":
            sandbox(root / "chrome-sandbox", image, item["sha256"])
        elif item["source"] == "derived":
            data = derive(image, name)
            if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError("Renderer asset differs: " + name)
            target.write_bytes(data)
            target.chmod(item["mode"])
        else:
            source = root / "payload" / relative(name) if item["source"] == "payload" else (
                inputs / ("vendor-app" if item["source"] == "vendor" else "providers") / relative(item["path"]))
            if source.is_symlink() or not source.is_file():
                raise ValueError("Missing regular package input: " + name)
            expected = item["sha256"] if item["source"] == "payload" else item["baseSha256"]
            if digest(source) != expected:
                raise ValueError("Input bytes differ: " + name)
            if "operations" in item:
                target.write_bytes(apply_patch(source.read_bytes(), item["operations"], item["size"]))
            else:
                shutil.copyfile(source, target)
            target.chmod(item["mode"])
        if index == total or index % 250 == 0:
            progress(f"重建原生镜像：{index}/{total}")
    progress("校验全部镜像文件与沙箱权限")
    verify(image, manifest, namespace_sandbox)
