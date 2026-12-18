#!/usr/bin/env python3
"""Tier-0 synthetic-only Linux media preparation, proof and finite launch CLI.

Private configuration (0600 JSON) has exactly the keys printed by config-schema.
No paths, UID, original-image hashes or loopback device are selected by default.
prepare makes a new 12-second mono WAV and labeled 640x360/15fps MP4. It never
opens a camera or audio server. renderer/probe/run create only owned finite
processes. Persistent normal WeLink requires fresh exact private-graph approval;
run observes the actual unchanged app and gates recording on its real UI/roles.
Only non-persistent configurations use the separate empty-profile renderer proof.
stdin controls are {"command":"record","seconds":5} and {"command":"stop"}.
EOF fails closed; stopping without a complete capture is not media-run success.
Each plan is single-use, with its own video writer and boot/source-bound evidence.
"""
import argparse
import re
import array
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import wave

SOURCE = Path(__file__).resolve().parent


def module(name):
    specification = importlib.util.spec_from_file_location("tier0_" + name, SOURCE / (name + ".py"))
    value = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(value)
    return value


policy = module("policy")


def dependencies(args):
    result = {"build": {"cc": shutil.which(args.cc), "pkg_config": shutil.which(args.pkg_config)},
              "required_development_package": "libpipewire-0.3 (PipeWire and SPA headers + library)",
              "runtime": {name: shutil.which(name) for name in ("python3", "bwrap", "pipewire", "pw-dump", "ffmpeg",
                          "unshare", "nsenter", "ip", "nft", "timeout", "xdg-dbus-proxy", "slirp4netns")},
              "kernel": ["x86_64 Linux", "unprivileged user/mount/net/IPC namespaces", "Landlock ABI >= 6",
                         "seccomp", "pidfds", "already provisioned exclusive_caps v4l2loopback endpoint"],
              "ffmpeg_filters": ["testsrc2", "drawtext"], "automatic_installation": False,
              "device_provisioning": False, "offline_build": True}
    print(json.dumps(result, sort_keys=True))


def build(args):
    out = args.out
    policy.require(out.is_absolute() and out.parent.resolve(strict=True) == out.parent, "Build output parent must be canonical")
    out.mkdir(mode=0o700)
    compiler = Path(shutil.which(args.cc) or args.cc).resolve(strict=True)
    pkg = Path(shutil.which(args.pkg_config) or args.pkg_config).resolve(strict=True)
    env = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
    if args.sysroot:
        policy.require(args.pkg_config_libdir, "A sysroot requires explicit --pkg-config-libdir; no host package fallback")
        sysroot = args.sysroot.resolve(strict=True)
        env["PKG_CONFIG_SYSROOT_DIR"] = str(sysroot)
        env["PKG_CONFIG_LIBDIR"] = args.pkg_config_libdir
        # This is a sparse dependency overlay, not a complete libc/toolchain sysroot.
        for directory in args.pkg_config_libdir.split(os.pathsep):
            policy.require(Path(directory).is_absolute() and Path(directory).resolve().is_relative_to(sysroot), "Package search path escaped dependency overlay")
    else:
        policy.require(not args.pkg_config_libdir, "--pkg-config-libdir requires --sysroot")
    def command(argv):
        return subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, check=True, timeout=120).stdout.strip()
    flags = shlex.split(command([str(pkg), "--cflags", "--libs", "libpipewire-0.3"]))
    version = command([str(pkg), "--modversion", "libpipewire-0.3"])
    commands = []
    sources = {name: policy.digest(SOURCE / name) for name in ("native_owner.c", "exact_rx_verifier.c", "exact_rx_cases.c")}
    for source, binary in (("native_owner.c", "native-owner"), ("exact_rx_verifier.c", "exact-rx-verifier"),
                           ("exact_rx_cases.c", "exact-rx-cases")):
        argv = [str(compiler), "-std=c11", "-O2", "-Wall", "-Wextra"]
        if source == "exact_rx_cases.c":
            argv.append('-DVERIFIER_SOURCE_FILE="' + str(SOURCE / "exact_rx_verifier.c") + '"')
        argv += [str(SOURCE / source), "-o", str(out / binary), *flags, "-lm"]
        command(argv)
        commands.append(argv)
    policy.require(sources == {name: policy.digest(SOURCE / name) for name in sources}, "Native sources changed during build")
    receipt = {"schema": "tier0-media-build/v1", "sources": sources,
               "binaries": {name: policy.digest(out / name) for name in ("native-owner", "exact-rx-verifier", "exact-rx-cases")},
               "compiler": str(compiler), "compiler_sha256": policy.digest(compiler),
               "compiler_version": command([str(compiler), "--version"]), "pipewire_version": version,
               "commands": commands, "sysroot": str(args.sysroot) if args.sysroot else None,
               "tests_run": False, "network_used": False}
    policy.exclusive(out / "build.json", receipt)
    print(json.dumps({"build_dir": str(out), "build_sha256": policy.object_hash(receipt), "tests_run": False}, sort_keys=True))


def apm_runtime(args):
    value = module("apm").snapshot(args.package_root, args.tools_root, os.getuid(), policy)
    policy.exclusive(args.out, value)
    print(json.dumps({"runtime": str(args.out), "sha256": policy.object_hash(value), "package": value["package"],
                      "build": value["build"], "pipewire_version": value["pipewire_version"],
                      "runtime_started": False, "peer_acceptance": False}, sort_keys=True))


def persistent_runtime(args):
    account = policy.pwd.getpwuid(os.getuid())
    config = {"home": str(args.home), "image": str(args.image), "profile": str(args.profile),
              "uid": os.getuid(), "user": account.pw_name}
    policy.require(config["uid"] > 0, "Use the real desktop UID, not root")
    value = policy.persistent_snapshot(config)
    policy.exclusive(args.out, value)
    print(json.dumps({"persistent": str(args.out), "build": value["build"], "sha256": policy.object_hash(value),
                      "account_data_read": False, "runtime_started": False}, sort_keys=True))


def config_schema():
    return {"schema": policy.SCHEMA, "required": sorted(policy.CONFIG_FIELDS),
            "apm_schema": policy.APM_SCHEMA, "apm_required": sorted(policy.CONFIG_FIELDS | {"apm"}),
            "persistent_schema": policy.PERSISTENT_SCHEMA, "persistent_required": sorted(policy.CONFIG_FIELDS | {"persistent"}),
            "persistent": "Embed persistent-runtime metadata for the normal WeLink installation and original profile; real HOME is bound in place. Probe-only approval precedes actual app renderer verification, never a fixture window",
            "apm": "Embed the exact apm-runtime descriptor; only genuine installed layers and isolated APM image/profile are accepted",
            "paths": sorted(policy.PATH_FIELDS), "pins": {**policy.PIN_PATHS, "network_helper": "configured absolute slirp4netns",
                "ffmpeg": "configured absolute FFmpeg"}, "rules": {
                "uid": "explicit non-root desktop UID", "hostname": "exact current hostname", "user": "desktop account name",
                "run_id": "fresh parent-assigned run identifier (ASCII letters/digits/._-)",
                "private_config": "canonical absolute path, current UID owner, mode 0600",
                "artifact_parent": "existing canonical mode-0700 private directory below home, disjoint from image/profile",
                "profile": "original existing mode-0700 account profile; metadata only before account run",
                "image": "original unchanged installed image; launch-welink resolves to resources/app/native/launch-welink",
                "display": "explicit local X11 :N; existing Xauthority file and user session bus",
                "video_device": "explicit /dev/videoN; verified sysfs virtual loopback, exact label, exclusive_caps",
                "video_label": "exact preprovisioned loopback card label, never a physical camera",
                "guest_cidr": "explicit private IPv4 /24 without host-interface overlap",
                "build_dir": "canonical directory produced by build; stage to runtime UID without modifying its contents",
                "pins": "lowercase SHA256 of every reviewed original entry/supervisor/electron/package/main and helper",
                "ffmpeg": "canonical executable supporting lavfi testsrc2 + drawtext and v4l2 output"},
            "physical_or_shared_fallback": False, "automatic_permission_decisions": False}


def _write_fixtures(config, nonce, root):
    samples = array.array("h")
    seed = int(hashlib.sha256((config["run_id"] + nonce).encode()).hexdigest()[:8], 16)
    # Original 12 s / 48000 Hz / mono PCM16 contract; session-coded gated tones.
    for index in range(576000):
        block, within = divmod(index, 12000)
        frequency = (523.25, 659.25, 783.99, 1046.5)[(block + seed) % 4]
        amplitude = 5000 + ((seed >> (block % 24)) & 7) * 700
        envelope = min(1.0, within / 240, (11999 - within) / 240) if within < 10560 else 0
        samples.append(round(amplitude * envelope * math.sin(2 * math.pi * frequency * index / 48000)))
    if sys.byteorder != "little":
        samples.byteswap()
    audio = root / "fixture.wav"
    with audio.open("xb") as stream:
        with wave.open(stream, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wav.writeframes(samples.tobytes())
    video = root / "fixture.mp4"
    title = "LINUX TX " + config["run_id"] + " " + nonce[:12]
    filters = "drawtext=text='" + title + "':fontsize=16:fontcolor=white:box=1:boxcolor=black:x=10:y=10,"
    filters += "drawtext=text='SYNTHETIC ONLY - NOT PEER EVIDENCE':fontsize=16:fontcolor=white:box=1:boxcolor=black:x=10:y=40,"
    filters += "drawtext=text='frame %{n}':fontsize=18:fontcolor=yellow:x=10:y=70"
    argv = [config["ffmpeg"], "-nostdin", "-hide_banner", "-loglevel", "error", "-n", "-f", "lavfi", "-i",
            "testsrc2=size=640x360:rate=15:duration=12", "-vf", filters, "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-r", "15", "-t", "12", str(video)]
    subprocess.run(argv, env={"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": config["home"]}, stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90, check=True)
    files = {kind: {"path": str(path), "sha256": policy.digest(path)} for kind, path in (("audio", audio), ("video", video))}
    return files, argv


def fixtures(args):
    policy.require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.run_id), "Invalid run identity")
    policy.require(args.out.is_absolute() and args.out.parent.resolve(strict=True) == args.out.parent,
                   "Fixture output must have an absolute canonical parent")
    policy.require(args.ffmpeg.is_absolute() and args.ffmpeg.is_file() and os.access(args.ffmpeg, os.X_OK)
                   and not args.ffmpeg.stat().st_mode & 0o6000, "An explicit unprivileged FFmpeg executable is required")
    tool_hash = policy.digest(args.ffmpeg)
    args.out.mkdir(mode=0o700)
    nonce = secrets.token_hex(16)
    files, argv = _write_fixtures({"run_id": args.run_id, "ffmpeg": str(args.ffmpeg), "home": str(args.out)}, nonce, args.out)
    receipt = {"schema": "tier0-media-fixtures/v1", "run_id": args.run_id, "fixture_nonce": nonce,
               "fixtures": files, "ffmpeg_sha256": tool_hash, "video_argv": argv,
               "physical_capture_performed": False, "runtime_readiness": False, "peer_acceptance": False}
    destination = args.out / "fixtures.json"
    policy.exclusive(destination, receipt)
    print(json.dumps({"receipt": str(destination), **receipt}, sort_keys=True))


def prepare(args):
    config = policy.validate_config(policy.load_json(args.config, private=True))
    sources, native = policy.verify_inputs(config)
    policy.require(180 <= args.expires_seconds <= 7200, "Preparation validity must be 180..7200 seconds")
    policy.require(args.out.parent == Path(config["artifact_parent"]), "Session output must be a direct private artifact child")
    nonce = secrets.token_hex(16)
    identity = {"run_id": config["run_id"], "boot_id": policy.boot_id(), "config_sha256": policy.object_hash(config),
                "source_sha256": policy.object_hash(sources), "build_sha256": policy.object_hash(native),
                "image_sha256": policy.image_digest(config), "session_id": nonce}
    root = Path(tempfile.mkdtemp(prefix="synthetic-", dir=config["artifact_parent"]))
    fixtures, argv = _write_fixtures(config, nonce, root)
    identity["source_sha256"] = policy.object_hash({"files": sources, "fixtures": fixtures})
    session = {"schema": "tier0-media-session/v1", "config": config, "identity": identity,
               "expires_monotonic": time.monotonic() + args.expires_seconds, "fixtures": fixtures}
    policy.exclusive(root / "preparation.json", {"identity": identity, "fixtures": fixtures, "video_argv": argv,
                     "physical_capture_performed": False, "runtime_readiness": False, "peer_acceptance": False})
    policy.exclusive(args.out, session)
    print(json.dumps({"session": str(args.out), "identity": identity, "fixtures": fixtures, "runtime_readiness": False}, sort_keys=True))


def plan(args):
    session = policy.load_session(args.session)
    config = session["config"]
    policy.require(not policy.is_persistent(config) or args.mode != "renderer",
                   "Persistent WeLink never launches the empty renderer fixture; run observes the actual application")
    policy.require(args.out.parent == Path(config["artifact_parent"]), "Plan must be a direct private artifact child")
    seconds = args.seconds if args.seconds is not None else (180 if args.mode == "run" else 60)
    policy.require(60 <= seconds <= 1800 and 1 <= args.capture_seconds <= 30 and seconds >= args.capture_seconds + 45,
                   "Invalid finite preparation/launch budget")
    policy.require(time.monotonic() + seconds + 12 < session["expires_monotonic"], "Session validity is too short for this plan")
    inputs = {"launcher": SOURCE / "launcher.py", "graph_script": SOURCE / "graph.py",
              "native_owner_exe": Path(config["build_dir"]) / "native-owner",
              "verifier_exe": Path(config["build_dir"]) / "exact-rx-verifier",
              "network_helper": Path(config["network_helper"]),
              "fixture": Path(session["fixtures"]["audio"]["path"]), "video_fixture": Path(session["fixtures"]["video"]["path"])}
    hashes = {key: policy.digest(path) for key, path in inputs.items()}
    hashes["verifier_source"] = policy.digest(SOURCE / "exact_rx_verifier.c")
    root = Path(tempfile.mkdtemp(prefix="contained-" + args.mode + "-", dir=config["artifact_parent"]))
    value = {"schema": "tier0-media-plan/v1", "mode": args.mode, "session": str(args.session), "config": config,
             "identity": session["identity"], "expires_monotonic": session["expires_monotonic"], "run": config["run_id"],
             "run_root": str(root), "app_entry": str(Path(config["image"]) / "launch-welink"), "profile": config["profile"],
             "seconds": seconds, "capture_seconds": args.capture_seconds, "sha256": hashes,
             **{key: str(path) for key, path in inputs.items() if key != "launcher"}}
    if args.mode == "run":
        policy.require(args.approval is not None and args.cold_launch_ack == config["run_id"], "run requires approval + cold-launch acknowledgement")
        value.update(sandbox_approval=str(args.approval), cold_launch_ack=args.cold_launch_ack)
        launcher = module("launcher")
        launcher.configure(value)
        launcher.approval_for(value, hashes["launcher"])
    else:
        policy.require(args.approval is None and args.cold_launch_ack is None, "No app approvals in synthetic proof mode")
    policy.exclusive(args.out, value)
    command = [sys.executable, "-I", "-B", str(SOURCE / "cli.py")]
    print(json.dumps({"plan": str(args.out), "run_root": str(root), "identity": value["identity"],
          "validate_argv": [*command, "validate", "--plan", str(args.out), "--offline"],
          "launch_argv": [*command, args.mode, "--plan", str(args.out)] + (["--control-stdin"] if args.mode == "run" else []),
          "runtime_started": False}, sort_keys=True))


def capture_path(root, capture):
    inside = Path(capture["path"])
    policy.require(inside.parent.parent == Path("/run/tier0-media/state") and inside.parent.name.startswith("rx-verifier-")
                   and inside.name == "capture.wav", "Capture path is outside exact verifier output")
    return root / "state" / inside.parent.name / "capture.wav"


def exact_match(root, session):
    capture = policy.load_json(root / "state/graph-capture.json")
    policy.require(capture.get("exit_verified") is True and capture.get("identity") == session["identity"], "Incomplete exact monitor capture")
    path = capture_path(root, capture)
    policy.require(policy.digest(path) == capture["sha256"], "Monitor capture bytes changed")
    with wave.open(str(path), "rb") as wav:
        policy.require((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (2, 2, 48000), "Wrong monitor PCM format")
        frames = wav.getnframes()
        data = array.array("h", wav.readframes(frames))
    policy.require(1 <= frames <= 30 * 48000 and len(data) == frames * 2, "Invalid capture duration")
    if sys.byteorder != "little":
        data.byteswap()
    left, right = data[::2], data[1::2]
    policy.require(left == right and any(left), "Probe channels are not identical non-silent synthetic PCM")
    with wave.open(session["fixtures"]["audio"]["path"], "rb") as wav:
        policy.require((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 48000, 576000),
                       "Synthetic source format changed")
        fixture = wav.readframes(576000)
    if sys.byteorder != "little":
        left.byteswap()
    needle = left.tobytes()
    repeated = fixture * (math.ceil(len(needle) / len(fixture)) + 1)
    offset = repeated.find(needle)
    policy.require(offset >= 0 and offset % 2 == 0 and offset < len(fixture), "RX channels do not exactly match the synthetic fixture")
    result = {"identity": session["identity"], "exact_stereo_match": True, "sample_offset": offset // 2,
              "frames": frames, "rate": 48000, "channels": 2, "fixture_sha256": session["fixtures"]["audio"]["sha256"],
              "capture_sha256": capture["sha256"], "peer_acceptance": False}
    policy.exclusive(root / "state/fixture-match.json", result)
    return result


def approve(args):
    session = policy.load_session(args.session)
    policy.require(args.parent_verified == session["identity"]["run_id"], "Explicit parent inspection acknowledgement required")
    policy.require(args.out.parent == Path(session["config"]["artifact_parent"]), "Approval must be a direct private artifact child")
    persistent = policy.is_persistent(session["config"])
    policy.require(args.renderer_root is None if persistent else args.renderer_root is not None,
                   "Persistent approval takes only --probe-root; actual app renderer evidence is mandatory before admission")
    evidence = {}
    roots = [("probe", args.probe_root)] if persistent else [("renderer", args.renderer_root), ("probe", args.probe_root)]
    for label, root in roots:
        policy.require(root.parent == Path(session["config"]["artifact_parent"]), "Proof escaped artifact parent")
        for relative in ("launch-receipt.json", "guardian-receipt.json", "state/launcher-inside-receipt.json"):
            record = policy.load_json(root / relative)
            policy.verify_receipt_identity(record, session["identity"], session["expires_monotonic"])
            evidence[label + "/" + relative] = policy.digest(root / relative)
    paths = [("probe/fixture-match", args.probe_root / "state/fixture-match.json")]
    if not persistent:
        paths += [("renderer/evidence", args.renderer_root / "state/chromium-renderer-evidence.json"),
                  ("renderer/surface", args.renderer_root / "state/chromium-renderer-surface.png")]
    for key, path in paths:
        evidence[key] = policy.digest(path)
    probe = policy.load_json(args.probe_root / "state/launcher-inside-receipt.json")
    launcher = module("launcher")
    value = {"schema": "tier0-media-approval/v2" if persistent else "tier0-media-approval/v1", "identity": session["identity"],
             "expires_monotonic": session["expires_monotonic"], "parent_verified": True, "render_flags": policy.RENDER_FLAGS,
             "graphics_environment": launcher.GRAPHICS_ENV,
             "probe_root": str(args.probe_root), "evidence": evidence,
             "video": probe["boundary"]["video"], "peer_acceptance": False}
    if persistent:
        value["renderer_policy"] = "actual-persistent-application-before-recording"
    else:
        value["renderer_root"] = str(args.renderer_root)
    # Validate the exact same admission predicate before publishing this approval.
    temporary = args.out.with_name(args.out.name + ".candidate-" + secrets.token_hex(6))
    policy.exclusive(temporary, value)
    proof_plan = {"config": session["config"], "identity": session["identity"], "expires_monotonic": session["expires_monotonic"],
                  "sha256": {"fixture": session["fixtures"]["audio"]["sha256"], "verifier_source": policy.digest(SOURCE / "exact_rx_verifier.c")},
                  "sandbox_approval": str(temporary)}
    try:
        launcher.configure(proof_plan)
        launcher.approval_for(proof_plan, policy.digest(SOURCE / "launcher.py"))
        policy.exclusive(args.out, value)
    finally:
        temporary.unlink()
    print(json.dumps({"approval": str(args.out), "identity": value["identity"], "peer_acceptance": False}, sort_keys=True))


def collect(args):
    value = policy.load_json(args.plan, private=True)
    session = policy.load_session(value["session"])
    policy.require(value["identity"] == session["identity"], "Plan/session identity mismatch")
    root = Path(value["run_root"])
    policy.require(root.parent == Path(session["config"]["artifact_parent"]), "Receipt root escaped private artifacts")
    missing = []
    def retained(relative):
        try:
            record = policy.load_json(root / relative)
        except FileNotFoundError:
            missing.append(relative)
            return None
        policy.require(record.get("identity") == value["identity"], "Retained receipt identity mismatch")
        return record
    records = {key: retained(path) for key, path in
               (("launcher", "launch-receipt.json"), ("guardian", "guardian-receipt.json"),
                ("inside", "state/launcher-inside-receipt.json"))}
    graph = None
    if value["mode"] != "renderer":
        graph = {"ready": retained("state/graph-ready.json"), "capture": retained("state/graph-capture.json"),
                 "closed": retained("state/graph-closed.json")}
        if graph["capture"] is not None:
            path = capture_path(root, graph["capture"])
            policy.require(policy.digest(path) == graph["capture"]["sha256"], "Graph capture changed")
            graph["capture"]["host_path"] = str(path)
    fixture_match = retained("state/fixture-match.json") if value["mode"] == "probe" else None
    artifacts = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            artifacts[str(path.relative_to(root))] = {"path": str(path), "sha256": policy.digest(path)}
    success = not missing and all(record.get("success") is True and record.get("cleanup_survivors", []) == []
                                  for record in records.values())
    success = success and (graph is None or graph["closed"].get("ok") is True and graph["capture"].get("exit_verified") is True)
    if value["mode"] == "probe":
        success = success and policy.probe_match_passed(fixture_match, graph["capture"], value["identity"],
                                                        session["fixtures"]["audio"]["sha256"])
    receipt = {"schema": "tier0-media-receipt/v1", "identity": value["identity"], "mode": value["mode"], "success": success,
               "local_synthetic_only": True, "peer_acceptance": False, "plan_sha256": policy.digest(args.plan),
               "run_root": str(root), **records, "graph": graph, "fixture_match": fixture_match,
               "artifacts": artifacts, "missing_artifacts": missing}
    policy.exclusive(args.out, receipt)
    print(json.dumps({"receipt": str(args.out), "success": success, "identity": value["identity"], "peer_acceptance": False}, sort_keys=True))


def execute(args):
    launcher = module("launcher")
    value = launcher.validate(args.plan, "validate" if args.command == "validate" else args.command,
                              offline=getattr(args, "offline", False))
    if args.command == "validate":
        print(json.dumps({"validated": True, "offline": args.offline, "identity": value["identity"],
                          "runtime_readiness": False, "peer_acceptance": False}, sort_keys=True))
        return 0
    if args.command == "renderer":
        return subprocess.call([sys.executable, "-I", "-B", str(SOURCE / "renderer.py"), "--launcher", str(SOURCE / "launcher.py"),
                                "--plan", str(args.plan)])
    policy.require(args.command != "run" or args.control_stdin, "Account launch requires --control-stdin")
    code = launcher.finite_guard(value, args.command, args.command == "run")
    if code == 0 and args.command == "probe":
        exact_match(Path(value["run_root"]), policy.load_session(value["session"]))
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("config-schema", help="Print the required private configuration contract")
    apm = sub.add_parser("apm-runtime", help="Pin installed APM layers and an additive private runtime overlay; never launch")
    apm.add_argument("--package-root", required=True, type=Path)
    apm.add_argument("--tools-root", required=True, type=Path)
    apm.add_argument("--out", required=True, type=Path)
    persistent = sub.add_parser("persistent-runtime", help="Read normal installed WeLink/profile ownership metadata; never create a profile or launch")
    persistent.add_argument("--home", required=True, type=Path)
    persistent.add_argument("--image", required=True, type=Path)
    persistent.add_argument("--profile", required=True, type=Path)
    persistent.add_argument("--out", required=True, type=Path)
    deps = sub.add_parser("dependencies", help="Inspect paths only; never install/download")
    deps.add_argument("--cc", default="cc")
    deps.add_argument("--pkg-config", default="pkg-config")
    native = sub.add_parser("build", help="Compile the actual owner, exact verifier and no-device case binary; do not run them")
    native.add_argument("--out", required=True, type=Path)
    native.add_argument("--cc", default="cc")
    native.add_argument("--pkg-config", default="pkg-config")
    native.add_argument("--sysroot", type=Path)
    native.add_argument("--pkg-config-libdir")
    synthetic = sub.add_parser("fixtures", help="Generate real synthetic WAV/MP4 files offline; not a session or readiness approval")
    synthetic.add_argument("--run-id", required=True)
    synthetic.add_argument("--out", type=Path, required=True)
    synthetic.add_argument("--ffmpeg", type=Path, required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--config", type=Path, required=True)
    prep.add_argument("--out", type=Path, required=True)
    prep.add_argument("--expires-seconds", type=int, default=3600)
    plans = sub.add_parser("plan")
    plans.add_argument("--session", type=Path, required=True)
    plans.add_argument("--mode", choices=("renderer", "probe", "run"), required=True)
    plans.add_argument("--out", type=Path, required=True)
    plans.add_argument("--seconds", type=int)
    plans.add_argument("--capture-seconds", type=int, default=5)
    plans.add_argument("--approval", type=Path)
    plans.add_argument("--cold-launch-ack")
    for name in ("validate", "renderer", "probe", "run"):
        action = sub.add_parser(name)
        action.add_argument("--plan", type=Path, required=True)
        if name == "validate":
            action.add_argument("--offline", action="store_true", help="Validate metadata, bytes and freshness without opening media/services")
        if name == "run":
            action.add_argument("--control-stdin", action="store_true", required=True)
    approval = sub.add_parser("approve")
    approval.add_argument("--session", type=Path, required=True)
    approval.add_argument("--renderer-root", type=Path)
    approval.add_argument("--probe-root", type=Path, required=True)
    approval.add_argument("--out", type=Path, required=True)
    approval.add_argument("--parent-verified", required=True)
    receipt = sub.add_parser("collect")
    receipt.add_argument("--plan", type=Path, required=True)
    receipt.add_argument("--out", type=Path, required=True)
    sub.add_parser("self-test", help="No-hardware fail-closed configuration, evidence and routing cases")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "config-schema":
        print(json.dumps(config_schema(), indent=2, sort_keys=True))
    elif args.command == "self-test":
        return module("self_test").main()
    elif args.command in ("validate", "renderer", "probe", "run"):
        return execute(args)
    elif args.command == "apm-runtime":
        apm_runtime(args)
    elif args.command == "persistent-runtime":
        persistent_runtime(args)
    else:
        globals()[args.command](args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = str(error)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail += ": " + (error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else error.stderr)
        print(json.dumps({"event": "refused", "error": detail, "peer_acceptance": False}), file=sys.stderr)
        raise SystemExit(1)
