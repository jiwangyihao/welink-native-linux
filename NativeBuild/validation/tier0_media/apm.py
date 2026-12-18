#!/usr/bin/env python3
"""Installed APM layer bindings for the finite synthetic-only Tier-0 boundary.

No installed launcher is executed. Root-owned package/base layers are the only
runtime roots; the private tool overlay may add missing files, never replace
installed files. Environment labels are emitted only after namespace evidence.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess

SCHEMA = "tier0-media-apm-runtime/v1"
FIELDS = {"schema", "package_root", "tools_root", "package", "build", "product", "state_name",
          "registry", "layers", "tool_tree", "installed", "tools", "witnesses", "host_tools", "pipewire_version"}
SYSTEM_TREES = ("usr", "etc", "opt")
HOST_TOOLS = ("/usr/bin/bwrap", "/usr/bin/python3", "/usr/bin/nsenter", "/usr/bin/ip",
              "/usr/sbin/nft", "/usr/bin/xdg-dbus-proxy", "/usr/bin/timeout")
LIB = "/usr/lib/x86_64-linux-gnu/"
WITNESSES = ("/usr/bin/python3", "/usr/bin/bash", "/usr/bin/unshare", "/usr/bin/true",
             "/usr/bin/pipewire", "/usr/bin/pw-dump",
             LIB + "libc.so.6", LIB + "ld-linux-x86-64.so.2", LIB + "libpipewire-0.3.so.0",
             "/usr/lib/i386-linux-gnu/libc.so.6", "/usr/lib/i386-linux-gnu/ld-linux.so.2") + tuple(
                 LIB + "pipewire-0.3/libpipewire-module-" + name + ".so" for name in (
                     "protocol-native", "metadata", "spa-node-factory", "client-node", "adapter",
                     "link-factory", "access", "protocol-pulse")) + (
             LIB + "spa-0.2/support/libspa-support.so", LIB + "spa-0.2/audioconvert/libspa-audioconvert.so")


def absolute(value, policy):
    policy.require(isinstance(value, str) and value.startswith("/") and str(Path(value)) == value and
                   ".." not in Path(value).parts and value != "/" and
                   not any(c in value for c in "\x00\n\r,:\\"), "Invalid APM layer path")
    return Path(value)


def protected(path, policy, boundary=Path("/")):
    """Protect the declared package subtree, not upstream APM's shared management roots."""
    path = Path(path)
    policy.require(path.resolve(strict=True) == path and path.is_relative_to(boundary),
                   "Installed APM path is not canonical or escaped its registry: " + str(path))
    for item in (path, *path.parents):
        info = item.lstat()
        policy.require(not stat.S_ISLNK(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                       "Installed APM path is not root-protected: " + str(item))
        if item == boundary:
            break
    return path.stat()


def metadata(path, policy, boundary=Path("/")):
    info = protected(path, policy, boundary)
    policy.require(stat.S_ISREG(info.st_mode) and info.st_size <= 8 * 1024 * 1024,
                   "Invalid installed APM metadata")
    return json.loads(path.read_bytes())


def directory_record(path, info=None):
    info = path.stat() if info is None else info
    return {"path": str(path), "dev": info.st_dev, "ino": info.st_ino, "ctime_ns": info.st_ctime_ns,
            "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid}


def installed_layers(package_root, policy):
    layers, installed, seen = [], {}, set()
    def visit(name):
        policy.require(re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", name), "Invalid declared APM base")
        if name in seen:
            return
        seen.add(name)
        directory = package_root if name == package_root.name else package_root.parent / name
        policy.require(directory.resolve(strict=True) == directory and directory.stat().st_uid == 0 and
                       not os.access(directory, os.W_OK), "APM package directory is not installed/protected")
        content = directory / "files/ace-env"
        if not content.is_dir():
            content = directory / "files/core"
        info = protected(content, policy, content)
        policy.require(stat.S_ISDIR(info.st_mode), "Installed APM layer is not a directory")
        record = directory_record(content, info)
        record["trees"] = {tree: directory_record(content / tree, protected(content / tree, policy, content))
                           for tree in SYSTEM_TREES if (content / tree).is_dir()}
        layers.append(record)
        status = content / "var/lib/dpkg/status"
        protected(status, policy, content)
        installed[str(status)] = policy.digest(status)
        bases = directory / "info"
        if bases.exists():
            protected(bases, policy, bases)
            installed[str(bases)] = policy.digest(bases)
            for base in bases.read_text().splitlines():
                if base.strip():
                    visit(base.strip())
    visit(package_root.name)
    policy.require(len(layers) >= 2, "The installed package must declare its APM base")
    return layers, installed


def resolve_file(roots, guest, policy):
    """Resolve merged-root symlinks in guest coordinates, never against host /."""
    pending, resolved, links = list(Path(guest).parts[1:]), [], 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            policy.require(resolved, "APM symlink escaped its runtime root")
            resolved.pop()
            continue
        relative = Path(*resolved, part)
        source = next((root / relative for root in roots if os.path.lexists(root / relative)), None)
        policy.require(source is not None, "Missing APM runtime file: /" + str(relative))
        info = source.lstat()
        if stat.S_ISLNK(info.st_mode):
            links += 1
            policy.require(links <= 40, "Cyclic APM runtime symlink")
            target = Path(os.readlink(source))
            if target.is_absolute():
                resolved = []
            pending = list(target.parts[1:] if target.is_absolute() else target.parts) + pending
        else:
            resolved.append(part)
            policy.require(not pending or stat.S_ISDIR(info.st_mode), "Non-directory APM path component")
    policy.require(resolved and stat.S_ISREG(source.stat().st_mode), "APM runtime target is not a regular file")
    return source, "/" + "/".join(resolved)


def tools_inventory(root, layers, uid, policy):
    policy.private_dir(root, uid)
    policy.require({p.name for p in root.iterdir()} == {"usr"}, "Runtime overlay must contain only usr/")
    roots = [Path(layer["path"]) for layer in layers]
    policy.require(all(not root.is_relative_to(p) and not p.is_relative_to(root) for p in roots), "APM layers overlap")
    records = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        info = path.lstat()
        policy.require(info.st_uid == uid and (stat.S_ISLNK(info.st_mode) or not info.st_mode & 0o022) and
                       not info.st_mode & 0o6000, "Unsafe private runtime overlay entry")
        policy.require(not path.name.startswith(".wh.") and not any("overlay." in x for x in os.listxattr(path, follow_symlinks=False)),
                       "Overlay whiteouts/opaque directories are forbidden")
        if stat.S_ISDIR(info.st_mode):
            policy.require(all(not os.path.lexists(p / relative) or (p / relative).is_dir() and not (p / relative).is_symlink()
                               for p in roots), "Tool directory replaces an installed non-directory")
            continue
        policy.require(not any(os.path.lexists(p / relative) for p in roots),
                       "Tool overlay replaces installed runtime: /" + str(relative))
        if stat.S_ISLNK(info.st_mode):
            source, guest = resolve_file([root, *roots], "/" + str(relative), policy)
            policy.require(guest.startswith("/usr/"), "Runtime tool symlink escaped usr/")
            records[str(relative)] = {"symlink": os.readlink(path)}
        else:
            policy.require(stat.S_ISREG(info.st_mode), "Special object in runtime tool overlay")
            records[str(relative)] = {"sha256": policy.digest(path), "mode": stat.S_IMODE(info.st_mode)}
    policy.require(records and len(records) <= 1024, "Runtime tool overlay is empty or oversized")
    return records


def snapshot(package_root, tools_root, uid, policy):
    package_root, tools_root = absolute(str(package_root), policy), absolute(str(tools_root), policy)
    policy.require(uid > 0 and package_root.is_relative_to(Path("/var/lib/apm")) and package_root.name.endswith(".apm"),
                   "An installed APM package and desktop UID are required")
    protected(package_root, policy, package_root.parent)
    registry = directory_record(package_root.parent, protected(package_root.parent, policy, package_root.parent))
    package = package_root.name
    bootstrap = package_root / "files/core/opt/apps" / package.removesuffix(".apm") / "files"
    layers, installed = installed_layers(package_root, policy)
    for path in (package_root / "files/launch", bootstrap / "seed.json", bootstrap / "seed.py",
                 bootstrap / "tools/delta.py", bootstrap / "tools/native_product.py", bootstrap / "tools/native_products.json"):
        protected(path, policy, package_root.parent)
        installed[str(path)] = policy.digest(path)
    spec = importlib.util.spec_from_file_location("tier0_installed_product", bootstrap / "tools/native_product.py")
    catalog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(catalog)
    seed = metadata(bootstrap / "seed.json", policy, package_root.parent)
    identity = catalog.parse_build(seed.get("build"))
    policy.require(seed.get("format") == 1 and identity and seed.get("version") == identity["version"] and
                   seed.get("product", identity["product"]["id"]) == identity["product"]["id"] and
                   package == identity["product"]["packageName"] + ".apm", "Installed package/seed identity mismatch")
    tools = tools_inventory(tools_root, layers, uid, policy)
    roots = [tools_root, *(Path(layer["path"]) for layer in layers)]
    witnesses = {}
    for guest in WITNESSES:
        source, resolved = resolve_file(roots, guest, policy)
        info = source.stat()
        policy.require(not info.st_mode & 0o6000, "Privileged runtime witness")
        if not source.is_relative_to(tools_root):
            layer_root = next(Path(layer["path"]) for layer in layers if source.is_relative_to(Path(layer["path"])))
            protected(source, policy, layer_root)
        if guest.endswith(("libc.so.6", "ld-linux.so.2", "ld-linux-x86-64.so.2", "libpipewire-0.3.so.0")):
            policy.require(not source.is_relative_to(tools_root), "Core runtime libraries must come from installed APM layers")
        witnesses[guest] = {"source": str(source), "resolved": resolved, "sha256": policy.digest(source),
                            "mode": stat.S_IMODE(info.st_mode)}
    library = Path(witnesses[LIB + "libpipewire-0.3.so.0"]["source"])
    provider = next(Path(layer["path"]) for layer in layers if library.is_relative_to(Path(layer["path"])))
    versions = []
    for stanza in (provider / "var/lib/dpkg/status").read_text().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in stanza.splitlines() if ": " in line and not line.startswith(" "))
        if (fields.get("Package") in ("libpipewire-0.3-0", "libpipewire-0.3-0t64") and
                fields.get("Architecture") == "amd64" and fields.get("Status") == "install ok installed"):
            versions.append(fields["Version"].split(":")[-1].rsplit("-", 1)[0])
    policy.require(len(versions) == 1, "Installed PipeWire version is not unambiguous")
    host_tools = {}
    for name in HOST_TOOLS:
        path = Path(name).resolve(strict=True)
        info = protected(path, policy)
        policy.require(info.st_mode & 0o111 and not info.st_mode & 0o6000, "Unsafe host boundary tool")
        host_tools[name] = {"path": str(path), "sha256": policy.digest(path)}
    return {"schema": SCHEMA, "package_root": str(package_root), "tools_root": str(tools_root), "package": package,
            "build": seed["build"], "product": identity["product"]["id"], "state_name": identity["product"]["stateName"],
            "registry": registry, "layers": layers, "tool_tree": directory_record(tools_root / "usr"),
            "installed": installed, "tools": tools, "witnesses": witnesses,
            "host_tools": host_tools, "pipewire_version": versions[0]}


def validate_descriptor(value, policy):
    policy.require(isinstance(value, dict) and set(value) == FIELDS and value["schema"] == SCHEMA,
                   "Incomplete explicit APM runtime descriptor")
    absolute(value["package_root"], policy)
    absolute(value["tools_root"], policy)


def verify(config, build, policy):
    value = config["apm"]
    validate_descriptor(value, policy)
    policy.require(snapshot(value["package_root"], value["tools_root"], config["uid"], policy) == value,
                   "Pinned installed APM layers/tools changed; prepare fresh evidence")
    state = value["state_name"] + "-apm"
    home = Path(config["home"])
    policy.require(Path(config["image"]).is_relative_to(home / ".local/opt" / state) and
                   Path(config["profile"]) == home / ".local/share" / state / "profile",
                   "APM validation requires the genuine isolated APM image/profile")
    tools = Path(value["tools_root"])
    for name in ("image", "profile", "artifact_parent"):
        path = Path(config[name])
        policy.require(not tools.is_relative_to(path) and not path.is_relative_to(tools),
                       "Private tools must be disjoint from mounted image/profile/artifacts")
    marker = policy.load_json(Path(config["profile"]) / ".native-product.json", private=True)
    policy.require(marker == {"format": 1, "product": value["product"], "apmPackage": value["package"]},
                   "Profile is not owned by this APM product")
    policy.require(build.get("pipewire_version") == value["pipewire_version"], "Native helpers were built against another PipeWire version")


def verify_image(config, entries, policy):
    value = config["apm"]
    seed_path = Path(value["package_root"]) / "files/core/opt/apps" / value["package"].removesuffix(".apm") / "files/seed.json"
    policy.require(policy.digest(seed_path) == value["installed"][str(seed_path)], "Installed seed changed")
    files = metadata(seed_path, policy, Path(value["package_root"]).parent).get("files", {})
    policy.require(set(entries) == set(files), "Reconstructed APM image differs from installed seed inventory")
    for name, expected in files.items():
        actual = entries[name]
        if "link" in expected:
            policy.require(actual == {"symlink": expected["link"]}, "APM image symlink differs from installed seed: " + name)
        else:
            mode = 0o755 if name == "chrome-sandbox" else expected["mode"]
            policy.require(actual == {"sha256": expected["sha256"], "mode": mode},
                           "APM image bytes/mode differ from installed seed: " + name)
    sandbox = Path(config["image"]) / "chrome-sandbox"
    policy.require(sandbox.stat().st_uid == config["uid"], "APM sandbox payload must remain user-owned")


def mount_layout(value):
    # bwrap overlay-src is bottom-first, unlike overlayfs lowerdir/APM layers.
    return {"/" + tree: [layer["trees"][tree]["path"] for layer in reversed(value["layers"]) if tree in layer["trees"]] +
            ([value["tool_tree"]["path"]] if tree == "usr" else []) for tree in SYSTEM_TREES}


def mount_arguments(value, policy, opened):
    argv = []
    expected = {record["path"]: record for layer in value["layers"] for record in layer["trees"].values()}
    expected[value["tool_tree"]["path"]] = value["tool_tree"]
    for destination, sources in mount_layout(value).items():
        policy.require(sources, "Missing installed APM system tree: " + destination)
        descriptors = []
        for source in sources:
            fd = os.open(source, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            opened.append(fd)
            policy.require(directory_record(Path(source), os.fstat(fd)) == expected[source],
                           "Pinned APM source directory changed before mount: " + source)
            descriptors.append(fd)
        if len(descriptors) == 1:
            argv += ["--ro-bind-fd", str(descriptors[0]), destination]
        else:
            for fd in descriptors:
                argv += ["--overlay-src", "/proc/self/fd/" + str(fd)]
            argv += ["--ro-overlay", destination, "--remount-ro", destination]
    roots = [Path(layer["path"]) for layer in value["layers"]]
    for name in ("bin", "sbin", "lib", "lib64"):
        source = next((root / name for root in roots if os.path.lexists(root / name)), None)
        policy.require(source is not None and source.is_symlink() and os.readlink(source) == "usr/" + name,
                       "APM requires the installed merged-usr layout")
        argv += ["--symlink", os.readlink(source), "/" + name]
    return argv


def mount_records(text):
    records = {}
    for line in text.splitlines():
        left, right = line.split(" - ", 1)
        fields, filesystem = left.split(), right.split()
        records[fields[4]] = {"id": fields[0], "device": fields[2], "root": fields[3],
                              "options": fields[5].split(","), "type": filesystem[0],
                              "source": filesystem[1], "super_options": filesystem[2].split(",")}
    return records


def verify_mounts(layout, records, policy):
    selected = {}
    for destination, sources in layout.items():
        record = records.get(destination, {})
        policy.require("ro" in record.get("options", []), "APM runtime tree is not a read-only mount: " + destination)
        if len(sources) > 1:
            options = record.get("super_options", [])
            lower = [item.removeprefix("lowerdir=") for item in options if item.startswith("lowerdir=")]
            policy.require(record.get("type") == "overlay" and len(lower) == 1 and len(lower[0].split(":")) == len(sources) and
                           not any(item.startswith(("upperdir=", "workdir=")) for item in options),
                           "Actual APM overlay topology differs from installed-layer plan")
        selected[destination] = record
    return selected


def pipewire_versions(text, expected, policy):
    versions = {}
    for line in text.splitlines():
        match = re.fullmatch(r"(Compiled|Linked) with libpipewire (\S+)", line.strip())
        if match:
            policy.require(match[1] not in versions, "Duplicate PipeWire version evidence")
            versions[match[1]] = match[2]
    policy.require(versions == {"Compiled": expected, "Linked": expected},
                   "PipeWire tool and linked installed runtime versions differ")
    return versions


def inside(plan, policy):
    value = plan["config"]["apm"]
    policy.require(plan["_apm_mounts"] == mount_layout(value), "Sealed APM mount plan differs from its pinned descriptor")
    # Layout is captured on the host: installed host paths are intentionally absent inside.
    mounts = verify_mounts(plan["_apm_mounts"], mount_records(Path("/proc/self/mountinfo").read_text()), policy)
    for guest, record in value["witnesses"].items():
        path = Path(guest).resolve(strict=True)
        policy.require(str(path) == record["resolved"] and policy.digest(path) == record["sha256"] and
                       stat.S_IMODE(path.stat().st_mode) == record["mode"], "Mounted APM runtime witness differs: " + guest)
    for relative, record in value["tools"].items():
        path = Path("/") / relative
        if "symlink" in record:
            policy.require(path.is_symlink() and os.readlink(path) == record["symlink"], "Mounted APM tool link changed")
        else:
            policy.require(not path.is_symlink() and policy.digest(path) == record["sha256"] and
                           stat.S_IMODE(path.stat().st_mode) == record["mode"], "Mounted APM tool bytes changed")
    bootstrap = Path("/opt/apps") / value["package"].removesuffix(".apm") / "files"
    source_seed = Path(value["package_root"]) / "files/core" / str(bootstrap / "seed.json").lstrip("/")
    policy.require(policy.digest(bootstrap / "seed.json") == value["installed"][str(source_seed)], "Mounted installed APM seed differs")
    versions = {}
    for tool in ("pipewire", "pw-dump"):
        result = subprocess.run(["/usr/bin/" + tool, "--version"], env={"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=3, check=True)
        versions[tool] = pipewire_versions(result.stdout, value["pipewire_version"], policy)
    return {"kind": "apm-installed-layers", "descriptor_sha256": policy.object_hash(value), "package": value["package"],
            "build": value["build"], "registry": value["registry"], "layers": value["layers"],
            "outer_management_ancestors_protected": False, "mounts": mounts, "pipewire_versions": versions,
            "witnesses_sha256": policy.object_hash(value["witnesses"]), "tools_sha256": policy.object_hash(value["tools"])}


def environment(value):
    return {"IS_ACE_ENV": "1", "APM_PKG_NAME": value["package"], "WELINK_NATIVE_APM_PACKAGE": value["package"]}


def require_receipt(config, boundary, policy):
    runtime = boundary.get("runtime", {})
    if "apm" in config:
        policy.require(runtime.get("kind") == "apm-installed-layers" and
                       runtime.get("descriptor_sha256") == policy.object_hash(config["apm"]) and
                       runtime.get("build") == config["apm"]["build"] and runtime.get("package") == config["apm"]["package"],
                       "APM approval lacks matching actual installed-runtime evidence")
    else:
        policy.require(runtime.get("kind") == "native", "Native proof has a different runtime context")
