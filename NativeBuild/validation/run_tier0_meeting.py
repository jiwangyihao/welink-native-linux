#!/usr/bin/env python3
"""Resumable Tier-0 preparation and real evidence collection; never an auto-Join bot.

Entry points (private JSON config supplies identities, paths, exact devices and hashes):
  init --config CONFIG --ledger NEW_DIR --offline linux --existing-e2e ORIGINAL.json
  commands --config CONFIG --client linux|windows --workspace ABSOLUTE_PRIVATE_DIR
  observe --config CONFIG --client CLIENT --pid ACTUAL_APP_PID --out NEW_OBSERVATION.json
  update --ledger DIR --client CLIENT --observation NEW_OBSERVATION.json
  pending --ledger DIR --client CLIENT --offline --reason REASON --retry-after 900
  request --ledger DIR --client CLIENT --collector cdp --cdp http://127.0.0.1:PORT \
          --target-id EXACT_TARGET [--electron-web-contents-id ID: Linux Electron inspector] --out NEW_REQUEST.json
  request --ledger DIR --client CLIENT --collector windows-native --hwnd HWND --out NEW_REQUEST.json
  collect --request REQUEST.json --out NEW_BUNDLE_DIR
  attach-native-audio --bundle BUNDLE (--lease LEASE | --receiver-receipt RECEIVER.json) --out NEW_BUNDLE_DIR
  sdk-filetime --observation OBSERVATION.json --out NEW_FILETIME.json
  ingest --ledger DIR --bundle COLLECTED_BUNDLE_DIR
  status --ledger DIR

Commands only prints executable argv; it never starts media. `observe` reads OS
metadata and pinned files only. `collect` reads the explicitly bound app target;
Windows native collection uses PrintWindow/UIA, never input/focus or device APIs.
Actual authentication, permission choices, source selection, Join and source
execution remain human/parent-owned. Missing peers are bounded pending work,
not frozen permission gates. All evidence directories and imports are immutable.
"""

import argparse
from contextlib import contextmanager
import datetime
import json
import os
import re
from pathlib import Path, PureWindowsPath
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import urlparse
import uuid
import wave

import verify_tier0_meeting as verify

HERE = Path(__file__).resolve().parent
CONFIG_SCHEMA = "tier0-meeting-config/v1"
REQUEST_SCHEMA = "tier0-meeting-request/v1"


def new_json(path, value):
    path = Path(path)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def absolute_path(value, platform_name):
    if platform_name == "windows":
        from pathlib import PureWindowsPath
        return PureWindowsPath(value).is_absolute()
    return Path(value).is_absolute()


def validate_config(config):
    verify.require(config.get("schema") == CONFIG_SCHEMA, "Unsupported private config schema")
    verify.require(config.get("run_id") and isinstance(config.get("meeting_id"), str) and config["meeting_id"],
                   "Explicit run_id and actual meeting_id required")
    origin = urlparse(config.get("meeting_origin", ""))
    verify.require(origin.scheme == "https" and origin.hostname and origin.path == ""
                   and not origin.query and not origin.fragment and not origin.username,
                   "An explicit actual HTTPS meeting_origin without path/trailing slash is required")
    clients = config.get("clients", {})
    verify.require(set(clients) == {"linux", "windows"}, "Exactly linux and windows endpoint configurations are required")
    verify.require(len({item.get("client_id") for item in clients.values()}) == 2
                   and len({item.get("participant_id") for item in clients.values()}) == 2,
                   "Distinct actual client and participant identities are required")
    for key in ("max_observation_age_seconds", "max_evidence_age_seconds"):
        verify.require(type(config.get(key)) is int and 30 <= config[key] <= 3600, key + " must be bounded (30..3600)")
    for client, spec in clients.items():
        verify.require(spec.get("platform") == client and spec.get("host") and spec.get("client_id")
                       and isinstance(spec.get("participant_id"), str) and spec["participant_id"],
                       "Explicit host/platform/client/participant binding required: " + client)
        policy = "synthetic-only-private" if client == "linux" else "authorized-native-audio-synthetic-video"
        verify.require(spec.get("media_policy") == policy, "No physical/default fallback policy: " + client)
        devices = spec.get("devices", {})
        verify.require(set(devices) == {"audioinput", "audiooutput", "videoinput"}
                       and all(isinstance(value, str) and value and value.lower() not in ("default", "communications")
                               for value in devices.values()), "All three exact non-default app device IDs are required")
        for kind in verify.KINDS:
            source = spec.get("sources", {}).get(kind, {})
            verify.require(source.get("path") and absolute_path(source["path"], client)
                           and isinstance(source.get("sha256"), str) and len(source["sha256"]) == 64,
                           "Pinned actual synthetic source path/hash required: " + client + "/" + kind)
        for category in ("build_files", "source_files"):
            files = spec.get(category)
            verify.require(isinstance(files, dict) and files, "Pinned " + category + " mapping required")
            for role, entry in files.items():
                verify.require(role and entry.get("path") and absolute_path(entry["path"], client)
                               and isinstance(entry.get("sha256"), str) and len(entry["sha256"]) == 64,
                               "Each pinned file requires an absolute path and SHA256")
        verify.require(isinstance(spec.get("tools"), dict) and spec["tools"].get("python"), "Explicit existing Python required")
        if client == "windows":
            backend = spec.get("native_audio_backend")
            verify.require(backend in (None, verify.RECEIVER_BACKEND),
                           "Unknown Windows native audio backend: " + str(backend))
            if backend == verify.RECEIVER_BACKEND:
                verify.require(isinstance(spec.get("receiver_run_id"), str) and spec["receiver_run_id"],
                               "V2 receiver backend requires its exact run string")
                for role in ("receiver_source", "receiver_wrapper", "receiver_invoke"):
                    pin = spec.get("tools", {}).get(role)
                    verify.require(isinstance(pin, dict) and pin.get("path")
                                   and absolute_path(pin["path"], "windows")
                                   and isinstance(pin.get("sha256"), str) and len(pin["sha256"]) == 64,
                                   "V2 receiver backend requires a pinned absolute helper: " + role)
                verify.require(isinstance(spec.get("native_audio_endpoints"), dict)
                               and spec["native_audio_endpoints"].get("capture"),
                               "V2 receiver backend requires its exact authorized endpoint")
    return config


def config_from(path):
    return validate_config(verify.load_json(path))


def pinned_files(files):
    result = {}
    for role, entry in files.items():
        path = Path(entry["path"])
        verify.require(path.is_file() and not path.is_symlink(), "Missing/non-regular pinned file: " + str(path))
        actual = verify.file_hash(path)
        verify.require(actual == entry["sha256"], "Pinned source/build changed: " + role)
        result[role] = {"path": str(path.resolve()), "sha256": actual}
    return result


def ps_json(script):
    executable = shutil.which("powershell.exe")
    verify.require(executable, "Existing Windows PowerShell is unavailable; no alternate backend")
    result = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding="utf-8-sig", errors="strict", timeout=15, check=True)
    return json.loads(result.stdout)


def process_identity(pid):
    verify.require(type(pid) is int and pid > 0, "Explicit positive app PID required")
    if sys.platform == "win32":
        value = ps_json("$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
                        + "$p=Get-Process -Id " + str(pid) + "; "
                        + "[ordered]@{pid=$p.Id;start_id=$p.StartTime.ToUniversalTime().ToString('o');"
                        + "executable=$p.Path;session=$p.SessionId} | ConvertTo-Json -Compress")
    elif sys.platform.startswith("linux"):
        proc = Path("/proc") / str(pid)
        stat = (proc / "stat").read_text()
        fields = stat[stat.rfind(")") + 2:].split()
        value = {"pid": pid, "start_id": fields[19], "executable": str((proc / "exe").resolve(strict=True)),
                 "uid": proc.stat().st_uid, "network_namespace": os.readlink(proc / "ns/net")}
    else:
        raise ValueError("Only the actual Linux and Windows observation paths are implemented")
    value["executable_sha256"] = verify.file_hash(value["executable"])
    return value


def sdk_filetime(observation_path):
    """Convert an actual observed Windows app start_id into the receiver's pinned FILETIME."""
    observation = verify.load_json(observation_path)
    verify.identity_key(observation)
    process = observation["process"]
    verify.require(type(process.get("pid")) is int and process["pid"] > 0
                   and isinstance(process.get("start_id"), str), "Observed process identity is incomplete")
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\.(\d{7})Z", process["start_id"])
    verify.require(match is not None, "Windows observation start_id must be the actual sub-millisecond UTC form")
    year, month, day, hour, minute, second, fraction = (int(value) for value in match.groups())
    try:
        moment = datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc)
    except ValueError as error:
        raise ValueError("Observed Windows start_id is not a real UTC date") from error
    delta = moment - datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)
    ticks = ((delta.days * 86400 + delta.seconds) * 10_000_000) + delta.microseconds * 10 + fraction
    return {"sdk_pid": process["pid"], "sdk_creation_file_time_utc": ticks, "run_id": observation.get("run_id"),
            "note": "Exact conversion of the observed process start; no live process is touched"}


def boot_identity():
    if sys.platform == "win32":
        return ps_json("$ErrorActionPreference='Stop'; (Get-CimInstance Win32_OperatingSystem).LastBootUpTime."
                       "ToUniversalTime().ToString('o') | ConvertTo-Json -Compress")
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def observe(config, client, pid):
    spec = config["clients"][client]
    actual_platform = "windows" if sys.platform == "win32" else "linux" if sys.platform.startswith("linux") else "unsupported"
    verify.require(spec["platform"] == actual_platform and socket.gethostname().casefold() == spec["host"].casefold(),
                   "Observation must run on the exact configured client host/platform")
    before = process_identity(pid)
    builds = pinned_files(spec["build_files"])
    tool_pins = {"tool-" + key: value for key, value in spec["tools"].items()
                 if isinstance(value, dict) and value.get("path") and value.get("sha256")}
    sources = pinned_files({**spec["source_files"], **tool_pins,
                            **{"fixture-" + key: value for key, value in spec["sources"].items()}})
    for name in ("run_tier0_meeting.py", "verify_tier0_meeting.py", "tier0_meeting_collect.cjs", "tier0_meeting_native.ps1"):
        sources["collector-" + name] = {"path": str(HERE / name), "sha256": verify.file_hash(HERE / name)}
    verify.require(before["executable_sha256"] in {item["sha256"] for item in builds.values()},
                   "Observed app executable is not among the pinned build files")
    after = process_identity(pid)
    verify.require(before == after, "App PID/start/image changed during metadata observation")
    return {"schema": "tier0-client-observation/v1", "client_id": spec["client_id"], "run_id": config["run_id"],
            "boot_id": boot_identity(), "host": socket.gethostname(), "process": before,
            "build_sha256": verify.value_hash(builds), "source_sha256": verify.value_hash(sources),
            "devices_sha256": verify.value_hash(spec["devices"]), "client_config_sha256": verify.client_config_hash(config, client),
            "observed_at": time.time(), "pinned_builds": builds, "pinned_sources": sources,
            "device_binding": "requested exact IDs; actual selection must be observed by the receiver collector",
            "permissions_inferred": False, "meeting_membership_inferred": False}


@contextmanager
def ledger_lock(root):
    path = Path(root) / ".ledger.lock"
    with path.open("a+b") as stream:
        if sys.platform == "win32":
            import msvcrt
            stream.seek(0)
            if not stream.read(1):
                stream.write(b"0"); stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def save_ledger(root, ledger, event):
    ledger["history"].append({"at": time.time(), **event})
    temporary = Path(root) / (".ledger-" + uuid.uuid4().hex + ".json")
    new_json(temporary, ledger)
    os.replace(temporary, Path(root) / "ledger.json")


def initialize(config, root, offline=(), retry=900, existing=None):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    (root / "evidence").mkdir(mode=0o700)
    ledger = {"schema": verify.SCHEMA, "run_id": config["run_id"], "created_at": time.time(), "config": config,
              "clients": {}, "evidence": [], "existing_e2e": {}, "history": [],
              "allFourPassedEndToEnd": False}
    for client in config["clients"]:
        ledger["clients"][client] = {"availability": "offline" if client in offline else "unknown",
            "observation": None, "human_step": None,
            "pending_reason": "Fresh deployment/boot/run observation and peer step required",
            "retry_after": time.time() + retry}
    if existing:
        original = Path(existing).resolve(strict=True)
        data = verify.load_json(original)
        verify.require(data.get("run") == config["run_id"], "Existing E2E ledger belongs to another run")
        retained = root / "existing-e2e.json"
        shutil.copyfile(original, retained)
        ledger["existing_e2e"] = {"source": str(original), "path": retained.name, "sha256": verify.file_hash(retained),
                                  "format": "welink-r46-tier0", "preserved_operations": ["search", "message", "file"]}
    new_json(root / "ledger.json", ledger)
    return ledger


def commands(config, client, workspace, config_path):
    spec = config["clients"][client]
    tools = spec["tools"]
    verify.require(absolute_path(workspace, client), "Use an explicit absolute client-local workspace")
    path_class = __import__("pathlib").PureWindowsPath if client == "windows" else Path
    root = path_class(workspace)
    rows = []
    def add(name, argv, **notes):
        rows.append({"step": name, "argv": [str(item) for item in argv], "executed": False, **notes})
    if client == "linux":
        cli = tools.get("media_cli")
        media_config = tools.get("media_config")
        verify.require(cli and media_config and tools.get("media_artifact_parent"),
                       "Configured tier0_media CLI, private config and exact artifact parent are required")
        verify.require(root == Path(tools["media_artifact_parent"]),
                       "Linux workspace must be the private media config's actual artifact_parent, not a guessed subdirectory")
        prefix = [tools["python"], cli]
        nonce = "meeting-" + uuid.uuid4().hex
        paths = {name: root / (nonce + "-" + name) for name in
                 ("session.json", "bound-config.json", "renderer.plan.json", "probe.plan.json", "run.plan.json", "approval.json", "run.receipt.json")}
        session = paths["session.json"]
        add("prepare-synthetic-only", [*prefix, "prepare", "--config", media_config, "--out", session])
        add("bind-actual-new-synthetic-sources", [tools["python"], str(Path(cli).parent.parent / "run_tier0_meeting.py"),
            "bind-media-session", "--config", config_path, "--session", session, "--run-plan", paths["run.plan.json"],
            "--out", paths["bound-config.json"]],
            prerequisite="Apply this new bound config to the coordinator ledger with reconfigure before observing either endpoint")
        for mode in ("renderer", "probe"):
            plan = paths[mode + ".plan.json"]
            add("plan-" + mode, [*prefix, "plan", "--session", session, "--mode", mode, "--out", plan])
            add("validate-" + mode, [*prefix, "validate", "--plan", plan])
            add(mode, [*prefix, mode, "--plan", plan], parent_owned=True, peer_acceptance=False)
            add("collect-" + mode, [*prefix, "collect", "--plan", plan, "--out", root / (nonce + "-" + mode + ".receipt.json")])
        add("human-sandbox-approval", [tools["python"], str(Path(cli).parent.parent / "run_tier0_meeting.py"), "approve-media",
            "--cli", cli, "--session", session, "--renderer-plan", paths["renderer.plan.json"],
            "--probe-plan", paths["probe.plan.json"], "--out", paths["approval.json"], "--parent-verified", config["run_id"]],
            prerequisite="Parent must verify actual renderer/probe receipts before invoking this explicit approval",
            human_choice=True)
        add("plan-contained-app", [*prefix, "plan", "--session", session, "--mode", "run", "--out", paths["run.plan.json"],
            "--approval", paths["approval.json"], "--cold-launch-ack", config["run_id"]], human_choice=True)
        add("run-contained-app", [*prefix, "run", "--plan", paths["run.plan.json"], "--control-stdin"],
            parent_owned=True, stdin_control={"command": "record", "seconds": 5},
            lifetime="Keep control stdin open; EOF/stop retires only the owned finite runtime. No default/physical fallback.")
        add("collect-contained-app", [*prefix, "collect", "--plan", paths["run.plan.json"], "--out", paths["run.receipt.json"]])
    else:
        audio = tools.get("audio_helper")
        video = tools.get("video_helper")
        verify.require(audio and video and spec.get("helper_run_id") and spec.get("expected_user_digest")
                       and type(spec.get("expected_session")) is int, "Explicit bounded Windows helper paths and interactive identity required")
        receiver = {}
        if spec.get("native_audio_backend") == verify.RECEIVER_BACKEND:
            receiver = {role: tools[role] for role in ("receiver_source", "receiver_wrapper", "receiver_invoke")}
        for helper in (audio, video, *receiver.values()):
            verify.require(helper.get("path") and helper.get("sha256"), "Pin each existing Windows helper")
            add("check-existing-helper-hash", [tools["python"], "-c",
                "import hashlib,pathlib,sys; actual=hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest(); "
                "sys.exit(0 if actual==sys.argv[2] else 'Pinned helper changed')", helper["path"], helper["sha256"]])
        for kind, helper, seconds in (("play", audio, 12), ("capture", audio, 5), ("video", video, 30)):
            if kind == "capture" and receiver:
                endpoint = spec.get("native_audio_endpoints", {}).get("capture")
                receipt_name = "ps-steam-rx-" + uuid.uuid4().hex
                add("windows-capture", [tools.get("powershell", "powershell.exe"), "-NoProfile", "-NonInteractive", "-File",
                    receiver["receiver_invoke"]["path"], "-Receipt", receipt_name,
                    "-SdkPid", "SDK_PID_FROM_FRESH_OBSERVE", "-SdkCreationFileTimeUtc", "SDK_FILETIME_FROM_FRESH_OBSERVE",
                    "-EndpointId", endpoint, "-SourceSha256", receiver["receiver_source"]["sha256"],
                    "-WrapperSha256", receiver["receiver_wrapper"]["sha256"], "-Arm", spec["receiver_run_id"],
                    "-Seconds", 10],
                    receiver_receipt=receipt_name, endpoint_id=endpoint,
                    invoke_sha256=receiver["receiver_invoke"]["sha256"],
                    source_sha256=receiver["receiver_source"]["sha256"],
                    wrapper_sha256=receiver["receiver_wrapper"]["sha256"],
                    required_outer_limit_seconds=45,
                    prerequisite="Substitute the exact observed app PID and its converted start_id (observe then sdk-filetime); a guessed PID is refused",
                    execution_context="Parent-owned exact interactive user/session; bounded fixed Steam render-endpoint loopback; no service-session fallback or elevation",
                    peer_acceptance=False)
                add("attach-native-audio", [tools["python"], str(Path(__file__).resolve()), "attach-native-audio",
                    "--bundle", "ACTUAL_COMPLETED_NATIVE_BUNDLE",
                    "--receiver-receipt", str(PureWindowsPath(receiver["receiver_wrapper"]["path"]).parent / (receipt_name + ".json")),
                    "--out", "NEW_AUDIO_BUNDLE_DIR"],
                    prerequisite="Attach only after the native bundle exists and this exact receiver receipt completed")
                continue
            lease = ("live-" if kind == "video" else "native-") + uuid.uuid4().hex
            flags = ["--arm", spec["helper_run_id"], "--lease", lease, "--expected-user-digest", spec["expected_user_digest"],
                     "--expected-session", spec["expected_session"]]
            argv = [tools["python"], "-I", "-B", helper["path"], "supervise", *flags]
            if kind == "video":
                argv += ["--seconds", seconds]
            else:
                argv += ["--operation", kind]
                if kind == "capture": argv += ["--seconds", seconds]
            broker = tools.get("audio_broker") if kind != "video" else None
            if broker:
                verify.require(broker.get("path") and broker.get("sha256"), "Pin the parent-owned audio broker")
                argv = [tools.get("powershell", "powershell.exe"), "-NoProfile", "-NonInteractive", "-File", broker["path"],
                        "-Operation", kind, "-Seconds", seconds, "-Lease", lease]
            add("windows-" + kind, argv, lease=lease, helper_sha256=helper["sha256"],
                broker_sha256=broker["sha256"] if broker else None,
                required_outer_limit_seconds=seconds + (20 if kind != "video" else 10),
                execution_context="Parent-owned exact interactive user/session; no service-session fallback or elevation",
                peer_acceptance=False, video_policy="Existing synthetic Unity source only; never default/physical camera")
            add("stop-" + kind, [tools["python"], "-I", "-B", helper["path"], "stop", *(flags if kind != "video" else ["--lease", lease])],
                parent_owned=True)
            if kind != "video":
                add("restore-" + kind, [tools["python"], "-I", "-B", helper["path"], "restore", *flags],
                    prerequisite="Use after this exact owned lease is stopped; helper verifies its volume journal")
    return {"run_id": config["run_id"], "client": client, "commands": rows,
            "authentication_and_permissions": "Human decisions only; no prompt dismissal or automatic selection",
            "meetingPassedEndToEnd": False, "allFourPassedEndToEnd": False}


def make_request(ledger, client, args):
    config = ledger["config"]
    identity = verify.active_identity(ledger, client, time.time())
    peer = next(key for key in config["clients"] if key != client)
    try:
        peer_identity = verify.active_identity(ledger, peer, time.time())
    except ValueError:
        peer_identity = None  # Still collect reachable local/native observations; never fabricate a peer.
    request = {"schema": REQUEST_SCHEMA, "run_id": ledger["run_id"], "client": client,
               "config": config, "collector": args.collector, "identity": identity, "peer_identity": peer_identity,
               "meeting_origin": config["meeting_origin"], "seconds": args.seconds, "created_at": time.time(),
               "request_id": uuid.uuid4().hex, "parent_owned_execution": True}
    if args.collector == "cdp":
        verify.require(args.cdp and args.target_id, "Explicit existing CDP origin and exact target ID required")
        request.update(cdp=args.cdp, target_id=args.target_id)
        if args.electron_web_contents_id is not None:
            verify.require(client == "linux", "The Electron inspector transport is the Linux read-only CDP mode")
            verify.require(type(args.electron_web_contents_id) is int and args.electron_web_contents_id > 0,
                           "Explicit positive Electron webContents ID required")
            request["electron_web_contents_id"] = args.electron_web_contents_id
    else:
        verify.require(client == "windows" and args.hwnd and args.hwnd > 0, "Native Windows collection requires an explicit HWND")
        request["hwnd"] = args.hwnd
    return request


def bundle_receipt(root, request, kind, before, after, started, ended, completed, **extra):
    files = {str(path.relative_to(root)).replace(os.sep, "/"): verify.file_hash(path)
             for path in sorted(root.rglob("*")) if path.is_file() and path.name != "receipt.json"}
    receipt = {"schema": verify.BUNDLE_SCHEMA, "kind": kind, "run_id": request["run_id"], "client": request["client"],
               "proof_scope": "real-two-peer" if kind in ("cdp", "windows-native") else "local-readiness-only",
               "identity": before, "identity_after": after, "peer_identity": request.get("peer_identity"),
               "started_at": started, "ended_at": ended, "collector_completed": completed,
               "peer_acceptance": False, "files": files, **extra}
    new_json(root / "receipt.json", receipt)
    return receipt


def require_cdp_owner(endpoint, pid, expected_netns=None):
    url = urlparse(endpoint)
    verify.require(url.scheme == "http" and url.hostname in ("127.0.0.1", "::1") and url.port
                   and url.path in ("", "/") and not url.username and not url.query and not url.fragment,
                   "Use an explicit numeric loopback CDP origin; no relay, localhost ambiguity or debug-port launch")
    binding = {"schema": "tier0-cdp-binding/v1", "endpoint": endpoint, "listener_pid": pid,
               "platform": "windows" if sys.platform == "win32" else "linux"}
    if sys.platform == "win32":
        rows = ps_json("$ErrorActionPreference='Stop'; @(Get-NetTCPConnection -State Listen -LocalPort " + str(url.port)
                       + " | Select-Object LocalAddress,OwningProcess) | ConvertTo-Json -Compress")
        if isinstance(rows, dict): rows = [rows]
        verify.require(any(row["LocalAddress"] == url.hostname and row["OwningProcess"] == pid for row in rows),
                       "CDP listener is not owned by the observed app PID")
    else:
        proc = Path("/proc") / str(pid)
        binding["network_namespaces"] = verify.require_collector_netns(
            os.readlink("/proc/self/ns/net"), os.readlink(proc / "ns/net"), expected_netns)
        inodes = set()
        wanted_address = "0100007F" if url.hostname == "127.0.0.1" else "00000000000000000000000001000000"
        table = proc / "net" / ("tcp" if url.hostname == "127.0.0.1" else "tcp6")
        for row in table.read_text().splitlines()[1:]:
            fields = row.split()
            address, port = fields[1].split(":")
            if address == wanted_address and int(port, 16) == url.port and fields[3] == "0A":
                inodes.add(fields[9])
        owned = set()
        for descriptor in (proc / "fd").iterdir():
            try:
                target = os.readlink(descriptor)
            except FileNotFoundError:
                continue
            if target.startswith("socket:["):
                owned.add(target[8:-1])
        verify.require(bool(owned & inodes), "CDP listener is not owned by the exact observed app PID/net namespace")
    return binding


def approve_media(args):
    plans = [verify.load_json(path) for path in (args.renderer_plan, args.probe_plan)]
    roots = []
    for expected, plan in zip(("renderer", "probe"), plans):
        verify.require(plan.get("mode") == expected and plan.get("identity", {}).get("run_id") == args.parent_verified,
                       "Actual renderer/probe plan mode/run mismatch")
        verify.require(Path(plan["session"]).resolve() == args.session.resolve(), "Plans must share the actual prepared session")
        roots.append(str(Path(plan["run_root"]).resolve(strict=True)))
    argv = [sys.executable, str(args.cli), "approve", "--session", str(args.session), "--renderer-root", roots[0],
            "--probe-root", roots[1], "--out", str(args.out), "--parent-verified", args.parent_verified]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=30, check=True)
    return {"approval_command": argv, "receipt": verify.load_json(args.out), "stdout": result.stdout,
            "peer_acceptance": False, "note": "Explicit parent-verified approval only; no app/auth/permission action"}


def collect_linux_route(config, root, phase):
    tools = config["clients"]["linux"]["tools"]
    verify.require(tools.get("media_cli") and tools.get("media_plan"), "Linux collection requires the actual isolated run plan")
    plan_path = Path(tools["media_plan"])
    plan = verify.load_json(plan_path)
    verify.require(plan.get("mode") == "run" and plan.get("identity") == config["clients"]["linux"].get("media_session_identity"),
                   "Actual isolated run/session binding is missing or changed")
    if phase == "before":
        shutil.copyfile(plan_path, root / "linux-plan.json")
    else:
        verify.require(verify.file_hash(plan_path) == verify.file_hash(root / "linux-plan.json"), "Isolated run plan changed")
    # Read the concrete live session/graph receipts; incomplete lifecycle
    # receipts remain explicit rather than being synthesized as successes.
    with (root / ("linux-" + phase + "-collect.log")).open("xb") as stream:
        subprocess.run([tools["python"], tools["media_cli"], "collect", "--plan", str(plan_path),
                        "--out", str(root / ("linux-" + phase + "-media.json"))], stdin=subprocess.DEVNULL,
                       stdout=stream, stderr=subprocess.STDOUT, timeout=30, check=True)
    events = Path(plan["run_root"]) / "launch-events.jsonl"
    with events.open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    verify.require(len(raw) <= 4 * 1024 * 1024, "Live launch event snapshot exceeds bounded collector")
    # A concurrent partial last record establishes no fact; retain complete
    # append-only records without filling in any missing events.
    complete = raw[:raw.rfind(b"\n") + 1]
    with (root / ("linux-" + phase + "-events.jsonl")).open("xb") as stream:
        stream.write(complete)


def collect(request_path, root):
    request = verify.load_json(request_path)
    verify.require(request.get("schema") == REQUEST_SCHEMA, "Unsupported collector request")
    config = validate_config(request["config"])
    verify.require(0 <= time.time() - request["created_at"] <= config["max_observation_age_seconds"], "Collector request expired; refresh observation/request")
    client = request["client"]
    before = observe(config, client, request["identity"]["process"]["pid"])
    verify.require(verify.same_identity(before, request["identity"]), "Request boot/run/build/source/device identity is stale")
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    new_json(root / "request.json", request)
    tools = config["clients"][client]["tools"]
    if request["collector"] == "cdp":
        verify.require(tools.get("node"), "Explicit existing Node >=22 required")
        source = HERE / "tier0_meeting_collect.cjs"
        argv = [tools["node"], str(source), "--request", str(root / "request.json"), "--out", str(root / "samples.json")]
    elif request["collector"] == "windows-native":
        verify.require(sys.platform == "win32", "Native Windows collector must execute on its bound Windows host")
        source = HERE / "tier0_meeting_native.ps1"
        argv = [tools.get("powershell", "powershell.exe"), "-NoProfile", "-NonInteractive", "-File", str(source),
                "-Request", str(root / "request.json"), "-OutDirectory", str(root)]
    else:
        raise ValueError("No generic/placeholder collector is implemented")
    started = time.time()
    completed = False
    error = None
    try:
        if client == "linux":
            collect_linux_route(config, root, "before")
        if request["collector"] == "cdp":
            # The graph snapshot survives refusal. The listener's /proc table
            # is relevant only when the child will inherit that same netns.
            binding = require_cdp_owner(request["cdp"], before["process"]["pid"],
                                        before["process"].get("network_namespace"))
            new_json(root / "cdp-binding.json", binding)
        with (root / "collector.log").open("xb") as stream:
            process = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                     timeout=request["seconds"] + 40, check=False)
        completed = process.returncode == 0
        if not completed: error = "Collector exited " + str(process.returncode) + "; see retained collector.log"
    except (OSError, ValueError, subprocess.SubprocessError) as failure:
        error = str(failure)
    ended = time.time()
    try:
        after = observe(config, client, before["process"]["pid"])
        if client == "linux":
            collect_linux_route(config, root, "after")
        if not verify.same_identity(before, after):
            completed = False
            error = (error + "; " if error else "") + "Identity changed during collector window"
    except (OSError, ValueError, subprocess.SubprocessError) as failure:
        after = {}; completed = False
        error = (error + "; " if error else "") + "Post-collection observation: " + str(failure)
    return bundle_receipt(root, request, request["collector"], before, after, started, ended, completed,
                          error=error, collector_sha256=verify.file_hash(source))


def copy_bundle(source, destination):
    receipt, root = verify.read_bundle(source)
    destination = Path(destination)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in receipt["files"]:
        target = destination / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(verify.confined(root, name), target)
    return receipt, destination


def seal_copy(receipt, root):
    receipt = dict(receipt)
    receipt["files"] = {str(path.relative_to(root)).replace(os.sep, "/"): verify.file_hash(path)
                        for path in sorted(root.rglob("*")) if path.is_file() and path.name != "receipt.json"}
    new_json(root / "receipt.json", receipt)
    return receipt


def helper_files(lease, kind, require_success=True):
    lease = Path(lease).resolve(strict=True)
    supervisor = verify.load_json(lease / "supervisor-result.json")
    worker = verify.load_json(lease / "worker-result.json")
    if require_success:
        verify.require(supervisor.get("exit_code") == 0 and worker.get("exit_code") == 0
                       and supervisor.get("owned_worker_exited") is True, "Helper did not complete its bounded actual operation")
    paths = [lease / name for name in ("supervisor-result.json", "worker-result.json", "supervisor.done")]
    if kind == "audio":
        if require_success:
            verify.require(supervisor.get("media_stopped_confirmed") is True and supervisor.get("volume_restoration", {}).get("restored") is True
                           and supervisor.get("default_roles_changed") is False, "Native audio ownership/restoration not confirmed")
            verify.require(worker.get("operation_started") is True and worker.get("buffer_completed") is True
                           and worker.get("explicit_endpoint"), "Audio did not complete on its explicit native endpoint")
        optional = ("lease.json", "launch.json", "operation-ready.json")
        if worker.get("capture_path"):
            capture = Path(worker["capture_path"]).resolve(strict=True)
            verify.require(capture.parent == lease and verify.file_hash(capture) == worker.get("capture_wav_sha256"), "Native capture path/hash mismatch")
            paths.append(capture)
    else:
        if require_success:
            verify.require(worker.get("mode") == "PRODUCER_ONLY" and worker.get("published_frames", 0) > 0
                           and worker.get("owned_decoder_exited") is True and worker.get("owned_ipc_handles_closed") is True,
                           "Unity producer/owned lifetime did not complete")
        optional = ("launch.json", "ready.json")
    for name in optional:
        path = lease / name
        if require_success:
            verify.require(path.is_file(), "Successful operation is missing its actual receipt: " + name)
        if path.is_file(): paths.append(path)
    return supervisor, worker, paths


def collect_helper(config, client, pid, kind, lease, root):
    verify.require(client == "windows", "Only the existing bounded Windows native helpers are supported here")
    before = observe(config, client, pid)
    supervisor, worker, paths = helper_files(lease, kind, require_success=False)
    spec = config["clients"][client]
    verify.require(supervisor["run"] == spec["helper_run_id"] and worker["run"] == spec["helper_run_id"], "Wrong helper run")
    helper = spec["tools"][kind + "_helper"]
    verify.require(verify.file_hash(helper["path"]) == helper["sha256"], "Existing Windows helper hash changed")
    succeeded, failure = True, None
    try:
        helper_files(lease, kind)
        if kind == "audio":
            operation = supervisor.get("operation")
            verify.require(worker.get("explicit_endpoint") == spec.get("native_audio_endpoints", {}).get(operation),
                           "Helper used a different native endpoint")
            if operation == "play":
                verify.require(worker.get("synthetic_fixture_sha256") == spec["sources"]["audio"]["sha256"], "Playback source changed")
        else:
            ready = verify.load_json(Path(lease) / "ready.json")
            verify.require(ready.get("fixture_sha256") == spec["sources"]["video"]["sha256"], "Unity synthetic source changed")
        first_write = min(path.stat().st_mtime for path in paths)
        for timestamp in (before["boot_id"], before["process"]["start_id"]):
            epoch = datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
            verify.require(first_write >= epoch, "Legacy helper receipt predates this actual boot/app lifetime")
    except (OSError, KeyError, TypeError, ValueError) as error:
        succeeded, failure = False, str(error)
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    for path in paths:
        shutil.copyfile(path, root / path.name)
    after = observe(config, client, pid)
    request = {"run_id": config["run_id"], "client": client}
    return bundle_receipt(root, request, "windows-" + kind + "-readiness", before, after,
                          min(path.stat().st_mtime for path in paths), max(path.stat().st_mtime for path in paths), succeeded,
                          helper_sha256=helper["sha256"], helper_operation_succeeded=succeeded, helper_failure=failure,
                          helper_capture_status=("captured" if succeeded else "not-started" if worker.get("operation_started") is False
                                                 else "failed") if supervisor.get("operation") == "capture" else "not-requested",
                          application_capture_status="unmeasured",
                          note="Actual helper success/failure retained independently; playback is not capture and neither is peer reception")




def receiver_capture_files(receipt_path, worker):
    """Bind the V2 receiver receipt to its own actual artifacts, never a sibling run's."""
    receipt_path = Path(receipt_path).resolve(strict=True)
    verify.require(receipt_path.name.startswith("ps-steam-rx-") and receipt_path.suffix == ".json",
                   "V2 receiver receipt must use its pinned stem naming")
    stem = receipt_path.stem
    suffix = stem[len("ps-steam-rx-"):]
    verify.require(len(stem) == len("ps-steam-rx-") + 32
                   and all(character in "0123456789abcdef" for character in suffix),
                   "V2 receiver receipt stem is not its pinned 32-hex form")
    media = worker.get("media", {})
    directory = PureWindowsPath(str(receipt_path.parent))
    for field, extension in (("wavPath", ".wav"), ("stopPath", ".stop")):
        declared = PureWindowsPath(str(media.get(field, "")))
        verify.require(declared.name == stem + extension and declared.parent == directory,
                       "V2 receiver " + field + " is not this receipt's own artifact")
    wav = receipt_path.parent / (stem + ".wav")
    stop = receipt_path.parent / (stem + ".stop")
    outer = receipt_path.parent / (stem + ".outer.json")
    for path in (wav, stop, outer):
        verify.require(path.is_file() and not path.is_symlink(), "V2 receiver artifact is missing: " + path.name)
    verify.require(verify.file_hash(wav) == media.get("wavSha256")
                   and wav.stat().st_size == media.get("wavBytes"), "V2 receiver WAV hash/size mismatch")
    return receipt_path, outer, wav, stop


def attach_audio(bundle, root, lease=None, receiver_receipt=None):
    verify.require((lease is None) != (receiver_receipt is None),
                   "Provide exactly one of --lease or --receiver-receipt")
    if receiver_receipt is not None:
        return attach_receiver_audio(bundle, receiver_receipt, root)
    return attach_audio_legacy(bundle, lease, root)


def attach_audio_legacy(bundle, lease, root):
    receipt, source = verify.read_bundle(bundle)
    verify.require(receipt.get("kind") == "windows-native" and receipt.get("collector_completed") is True, "Attach audio only to an actual completed native capture")
    request = verify.load_json(source / "request.json")
    config = request["config"]
    receiver = receipt["client"]
    sender = next(key for key in config["clients"] if key != receiver)
    current = observe(config, receiver, receipt["identity"]["process"]["pid"])
    verify.require(verify.same_identity(current, receipt["identity"]), "Native/audio boot/run/build/source/device changed")
    supervisor, worker, paths = helper_files(lease, "audio")
    verify.require(supervisor.get("operation") == "capture" and worker.get("capture_path"), "An actual native capture is required, not playback readiness")
    spec = config["clients"][receiver]
    verify.require(spec.get("native_audio_backend") is None,
                   "Legacy lease attach requires the legacy backend; use --receiver-receipt for the configured receiver")
    verify.require(supervisor.get("run") == spec.get("helper_run_id") and worker.get("run") == spec.get("helper_run_id"),
                   "Native capture belongs to another helper run")
    verify.require(worker.get("explicit_endpoint") == spec.get("native_audio_endpoints", {}).get("capture"),
                   "Native capture is not the explicitly configured authorized endpoint")
    capture = Path(worker["capture_path"])
    started = (Path(lease) / "operation-ready.json").stat().st_mtime
    ended = capture.stat().st_mtime
    frames = verify.load_json(source / "native.json")["frames"]
    verify.require(len(frames) == 2 and frames[0]["at"] <= started < ended <= frames[-1]["at"],
                   "Native audio is outside the actual first/last window observations; collect only after the first frame exists")
    remote_reference = config["clients"][sender]["sources"]["audio"]
    local_reference = config["clients"][receiver]["sources"]["audio"]
    # A transferred, pinned remote fixture path is required on the receiver; its
    # bytes must be identical to the sender's actual synthetic source.
    reference_path = config["clients"][receiver].get("peer_audio_reference")
    verify.require(reference_path and verify.file_hash(reference_path) == remote_reference["sha256"], "Exact remote fixture reference must be transferred to the receiver")
    verify.require(verify.file_hash(local_reference["path"]) == local_reference["sha256"], "Local source changed")
    measured = verify.audio_match(reference_path, local_reference["path"], capture)
    receipt, destination = copy_bundle(bundle, root)
    shutil.copyfile(capture, destination / "received.wav")
    shutil.copyfile(reference_path, destination / "remote-reference.wav")
    shutil.copyfile(local_reference["path"], destination / "local-reference.wav")
    for path in paths:
        if path == capture: continue
        shutil.copyfile(path, destination / ("audio-" + path.name))
    match = {"schema": "tier0-audio-match/v1", "run_id": receipt["run_id"], "sender": sender, "receiver": receiver,
             "capture_path": "received.wav", "capture_sha256": verify.file_hash(capture),
             "reference_sha256": remote_reference["sha256"], "local_reference_sha256": local_reference["sha256"],
             "capture_started_at": started, "capture_ended_at": ended, **measured,
             "algorithm": "maximum absolute normalized one-second PCM correlation; remote >=0.70, local <0.35",
             "peer_acceptance": False}
    new_json(destination / "audio-match.json", match)
    return seal_copy(receipt, destination)


def attach_receiver_audio(bundle, receipt_path, root):
    receipt, source = verify.read_bundle(bundle)
    verify.require(receipt.get("kind") == "windows-native" and receipt.get("collector_completed") is True,
                   "Attach audio only to an actual completed native capture")
    request = verify.load_json(source / "request.json")
    config = request["config"]
    receiver = receipt["client"]
    sender = next(key for key in config["clients"] if key != receiver)
    spec = config["clients"][receiver]
    verify.require(spec.get("native_audio_backend") == verify.RECEIVER_BACKEND,
                   "Receiver-receipt attach requires the configured " + verify.RECEIVER_BACKEND + " backend")
    current = observe(config, receiver, receipt["identity"]["process"]["pid"])
    verify.require(verify.same_identity(current, receipt["identity"]), "Native/audio boot/run/build/source/device changed")
    worker = verify.load_json(receipt_path)
    receipt_path, outer_path, capture, stop_path = receiver_capture_files(receipt_path, worker)
    outer = verify.load_json(outer_path)
    facts = verify.validate_receiver_receipt_v2(worker, outer, spec)
    process = receipt["identity"]["process"]
    verify.require(facts["sdk"]["pid"] == process["pid"] and facts["sdk"]["creation_utc"] == process["start_id"],
                   "V2 receiver capture SDK process is not the observed native app")
    started, ended = facts["started_at"], facts["ended_at"]
    frames = verify.load_json(source / "native.json")["frames"]
    verify.require(len(frames) == 2 and frames[0]["at"] <= started < ended <= frames[-1]["at"],
                   "V2 receiver audio is outside the actual first/last window observations; collect only after the first frame exists")
    remote_reference = config["clients"][sender]["sources"]["audio"]
    local_reference = config["clients"][receiver]["sources"]["audio"]
    # A transferred, pinned remote fixture path is required on the receiver; its
    # bytes must be identical to the sender's actual synthetic source.
    reference_path = config["clients"][receiver].get("peer_audio_reference")
    verify.require(reference_path and verify.file_hash(reference_path) == remote_reference["sha256"], "Exact remote fixture reference must be transferred to the receiver")
    verify.require(verify.file_hash(local_reference["path"]) == local_reference["sha256"], "Local source changed")
    measured = verify.audio_match(reference_path, local_reference["path"], capture)
    receipt, destination = copy_bundle(bundle, root)
    shutil.copyfile(capture, destination / "received.wav")
    shutil.copyfile(reference_path, destination / "remote-reference.wav")
    shutil.copyfile(local_reference["path"], destination / "local-reference.wav")
    shutil.copyfile(receipt_path, destination / "audio-receiver-result.json")
    shutil.copyfile(outer_path, destination / "audio-receiver-outer.json")
    shutil.copyfile(stop_path, destination / "audio-receiver-stop")
    match = {"schema": "tier0-audio-match/v1", "backend": verify.RECEIVER_BACKEND, "run_id": receipt["run_id"],
             "sender": sender, "receiver": receiver,
             "capture_path": "received.wav", "capture_sha256": verify.file_hash(capture),
             "reference_sha256": remote_reference["sha256"], "local_reference_sha256": local_reference["sha256"],
             "capture_started_at": started, "capture_ended_at": ended, **measured,
             "algorithm": "maximum absolute normalized one-second PCM correlation; remote >=0.70, local <0.35",
             "peer_acceptance": False}
    new_json(destination / "audio-match.json", match)
    return seal_copy(receipt, destination)


def retain_windows_inspection(config, receipt_path, root):
    record = verify.load_json(receipt_path)
    spec = config["clients"]["windows"]
    status = verify.native_initialization_status(record, spec.get("native_audio_endpoints", {}).get("capture"),
                                                 spec.get("expected_session"))
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    shutil.copyfile(receipt_path, root / "native-initialization.json")
    # The existing inspector has no boot/app/run identity. Preserve that absence;
    # importing it must not stamp today's identity onto a historical denial.
    return bundle_receipt(root, {"run_id": config["run_id"], "client": "windows"},
                          "windows-native-initialization", {}, {}, 0, 0, True,
                          **status, run_identity_observed=False, boot_identity_observed=False,
                          note="Historical helper initialization only. Application capture remains unmeasured; no API/device retry is performed.")


def retain_linux(config, client, receipt_path, root):
    data = verify.load_json(receipt_path)
    verify.require(client == "linux" and data.get("schema") == "tier0-media-receipt/v1"
                   and data.get("local_synthetic_only") is True and data.get("peer_acceptance") is False,
                   "Require the concrete tier0_media collect receipt, never an invented peer result")
    verify.require(data.get("identity", {}).get("run_id") == config["run_id"], "Linux media receipt belongs to another run")
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    shutil.copyfile(receipt_path, root / "media-receipt.json")
    return bundle_receipt(root, {"run_id": config["run_id"], "client": client}, "linux-local-media", {}, {},
                          time.time(), time.time(), data.get("success") is True, local_synthetic_only=True)


def ingest(root, bundle):
    receipt, source = verify.read_bundle(bundle)
    with ledger_lock(root):
        ledger = verify.load_json(Path(root) / "ledger.json")
        verify.require(receipt["run_id"] == ledger["run_id"] and receipt["client"] in ledger["clients"], "Evidence belongs to another run/client")
        digest = verify.file_hash(source / "receipt.json")
        existing = next((item for item in ledger["evidence"] if item["sha256"] == digest), None)
        if existing: return existing
        identifier = uuid.uuid4().hex
        relative = "evidence/" + identifier
        _, destination = copy_bundle(source, Path(root) / relative)
        shutil.copyfile(source / "receipt.json", destination / "receipt.json")
        retained, _ = verify.read_bundle(destination, digest)
        record = {"id": identifier, "directory": relative, "sha256": digest, "kind": retained["kind"], "client": retained["client"]}
        ledger["evidence"].append(record)
        save_ledger(root, ledger, {"event": "evidence-retained", "evidence": identifier, "client": retained["client"]})
        return record


def offline_scenario(root):
    """Actual filesystem/ledger round-trip only; no fabricated online app observations."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    executable = str(Path(sys.executable).resolve())
    source = str(Path(__file__).resolve())
    fixtures = {}
    import math
    import struct
    for name, frequency in (("linux", 719), ("windows", 1327)):
        fixture = root / (name + ".wav")
        with wave.open(str(fixture), "wb") as stream:
            stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(8000)
            stream.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(index * frequency * math.tau / 8000))) for index in range(16000)))
        fixtures[name] = {"path": str(fixture.resolve()), "sha256": verify.file_hash(fixture)}
    clients = {}
    for name in ("linux", "windows"):
        clients[name] = {"client_id": "regression-only-" + name, "participant_id": "regression-only-" + name,
            "host": "not-a-live-client", "platform": name,
            "media_policy": "synthetic-only-private" if name == "linux" else "authorized-native-audio-synthetic-video",
            "devices": {kind: "regression-only-" + kind for kind in ("audioinput", "audiooutput", "videoinput")},
            "sources": {"audio": fixtures[name], "video": fixtures[name]},
            "build_files": {"python-not-an-app": {"path": executable, "sha256": verify.file_hash(executable)}},
            "source_files": {"runner": {"path": source, "sha256": verify.file_hash(source)}}, "tools": {"python": executable}}
    config = {"schema": CONFIG_SCHEMA, "run_id": "offline-ledger-" + uuid.uuid4().hex,
              "meeting_id": "regression-only-no-room", "meeting_origin": "https://invalid.example",
              "max_observation_age_seconds": 900, "max_evidence_age_seconds": 900, "clients": clients}
    # Deliberately not deployable: Windows fixture paths point to the local proof
    # directory, and no live observations or real client IDs are written.
    new_json(root / "config.regression-only.json", config)
    ledger = initialize(config, root / "ledger", offline=("linux",), retry=900)
    with ledger_lock(root / "ledger"):
        ledger["clients"]["windows"]["human_step"] = "Native collection can proceed independently after an actual host observation"
        save_ledger(root / "ledger", ledger, {"event": "offline-local-resume-proof", "scope": "regression-only"})
    verdict = verify.evaluate(verify.load_json(root / "ledger/ledger.json"), root / "ledger")
    verify.require(verdict["meetingPassedEndToEnd"] is False and verdict["allFourPassedEndToEnd"] is False,
                   "Offline ledger incorrectly promoted to peer proof")
    result = {"scope": "offline-local-ledger-only", "fixture_files_written": True, "resumed_ledger": True,
              "linux_offline_is_pending": True, "windows_work_not_frozen": True,
              "meetingPassedEndToEnd": False, "allFourPassedEndToEnd": False, "verdict": verdict}
    new_json(root / "offline-proof.json", result)
    return result


def bind_media_session(config, session_path, run_plan):
    session = verify.load_json(session_path)
    verify.require(session.get("schema") == "tier0-media-session/v1"
                   and session.get("identity", {}).get("run_id") == config["run_id"], "Actual prepared media session required")
    result = json.loads(json.dumps(config))
    spec = result["clients"]["linux"]
    spec["sources"] = session["fixtures"]
    spec["sources"]["video"]["marker"] = "LINUX TX " + config["run_id"] + " " + session["identity"]["session_id"][:12]
    spec["tools"]["media_session"] = str(session_path)
    spec["tools"]["media_plan"] = str(run_plan)
    spec["tools"]["media_artifact_parent"] = session["config"]["artifact_parent"]
    spec["media_session_identity"] = session["identity"]
    return validate_config(result)


def config_contract():
    return {
        "schema": CONFIG_SCHEMA, "description_only": True,
        "top_level": {"run_id": "Existing private Tier-0 run string", "meeting_id": "Actual conference ID string",
            "meeting_origin": "Actual HTTPS origin, without path or trailing slash",
            "max_observation_age_seconds": "Integer 30..3600", "max_evidence_age_seconds": "Integer 30..3600",
            "clients": "Exactly linux and windows, using the endpoint contract below"},
        "endpoint": {"client_id": "Stable actual bridge client ID", "platform": "linux or windows matching key",
            "host": "Actual OS hostname", "participant_id": "Actual approved meeting participant ID, not a display-name guess",
            "media_policy": "linux: synthetic-only-private; windows: authorized-native-audio-synthetic-video",
            "devices": {"audioinput": "Exact app-selected ID", "audiooutput": "Exact app-selected ID", "videoinput": "Exact synthetic-only app-selected ID"},
            "sources": {"audio": {"path": "Absolute local synthetic fixture", "sha256": "Exact SHA256"},
                        "video": {"path": "Absolute local synthetic fixture", "sha256": "Exact SHA256", "marker": "Visible source-specific marker in actual generated frames"}},
            "build_files": "Nonempty role -> {path:absolute actual image file, sha256} mapping; include the actual app executable",
            "source_files": "Nonempty role -> {path:absolute actual source/helper file, sha256} mapping",
            "tools": {"python": "Existing absolute Python", "node": "Existing Node >=22 for CDP",
                "powershell": "Existing PowerShell on Windows",
                "media_cli": "Linux: installed validation/tier0_media/cli.py",
                "media_config": "Linux: absolute existing private tier0_media config",
                "media_artifact_parent": "Linux: exact existing private artifact_parent in media config",
                "media_session": "Linux: actual session JSON produced by prepare, bound with bind-media-session",
                "audio_helper": "Windows: {path,sha256} for existing native_audio.py",
                "media_plan": "Linux: exact fresh isolated run plan path; collect retains graph/event evidence before and after receiver observations",
                "video_helper": "Windows: {path,sha256} for existing Unity live_unity.py",
                "audio_broker": "Optional Windows: {path,sha256} for parent-owned interactive TaskScheduler broker",
                "receiver_source": "V2 Windows: {path,sha256} pin for the audited ps-steam-rx.cs",
                "receiver_wrapper": "V2 Windows: {path,sha256} pin for the audited ps-steam-rx.ps1",
                "receiver_invoke": "V2 Windows: {path,sha256} pin for the audited invoke-steam-rx.ps1"},
            "helper_run_id": "Windows: exact existing helpers' --arm run string",
            "expected_user_digest": "Windows: existing helper's actual interactive-user digest",
            "expected_session": "Windows: actual integer interactive session",
            "native_audio_endpoints": {"play": "Windows explicit authorized Senary endpoint ID",
                "capture": "Windows explicit authorized endpoint ID; the V2 receiver backend uses the approved fixed Steam render endpoint"},
            "native_audio_backend": "Optional Windows: 'fixed-steam-wasapi-loopback/v2' selects the approved receiver instead of the legacy capture lease; omit for legacy",
            "receiver_run_id": "V2 Windows: exact receiver run string recorded in its receipt",
            "peer_audio_reference": "Windows: transferred Linux WAV path, verified against Linux source SHA256"},
        "source_handoff": "prepare generates fresh fixtures. bind-media-session produces a new config; reconfigure preserves old ledger evidence but invalidates only changed client bindings. Observe after binding.",
        "native_review": {"schema": "tier0-native-review/v1", "reviewer": "Actual human reviewer", "reviewed_at": "Unix seconds after collection",
            "basis": "actual-captured-window-and-source-markers", "run_id": "Exact run", "client": "windows",
            "artifact_sha256": "Exact files mapping from the final unreviewed bundle receipt (including attached audio)",
            "membership": {"meeting_id": "Actual visible room", "joined": "True only after actual membership",
                "self_participant_id": "Actual self", "peer_participant_id": "Actual other endpoint",
                "session_key": "Actual observed native room/lifetime identity", "rtc_user_id": "Actual RTC actor, never guessed",
                "rtc_identity_basis": "actual-peer-binding", "rtc_identity_evidence": "Retained actual artifact proving RTC actor mapping",
                "evidence": ["window-0.bmp", "window-1.bmp"]},
            "transmit": "audio/video -> {selected_device, source_sha256, actual_app_selection_observed:true, evidence:[actual retained artifact names]}",
            "receive": "audio/video -> {sender:linux, receiver:windows, peer_participant_id, source_sha256}; video also {remote_tile:true, source_marker, roi:[x,y,w,h], evidence:[window-0.bmp,window-1.bmp]}; audio also {actual_remote_playout_observed:true}. This is a human assertion bound to real captures, not an automated success writer."},
        "native_audio": "Start the separate parent-owned finite capture inside the native observation interval: the legacy lease helper, or the approved fixed-steam-wasapi-loopback/v2 receiver via attach-native-audio --receiver-receipt. attach remeasures received PCM against remote and local controls; review-native makes a new bundle without rewriting original artifacts.",
        "limitations": "Opaque native UI may not expose RTC actor identity. Missing attribution, undecodable/mixed tracks, absent receiver energy/frames or inaccessible CDP remain explicit pending evidence; no producer/local proof is promoted."
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("config-schema", help="Print exact private config and native-review contracts, without producing live evidence")
    bind = sub.add_parser("bind-media-session", help="Bind the actual freshly generated Linux fixtures into a new private config")
    bind.add_argument("--config", type=Path, required=True); bind.add_argument("--session", type=Path, required=True)
    bind.add_argument("--out", type=Path, required=True)
    bind.add_argument("--run-plan", type=Path, required=True, help="Exact fresh run plan path printed by commands")
    approve = sub.add_parser("approve-media", help="Use actual plan roots for an explicit parent-verified local sandbox approval")
    approve.add_argument("--cli", type=Path, required=True); approve.add_argument("--session", type=Path, required=True)
    approve.add_argument("--renderer-plan", type=Path, required=True); approve.add_argument("--probe-plan", type=Path, required=True)
    approve.add_argument("--out", type=Path, required=True); approve.add_argument("--parent-verified", required=True)
    init = sub.add_parser("init")
    init.add_argument("--config", type=Path, required=True); init.add_argument("--ledger", type=Path, required=True)
    init.add_argument("--existing-e2e", type=Path); init.add_argument("--offline", choices=("linux", "windows"), action="append", default=[])
    init.add_argument("--retry-after", type=int, default=900)
    plan = sub.add_parser("commands")
    plan.add_argument("--config", type=Path, required=True); plan.add_argument("--client", choices=("linux", "windows"), required=True)
    plan.add_argument("--workspace", required=True)
    observation = sub.add_parser("observe")
    observation.add_argument("--config", type=Path, required=True); observation.add_argument("--client", choices=("linux", "windows"), required=True)
    observation.add_argument("--pid", type=int, required=True); observation.add_argument("--out", type=Path, required=True)
    update = sub.add_parser("update")
    update.add_argument("--ledger", type=Path, required=True); update.add_argument("--client", choices=("linux", "windows"), required=True)
    update.add_argument("--observation", type=Path, required=True)
    pending = sub.add_parser("pending")
    pending.add_argument("--ledger", type=Path, required=True); pending.add_argument("--client", choices=("linux", "windows"), required=True)
    pending.add_argument("--offline", action="store_true"); pending.add_argument("--reason", required=True)
    pending.add_argument("--retry-after", type=int, default=900)
    reconfigure = sub.add_parser("reconfigure")
    reconfigure.add_argument("--ledger", type=Path, required=True); reconfigure.add_argument("--config", type=Path, required=True)
    request = sub.add_parser("request")
    request.add_argument("--ledger", type=Path, required=True); request.add_argument("--client", choices=("linux", "windows"), required=True)
    request.add_argument("--collector", choices=("cdp", "windows-native"), required=True)
    request.add_argument("--cdp"); request.add_argument("--target-id"); request.add_argument("--hwnd", type=int)
    request.add_argument("--electron-web-contents-id", type=int, help="Linux only: read-only collection through the already-running Electron main inspector")
    request.add_argument("--seconds", type=int, choices=range(1, 31), default=5); request.add_argument("--out", type=Path, required=True)
    collection = sub.add_parser("collect")
    collection.add_argument("--request", type=Path, required=True); collection.add_argument("--out", type=Path, required=True)
    helper = sub.add_parser("collect-helper")
    helper.add_argument("--config", type=Path, required=True); helper.add_argument("--client", choices=("windows",), required=True)
    helper.add_argument("--pid", type=int, required=True); helper.add_argument("--kind", choices=("audio", "video"), required=True)
    helper.add_argument("--lease", type=Path, required=True); helper.add_argument("--out", type=Path, required=True)
    inspection = sub.add_parser("retain-windows-inspection", help="Retain the actual no-Start WASAPI inspector; never execute capture")
    inspection.add_argument("--config", type=Path, required=True); inspection.add_argument("--receipt", type=Path, required=True)
    inspection.add_argument("--out", type=Path, required=True)
    filetime = sub.add_parser("sdk-filetime", help="Convert an actual observed Windows app start_id into the receiver's pinned FILETIME")
    filetime.add_argument("--observation", type=Path, required=True); filetime.add_argument("--out", type=Path, required=True)
    audio = sub.add_parser("attach-native-audio")
    audio.add_argument("--bundle", type=Path, required=True); audio.add_argument("--lease", type=Path); audio.add_argument("--receiver-receipt", type=Path)
    audio.add_argument("--out", type=Path, required=True)
    review = sub.add_parser("review-native")
    review.add_argument("--bundle", type=Path, required=True); review.add_argument("--review", type=Path, required=True); review.add_argument("--out", type=Path, required=True)
    retain = sub.add_parser("retain-linux")
    retain.add_argument("--config", type=Path, required=True); retain.add_argument("--receipt", type=Path, required=True); retain.add_argument("--out", type=Path, required=True)
    imported = sub.add_parser("ingest")
    imported.add_argument("--ledger", type=Path, required=True); imported.add_argument("--bundle", type=Path, required=True)
    status = sub.add_parser("status"); status.add_argument("--ledger", type=Path, required=True)
    demo = sub.add_parser("offline-scenario"); demo.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if hasattr(args, "retry_after"):
        verify.require(1 <= args.retry_after <= 3600, "Pending retry must be bounded to 1..3600 seconds; never waits automatically")
    command = args.command
    if command == "config-schema":
        result = config_contract()
    elif command == "bind-media-session":
        result = bind_media_session(config_from(args.config), args.session, args.run_plan); new_json(args.out, result)
    elif command == "approve-media":
        result = approve_media(args)
    elif command == "init":
        result = initialize(config_from(args.config), args.ledger, args.offline, args.retry_after, args.existing_e2e)
    elif command == "commands":
        result = commands(config_from(args.config), args.client, args.workspace, args.config)
    elif command == "observe":
        result = observe(config_from(args.config), args.client, args.pid); new_json(args.out, result)
    elif command in ("update", "pending", "reconfigure"):
        with ledger_lock(args.ledger):
            ledger = verify.load_json(args.ledger / "ledger.json")
            if command == "reconfigure":
                config = config_from(args.config)
                verify.require(config["run_id"] == ledger["run_id"], "A different test run requires a new ledger")
                ledger["config"] = config
            else:
                state = ledger["clients"][args.client]
                if command == "pending":
                    if args.offline: state["availability"] = "offline"
                    state["human_step"] = args.reason
                    state["retry_after"] = time.time() + args.retry_after
                else:
                    observation = verify.load_json(args.observation)
                    verify.require(observation.get("schema") == "tier0-client-observation/v1", "Use an actual metadata observation")
                    verify.identity_key(observation)
                    verify.require(observation["run_id"] == ledger["run_id"]
                                   and observation["client_id"] == ledger["config"]["clients"][args.client]["client_id"]
                                   and observation["client_config_sha256"] == verify.client_config_hash(ledger["config"], args.client),
                                   "Observation run/client/config mismatch")
                    verify.require(0 <= time.time() - observation["observed_at"] <= ledger["config"]["max_observation_age_seconds"], "Observation already stale")
                    state.update(availability="online", observation=observation, human_step=None, retry_after=None)
            save_ledger(args.ledger, ledger, {"event": command, "client": getattr(args, "client", None)})
            result = verify.evaluate(ledger, args.ledger)
    elif command == "request":
        result = make_request(verify.load_json(args.ledger / "ledger.json"), args.client, args); new_json(args.out, result)
    elif command == "collect":
        result = collect(args.request, args.out)
    elif command == "collect-helper":
        result = collect_helper(config_from(args.config), args.client, args.pid, args.kind, args.lease, args.out)
    elif command == "retain-windows-inspection":
        result = retain_windows_inspection(config_from(args.config), args.receipt, args.out)
    elif command == "sdk-filetime":
        result = sdk_filetime(args.observation); new_json(args.out, result)
    elif command == "attach-native-audio":
        result = attach_audio(args.bundle, args.out, lease=args.lease, receiver_receipt=args.receiver_receipt)
    elif command == "review-native":
        receipt, original = verify.read_bundle(args.bundle)
        verify.require(receipt["kind"] == "windows-native", "Native review only applies to actual native capture")
        review_data = verify.load_json(args.review)
        verify.require(review_data.get("artifact_sha256") == receipt["files"], "Review must cite every original artifact hash")
        receipt, root = copy_bundle(original, args.out)
        shutil.copyfile(args.review, root / "native-review.json")
        result = seal_copy(receipt, root)
    elif command == "retain-linux":
        result = retain_linux(config_from(args.config), "linux", args.receipt, args.out)
    elif command == "ingest":
        result = ingest(args.ledger, args.bundle)
    elif command == "status":
        result = verify.evaluate(verify.load_json(args.ledger / "ledger.json"), args.ledger)
    else:
        result = offline_scenario(args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if command == "collect" and not result["collector_completed"]: return 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print("REFUSED: " + str(error), file=sys.stderr)
        raise SystemExit(2)
