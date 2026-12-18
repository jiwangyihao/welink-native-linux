#!/usr/bin/python3
"""Reusable, fail-closed Tier-0 media boundary; never an installed launcher.

Outer modes: --plan ABSOLUTE_JSON --mode validate|probe|run [--control-stdin].
validate performs only metadata/hash validation. probe starts only owned synthetic
participants. run requires a cold original image/profile and fresh private-graph
approval. Persistent WeLink binds the original HOME and verifies the real app's
surface and role-specific sandbox before recording; it never opens a fixture
profile. Other configurations retain their separate renderer-proof gate.
The unchanged launcher uses shared CPU flags plus --disable-setuid-sandbox
(NNP cannot elevate setuid); namespace/seccomp/GPU protections stay enabled.
Native mode uses host system libraries. Explicit APM mode uses only pinned,
installed APM runtime layers; neither mode exposes shared media or host launch
services. Every subprocess inherits the mount/user/IPC/Landlock boundary.

All output is JSONL. application_verified is actual persistent UI/role evidence,
not an authenticated-login or peer-reception claim. app_started reports the
original Electron exec; only its explicit ui_ready field reports UI evidence.
Profile reads are ownership metadata only. No permissions, defaults, installed
launchers, or application settings are changed by this boundary.
"""
import argparse
import ctypes
import errno
import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import platform
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

RUN = "unconfigured"
UID = None
HOME = IMAGE = ENTRY = REAL_ENTRY = SUPERVISOR = PROFILE = ARTIFACT_PARENT = None
XAUTH = VIDEO = VIDEO_SYS = NETWORK_HELPER = GATE = None
VIDEO_LABEL = ENTRY_HASH = SUPERVISOR_HASH = FIXTURE_HASH = VERIFIER_SOURCE_HASH = None
NETWORK_HELPER_HASH = GUEST_NET = GUEST_DNS = DISPLAY = HOSTNAME = None
IDENTITY = None
PERSISTENT = False
NS = Path("/run/tier0-media")
RX = "tier0.synthetic.rx"
BASE_ENV = {}
RENDER_FLAGS = ("--use-gl=angle", "--use-angle=swiftshader", "--disable-dev-shm-usage", "--disable-gpu-memory-buffer-video-frames", "--disable-gpu-compositing")
# ANGLE's SwiftShader selection does not control Mesa's separate GL/GBM paths.
# Keep those on the installed CPU rasterizer too; no DRM access or sandbox
# relaxation is needed or granted by this shared proof/account-launch policy.
GRAPHICS_ENV = {"LIBGL_ALWAYS_SOFTWARE": "1", "GBM_ALWAYS_SOFTWARE": "1", "GALLIUM_DRIVER": "llvmpipe"}


def require_graphics_environment(value):
    require(value == GRAPHICS_ENV, "Software graphics environment differs from the contained launch policy")


def require_renderer_presentation(proof):
    features = proof.get("gpuFeatureStatus")
    require(isinstance(features, dict) and features.get("gpu_compositing") == "disabled_software",
            "Genuine renderer did not observe the required CPU compositor")
    surface = proof.get("surface")
    require(proof.get("windowVisible") is True and isinstance(surface, dict) and surface.get("visibility") == "visible",
            "Genuine renderer surface was not visibly presented")


def configure(plan):
    global RUN, UID, HOME, IMAGE, ENTRY, REAL_ENTRY, SUPERVISOR, PROFILE, ARTIFACT_PARENT
    global XAUTH, VIDEO, VIDEO_SYS, VIDEO_LABEL, ENTRY_HASH, SUPERVISOR_HASH, FIXTURE_HASH
    global VERIFIER_SOURCE_HASH, NETWORK_HELPER, NETWORK_HELPER_HASH, GUEST_NET, GUEST_DNS
    global GATE, BASE_ENV, IDENTITY, DISPLAY, HOSTNAME, PERSISTENT
    config = plan["config"]
    PERSISTENT = plan["config"].get("schema") == "tier0-media-config/v3"
    RUN, UID, IDENTITY = config["run_id"], config["uid"], plan["identity"]
    HOME, IMAGE, PROFILE, ARTIFACT_PARENT = (Path(config[k]) for k in ("home", "image", "profile", "artifact_parent"))
    ENTRY = IMAGE / "launch-welink"
    REAL_ENTRY = IMAGE / "resources/app/native/launch-welink"
    SUPERVISOR = IMAGE / "resources/app/native/update_supervisor.py"
    XAUTH, VIDEO = Path(config["xauthority"]), Path(config["video_device"])
    VIDEO_SYS = Path("/sys/devices/virtual/video4linux") / VIDEO.name
    VIDEO_LABEL = config["video_label"]
    ENTRY_HASH, SUPERVISOR_HASH = (config["pins"][k] for k in ("entry", "supervisor"))
    FIXTURE_HASH, VERIFIER_SOURCE_HASH = (plan["sha256"][k] for k in ("fixture", "verifier_source"))
    NETWORK_HELPER, NETWORK_HELPER_HASH = Path(config["network_helper"]), config["pins"]["network_helper"]
    GUEST_NET = ipaddress.ip_network(config["guest_cidr"])
    GUEST_DNS = str(GUEST_NET.network_address + 3)
    DISPLAY, HOSTNAME = config["display"], config["hostname"]
    GATE = PROFILE.parent / ".welink-native-profile-gates" / (hashlib.sha256(os.fsencode(PROFILE)).hexdigest() + ".lock")
    BASE_ENV = {"PATH": "/usr/bin:/bin", "HOME": str(HOME), "USER": config["user"], "LOGNAME": config["user"],
                "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", **GRAPHICS_ENV}


def policy_module():
    import importlib.util
    specification = importlib.util.spec_from_file_location("tier0_policy", Path(__file__).with_name("policy.py"))
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


MEDIA_ENV = {
    "PIPEWIRE_CONFIG_DIR": str(NS / "config"),
    "PIPEWIRE_CONFIG_NAME": str(NS / "config/native-client.conf"),
    "PIPEWIRE_RUNTIME_DIR": str(NS / "pw"),
    "PIPEWIRE_STATE_DIR": str(NS / "state"),
    "PIPEWIRE_REMOTE": str(NS / "pw/tier0-pw"),
    "PIPEWIRE_DAEMON": "false",
    "PULSE_RUNTIME_PATH": str(NS / "pulse"),
    "PULSE_SERVER": "unix:" + str(NS / "pulse/native"),
    "PULSE_CLIENTCONFIG": str(NS / "config/pulse-client.conf"),
    "PULSE_SOURCE": "tier0.synthetic.tx",
    "PULSE_SINK": RX,
    "ALSA_CONFIG_PATH": str(NS / "config/alsa-empty.conf"),
    "XDG_RUNTIME_DIR": str(NS / "xdg"),
}
MAX_JSON = 262144
STOP = False
LIBC = ctypes.CDLL(None, use_errno=True)
LIBC.prctl.restype = ctypes.c_int
LIBC.syscall.restype = ctypes.c_long


class Refusal(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def now():
    return time.monotonic()


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def emit(event, **values):
    os.write(1, encoded({"event": event, "run": RUN, "identity": IDENTITY, "monotonic": now(), **values}))


def signal_stop(_signum, _frame):
    global STOP
    STOP = True


def install_signals():
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal_stop)


def prctl(option, argument):
    if LIBC.prctl(option, argument, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl failed")


def private_dir(path):
    info = path.lstat()
    require(path.is_absolute() and path.resolve(strict=True) == path, "Directory must be canonical: " + str(path))
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == UID and not info.st_mode & 0o077, "Directory must be private and configured-UID-owned: " + str(path))
    return info


def regular_fd(path, executable=False, owned=True):
    require(path.is_absolute() and path.resolve(strict=True) == path, "File must be canonical: " + str(path))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected singly linked regular file: " + str(path))
        require(not info.st_mode & 0o022, "File is group/world writable: " + str(path))
        if owned:
            require(info.st_uid == UID, "File is not configured-UID-owned: " + str(path))
        if executable:
            require(info.st_mode & 0o111 and not info.st_mode & 0o6000, "Helper must be executable, non-setuid, non-setgid: " + str(path))
        return fd
    except BaseException:
        os.close(fd)
        raise

def close_inherited_descriptors(plan_fd):
    # overlay-src uses inherited O_PATH descriptors. Once mounts exist they are
    # no longer needed, and retaining one would expose its original host tree.
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        if fd > 2 and fd != plan_fd:
            try:
                os.close(fd)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise



def digest_fd(fd):
    result = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 1048576)
        if not chunk:
            break
        result.update(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return result.hexdigest()


def digest(path):
    fd = regular_fd(path)
    try:
        return digest_fd(fd)
    finally:
        os.close(fd)


def read_json(path):
    fd = regular_fd(path)
    try:
        require(os.fstat(fd).st_size <= MAX_JSON, "JSON input too large")
        data = os.read(fd, MAX_JSON + 1)
    finally:
        os.close(fd)
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "Duplicate JSON key: " + key)
            result[key] = value
        return result
    value = json.loads(data, object_pairs_hook=pairs, parse_constant=lambda _x: (_ for _ in ()).throw(Refusal("Non-finite JSON")))
    require(isinstance(value, dict), "JSON object required")
    return value


def exclusive(path, data, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            require(count > 0, "Short artifact write")
            view = view[count:]
        os.fsync(fd)
    finally:
        os.close(fd)


def proc_info(pid):
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        fields = text[text.rfind(")") + 2:].split()
        if fields[0] == "Z":
            return None
        return {"pid": pid, "ppid": int(fields[1]), "start_ticks": int(fields[19])}
    except (OSError, ValueError, IndexError):
        return None


def namespace(pid, name):
    return os.readlink(f"/proc/{pid}/ns/{name}")


def status_fields(pid):
    value = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        key, _, text = line.partition(":")
        if key in ("NoNewPrivs", "Seccomp", "Seccomp_filters", "NSpid", "Uid", "CapEff"):
            value[key] = text.strip()
    return value


def descendants(root):
    entries = {}
    for name in os.listdir("/proc"):
        if name.isdecimal():
            item = proc_info(int(name))
            if item:
                entries[item["pid"]] = item
    found = set()
    parents = {root}
    while parents:
        children = {pid for pid, item in entries.items() if item["ppid"] in parents and pid not in found and pid != root}
        found.update(children)
        parents = children
    return [entries[pid] for pid in sorted(found, reverse=True)]


def signal_owned(item, signum):
    # pidfds close the PID-reuse race. Reconfirm start time AFTER opening one.
    try:
        fd = os.pidfd_open(item["pid"], 0)
        try:
            current = proc_info(item["pid"])
            if current and current["start_ticks"] == item["start_ticks"]:
                signal.pidfd_send_signal(fd, signum)
        finally:
            os.close(fd)
    except ProcessLookupError:
        pass


def reap():
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
            if not pid:
                return
        except ChildProcessError:
            return


def clean_descendants(grace=2.0):
    deadline = now() + grace
    first = True
    while True:
        owned = descendants(os.getpid())
        if not owned:
            reap()
            return []
        signum = signal.SIGTERM if first else signal.SIGKILL
        if first or now() >= deadline:
            for item in owned:
                signal_owned(item, signum)
            first = False
            if signum == signal.SIGKILL:
                deadline = now() + 1.0
                while now() < deadline:
                    reap()
                    if not descendants(os.getpid()):
                        return []
                    time.sleep(0.05)
                return descendants(os.getpid())
        reap()
        time.sleep(0.05)


def verify_video(expected=None):
    info = VIDEO.lstat()
    require(stat.S_ISCHR(info.st_mode), "configured video must be a character node")
    identity = {"device": info.st_dev, "inode": info.st_ino, "rdev": info.st_rdev}
    if expected is None:
        require(info.st_uid == 0, "Host configured video must be root-owned")
    else:
        # Host UID0 is unmapped in the configured-UID-only user namespace. Bind mounts
        # preserve device/inode/rdev identity, not the displayed owner UID.
        require(all(identity[key] == expected.get(key) for key in identity), "Bound configured video does not match the sealed host device identity")
    require(((Path("/sys/class/video4linux") / VIDEO.name).resolve(strict=True) == VIDEO_SYS), "configured video is not the expected virtual video device")
    require((VIDEO_SYS / "name").read_text().strip() == VIDEO_LABEL, "Synthetic video label mismatch")
    require((VIDEO_SYS / "dev").read_text().strip() == f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}",
            "Loopback sysfs/device identity mismatch")
    fd = os.open(VIDEO, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened = os.fstat(fd)
        require((opened.st_dev, opened.st_ino, opened.st_rdev) == (info.st_dev, info.st_ino, info.st_rdev), "configured video changed while opening its verified node")
        cap = bytearray(104)
        fcntl.ioctl(fd, 0x80685600, cap, True)  # VIDIOC_QUERYCAP only; no streaming/capture.
        driver = bytes(cap[:16]).split(b"\0", 1)[0].decode("ascii")
        card = bytes(cap[16:48]).split(b"\0", 1)[0].decode("ascii")
        require(driver == "v4l2 loopback" and card == VIDEO_LABEL, "configured video is not the verified loopback endpoint")
    finally:
        os.close(fd)
    result = {**identity, "major": os.major(info.st_rdev), "minor": os.minor(info.st_rdev), "driver": driver, "label": card}
    if expected is not None:
        require(result == expected, "Bound configured video identity, driver or label changed")
    return result


def ensure_cold():
    # Metadata only: never inspect environ, argv, singleton contents or profile data.
    for name in os.listdir("/proc"):
        if not name.isdecimal():
            continue
        try:
            exe = os.readlink(f"/proc/{name}/exe").removesuffix(" (deleted)")
        except OSError:
            continue
        normal_welink = PERSISTENT and Path(exe).name == "electron" and Path(exe).parent.name == "image" and \
            Path(exe).parent.parent.parent == HOME / ".local/opt" and Path(exe).parent.parent.name.startswith("welink-native-r46.")
        require(exe != str(IMAGE / "electron") and not normal_welink,
                "Normal WeLink image is still running (PID " + name + "); parent must cold-stop only WeLink first")

def prepare_profile_gate():
    # Use the unchanged update_supervisor.open_profile_gate path/metadata contract.
    # First APM launch need not have run an account app to provision this inode.
    GATE.parent.mkdir(mode=0o700, exist_ok=True)
    private_dir(GATE.parent)
    fd = os.open(GATE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == UID and info.st_nlink == 1 and not info.st_mode & 0o077,
                "Original profile gate metadata mismatch")
    finally:
        os.close(fd)



def approval_for(plan, launcher_hash):
    policy = policy_module()
    approval_path = Path(plan["sandbox_approval"])
    require(approval_path.is_relative_to(ARTIFACT_PARENT), "Approval must be a private owned artifact")
    approval = policy.load_json(approval_path, private=True)
    policy.check_fresh(approval.get("identity"), approval.get("expires_monotonic"), expected=plan["identity"])
    persistent = policy.is_persistent(plan["config"])
    require(approval.get("schema") == ("tier0-media-approval/v2" if persistent else "tier0-media-approval/v1") and
            approval.get("parent_verified") is True, "Explicit matching parent approval is missing")
    if persistent:
        require(approval.get("renderer_policy") == "actual-persistent-application-before-recording" and
                "renderer_root" not in approval, "Persistent startup cannot use an empty-profile renderer proof")
    require(approval.get("render_flags") == list(RENDER_FLAGS), "Renderer proof flags differ from account launch")
    require_graphics_environment(approval.get("graphics_environment"))
    for mode in (("probe",) if persistent else ("renderer", "probe")):
        root = Path(approval[mode + "_root"])
        require(root.parent == ARTIFACT_PARENT, "Proof root escaped private artifacts")
        for relative in ("launch-receipt.json", "guardian-receipt.json", "state/launcher-inside-receipt.json"):
            path = root / relative
            require(policy.digest(path) == approval["evidence"][mode + "/" + relative], "Proof evidence changed")
            record = policy.load_json(path)
            policy.verify_receipt_identity(record, plan["identity"], plan["expires_monotonic"])
        inside = policy.load_json(root / "state/launcher-inside-receipt.json")
        require(inside.get("mode") == ("renderer-proof" if mode == "renderer" else "probe") and
                inside.get("launcher_sha256") == launcher_hash and inside.get("boundary", {}).get("passed") is True,
                "Wrong proof mode, launcher or boundary")
        require(inside["boundary"].get("video") == approval.get("video"), "Proof loopback identity mismatch")
        policy.apm_module().require_receipt(plan["config"], inside["boundary"], policy)
        policy.require_persistent_receipt(plan["config"], inside["boundary"])
        require_graphics_environment(inside["boundary"].get("graphics_environment"))
        if mode == "renderer":
            evidence = root / "state/chromium-renderer-evidence.json"
            surface = root / "state/chromium-renderer-surface.png"
            require(policy.digest(evidence) == approval["evidence"]["renderer/evidence"] and
                    policy.digest(surface) == approval["evidence"]["renderer/surface"], "Renderer surface/evidence changed")
            proof = policy.load_json(evidence)
            require_graphics_environment(proof.get("graphicsEnvironment"))
            require_renderer_presentation(proof)
            chromium = proof.get("chromium", {})
            require(proof.get("success") is True and proof.get("renderFlags") == list(RENDER_FLAGS) and
                    proof.get("accountProfileUsed") is False and proof.get("mediaRequested") is False and
                    chromium.get("NoNewPrivs") == 1 and chromium.get("Seccomp") == 2 and
                    all(chromium.get(k) is True for k in ("nested_user", "nested_pid", "nested_net")),
                    "Genuine renderer proof is incomplete")
            require(proof.get("gpuProcessFailures") == [], "GPU process failed during renderer proof")
        else:
            exact = root / "state/fixture-match.json"
            require(policy.digest(exact) == approval["evidence"]["probe/fixture-match"], "Exact audio proof changed")
            match = policy.load_json(exact)
            require(match.get("identity") == plan["identity"] and match.get("exact_stereo_match") is True and
                    match.get("fixture_sha256") == FIXTURE_HASH, "Private graph exact synthetic match missing")
            capture = policy.load_json(root / "state/graph-capture.json")
            closed = policy.load_json(root / "state/graph-closed.json")
            require(capture.get("identity") == plan["identity"] and closed.get("identity") == plan["identity"] and
                    closed.get("ok") is True, "Private graph did not complete owned cleanup")
            require(capture.get("exit_verified") is True and capture.get("sha256") == match.get("capture_sha256"),
                    "Verifier did not finish the exact monitor capture")
            capture_path = root / "state" / Path(capture["path"]).parent.name / "capture.wav"
            require(policy.digest(capture_path) == capture["sha256"], "Captured synthetic proof changed")
    if "_video" in plan:
        require(plan["_video"] == approval["video"], "Loopback device changed since fresh approval")
    return {"approval_sha256": policy.digest(approval_path), "identity": plan["identity"]}


def validate(path, mode, offline=False):
    policy = policy_module()
    plan = policy.load_json(path, private=True)
    required = {"schema", "mode", "session", "config", "identity", "expires_monotonic", "run", "run_root",
                "graph_script", "verifier_exe", "native_owner_exe", "network_helper", "fixture", "video_fixture",
                "app_entry", "profile", "seconds", "capture_seconds", "sha256"}
    optional = {"sandbox_approval", "cold_launch_ack"}
    require(required <= plan.keys() and not plan.keys() - required - optional, "Unknown or missing plan fields")
    session = policy.load_session(plan["session"])
    require(plan["config"] == session["config"] and plan["identity"] == session["identity"] and
            plan["expires_monotonic"] == session["expires_monotonic"], "Plan differs from preparation session")
    require(plan["schema"] == "tier0-media-plan/v1" and plan["mode"] in ("renderer", "probe", "run") and
            (mode == "validate" or mode == plan["mode"]), "Plan mode mismatch")
    require(not policy.is_persistent(plan["config"]) or plan["mode"] != "renderer",
            "Persistent WeLink must inspect the actual application, never an empty renderer fixture")
    configure(plan)
    require(plan["run"] == RUN and plan["app_entry"] == str(ENTRY) and plan["profile"] == str(PROFILE), "Original entry/profile mismatch")
    require(type(plan["seconds"]) is int and 60 <= plan["seconds"] <= 1800, "seconds must be 60..1800")
    require(type(plan["capture_seconds"]) is int and 1 <= plan["capture_seconds"] <= 30 and
            plan["seconds"] >= plan["capture_seconds"] + 45, "Insufficient finite capture budget")
    require(now() + plan["seconds"] + 12 < plan["expires_monotonic"], "Session expires before guarded run ends")
    root = Path(plan["run_root"])
    private_dir(root)
    require(root.parent == ARTIFACT_PARENT and root.name.startswith("contained-"), "Run root must be a fresh private direct child")
    require(not any(root.iterdir()), "Run root is consumed; every invocation needs a fresh plan")
    sources = Path(__file__).resolve().parent
    build = Path(plan["config"]["build_dir"])
    inputs = {"launcher": sources / "launcher.py", "graph_script": sources / "graph.py",
              "native_owner_exe": build / "native-owner", "verifier_exe": build / "exact-rx-verifier",
              "network_helper": NETWORK_HELPER, "fixture": Path(session["fixtures"]["audio"]["path"]),
              "video_fixture": Path(session["fixtures"]["video"]["path"])}
    expected = {key: policy.digest(value) for key, value in inputs.items()}
    expected["verifier_source"] = policy.digest(sources / "exact_rx_verifier.c")
    require(plan["sha256"] == expected and all(plan[key] == str(value) for key, value in inputs.items() if key != "launcher"),
            "Plan binary/fixture/source paths or hashes changed")
    plan["_inputs"] = {key: str(value) for key, value in inputs.items()}
    if "apm" in plan["config"]:
        plan["_apm_mounts"] = policy.apm_module().mount_layout(plan["config"]["apm"])
        plan["_apm_sources"] = {name: policy.digest(sources / name) for name in ("policy.py", "apm.py")}
    if policy.is_persistent(plan["config"]):
        plan["_persistent_sources"] = {name: policy.digest(sources / name) for name in
                                       ("policy.py", "apm.py", "renderer.py", "renderer.cjs")}
    if plan["mode"] == "run":
        require(plan.get("cold_launch_ack") == RUN, "Parent cold-launch acknowledgement required")
        plan["_approval"] = approval_for(plan, expected["launcher"])
    else:
        require(not optional & plan.keys(), "Non-account proof cannot accept account approvals")
    if offline:
        return plan
    require(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"), "pidfd support required")
    tools = ("bwrap", "python3", "unshare", "nsenter", "ip", "xdg-dbus-proxy", "timeout")
    if "apm" not in plan["config"]:
        tools += ("pipewire", "pw-dump")
    for tool in tools:
        require(os.access("/usr/bin/" + tool, os.X_OK), "Missing required executable: " + tool)
    require(os.access("/sbin/nft", os.X_OK), "nft required only inside owned netns")
    require(stat.S_ISSOCK(Path(f"/run/user/{UID}/bus").lstat().st_mode), "Session bus unavailable")
    require(stat.S_ISSOCK(Path("/tmp/.X11-unix/X" + DISPLAY[1:]).lstat().st_mode), "X11 display unavailable")
    auth = XAUTH.lstat()
    require(XAUTH.resolve(strict=True) == XAUTH and stat.S_ISREG(auth.st_mode) and auth.st_uid == UID and not auth.st_mode & 0o077,
            "Xauthority is not private/canonical/user-owned")
    plan["_video"] = verify_video()
    if plan["mode"] == "run":
        ensure_cold()
        plan["_approval"] = approval_for(plan, expected["launcher"])
    return plan


def landlock_scope():
    # ABI6 is mandatory, never silently downgraded. No filesystem rules: those
    # would prohibit Chromium's own nested mounts. bwrap owns the filesystem
    # allowlist. The domain ALSO restricts ptrace and /proc/*/{root,fd,ns} of
    # outside-domain processes (kernel Landlock userspace API documentation).
    class Ruleset(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]
    abi = LIBC.syscall(444, None, 0, 1)
    require(abi >= 6, "Landlock ABI6 (abstract-UNIX/signal scope) is required")
    attr = Ruleset(0, 0, 3)
    fd = LIBC.syscall(444, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    try:
        prctl(38, 1)  # PR_SET_NO_NEW_PRIVS
        if LIBC.syscall(446, fd, 0) < 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    finally:
        os.close(fd)
    return abi


def seccomp_probe():
    # A sacrificial fork proves NNP seccomp installation without affecting the
    # supervisor. This is NOT substituted for parent Chromium-renderer proof.
    child = os.fork()
    if child == 0:
        try:
            class Filter(ctypes.Structure):
                _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]
            class Program(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]
            instructions = (Filter * 4)(Filter(0x20, 0, 0, 0), Filter(0x15, 0, 1, 110), Filter(0x06, 0, 0, 0x00050000 | errno.EPERM), Filter(0x06, 0, 0, 0x7fff0000))
            program = Program(4, instructions)
            if LIBC.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
                os._exit(2)
            ctypes.set_errno(0)
            result = LIBC.syscall(110)
            os._exit(0 if result == -1 and ctypes.get_errno() == errno.EPERM else 3)
        except BaseException:
            os._exit(4)
    _, code = os.waitpid(child, 0)
    require(os.waitstatus_to_exitcode(code) == 0, "NNP/seccomp kernel probe failed")


def persistent_home_arguments(plan, mode):
    """Bind the original HOME; masks hide protected products, not substitute state."""
    argv = ["--ro-bind", str(HOME), str(HOME)]
    for path, kind in plan["config"]["persistent"]["blocked_home"].items():
        if kind == "directory":
            argv += ["--perms", "0000", "--tmpfs", path, "--remount-ro", path]
        else:
            argv += ["--ro-bind", "/dev/null", path]
    if mode == "run":
        argv += ["--bind", str(PROFILE.parent), str(PROFILE.parent)]
    return argv


def persistent_boundary(plan):
    policy = policy_module()
    expected = plan["config"]["persistent"]
    root_info = Path("/").stat()
    require(root_info.st_uid == UID and not root_info.st_mode & 0o022,
            "Persistent namespace root must retain mapped desktop ownership without shared writes")
    directories = {path: policy.directory_identity(path, UID) for path in expected["directories"]}
    require(directories == expected["directories"], "Original persistent HOME/profile directory identity changed in the namespace")
    mounts = policy.apm_module().mount_records(Path("/proc/self/mountinfo").read_text())
    require("ro" in mounts.get(str(HOME), {}).get("options", []), "Real HOME must be a read-only bind, never temporary storage")
    require(mounts.get(str(HOME), {}).get("type") != "tmpfs", "Persistent HOME was replaced with tmpfs")
    for path, kind in expected["blocked_home"].items():
        info = Path(path).lstat()
        record = mounts.get(path, {})
        require("ro" in record.get("options", []), "Protected product/media mask is not read-only")
        require((kind == "directory" and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0 and record.get("type") == "tmpfs") or
                (kind == "file" and stat.S_ISCHR(info.st_mode) and info.st_rdev == os.makedev(1, 3)),
                "Protected product/media endpoint was exposed: " + path)
    writable = plan["mode"] == "run"
    require(("rw" in mounts.get(str(PROFILE.parent), {}).get("options", [])) == writable,
            "Persistent WeLink state has the wrong probe/account mount mode")
    require(policy.load_json(PROFILE / ".native-product.json", private=True) ==
            {"format": 1, "product": "welink", "apmPackage": None} and
            policy.digest(PROFILE / ".native-product.json") == expected["marker_sha256"], "Normal WeLink profile identity changed")
    return {"descriptor_sha256": policy.object_hash(expected), "directories": directories,
            "real_home_bound": True, "protected_home_masked": True, "profile_writable": writable}


def boundary_probe(plan):
    outer = plan["_outer"]
    require(namespace(os.getpid(), "mnt") != outer["mnt"] and namespace(os.getpid(), "user") != outer["user"], "User/mount isolation missing")
    require(namespace(os.getpid(), "pid") == outer["pid"] and namespace(os.getpid(), "net") != outer["net"], "Host PID/private network identity mismatch")
    require(status_fields(os.getpid()).get("NoNewPrivs") == "1", "NNP is missing")
    require(not any(name in os.environ for name in ("WELINK_NATIVE_APM_PACKAGE", "IS_ACE_ENV", "APM_PKG_NAME", "LD_PRELOAD", "LD_AUDIT", "NODE_OPTIONS")), "Unexpected identity/injection environment")
    for path in ("/dev/snd", "/dev/dsp", "/dev/audio", f"/run/user/{UID}/bus", f"/run/user/{UID}/pulse/native", f"/run/user/{UID}/pipewire-0", "/run/dbus/system_bus_socket", "/run/systemd/private"):
        require(not os.path.lexists(path), "Shared media/service endpoint leaked: " + path)
    cameras = sorted(item.name for item in Path("/dev").glob("video*"))
    require(cameras == [VIDEO.name], "Unexpected camera device view")
    graphics_environment = {name: os.environ.get(name) for name in GRAPHICS_ENV}
    require_graphics_environment(graphics_environment)
    verify_video(expected=plan["_video"])
    for suffix in ("root", "fd/" + str(plan["_outside_fd"]), "ns/mnt"):
        try:
            fd = os.open(f"/proc/{outer['process']}/{suffix}", os.O_PATH | os.O_CLOEXEC)
        except OSError as error:
            require(error.errno in (errno.EACCES, errno.EPERM), "Unexpected external-proc denial: " + str(error))
        else:
            os.close(fd)
            raise Refusal("Landlock did not deny outside-domain /proc/" + suffix)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            sock.connect("\0" + plan["_abstract"])
        except OSError as error:
            require(error.errno in (errno.EACCES, errno.EPERM), "Abstract witness did not produce a policy denial")
        else:
            raise Refusal("Outside-domain abstract UNIX connection was allowed")
    finally:
        sock.close()
    nested = subprocess.run(["/usr/bin/unshare", "--user", "--map-root-user", "--pid", "--net", "--fork", "/usr/bin/true"], env=BASE_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=False)
    require(nested.returncode == 0, "Genuine nested user/PID/network namespaces are unavailable")
    runtime = {"kind": "native"}
    if "apm" in plan["config"]:
        policy = policy_module()
        apm = policy.apm_module()
        runtime = apm.inside(plan, policy)
        # Never inherit labels from the host. Only observed installed mounts and
        # pinned runtime bytes authorize the APM launcher context for children.
        BASE_ENV.update(apm.environment(plan["config"]["apm"]))
    seccomp_probe()
    persistent = persistent_boundary(plan) if PERSISTENT else None
    return {"passed": True, "supervisor": proc_info(os.getpid()), "namespaces": {name: namespace(os.getpid(), name) for name in ("user", "mnt", "pid", "net", "ipc", "uts")}, "status": status_fields(os.getpid()), "host_pid_semantics": True, "private_mount_user_ipc_network": True, "external_proc_denied": True, "external_abstract_unix_denied": True, "nested_user_pid_net": True, "nnp_seccomp_kernel": True, "chromium_renderer_proof": "actual role-aware application observation before admission" if PERSISTENT else "parent-owned; not inferred from kernel probe", "video": plan["_video"], "runtime": runtime, "persistent": persistent, "graphics_environment": graphics_environment, "trust": "Pinned-build synthetic media boundary; co-resident host UID and display/session services are trusted, not a hostile-code sandbox"}


def inner(plan_fd, mode, deadline):
    require(Path(__file__).resolve() == NS / "code/launcher.py", "Internal entry is only valid in the constructed namespace")
    close_inherited_descriptors(plan_fd)
    seals = fcntl.fcntl(plan_fd, fcntl.F_GET_SEALS)
    require(seals & 15 == 15, "Internal plan descriptor is not sealed")
    os.lseek(plan_fd, 0, os.SEEK_SET)
    plan = json.loads(os.read(plan_fd, MAX_JSON))
    os.close(plan_fd)
    configure(plan)
    require(math.isfinite(deadline) and now() < deadline <= now() + 1800, "Invalid internal deadline")
    install_signals()
    prctl(36, 1)  # PR_SET_CHILD_SUBREAPER
    # Nothing that can capture or launch the app starts before the outer owner
    # finishes slirp and the deny policy in this exact network namespace.
    network_identity = proc_info(os.getpid())
    emit("network_wait", **network_identity, user_namespace=namespace(os.getpid(), "user"), network_namespace=namespace(os.getpid(), "net"))
    wait_selector = selectors.DefaultSelector()
    wait_selector.register(0, selectors.EVENT_READ)
    pending = bytearray()
    setup_deadline = min(deadline, now() + 15)
    while b"\n" not in pending:
        require(not STOP and now() < setup_deadline, "Network setup gate timed out")
        for _key, _mask in wait_selector.select(0.2):
            data = os.read(0, 4096)
            require(data and len(pending) + len(data) <= MAX_JSON, "Network setup channel closed or oversized")
            pending.extend(data)
    wait_selector.close()
    network_ack = json.loads(pending)
    require(network_ack.get("command") == "network_ready" and network_ack.get("pid") == os.getpid() and network_ack.get("start_ticks") == network_identity["start_ticks"], "Network setup acknowledgement mismatch")
    # An owned abstract witness created BEFORE applying the domain proves
    # Landlock scoping in this same network namespace, not just netns absence.
    scope_witness = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    scope_witness.bind("\0" + plan["_abstract"])
    scope_witness.listen(1)
    abi = landlock_scope()
    result = {"mode": mode, "run": RUN, "identity": IDENTITY, "launcher_sha256": plan["sha256"]["launcher"], "success": False, "landlock_abi": abi}
    graph = None
    app = None
    gate_fd = None
    graph_ready = False
    graph_receipt = False
    graph_closed = False
    graph_eof = False
    error = None
    log = None
    renderer_monitor = None
    try:
        result["boundary"] = boundary_probe(plan)
        scope_witness.close()
        result["network"] = network_ack["receipt"]
        emit("boundary", **result["boundary"], landlock_abi=abi)
        if mode == "run":
            ensure_cold()
            gate_fd = os.open(GATE, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            gate_info = os.fstat(gate_fd)
            require(stat.S_ISREG(gate_info.st_mode) and gate_info.st_uid == UID and gate_info.st_nlink == 1 and not gate_info.st_mode & 0o077, "Original profile gate metadata mismatch")
            fcntl.flock(gate_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Preserve the original gate inode/open-file description and SH
            # lifetime. This is not a replacement for Chromium's singleton.
            fcntl.flock(gate_fd, fcntl.LOCK_SH)
        graph_log = open(NS / "logs/graph-stderr.log", "xb", buffering=0)
        graph = subprocess.Popen(["/usr/bin/python3", "-I", "-B", str(NS / "code/graph.py"), "--plan", str(NS / "plan.json"), "--mode", mode, "--deadline-monotonic", str(deadline)], env=dict(BASE_ENV, **MEDIA_ENV), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=graph_log, close_fds=True)
        graph_log.close()
        selector = selectors.DefaultSelector()
        selector.register(graph.stdout, selectors.EVENT_READ, "graph")
        selector.register(sys.stdin.buffer, selectors.EVENT_READ, "control")
        buffers = {"graph": bytearray(), "control": bytearray()}
        ready_deadline = min(deadline, now() + 12.5)
        while not STOP and now() < deadline:
            if graph.poll() is not None and graph_eof:
                require(graph.returncode == 0 and graph_receipt and graph_closed, "Graph exited without a successful complete receipt")
                break
            require(graph_ready or now() < ready_deadline, "Private graph readiness deadline expired")
            if app is not None and app.poll() is not None:
                raise Refusal("Original app main exited; contained relaunch/update/URI reuse is not accepted by this finite run")
            if renderer_monitor is not None:
                renderer_monitor.check()
            for key, _mask in selector.select(timeout=min(0.2, max(0, deadline - now()))):
                kind = key.data
                data = os.read(key.fileobj.fileno(), 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    if kind == "control":
                        raise Refusal("Outer lifetime/control channel closed")
                    graph_eof = True
                    continue
                buf = buffers[kind]
                buf.extend(data)
                require(len(buf) <= MAX_JSON, "Oversized protocol line")
                while b"\n" in buf:
                    line, _, remainder = buf.partition(b"\n")
                    buf[:] = remainder
                    value = json.loads(line)
                    require(isinstance(value, dict), "Protocol must be a JSON object")
                    if kind == "control":
                        require(value.get("command") in ("stop", "record"), "Only stop/record controls are accepted")
                        if value["command"] == "stop":
                            graph.stdin.write(encoded({"command": "stop"}))
                            graph.stdin.flush()
                            continue
                        require(mode == "run" and graph_ready and app is not None, "Record control requires admitted app")
                        if PERSISTENT:
                            require(renderer_monitor is not None, "Actual application renderer evidence is required before recording")
                            renderer_monitor.check(force=True)
                        seconds = value.get("seconds")
                        require(type(seconds) is int and 1 <= seconds <= 30, "Invalid record duration")
                        graph.stdin.write(encoded({"command": "record", "seconds": seconds}))
                        graph.stdin.flush()
                        continue
                    emit("graph", message=value)
                    event = value.get("event")
                    require(event != "error", "Graph reported an error; see retained graph events")
                    if event == "ready":
                        require(not graph_ready, "Duplicate graph readiness")
                        graph_ready = True
                        result["graph_ready"] = value
                        if mode == "run":
                            ensure_cold()
                            app_env = dict(BASE_ENV, **MEDIA_ENV, DISPLAY=DISPLAY, XAUTHORITY=str(XAUTH), DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(NS / "bus"), DBUS_SYSTEM_BUS_ADDRESS="unix:path=" + str(NS / "no-system-bus"), WELINK_NATIVE_PROFILE_DIR=str(PROFILE), WELINK_NATIVE_PROFILE_GATE_FD=str(gate_fd), XDG_CONFIG_HOME=str(HOME / ".config"), XDG_DATA_HOME=str(HOME / ".local/share"), XDG_CACHE_HOME=str(HOME / ".cache"), NO_AT_BRIDGE="1", GTK_USE_PORTAL="0")
                            log = open(NS / "logs/app.log", "xb", buffering=0)
                            arguments = [str(ENTRY), "--disable-setuid-sandbox", *RENDER_FLAGS]
                            if PERSISTENT:
                                arguments.append("--inspect=127.0.0.1:0")
                            app = subprocess.Popen(arguments, env=app_env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, pass_fds=(gate_fd,))
                            identity = proc_info(app.pid)
                            require(identity is not None, "App launch process vanished")
                            exec_deadline = min(deadline, now() + 10)
                            while now() < exec_deadline and app.poll() is None:
                                try:
                                    if os.readlink(f"/proc/{app.pid}/exe") == str(IMAGE / "electron"):
                                        break
                                except OSError:
                                    pass
                                time.sleep(0.05)
                            else:
                                raise Refusal("Original launcher did not reach the original Electron exec")
                            require(proc_info(app.pid) == identity, "Original main PID identity changed during exec")
                            require(namespace(app.pid, "mnt") == namespace(os.getpid(), "mnt") and namespace(app.pid, "user") == namespace(os.getpid(), "user"), "Main process escaped launch namespaces")
                            require(status_fields(app.pid).get("NoNewPrivs") == "1", "Main process lost NNP")
                            # Admit ownership for ordinary startup audio, not UI/sandbox
                            # acceptance. Recording still requires actual app evidence.
                            graph.stdin.write(encoded({"command": "admit", "pid": app.pid, "start_ticks": identity["start_ticks"]}))
                            graph.stdin.flush()
                            if PERSISTENT:
                                import importlib.util
                                spec = importlib.util.spec_from_file_location("tier0_actual_renderer", NS / "code/renderer.py")
                                observer = importlib.util.module_from_spec(spec)
                                spec.loader.exec_module(observer)
                                def inspection_lifetime():
                                    require(app.poll() is None and graph.poll() is None, "App/private graph exited during actual surface inspection")
                                    for selected, _flags in selector.select(0):
                                        if selected.data != "control":
                                            continue
                                        chunk = os.read(selected.fileobj.fileno(), 65536)
                                        require(chunk, "Parent lifetime/control channel closed during application inspection")
                                        buffers["control"].extend(chunk)
                                        require(len(buffers["control"]) <= MAX_JSON, "Oversized startup control")
                                        while b"\n" in buffers["control"]:
                                            command, _, rest = buffers["control"].partition(b"\n")
                                            buffers["control"][:] = rest
                                            command = json.loads(command)
                                            require(isinstance(command, dict) and command.get("command") == "stop", "Recording requires verified actual application evidence")
                                            raise Refusal("Parent stopped actual application inspection before recording")
                                renderer_monitor = observer.ActualApplication(sys.modules[__name__], plan, app, deadline, inspection_lifetime)
                                result["renderer"] = renderer_monitor.prove()
                                emit("application_verified", renderer_evidence_sha256=digest(NS / "state/chromium-renderer-evidence.json"),
                                     profile=str(PROFILE), ui_ready=True, role_aware_sandbox=True)
                            result["app"] = identity
                            emit("app_started", **identity, executable=str(IMAGE / "electron"), profile=str(PROFILE), ui_ready=PERSISTENT)
                    elif event == "receipt":
                        graph_receipt = True
                        result["graph_receipt"] = value
                    elif event == "closed":
                        graph_closed = True
            if mode == "probe" and graph_receipt and graph_closed:
                break
        require(not STOP, "Supervisor interrupted")
        require(graph_ready and graph_receipt, "Finite run ended without private graph/capture receipt")
        result["success"] = True
    except BaseException as exc:
        error = str(exc)
        result["error"] = error
        emit("error", scope="inner", error=error)
    finally:
        scope_witness.close()
        if renderer_monitor is not None:
            renderer_monitor.close()
        if graph is not None and graph.poll() is None:
            try:
                graph.stdin.write(encoded({"command": "stop"}))
                graph.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        survivors = clean_descendants()
        if survivors:
            result["success"] = False
            result["cleanup_survivors"] = survivors
        if gate_fd is not None:
            os.close(gate_fd)
        if log is not None:
            log.close()
        result["closed_monotonic"] = now()
        exclusive(NS / "state/launcher-inside-receipt.json", encoded(result))
        emit("inside_closed", success=result["success"], error=error)
    return 0 if result["success"] else 1


def proxy_start(root, deadline):
    runtime = Path(tempfile.mkdtemp(prefix="tier0-media-", dir=f"/run/user/{UID}"))
    private_dir(runtime)
    parent, child = socket.socketpair()
    log = open(root / "logs/dbus-proxy.log", "xb", buffering=0)
    destination = runtime / "bus"
    argv = ["/usr/bin/xdg-dbus-proxy", "--fd=" + str(child.fileno()), f"unix:path=/run/user/{UID}/bus", str(destination), "--filter"]
    for method in ("GetCapabilities", "GetServerInformation", "Notify", "CloseNotification"):
        argv.append("--call=org.freedesktop.Notifications=org.freedesktop.Notifications." + method + "@/org/freedesktop/Notifications")
    for member in ("ActionInvoked", "NotificationClosed"):
        argv.append("--broadcast=org.freedesktop.Notifications=org.freedesktop.Notifications." + member + "@/org/freedesktop/Notifications")
    process = subprocess.Popen(argv, env=BASE_ENV, stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(child.fileno(),), close_fds=True)
    child.close()
    log.close()
    try:
        parent.settimeout(max(0.01, min(5.0, deadline - now())))
        require(len(parent.recv(1)) == 1 and process.poll() is None and stat.S_ISSOCK(destination.lstat().st_mode), "Filtered desktop bus did not become ready")
        parent.settimeout(None)
        return process, parent, runtime
    except BaseException:
        parent.close()
        identity = proc_info(process.pid)
        if identity:
            signal_owned(identity, signal.SIGTERM)
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            if identity:
                signal_owned(identity, signal.SIGKILL)
            process.wait(timeout=1)
        if destination.exists():
            destination.unlink()
        runtime.rmdir()
        raise


def create_memfd(value):
    fd = os.memfd_create("tier0-contained-plan", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    os.write(fd, encoded(value))
    os.lseek(fd, 0, os.SEEK_SET)
    fcntl.fcntl(fd, fcntl.F_ADD_SEALS, 15)
    return fd


def build_command(plan, mode, deadline, proxy_path, plan_fd, opened):
    root = Path(plan["run_root"])
    argv = ["/usr/bin/bwrap", "--unshare-user", "--uid", str(UID), "--gid", str(os.getgid()), "--unshare-ipc", "--unshare-net", "--unshare-uts", "--hostname", HOSTNAME, "--cap-drop", "ALL", "--new-session", "--die-with-parent", "--clearenv"]
    # A host-root bind exposes its unmapped root UID to strict SDK path walkers.
    # Only the namespace root is private; persistent HOME/profile stay bound in place.
    argv += ["--perms", "0755", "--tmpfs", "/", "--dir", "/sys", "--dir", "/etc"]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/tmp"]
    if "apm" in plan["config"]:
        policy = policy_module()
        argv += policy.apm_module().mount_arguments(plan["config"]["apm"], policy, opened)
        for name, sha in plan["_apm_sources"].items():
            fd = regular_fd(Path(__file__).with_name(name).resolve(strict=True))
            require(digest_fd(fd) == sha, "APM boundary source changed: " + name)
            opened.append(fd)
            argv += ["--ro-bind-fd", str(fd), str(NS / "code" / name)]
    else:
        argv += ["--ro-bind", "/usr", "/usr"]
        for name in ("bin", "sbin", "lib", "lib64"):
            source = Path("/" + name)
            if source.is_symlink():
                argv += ["--symlink", os.readlink(source), str(source)]
            else:
                argv += ["--ro-bind", str(source), str(source)]
        for path in ("/etc/ssl", "/etc/fonts", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/localtime", "/etc/ld.so.cache", "/etc/machine-id"):
            require(os.path.exists(path), "Required system data missing: " + path)
            argv += ["--ro-bind", path, path]
    argv += ["--ro-bind", str(root / "resolv.conf"), "/etc/resolv.conf"]
    if PERSISTENT:
        argv += persistent_home_arguments(plan, mode)
        for name, sha in plan["_persistent_sources"].items():
            fd = regular_fd(Path(__file__).with_name(name).resolve(strict=True))
            require(digest_fd(fd) == sha, "Persistent boundary source changed: " + name)
            opened.append(fd)
            argv += ["--ro-bind-fd", str(fd), str(NS / "code" / name)]
    else:
        argv += ["--dir", str(HOME), "--dir", str(HOME / ".config"), "--dir", str(HOME / ".cache"), "--dir", str(HOME / ".local/share")]
    argv += ["--dir", str(NS), "--dir", str(NS / "code")]
    for leaf in ("pw", "pulse", "xdg"):
        argv += ["--perms", "0700", "--tmpfs", str(NS / leaf)]
    argv += ["--ro-bind", str(IMAGE), str(IMAGE), "--bind", str(ARTIFACT_PARENT), str(ARTIFACT_PARENT), "--bind", str(root / "config"), str(NS / "config"), "--bind", str(root / "state"), str(NS / "state"), "--bind", str(root / "logs"), str(NS / "logs")]
    argv += ["--dev-bind", str(VIDEO), str(VIDEO), "--ro-bind", str(VIDEO_SYS), str(VIDEO_SYS), "--symlink", "../../devices/virtual/video4linux/" + VIDEO.name, str(Path("/sys/class/video4linux") / VIDEO.name)]
    argv += ["--ro-bind", "/tmp/.X11-unix/X" + DISPLAY[1:], "/tmp/.X11-unix/X" + DISPLAY[1:], "--ro-bind", str(XAUTH), str(XAUTH), "--ro-bind", str(proxy_path), str(NS / "bus")]
    if mode == "run" and not PERSISTENT:
        argv += ["--bind", str(PROFILE), str(PROFILE), "--bind", str(GATE.parent), str(GATE.parent)]
    aliases = {"launcher": "code/launcher.py", "graph_script": "code/graph.py", "native_owner_exe": "code/native-owner", "verifier_exe": "code/verifier", "fixture": "fixture.wav"}
    for key, relative in aliases.items():
        fd = regular_fd(Path(plan["_inputs"][key]), executable=key.endswith("_exe"))
        require(digest_fd(fd) == plan["sha256"][key], "Input changed since validation: " + key)
        opened.append(fd)
        argv += ["--ro-bind-fd", str(fd), str(NS / relative)]
    # Separate read-only visible plan for the graph, same immutable bytes as the
    # inherited descriptor used by the launcher. Input hash checks precede bind.
    argv += ["--ro-bind-data", str(plan_fd), str(NS / "plan.json")]
    for key, value in dict(BASE_ENV, **MEDIA_ENV).items():
        argv += ["--setenv", key, value]
    argv += ["--chdir", str(HOME), "--", "/usr/bin/python3", "-I", "-B", str(NS / "code/launcher.py"), "--inside", str(plan["_inside_fd"]), "--mode", mode, "--deadline-monotonic", str(deadline)]
    return argv


def host_addresses():
    value = subprocess.run(["/usr/bin/ip", "-j", "address", "show"], env=BASE_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3, check=True)
    result = []
    for link in json.loads(value.stdout):
        for address in link.get("addr_info", []):
            if address.get("family") not in ("inet", "inet6"):
                continue
            local = ipaddress.ip_address(address["local"])
            prefix = int(address["prefixlen"])
            network = ipaddress.ip_network(str(local) + "/" + str(prefix), strict=False)
            if local.version == 4:
                require(not network.overlaps(GUEST_NET), "Host interface overlaps the dedicated guest IPv4 subnet")
            else:
                require(not network.overlaps(ipaddress.ip_network("fd00::/64")), "Host interface overlaps slirp's dedicated IPv6 subnet")
            result.append({"ifindex": int(link["ifindex"]), "address": str(local), "prefixlen": prefix, "family": local.version})
    require(result, "No host address snapshot available")
    return sorted(result, key=lambda item: (item["ifindex"], item["family"], item["address"], item["prefixlen"]))


def wireless_status_only(data, sender_pid, interface_ids):
    """WEXT status notifications carry no address or link-state mutation."""
    if sender_pid != 0 or not data:
        return False
    offset = 0
    while offset < len(data):
        if len(data) - offset < 32:
            return False
        length, kind, flags, sequence, sender = struct.unpack_from("=IHHII", data, offset)
        padded = (length + 3) & ~3
        if (length < 32 or padded > len(data) - offset or kind != 16 or
                flags != 0 or sequence != 0 or sender != 0):
            return False
        _family, _pad, _hardware, index, _link_flags, change = struct.unpack_from("=BBHiII", data, offset + 16)
        if index not in interface_ids or change != 0:
            return False
        position, end = offset + 32, offset + length
        attributes = set()
        while position < end:
            if end - position < 4:
                return False
            size, tag = struct.unpack_from("=HH", data, position)
            if size < 4 or position + size > end or tag not in (3, 11) or tag in attributes:
                return False
            value = data[position + 4:position + size]
            if tag == 3 and not (2 <= len(value) <= 16 and value[-1:] == b"\0" and value.count(b"\0") == 1):
                return False
            if tag == 11 and len(value) < 4:
                return False
            attributes.add(tag)
            position += (size + 3) & ~3
        if position != end or attributes != {3, 11}:
            return False
        offset += padded
    return offset == len(data)


def ipv6_lifetime_refresh_only(data, sender_pid, known_addresses):
    """Accept only kernel renewals of IPv6 destinations already denied at startup."""
    if sender_pid != 0 or not data:
        return False
    offset = 0
    while offset < len(data):
        if len(data) - offset < 24:
            return False
        length, kind, flags, sequence, sender = struct.unpack_from("=IHHII", data, offset)
        padded = (length + 3) & ~3
        if (length < 24 or padded > len(data) - offset or kind != 20 or
                flags != 0 or sequence != 0 or sender != 0):
            return False
        family, prefix, address_flags, scope, index = struct.unpack_from("=BBBBI", data, offset + 16)
        if family != socket.AF_INET6 or address_flags != 0 or scope != 0:
            return False
        position, end = offset + 24, offset + length
        attributes = {}
        while position < end:
            if end - position < 4:
                return False
            size, tag = struct.unpack_from("=HH", data, position)
            if tag not in (1, 6, 8) or tag in attributes or size != {1: 20, 6: 20, 8: 8}[tag] or position + size > end:
                return False
            attributes[tag] = data[position + 4:position + size]
            position += (size + 3) & ~3
        if position != end or set(attributes) != {1, 6, 8}:
            return False
        preferred, valid = struct.unpack_from("=II", attributes[6])
        full_flags = struct.unpack("=I", attributes[8])[0]
        # IFA_F_NOPREFIXROUTE is high-bit metadata, not a new destination.
        if valid == 0 or preferred > valid or full_flags not in (0, 0x200):
            return False
        if (index, prefix, attributes[1]) not in known_addresses:
            return False
        offset += padded
    return offset == len(data)


def drain_host_network_events(watcher, interface_ids, known_ipv6):
    wireless = renewals = 0
    for _ in range(64):
        try:
            data, _ancillary, flags, peer = watcher.recvmsg(65536, 0, socket.MSG_DONTWAIT)
        except BlockingIOError:
            return wireless, renewals
        complete = not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
        if complete and peer == (0, 1) and wireless_status_only(data, peer[0], interface_ids):
            wireless += 1
        elif complete and peer == (0, 0x100) and ipv6_lifetime_refresh_only(data, peer[0], known_ipv6):
            renewals += 1
        else:
            raise Refusal("Host network link/address event; forwarding stopped rather than accepting a stale deny snapshot")
    raise Refusal("Host network notification queue exceeded the bounded drain")


def network_policy(addresses):
    # Loopback output stays in the guest, and is needed by ordinary Chromium
    # IPC. All packets forwarded through slirp to ANY host interface address
    # are denied. DNS redirect is the sole gateway-service exception: port 53.
    lines = ["table inet tier0_media {"]
    for version, nft_type in ((4, "ipv4_addr"), (6, "ipv6_addr")):
        values = sorted({item["address"] for item in addresses if item["family"] == version})
        require(values, "Both host IPv4/IPv6 address snapshots (including loopback) are required")
        lines.append(" set host" + str(version) + " { type " + nft_type + "; elements = { " + ", ".join(values) + " }; }")
    lines += [
        " chain output { type filter hook output priority -300; policy accept;",
        '  oifname "lo" accept',
        "  ip daddr " + GUEST_DNS + " udp dport 53 accept",
        "  ip daddr " + GUEST_DNS + " tcp dport 53 accept",
        "  ip daddr " + str(GUEST_NET) + " drop",
        "  ip6 daddr fd00::/64 drop",
        "  ip daddr @host4 drop",
        "  ip6 daddr @host6 drop",
        " }",
        "}",
    ]
    return ("\n".join(lines) + "\n").encode()


def setup_network(plan, event, root, deadline, addresses):
    pid = event.get("pid")
    require(type(pid) is int and type(event.get("start_ticks")) is int, "Invalid namespace startup identity")
    identity = proc_info(pid)
    require(identity and identity["start_ticks"] == event["start_ticks"] and any(item["pid"] == pid for item in descendants(os.getpid())), "Namespace startup process is not an owned descendant")
    user_ns = namespace(pid, "user")
    net_ns = namespace(pid, "net")
    require(user_ns != namespace(os.getpid(), "user") and net_ns != namespace(os.getpid(), "net"), "Refusing host namespace network setup")
    require(event.get("user_namespace") == user_ns and event.get("network_namespace") == net_ns, "Namespace event identity mismatch")
    payload_user_fd = os.open(f"/proc/{pid}/ns/user", os.O_RDONLY | os.O_CLOEXEC)
    net_fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
    helper_fd = regular_fd(Path(plan["network_helper"]), executable=True, owned=False)
    ready_read, ready_write = os.pipe2(os.O_CLOEXEC)
    exit_read, exit_write = os.pipe2(os.O_CLOEXEC)
    helper = None
    user_fd = None
    try:
        require(proc_info(pid) == identity and os.readlink(f"/proc/self/fd/{net_fd}") == net_ns and os.readlink(f"/proc/self/fd/{payload_user_fd}") == user_ns, "Namespace changed during setup pinning")
        # bwrap can enter a second payload userns after creating its netns.
        # Only the netns's actual owning userns grants network-admin authority.
        user_fd = fcntl.ioctl(net_fd, 0xB701)  # NS_GET_USERNS: _IO(0xb7, 1).
        os.set_inheritable(user_fd, False)
        network_owner_ns = os.readlink(f"/proc/self/fd/{user_fd}")
        require(network_owner_ns.startswith("user:[") and network_owner_ns != namespace(os.getpid(), "user"), "Refusing network setup in a host-owned user namespace")
        require(digest_fd(helper_fd) == NETWORK_HELPER_HASH, "Network helper changed since validation")
        # In slirp 1.2.1 path mode, the sandbox parent ignores --userns-path.
        # Enter only the pinned owning userns; slirp's child still enters net_fd.
        argv = [
            "/usr/bin/nsenter", f"--user=/proc/self/fd/{user_fd}",
            "--preserve-credentials", "--keep-caps", "--",
            f"/proc/self/fd/{helper_fd}", "--configure", "--mtu=1500",
            "--enable-ipv6", "--cidr=" + str(GUEST_NET),
            "--disable-host-loopback", "--enable-sandbox", "--enable-seccomp",
            "--netns-type=path", f"--ready-fd={ready_write}",
            f"--exit-fd={exit_read}", f"/proc/self/fd/{net_fd}", "tap0",
        ]
        with open(root / "logs/slirp.log", "xb", buffering=0) as log:
            helper = subprocess.Popen(argv, env=BASE_ENV, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, pass_fds=(helper_fd, user_fd, net_fd, ready_write, exit_read))
        os.close(ready_write)
        ready_write = None
        selector = selectors.DefaultSelector()
        selector.register(ready_read, selectors.EVENT_READ)
        timeout = min(8.0, deadline - now())
        require(timeout > 0 and selector.select(timeout) and os.read(ready_read, 1) == b"1" and helper.poll() is None, "slirp4netns did not become ready")
        selector.close()
        policy = network_policy(addresses)
        exclusive(root / "network-policy.nft", policy)
        prefix = ["/usr/bin/nsenter", f"--user=/proc/self/fd/{user_fd}", f"--net=/proc/self/fd/{net_fd}", "--preserve-credentials", "--keep-caps", "--", "/sbin/nft"]
        subprocess.run([*prefix, "-f", "-"], input=policy, env=BASE_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, pass_fds=(user_fd, net_fd), timeout=3, check=True)
        installed = subprocess.run([*prefix, "-j", "list", "table", "inet", "tier0_media"], env=BASE_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, pass_fds=(user_fd, net_fd), timeout=3, check=True)
        require(json.loads(installed.stdout).get("nftables"), "Guest network policy is not observable")
        exclusive(root / "network-policy.json", installed.stdout)
        require(host_addresses() == addresses and helper.poll() is None, "Host addresses/helper changed during network setup")
        receipt = {"helper": str(NETWORK_HELPER), "helper_sha256": NETWORK_HELPER_HASH, "helper_pid": helper.pid, "namespace_pid": pid, "namespace_start_ticks": identity["start_ticks"], "user_namespace": user_ns, "network_owner_user_namespace": network_owner_ns, "network_namespace": net_ns, "host_addresses": addresses, "guest_cidr": str(GUEST_NET), "dns_redirect": GUEST_DNS + ":53 only", "host_loopback_disabled": True, "api_host_forwarding": False, "policy_sha256": hashlib.sha256(policy).hexdigest(), "installed_policy_sha256": hashlib.sha256(installed.stdout).hexdigest()}
        exclusive(root / "network-receipt.json", encoded(receipt))
        return helper, exit_write, receipt
    except BaseException:
        os.close(exit_write)
        raise
    finally:
        for fd in (payload_user_fd, user_fd, net_fd, helper_fd, ready_read, ready_write, exit_read):
            if fd is not None:
                os.close(fd)


def run_outer(plan, mode, control_stdin):
    install_signals()
    prctl(36, 1)
    root = Path(plan["run_root"])
    deadline = now() + plan["seconds"]
    result = {"schema": 1, "run": RUN, "identity": IDENTITY, "mode": mode, "success": False, "launcher_sha256": plan["sha256"]["launcher"], "sha256": plan["sha256"], "started_monotonic": now(), "deadline_monotonic": deadline}
    for name in ("config", "state", "logs"):
        (root / name).mkdir(mode=0o700)
    exclusive(root / "requested-plan.json", encoded({key: value for key, value in plan.items() if not key.startswith("_")}))
    exclusive(root / "resolv.conf", ("nameserver " + GUEST_DNS + "\noptions timeout:2 attempts:2\n").encode())
    event_fd = os.open(root / "launch-events.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    opened = []
    proxy = lifeline = runtime = process = network = video = None
    network_exit = None
    watcher = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, socket.NETLINK_ROUTE)
    try:
        if mode == "run":
            prepare_profile_gate()
        # Subscribe before freezing the deny set. Status/lifetime notifications
        # may not introduce an address; topology changes never refresh policy silently.
        watcher.bind((0, 0x111))  # LINK | IPV4_IFADDR | IPV6_IFADDR
        addresses = host_addresses()
        interface_ids = frozenset(item["ifindex"] for item in addresses)
        known_ipv6 = frozenset((item["ifindex"], item["prefixlen"], ipaddress.IPv6Address(item["address"]).packed)
                              for item in addresses if item["family"] == 6)
        result["ignored_wireless_status_notifications"] = 0
        result["ignored_ipv6_lifetime_refresh_notifications"] = 0

        def check_host_network():
            nonlocal network_exit
            try:
                counts = drain_host_network_events(watcher, interface_ids, known_ipv6)
            except BaseException:
                if network_exit is not None:
                    os.close(network_exit)
                    network_exit = None
                raise
            for kind, ignored in (("wireless_status", counts[0]), ("ipv6_lifetime_refresh", counts[1])):
                if ignored:
                    result["ignored_" + kind + "_notifications"] += ignored
                    row = encoded({"event": kind + "_ignored", "run": RUN, "identity": IDENTITY,
                                   "monotonic": now(), "notifications": ignored})
                    os.write(event_fd, row)
                    os.write(1, row)

        import importlib.util
        spec = importlib.util.spec_from_file_location("tier0_video", Path(__file__).with_name("video.py"))
        video_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(video_module)
        video = video_module.start(plan, root, deadline, verify_video, proc_info)
        result["video"] = video.receipt
        plan["_outer"] = {"process": os.getpid(), **{name: namespace(os.getpid(), name) for name in ("mnt", "user", "pid", "net")}}
        plan["_outside_fd"] = event_fd
        plan["_abstract"] = "tier0-media-" + str(os.getpid()) + "-" + os.urandom(12).hex()
        proxy, lifeline, runtime = proxy_start(root, deadline)
        inner_plan = dict(plan, graph_script=str(NS / "code/graph.py"), verifier_exe=str(NS / "code/verifier"), native_owner_exe=str(NS / "code/native-owner"), fixture=str(NS / "fixture.wav"))
        internal_fd = create_memfd(inner_plan)
        opened.append(internal_fd)
        plan["_inside_fd"] = internal_fd
        visible_fd = create_memfd(inner_plan)
        opened.append(visible_fd)
        argv = build_command(plan, mode, deadline, runtime / "bus", visible_fd, opened)
        exclusive(root / "launch-argv.json", encoded({"argv": argv, "environment": BASE_ENV, "note": "FD numbers are receipt-only; repeat via launcher, not by replaying argv"}))
        with open(root / "logs/bwrap.log", "xb", buffering=0) as stderr:
            process = subprocess.Popen(argv, env=BASE_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, close_fds=True, pass_fds=tuple(opened))
        for fd in opened:
            os.close(fd)
        opened.clear()
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ, "output")
        selector.register(watcher, selectors.EVENT_READ, "host_network")
        if control_stdin:
            selector.register(sys.stdin.buffer, selectors.EVENT_READ, "control")
        buffers = {"output": bytearray(), "control": bytearray()}
        output_eof = False
        while now() < deadline + 5 and not STOP:
            require(proxy.poll() is None, "Filtered desktop bus exited")
            video.check()
            require(network is None or network.poll() is None, "Private network helper exited")
            for key, _mask in selector.select(timeout=0.2):
                kind = key.data
                if kind == "host_network":
                    check_host_network()
                    continue
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    require(kind != "control", "Parent control channel closed")
                    output_eof = True
                    continue
                if kind == "output":
                    os.write(event_fd, chunk)
                    os.write(1, chunk)
                buffer = buffers[kind]
                buffer.extend(chunk)
                require(len(buffer) <= MAX_JSON, "Oversized launch protocol line")
                while b"\n" in buffer:
                    line, _, remainder = buffer.partition(b"\n")
                    buffer[:] = remainder
                    value = json.loads(line)
                    require(isinstance(value, dict), "Protocol must be JSON objects")
                    if kind == "output" and value.get("event") == "network_wait":
                        require(network is None, "Duplicate network startup event")
                        network, network_exit, receipt = setup_network(plan, value, root, deadline, addresses)
                        check_host_network()
                        process.stdin.write(encoded({"command": "network_ready", "pid": value["pid"], "start_ticks": value["start_ticks"], "receipt": receipt}))
                        process.stdin.flush()
                        result["network"] = receipt
                    elif kind == "control":
                        require(network is not None and value.get("command") in ("stop", "record"), "Parent control requires completed network setup and stop/record command")
                        process.stdin.write(encoded(value))
                        process.stdin.flush()
            if process.poll() is not None and output_eof:
                break
        require(not STOP, "Outer supervisor interrupted")
        require(process.poll() is not None, "Independent outer deadline expired")
        result["bwrap_exit"] = process.returncode
        require(process.returncode == 0, "Contained supervisor failed; inspect retained receipts/logs")
        inside = read_json(root / "state/launcher-inside-receipt.json")
        require(inside.get("success") is True, "Inside receipt is not successful")
        result["inside_receipt_sha256"] = digest(root / "state/launcher-inside-receipt.json")
        result["boundary"] = inside["boundary"]
        result["success"] = True
    except BaseException as exc:
        result["error"] = str(exc)
        emit("error", scope="outer", error=str(exc))
    finally:
        if process is not None and process.poll() is None:
            try:
                process.stdin.write(encoded({"command": "stop"}))
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        if network_exit is not None:
            os.close(network_exit)
        if lifeline is not None:
            lifeline.close()
        watcher.close()
        if video is not None:
            try:
                video.close()
            except (OSError, subprocess.SubprocessError, RuntimeError) as error:
                result["success"] = False
                result["video_cleanup_error"] = str(error)
        for fd in opened:
            os.close(fd)
        survivors = clean_descendants()
        if survivors:
            result["success"] = False
            result["cleanup_survivors"] = survivors
        if runtime is not None:
            socket_path = runtime / "bus"
            if socket_path.exists():
                socket_path.unlink()
            runtime.rmdir()
        result["closed_monotonic"] = now()
        os.fsync(event_fd)
        os.close(event_fd)
        exclusive(root / "launch-receipt.json", encoded(result))
        emit("closed", success=result["success"], receipt=str(root / "launch-receipt.json"), receipt_sha256=digest(root / "launch-receipt.json"))
    return 0 if result["success"] else 1


def finite_guard(plan, mode, control_stdin):
    # Independent ancestor/subreaper remains outside all app namespaces. The
    # controller is in its own session: loss of the calling process group does
    # not kill both supervisors before PDEATHSIG can drive owned cleanup.
    install_signals()
    prctl(36, 1)
    parent = os.getpid()
    child = os.fork()
    if child == 0:
        try:
            os.setsid()
            prctl(1, signal.SIGTERM)
            require(os.getppid() == parent, "Finite lifetime owner disappeared")
            code = run_outer(plan, mode, control_stdin)
        except BaseException as exc:
            emit("error", scope="controller", error=str(exc))
            code = 1
        os._exit(code)
    deadline = now() + plan["seconds"] + 12
    exitcode = None
    while not STOP and now() < deadline:
        waited, status = os.waitpid(child, os.WNOHANG)
        if waited:
            exitcode = os.waitstatus_to_exitcode(status)
            break
        time.sleep(0.1)
    survivors = clean_descendants()
    success = exitcode == 0 and not STOP and not survivors
    receipt = {"run": RUN, "identity": IDENTITY, "success": success, "controller_pid": child, "controller_exit": exitcode, "interrupted": STOP, "deadline_monotonic": deadline, "closed_monotonic": now(), "cleanup_survivors": survivors}
    path = Path(plan["run_root"]) / "guardian-receipt.json"
    exclusive(path, encoded(receipt))
    emit("guardian_closed", success=success, receipt=str(path), receipt_sha256=digest(path))
    return 0 if success else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--mode", required=True, choices=("validate", "probe", "run"))
    parser.add_argument("--control-stdin", action="store_true")
    parser.add_argument("--inside", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--deadline-monotonic", type=float, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    os.umask(0o077)
    if arguments.inside is not None:
        require(arguments.mode in ("probe", "run") and arguments.plan is None and arguments.deadline_monotonic is not None, "Invalid internal invocation")
        return inner(arguments.inside, arguments.mode, arguments.deadline_monotonic)
    require(arguments.plan is not None and arguments.deadline_monotonic is None, "An absolute plan path is required")
    require(arguments.mode != "run" or arguments.control_stdin, "run requires --control-stdin for parent-coordinated recording; no automatic capture is authorized")
    plan = validate(arguments.plan, arguments.mode)
    if arguments.mode == "validate":
        emit("validated_static_only", plan_sha256=digest(arguments.plan), launcher_sha256=plan["sha256"]["launcher"], run_root=plan["run_root"], no_runtime_readiness_claim=True)
        return 0
    return finite_guard(plan, arguments.mode, arguments.control_stdin)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException as exception:
        if isinstance(exception, SystemExit):
            raise
        emit("refused", error=str(exception))
        sys.exit(1)
