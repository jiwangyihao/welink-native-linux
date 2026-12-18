#!/usr/bin/env python3
"""Private Tier-0 configuration and boot/run/build/source evidence policy.

No import starts a process, discovers a device, opens media, or loads a module.
The same-UID host and display/session services are trusted, as in the original
contained launcher. Receipts are evidence bindings, not cryptographic attestations.
"""
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import socket
import stat
import time
import ipaddress
import pwd
import shlex

SCHEMA = "tier0-media-config/v1"
APM_SCHEMA = "tier0-media-config/v2"
PERSISTENT_SCHEMA = "tier0-media-config/v3"
PERSISTENT_RUNTIME = "tier0-media-persistent-welink/v1"
WELINK_PACKAGE = "io.github.jiwangyihao.welink.native"
SOURCE_NAMES = (
    "cli.py", "policy.py", "launcher.py", "graph.py", "renderer.py", "apm.py",
    "renderer.cjs", "video.py", "self_test.py", "native_owner.c",
    "exact_rx_verifier.c", "exact_rx_cases.c",
)
RENDER_FLAGS = ["--use-gl=angle", "--use-angle=swiftshader", "--disable-dev-shm-usage",
                "--disable-gpu-memory-buffer-video-frames", "--disable-gpu-compositing"]
PIN_PATHS = {"entry": "resources/app/native/launch-welink",
             "supervisor": "resources/app/native/update_supervisor.py",
             "electron": "electron", "package": "resources/app/package.json",
             "main": "resources/app/main.js"}
CONFIG_FIELDS = {"schema", "run_id", "uid", "hostname", "home", "user", "artifact_parent",
                 "image", "profile", "xauthority", "display", "video_device", "video_label",
                 "network_helper", "guest_cidr", "build_dir", "pins", "ffmpeg"}
PATH_FIELDS = {"home", "artifact_parent", "image", "profile", "xauthority", "video_device",
               "network_helper", "build_dir", "ffmpeg"}


class Refusal(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def object_hash(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def is_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def load_json(path, private=False, uid=None):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, "JSON path must be canonical")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1024 * 1024,
                "JSON must be a bounded singly linked regular file")
        require(not info.st_mode & (0o077 if private else 0o022), "Unsafe JSON permissions")
        require(info.st_uid == (os.getuid() if uid is None else uid), "JSON owner mismatch")
        raw = os.read(fd, info.st_size + 1)
        require(len(raw) == info.st_size, "JSON changed during read")
    finally:
        os.close(fd)
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "Duplicate JSON key: " + key)
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(Refusal("Non-finite JSON")))
    require(isinstance(value, dict), "JSON object required")
    return value


def digest(path):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, "File must be canonical: " + str(path))
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        first = os.fstat(fd)
        require(stat.S_ISREG(first.st_mode) and first.st_nlink == 1 and not first.st_mode & 0o022,
                "Unsafe source/input file: " + str(path))
        result = hashlib.sha256()
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            result.update(block)
        last = os.fstat(fd)
        require((first.st_dev, first.st_ino, first.st_size, first.st_mtime_ns, first.st_ctime_ns) ==
                (last.st_dev, last.st_ino, last.st_size, last.st_mtime_ns, last.st_ctime_ns),
                "Input changed while hashing")
        return result.hexdigest()
    finally:
        os.close(fd)


def exclusive(path, value):
    path = Path(path)
    require(path.is_absolute() and path.parent.resolve(strict=True) == path.parent, "Output parent must be canonical")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(encoded(value))
        while view:
            written = os.write(fd, view)
            require(written > 0, "Short output write")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def private_dir(path, uid):
    path = Path(path)
    info = path.lstat()
    require(path.is_absolute() and path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode),
            "Directory must be canonical")
    require(info.st_uid == uid and not info.st_mode & 0o077, "Directory must be private and configured-UID owned")


def apm_module():
    spec = importlib.util.spec_from_file_location("tier0_apm_runtime", Path(__file__).with_name("apm.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def is_persistent(config):
    return config.get("schema") == PERSISTENT_SCHEMA


def directory_identity(path, uid):
    path = Path(path)
    info = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode) and
            info.st_uid == uid and not info.st_mode & 0o022, "Unsafe persistent directory: " + str(path))
    return {"dev": info.st_dev, "ino": info.st_ino, "uid": info.st_uid, "mode": stat.S_IMODE(info.st_mode)}


def persistent_paths(config):
    home, image = Path(config["home"]), Path(config["image"])
    require(Path(config["profile"]) == home / ".local/share/welink-native/profile",
            "Persistent WeLink requires its original normal profile, never an APM or replacement profile")
    require(image.parent.parent == home / ".local/opt" and image.name == "image" and
            re.fullmatch(r"welink-native-r46\.(0|[1-9][0-9]*)", image.parent.name),
            "Persistent WeLink requires a normal installed r46 image")
    return home, image, Path(config["profile"])


def persistent_snapshot(config):
    """Read installation/ownership metadata only; never enumerate account data."""
    home, image, profile = persistent_paths(config)
    account = pwd.getpwuid(config["uid"])
    require(account.pw_name == config["user"] and account.pw_dir == str(home) and home.parent == Path("/home"),
            "Persistent HOME must be the real desktop account's passwd HOME")
    require(image.resolve(strict=True) == image, "Installed WeLink image must be canonical")
    package = load_json(image / "resources/app/package.json", uid=config["uid"])
    metadata = load_json(image / "resources/app/native/build.json", uid=config["uid"])
    build = "welink-native-linux-ia32-" + image.parent.name.removeprefix("welink-native-")
    require(metadata.get("build") == build and metadata.get("product") == "welink" and
            metadata.get("platform") == "linux" and metadata.get("arch") == "ia32" and
            metadata.get("upstream") == {"product": "WeLink", "version": "7.59.1"} and
            package.get("productName") == "WeLink" and package.get("version") == "7.59.1" and
            package.get("main") == "main.js", "Installed build is not the normal official WeLink product")
    marker = profile / ".native-product.json"
    require(load_json(marker, private=True, uid=config["uid"]) ==
            {"format": 1, "product": "welink", "apmPackage": None}, "Original normal WeLink ownership marker is required")
    directories = {str(path): directory_identity(path, config["uid"]) for path in
                   (home, home / ".config", home / ".cache", profile.parent, profile, profile / "runtime")}
    launcher = home / ".local/bin/welink-native"
    launcher_hash = digest(launcher)
    require(launcher.stat().st_uid == config["uid"] and os.access(launcher, os.X_OK), "Normal WeLink launcher owner/mode mismatch")
    lines = launcher.read_text().splitlines()
    require("export WELINK_NATIVE_PROFILE_DIR=" + shlex.quote(str(profile)) in lines and
            "image=" + shlex.quote(str(image)) in lines, "Normal installer must point WeLink to this image and original profile")
    # Only lstat these product roots/entrypoints, never read their account files.
    # Also conceal alternate home media sockets/config; private endpoints are mandatory.
    blocked = [home / relative for relative in (
        ".local/share/hit-welink-native", ".local/share/hit-welink-native-apm",
        ".config/cn.edu.hit.welink.native", ".config/cn.edu.hit.welink.native.apm",
        ".cache/cn.edu.hit.welink.native", ".cache/hit-welink-native",
        ".local/opt/hit-welink-native", ".local/opt/hit-welink-native-apm",
        ".local/bin/hit-welink-native", ".local/bin/hit-welink-native-apm",
        ".local/share/applications/cn.edu.hit.welink.native.desktop",
        ".local/share/applications/cn.edu.hit.welink.native.apm.desktop",
        ".local/share/applications/hit-welink-native.desktop",
        ".config/pulse", ".pulse", ".config/pipewire")]
    blocked += [path for path in (home / ".local/opt").iterdir() if path.name.startswith("hit-welink-native-r45.")]
    autostart = home / ".config/autostart"
    if autostart.is_dir():
        blocked += [path for path in autostart.iterdir() if path.name.startswith(("cn.edu.hit.welink.native", "hit-welink-native"))]
    masks = {}
    for path in blocked:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        require(not stat.S_ISLNK(info.st_mode), "Protected home endpoint is an alias; resolve its boundary explicitly: " + str(path))
        require(stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISSOCK(info.st_mode),
                "Unexpected protected home endpoint kind")
        masks[str(path)] = "directory" if stat.S_ISDIR(info.st_mode) else "file"
    return {"schema": PERSISTENT_RUNTIME, "product": "welink", "package": WELINK_PACKAGE, "build": build,
            "directories": directories, "marker_sha256": digest(marker), "build_sha256": digest(image / "resources/app/native/build.json"),
            "launcher": {"path": str(launcher), "sha256": launcher_hash}, "blocked_home": masks}


def validate_persistent(config):
    home, image, profile = persistent_paths(config)
    value = config["persistent"]
    require(isinstance(value, dict) and set(value) == {"schema", "product", "package", "build", "directories",
            "marker_sha256", "build_sha256", "launcher", "blocked_home"} and value["schema"] == PERSISTENT_RUNTIME and
            value["product"] == "welink" and value["package"] == WELINK_PACKAGE,
            "Explicit persistent normal-WeLink metadata descriptor required")
    expected_directories = {str(path) for path in (home, home / ".config", home / ".cache", profile.parent, profile, profile / "runtime")}
    launcher = value["launcher"]
    require(value["build"] == "welink-native-linux-ia32-" + image.parent.name.removeprefix("welink-native-") and
            is_hash(value["marker_sha256"]) and is_hash(value["build_sha256"]) and isinstance(launcher, dict) and
            set(launcher) == {"path", "sha256"} and launcher["path"] == str(home / ".local/bin/welink-native") and
            is_hash(launcher["sha256"]), "Persistent build/marker/normal launcher identity is incomplete")
    require(isinstance(value["directories"], dict) and set(value["directories"]) == expected_directories,
            "Persistent metadata must bind original HOME/config/cache/state/profile/runtime directories")
    for identity in value["directories"].values():
        require(isinstance(identity, dict) and set(identity) == {"dev", "ino", "uid", "mode"} and
                all(type(number) is int and number >= 0 for number in identity.values()) and
                identity["uid"] == config["uid"] and identity["ino"] > 0 and not identity["mode"] & 0o022,
                "Invalid persistent directory ownership/inode evidence")
    require(isinstance(value["blocked_home"], dict) and all(Path(path).is_relative_to(home) and Path(path) != home and
            ".." not in Path(path).parts and kind in ("file", "directory") for path, kind in value["blocked_home"].items()),
            "Protected home masks escaped their original HOME")
    require(config["video_device"] == "/dev/video42" and config["video_label"] == "WeLink-T0-2F27FC00",
            "Persistent WeLink requires the approved synthetic video42 endpoint and exact label")


def require_persistent_receipt(config, boundary):
    if is_persistent(config):
        value = boundary.get("persistent", {})
        require(value.get("descriptor_sha256") == object_hash(config["persistent"]) and
                value.get("directories") == config["persistent"]["directories"] and
                value.get("protected_home_masked") is True and value.get("real_home_bound") is True,
                "Persistent proof lacks actual original HOME/profile and protected-product mount evidence")



def validate_config(config):
    require(isinstance(config, dict), "Configuration must be an object")
    apm = config.get("schema") == APM_SCHEMA
    persistent = is_persistent(config)
    require(set(config) == CONFIG_FIELDS | ({"apm"} if apm else {"persistent"} if persistent else set()), "Unknown or missing configuration fields")
    require(config["schema"] in (SCHEMA, APM_SCHEMA, PERSISTENT_SCHEMA), "Unsupported configuration schema")
    if apm:
        apm_module().validate_descriptor(config["apm"], sys_policy())
    require(type(config["uid"]) is int and 0 < config["uid"] < 2**31, "A non-root desktop UID is required")
    for key in ("run_id", "hostname", "user"):
        require(isinstance(config[key], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", config[key]),
                "Invalid identity: " + key)
    for key in PATH_FIELDS:
        value = config[key]
        require(isinstance(value, str) and value.startswith("/") and "\x00" not in value and
                str(Path(value)) == value and ".." not in Path(value).parts and value != "/", "Invalid absolute path: " + key)
    require(re.fullmatch(r"/dev/video[0-9]+", config["video_device"]), "One explicit V4L2 endpoint is required; no device default")
    require(isinstance(config["video_label"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,30}", config["video_label"]),
            "Explicit loopback card label required")
    require(isinstance(config["display"], str) and re.fullmatch(r":[0-9]+", config["display"]), "Only an explicit local X11 display is supported")
    home = Path(config["home"])
    for key in ("image", "profile", "artifact_parent"):
        require(Path(config[key]).is_relative_to(home) and Path(config[key]) != home, key + " must be below configured home")
    roots = [Path(config[key]) for key in ("image", "profile", "artifact_parent")]
    require(all(not a.is_relative_to(b) for a in roots for b in roots if a != b) and len(set(roots)) == 3,
            "Image, profile and artifacts must be disjoint")
    network = ipaddress.ip_network(config["guest_cidr"])
    require(network.version == 4 and network.prefixlen == 24 and network.is_private and not network.is_loopback,
            "Explicit private /24 slirp subnet required")
    pins = config["pins"]
    require(isinstance(pins, dict) and set(pins) == set(PIN_PATHS) | {"network_helper", "ffmpeg"}
            and all(is_hash(v) for v in pins.values()), "All reviewed image/tool SHA256 pins are required")
    if persistent:
        validate_persistent(config)
    return config


def sys_policy():
    # Modules are loaded by file under -I, not necessarily registered in sys.modules.
    from types import SimpleNamespace
    return SimpleNamespace(**globals())


def source_hashes(directory=None):
    directory = Path(directory or __file__).resolve().parent if directory is None else Path(directory)
    return {name: digest(directory / name) for name in SOURCE_NAMES}


def image_digest(config):
    root = Path(config["image"])
    require(root.resolve(strict=True) == root and not root.stat().st_mode & 0o022, "Unsafe image root")
    entries = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        relative = str(path.relative_to(root))
        require(not info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode), "Writable shared image entry")
        if stat.S_ISLNK(info.st_mode):
            require(path.resolve(strict=True).is_relative_to(root), "Image symlink escapes original image")
            entries[relative] = {"symlink": os.readlink(path)}
        elif stat.S_ISREG(info.st_mode):
            entries[relative] = {"sha256": digest(path), "mode": stat.S_IMODE(info.st_mode)}
        else:
            require(stat.S_ISDIR(info.st_mode), "Non-file object in original image")
    require(entries, "Original image is empty")
    if "apm" in config:
        apm_module().verify_image(config, entries, sys_policy())
    return object_hash(entries)


def build_manifest(config):
    root = Path(config["build_dir"])
    value = load_json(root / "build.json")
    require(value.get("schema") == "tier0-media-build/v1", "Unsupported native build receipt")
    expected = {name: digest(Path(__file__).resolve().parent / name)
                for name in ("native_owner.c", "exact_rx_verifier.c", "exact_rx_cases.c")}
    require(value.get("sources") == expected, "Native build belongs to different sources")
    require(set(value.get("binaries", {})) == {"native-owner", "exact-rx-verifier", "exact-rx-cases"}, "Incomplete native build")
    for name, sha in value["binaries"].items():
        path = root / name
        info = path.lstat()
        require(info.st_mode & 0o111 and not info.st_mode & 0o6000 and digest(path) == sha,
                "Native binary missing, changed or privileged: " + name)
    return value


def verify_inputs(config):
    validate_config(config)
    require(os.getuid() == config["uid"] and os.geteuid() == config["uid"], "Wrong desktop UID")
    require(socket.gethostname() == config["hostname"] and platform.machine() == "x86_64", "Wrong host or architecture")
    for key in ("artifact_parent", "profile"):
        private_dir(config[key], config["uid"])
    image = Path(config["image"])
    require((image / "launch-welink").resolve(strict=True) == image / PIN_PATHS["entry"], "Original entry symlink changed")
    for key, relative in PIN_PATHS.items():
        require(digest(image / relative) == config["pins"][key], "Reviewed original image changed: " + key)
    for key in ("network_helper", "ffmpeg"):
        path = Path(config[key])
        require(os.access(path, os.X_OK) and not path.stat().st_mode & 0o6000 and digest(path) == config["pins"][key],
                "Reviewed tool changed: " + key)
    build = build_manifest(config)
    if "apm" in config:
        apm_module().verify(config, build, sys_policy())
    elif is_persistent(config):
        require(persistent_snapshot(config) == config["persistent"], "Persistent installation/profile metadata changed; prepare fresh evidence")
    else:
        marker = Path(config["profile"]) / ".native-product.json"
        if marker.exists():
            ownership = load_json(marker, private=True)
            require(not ownership.get("apmPackage"), "An APM profile requires explicit v2 installed-runtime configuration")
            require(ownership.get("product") != "welink",
                    "Normal WeLink must use persistent v3 configuration, never a blank HOME/fixture workflow")
    return source_hashes(), build


def boot_id():
    value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    require(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value), "Actual kernel boot identity unavailable")
    return value


def check_fresh(identity, expires, expected=None, current_boot=None, clock=None):
    require(isinstance(identity, dict) and set(identity) == {"run_id", "boot_id", "config_sha256", "source_sha256",
            "build_sha256", "image_sha256", "session_id"}, "Incomplete evidence identity")
    require(all(is_hash(identity[k]) for k in ("config_sha256", "source_sha256", "build_sha256", "image_sha256")),
            "Invalid evidence digest")
    require(isinstance(identity["session_id"], str) and re.fullmatch(r"[0-9a-f]{32}", identity["session_id"]), "Invalid session nonce")
    require(identity["boot_id"] == (boot_id() if current_boot is None else current_boot), "Stale evidence from a different boot")
    now = time.monotonic() if clock is None else clock
    require(type(expires) in (int, float) and math.isfinite(expires) and now < expires <= now + 7200,
            "Evidence expired or has an invalid lifetime")
    if expected is not None:
        require(identity == expected, "Evidence belongs to a different run/build/source/session")


def load_session(path):
    value = load_json(path, private=True)
    require(set(value) == {"schema", "config", "identity", "expires_monotonic", "fixtures"}
            and value["schema"] == "tier0-media-session/v1", "Invalid preparation session")
    config = validate_config(value["config"])
    check_fresh(value["identity"], value["expires_monotonic"])
    sources, build = verify_inputs(config)
    identity = value["identity"]
    require(identity["run_id"] == config["run_id"] and identity["config_sha256"] == object_hash(config) and
            identity["source_sha256"] == object_hash({"files": sources, "fixtures": value["fixtures"]}) and
            identity["build_sha256"] == object_hash(build) and identity["image_sha256"] == image_digest(config),
            "Preparation inputs changed")
    require(set(value["fixtures"]) == {"audio", "video"}, "Synthetic fixtures missing")
    for record in value["fixtures"].values():
        require(set(record) == {"path", "sha256"} and Path(record["path"]).is_relative_to(Path(config["artifact_parent"])),
                "Fixture escaped private artifacts")
        require(digest(record["path"]) == record["sha256"], "Synthetic fixture changed")
    return value


def verify_receipt_identity(value, identity, expires):
    check_fresh(value.get("identity"), expires, expected=identity)
    require(value.get("success") is True and value.get("cleanup_survivors", []) == [], "Receipt is incomplete or cleanup failed")


def probe_match_passed(match, capture, identity, fixture_sha256):
    """Capture completion alone cannot establish an exact synthetic probe pass."""
    if not isinstance(match, dict) or not isinstance(capture, dict):
        return False
    return (capture.get("exit_verified") is True and
            match.get("identity") == capture.get("identity") == identity and
            match.get("exact_stereo_match") is True and is_hash(fixture_sha256) and
            match.get("fixture_sha256") == fixture_sha256 and is_hash(capture.get("sha256")) and
            match.get("capture_sha256") == capture["sha256"] and
            type(match.get("frames")) is int and 0 < match["frames"] <= 30 * 48000 and
            match["frames"] == capture.get("frames") and match.get("rate") == capture.get("rate") == 48000 and
            match.get("channels") == capture.get("channels") == 2 and
            type(match.get("sample_offset")) is int and 0 <= match["sample_offset"] < 576000)
