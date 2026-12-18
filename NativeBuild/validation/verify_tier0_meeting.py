#!/usr/bin/env python3
"""Strict, offline evaluation of retained Tier-0 meeting observations.

No network, UI, microphone, camera, permission or account operations occur here.
`self-test` exercises synthetic regression records only; it is not peer proof.
"""

import argparse
import copy
import datetime
import hashlib
import ipaddress
import json
import math
import re
from pathlib import Path
from urllib.parse import urlparse
import struct
import sys
import time
import unittest

SCHEMA = "tier0-meeting-ledger/v1"
BUNDLE_SCHEMA = "tier0-meeting-bundle/v1"
IDENTITY_FIELDS = ("client_id", "run_id", "boot_id", "host", "process", "build_sha256",
                   "source_sha256", "devices_sha256", "client_config_sha256")
KINDS = ("audio", "video")
RECEIVER_BACKEND = "fixed-steam-wasapi-loopback/v2"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_json(path):
    def reject(value):
        raise ValueError("Non-finite JSON number: " + value)
    return json.loads(Path(path).read_text(encoding="utf-8-sig"), parse_constant=reject)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def value_hash(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def identity_key(identity):
    require(isinstance(identity, dict), "Missing observed process identity")
    for key in IDENTITY_FIELDS:
        require(identity.get(key) not in (None, "", {}), "Missing identity field: " + key)
    process = identity["process"]
    require(type(process.get("pid")) is int and process["pid"] > 0 and process.get("start_id")
            and process.get("executable_sha256"), "Incomplete PID/start/executable binding")
    return {key: identity[key] for key in IDENTITY_FIELDS}


def same_identity(left, right):
    return identity_key(left) == identity_key(right)


def client_config_hash(config, client):
    return value_hash(config["clients"][client])


def confined(root, relative):
    require(isinstance(relative, str) and relative and "\\" not in relative,
            "Artifact names must be relative POSIX paths")
    path = Path(relative)
    require(not path.is_absolute() and ".." not in path.parts, "Artifact escapes bundle")
    target = root / path
    require(target.resolve().is_relative_to(root.resolve()), "Artifact symlink escapes bundle")
    require(target.is_file() and not target.is_symlink(), "Missing/non-regular artifact: " + relative)
    return target


def read_bundle(directory, expected_hash=None):
    root = Path(directory)
    receipt_path = root / "receipt.json"
    if expected_hash:
        require(file_hash(receipt_path) == expected_hash, "Retained receipt changed")
    receipt = load_json(receipt_path)
    require(receipt.get("schema") == BUNDLE_SCHEMA, "Unsupported evidence bundle")
    require(isinstance(receipt.get("files"), dict) and receipt["files"], "Empty evidence bundle")
    for name, digest in receipt["files"].items():
        require(file_hash(confined(root, name)) == digest, "Artifact hash mismatch: " + name)
    return receipt, root


def active_identity(ledger, client, now):
    state = ledger["clients"][client]
    availability = state.get("availability")
    require(availability == "online", "Client offline: pending deployment/peer step" if availability == "offline"
            else "Client availability not yet observed: actual host metadata required")
    observation = state.get("observation")
    identity_key(observation)
    require(observation["run_id"] == ledger["run_id"], "Run identity changed")
    require(observation["client_id"] == ledger["config"]["clients"][client]["client_id"], "Wrong client")
    require(observation["client_config_sha256"] == client_config_hash(ledger["config"], client),
            "Client configuration changed; refresh only this client's observation")
    age = now - observation["observed_at"]
    require(0 <= age <= ledger["config"]["max_observation_age_seconds"],
            "Fresh boot/run observation required; old permission state is not an admission gate")
    return observation


def validate_live_bundle(receipt, ledger, client, now):
    require(receipt.get("client") == client and receipt.get("run_id") == ledger["run_id"], "Wrong run/client")
    require(receipt.get("proof_scope") == "real-two-peer", "Local/regression evidence is not peer proof")
    require(receipt.get("kind") in ("cdp", "windows-native"), "Producer/local capture is not a receiver")
    require(receipt.get("collector_completed") is True,
            "Collector failed; partial artifacts are not acceptance: " + str(receipt.get("error") or "completion not observed"))
    own = active_identity(ledger, client, now)
    require(same_identity(receipt["identity"], own), "Stale boot/run/build/device/source evidence")
    require(same_identity(receipt["identity"], receipt["identity_after"]), "Identity changed during collection")
    start, end = receipt.get("started_at"), receipt.get("ended_at")
    require(number(start) and number(end) and start < end <= now + 2, "Invalid collection window")
    require(1 <= end - start <= 120, "Observation window must be finite (1..120 seconds)")
    require(now - end <= ledger["config"]["max_evidence_age_seconds"], "Evidence window expired")
    peer = next(key for key in ledger["clients"] if key != client)
    require(same_identity(receipt["peer_identity"], active_identity(ledger, peer, now)),
            "Peer reboot/run/build/device/source changed")
    return peer


def require_collector_netns(collector, listener, expected):
    values = (collector, listener, expected)
    require(all(isinstance(value, str) and value.startswith("net:[") and value.endswith("]")
                and value[5:-1].isdigit() for value in values)
            and collector == listener == expected,
            "CDP_NAMESPACE_MISMATCH: collector=" + str(collector) + ", listener=" + str(listener) + ", expected=" + str(expected))
    return {"collector": collector, "listener": listener, "expected": expected}


def validate_cdp_provenance(receipt, root, observations):
    require("cdp-binding.json" in receipt["files"] and "request.json" in receipt["files"], "Missing actual CDP listener binding")
    binding = load_json(root / "cdp-binding.json")
    request = load_json(root / "request.json")
    process = receipt["identity"]["process"]
    require(binding.get("schema") == "tier0-cdp-binding/v1" and binding.get("endpoint") == request.get("cdp")
            and binding.get("listener_pid") == process["pid"] and binding.get("platform") == receipt["client"]
            and observations.get("target_id") == request.get("target_id"), "CDP target/listener provenance mismatch")
    if receipt["client"] == "linux":
        namespaces = binding.get("network_namespaces", {})
        checked = require_collector_netns(namespaces.get("collector"), namespaces.get("listener"), process.get("network_namespace"))
        require(namespaces == checked and observations.get("network_namespaces") == checked,
                "CDP_NAMESPACE_MISMATCH: actual Node collector did not retain the checked listener namespace")
    inspector = observations.get("transport")
    if "electron_web_contents_id" in request:
        require(inspector == "electron-main-inspector/webContents.debugger", "Electron inspector transport provenance mismatch")
        require(type(request["electron_web_contents_id"]) is int
                and request["electron_web_contents_id"] == observations.get("electron_web_contents_id"),
                "Inspector webContents provenance mismatch")
        target = observations.get("target_binding") or {}
        socket = urlparse(target.get("inspector_websocket_url", ""))
        require(target.get("inspector_target_id") == request.get("target_id") and target.get("inspector_target_type") == "node"
                and socket.scheme == "ws" and socket.hostname in ("127.0.0.1", "::1")
                and socket.port == urlparse(request.get("cdp", "")).port and socket.path == "/" + request.get("target_id", ""),
                "Inspector target/socket provenance mismatch")
        require(target.get("debugger_cleanup") == {"attached_by_collector": True, "object_group_released": True, "detached": True},
                "Collector did not complete its owned debugger cleanup")
        documents = []
        for phase in ("before", "after"):
            snapshot = target.get(phase) or {}
            require(snapshot.get("web_contents_id") == request["electron_web_contents_id"]
                    and snapshot.get("origin") == request.get("meeting_origin"),
                    "Inspector webContents/origin provenance mismatch: " + phase)
            main = snapshot.get("main_process") or {}
            require(all(main.get(key) == process.get(key) for key in ("pid", "start_id", "executable", "uid", "network_namespace")),
                    "Inspector main process identity mismatch: " + phase)
            renderer = snapshot.get("renderer_process") or {}
            require(renderer.get("pid") != main.get("pid") and renderer.get("executable") == main.get("executable")
                    and renderer.get("uid") == main.get("uid"), "Inspector renderer process mismatch: " + phase)
            frame = snapshot.get("main_frame") or {}
            require(frame.get("id") and frame.get("loader_id")
                    and str(frame.get("url", "")).startswith(str(request.get("meeting_origin", "")) + "/"),
                    "Inspector main frame is not the actual meeting document: " + phase)
            documents.append(frame)
        require(documents[0] == documents[1], "Meeting document navigated during inspector collection")
    else:
        require(inspector is None and observations.get("electron_web_contents_id") is None
                and observations.get("target_binding") is None,
                "Direct-page collection must not claim an inspector transport")


def validate_linux_route(receipt, root, config):
    spec = config["clients"]["linux"]
    plan = load_json(confined(root, "linux-plan.json"))
    require(plan.get("schema") == "tier0-media-plan/v1" and plan.get("mode") == "run"
            and plan.get("identity") == spec.get("media_session_identity"), "Missing actual contained run/session proof")
    require(plan["identity"]["boot_id"] == receipt["identity"]["boot_id"], "Private graph belongs to an old boot")
    require(plan["sha256"]["fixture"] == spec["sources"]["audio"]["sha256"]
            and plan["sha256"]["video_fixture"] == spec["sources"]["video"]["sha256"], "Wrong private synthetic source")
    boundaries = []
    for phase in ("before", "after"):
        media = load_json(confined(root, "linux-" + phase + "-media.json"))
        require(media.get("schema") == "tier0-media-receipt/v1" and media.get("identity") == plan["identity"]
                and media.get("plan_sha256") == file_hash(root / "linux-plan.json")
                and media.get("peer_acceptance") is False, "Actual live graph identity/plan mismatch")
        ready = (media.get("graph") or {}).get("ready")
        require(isinstance(ready, dict) and ready.get("identity") == plan["identity"], "Private graph was not actually ready")
        events_path = confined(root, "linux-" + phase + "-events.jsonl")
        events = [json.loads(line) for line in events_path.read_text().splitlines() if line]
        require(events and not any(event.get("event") in ("error", "inside_closed", "closed") for event in events),
                "Private runtime already failed/closed during receiver collection")
        starts = [event for event in events if event.get("event") == "app_started"]
        boundary = [event for event in events if event.get("event") == "boundary"]
        require(len(starts) == 1 and len(boundary) == 1 and boundary[0].get("passed") is True,
                "Actual contained app admission/boundary event is absent")
        process = receipt["identity"]["process"]
        require(starts[0].get("pid") == process["pid"] and str(starts[0].get("start_ticks")) == process["start_id"]
                and starts[0].get("executable") == process["executable"], "Observed app is not the admitted private-route process")
        require(boundary[0].get("private_mount_user_ipc_network") is True
                and boundary[0].get("external_proc_denied") is True and boundary[0].get("video"),
                "Private media/device boundary is not established")
        boundaries.append(boundary[0]["video"])
    require(boundaries[0] == boundaries[1], "Virtual video device identity changed during collection")


def validate_membership(samples, config, client):
    require(isinstance(samples, list) and len(samples) >= 2, "Two actual membership observations required")
    own = config["clients"][client]["participant_id"]
    peer = next(value["participant_id"] for key, value in config["clients"].items() if key != client)
    require(own != peer, "Endpoints cannot be the same participant")
    session = samples[0].get("session_key")
    rtc_user = samples[0].get("rtc_user_id")
    require(session and rtc_user, "Missing actual room session/RTC identity")
    for sample in samples:
        require(sample.get("joined") is True and sample.get("room_joined") is True
                and sample.get("connection") == "CONNECTED", "Join request/readiness is not actual membership")
        require(sample.get("meeting_id") == config["meeting_id"] and sample.get("self_participant_id") == own,
                "Wrong meeting/self membership")
        require(sample.get("session_key") == session and sample.get("rtc_user_id") == rtc_user,
                "Meeting session/RTC actor changed")
        roster = sample.get("roster", [])
        require(own in roster and peer in roster, "Both actual peers must be in the received roster")
        require(sample.get("origin") == config["meeting_origin"], "Wrong meeting origin")
    require(samples[-1]["at"] - samples[0]["at"] >= 1, "Membership samples are not temporally separated")
    return {"session_key": session, "rtc_user_id": rtc_user}


def changed(first, last, key, minimum=0):
    a, b = first.get(key), last.get(key)
    return number(a) and number(b) and b - a > minimum


def nonlocal_address(value):
    try:
        address = ipaddress.ip_address(value)
    except (ValueError, TypeError):
        return False  # An unresolved/missing candidate does not establish a non-loopback transport.
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    return not (address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast)


def transport_ok(stream):
    transport = stream.get("transport", {})
    return (transport.get("dtls_state") == "connected" and transport.get("pair_state") == "succeeded"
            and transport.get("nominated") is True and nonlocal_address(transport.get("remote_address")))


def matching_streams(first, last, direction, kind, peer=None):
    fields = ("track_id", "ssrc", "rtc_user_id")
    for left in first.get(direction, []):
        if left.get("kind") != kind or (peer is not None and left.get("rtc_user_id") != peer):
            continue
        for right in last.get(direction, []):
            if right.get("kind") == kind and all(left.get(key) == right.get(key) and left.get(key) not in (None, "") for key in fields):
                yield left, right


def cdp_transmit(samples, config, client, kind):
    first, last = samples[0], samples[-1]
    input_key = "audioinput" if kind == "audio" else "videoinput"
    selected = config["clients"][client]["devices"][input_key]
    require(selected and selected not in ("default", "communications"), "Default/physical fallback is forbidden")
    for sample in samples:
        require(sample.get("selected_devices", {}).get(input_key) == selected, "Wrong selected source device")
    for left, right in matching_streams(first, last, "outbound", kind, first["rtc_user_id"]):
        if all(item.get("ready_state") == "live" and item.get("enabled") is True
               and item.get("device_id") == selected and item.get("local") is True for item in (left, right)):
            if changed(left, right, "bytesSent") and changed(left, right, "packetsSent"):
                return
    raise ValueError("No advancing outbound track bound to the exact selected source")


def cdp_receive(samples, sender_rtc, kind):
    first, last = samples[0], samples[-1]
    require(sender_rtc and sender_rtc != first["rtc_user_id"], "Local loopback cannot be the peer")
    for left, right in matching_streams(first, last, "inbound", kind, sender_rtc):
        if not all(item.get("remote") is True and item.get("binding") == "hrtc-user-ssrc-receiver-track"
                   and item.get("stats_type") == "inbound-rtp" and item.get("ready_state") == "live"
                   and transport_ok(item) for item in (left, right)):
            continue
        if not (changed(left, right, "bytesReceived") and changed(left, right, "packetsReceived")):
            continue
        if kind == "audio":
            if changed(left, right, "totalAudioEnergy") and changed(left, right, "totalSamplesDuration"):
                return
        elif changed(left, right, "framesDecoded", 1):
            for a in left.get("surfaces", []):
                for b in right.get("surfaces", []):
                    if (a.get("element") == b.get("element") and all(surface.get("visible") is True
                            and surface.get("paused") is False and surface.get("width", 0) > 0
                            and surface.get("height", 0) > 0 for surface in (a, b))
                            and changed(a, b, "frames", 1)):
                        return
    raise ValueError("No advancing, decoded, direction-bound remote " + kind + " receiver" +
                     (" with a visible advancing surface" if kind == "video" else " with decoded nonzero energy"))


def bmp_region(path, roi):
    data = Path(path).read_bytes()
    require(data[:2] == b"BM" and len(data) >= 54, "Native surface must be an actual BMP")
    offset = struct.unpack_from("<I", data, 10)[0]
    header, width, signed_height, planes, bits, compression = struct.unpack_from("<IiiHHI", data, 14)
    height = abs(signed_height)
    require(header >= 40 and planes == 1 and bits in (24, 32) and compression == 0 and width > 0 and height > 0,
            "Unsupported native BMP layout")
    require(isinstance(roi, list) and len(roi) == 4 and all(type(v) is int for v in roi), "Exact native remote-tile ROI required")
    x, y, w, h = roi
    require(x >= 0 and y >= 0 and w >= 16 and h >= 16 and x + w <= width and y + h <= height, "ROI outside actual window")
    pixel = bits // 8
    stride = ((width * bits + 31) // 32) * 4
    require(len(data) >= offset + stride * height, "Truncated BMP")
    # Sample a bounded grid; exclude alpha, borders, cursors and unrelated UI via the reviewed remote-tile ROI.
    pixels = bytearray()
    for row in range(y, y + h, max(1, h // 64)):
        stored = height - 1 - row if signed_height > 0 else row
        for col in range(x, x + w, max(1, w // 64)):
            pos = offset + stored * stride + col * pixel
            pixels.extend(data[pos:pos + 3])
    return bytes(pixels)


def native_review(receipt, root, config, client):
    require("native-review.json" in receipt["files"], "Native capture retained; human peer/roster/source review is pending")
    review = load_json(root / "native-review.json")
    require(review.get("schema") == "tier0-native-review/v1" and review.get("reviewer")
            and review.get("basis") == "actual-captured-window-and-source-markers", "Explicit human native-window review required")
    require(review.get("run_id") == receipt["run_id"] and review.get("client") == client,
            "Native review run/client mismatch")
    require(receipt["ended_at"] <= review.get("reviewed_at", 0), "Review predates the captured evidence")
    captured = {key: value for key, value in receipt["files"].items() if key != "native-review.json"}
    require(review.get("artifact_sha256") == captured, "Review is not bound to every actual collected artifact")
    native = load_json(root / "native.json")
    frames = native.get("frames", [])
    require(len(frames) == 2 and frames[1]["at"] - frames[0]["at"] >= 1,
            "Two separately captured native frames required")
    for frame in frames:
        require(frame["path"] in captured and frame["pid"] == receipt["identity"]["process"]["pid"],
                "Native window is not owned by the observed app")
        require(frame["process_start"] == receipt["identity"]["process"]["start_id"], "Window process lifetime mismatch")
        require(receipt["started_at"] <= frame["at"] <= receipt["ended_at"] and frame.get("print_window_reported") is True,
                "Native frame is stale/outside the bound collection window")
    membership = review.get("membership", {})
    peer = next(key for key in config["clients"] if key != client)
    require(membership.get("meeting_id") == config["meeting_id"] and membership.get("joined") is True
            and membership.get("self_participant_id") == config["clients"][client]["participant_id"]
            and membership.get("peer_participant_id") == config["clients"][peer]["participant_id"],
            "Native review does not establish both actual members")
    require(membership.get("evidence") == [frame["path"] for frame in frames]
            and membership.get("rtc_user_id") and membership.get("session_key")
            and membership.get("rtc_identity_basis") == "actual-peer-binding"
            and membership.get("rtc_identity_evidence") in captured,
            "Native membership/RTC attribution must cite actual retained identity evidence, never a guessed actor ID")
    return review, frames


def native_transmit(receipt, review, config, client, kind):
    proof = review.get("transmit", {}).get(kind, {})
    key = "audioinput" if kind == "audio" else "videoinput"
    citations = proof.get("evidence", [])
    require(isinstance(citations, list) and citations and all(name in receipt["files"] and
            (name.endswith(".bmp") or name in ("uia-0.json", "uia-1.json")) for name in citations),
            "Source-selection review must cite actual captured UI, not a request/config or producer assertion")
    require(proof.get("selected_device") == config["clients"][client]["devices"][key]
            and proof.get("source_sha256") == config["clients"][client]["sources"][kind]["sha256"]
            and proof.get("actual_app_selection_observed") is True,
            "Native exact app source selection is not established")


_UTC_SECONDS = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\.(\d{7})Z")


def utc_epoch(value, label):
    """Parse the V2 receiver receipts' actual sub-millisecond UTC timestamps."""
    require(isinstance(value, str), "V2 receiver " + label + " must be an explicit UTC timestamp string")
    match = _UTC_SECONDS.fullmatch(value)
    require(match is not None, "V2 receiver " + label + " is not the pinned sub-millisecond UTC form")
    year, month, day, hour, minute, second, fraction = (int(part) for part in match.groups())
    try:
        moment = datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc)
    except ValueError as error:
        raise ValueError("V2 receiver " + label + " is not a real UTC date") from error
    return moment.timestamp() + fraction * 1e-7


def validate_receiver_receipt_v2(worker, outer, spec):
    """Validate the approved fixed Steam render-endpoint WASAPI loopback receiver.

    Both JSON receipts are recorded facts of one bounded supervisor run. Nothing
    here promotes a helper capture to peer acceptance or invents legacy fields."""
    require(isinstance(worker, dict) and isinstance(outer, dict), "V2 receiver receipts must be JSON objects")
    require(spec.get("native_audio_backend") == RECEIVER_BACKEND, "Receiver receipts do not match the configured V2 backend")
    media = worker.get("media")
    require(isinstance(media, dict), "V2 receiver worker receipt has no actual media record")
    run = spec.get("receiver_run_id")
    require(run and worker.get("run") == run, "V2 receiver capture belongs to another run")
    require(worker.get("mode") == "live" and worker.get("complete") is True, "V2 receiver did not complete its bounded live capture")
    require(worker.get("remoteDecoded") is False and worker.get("permissionRequested") is False,
            "V2 receiver receipt must not claim decoding or permission actions")
    require(worker.get("capability") == "Allowed" and worker.get("exitCode") == 0,
            "V2 receiver capability or exit status mismatch")
    seconds = worker.get("requestedSeconds")
    require(type(seconds) is int and 1 <= seconds <= 30, "V2 receiver seconds outside the bounded 1..30 range")
    endpoint = spec.get("native_audio_endpoints", {}).get("capture")
    require(endpoint and worker.get("endpointId") == endpoint and media.get("endpoint") == endpoint,
            "V2 receiver capture is not the explicitly configured authorized endpoint")
    for role, field in (("receiver_source", "sourceSha256"), ("receiver_wrapper", "wrapperSha256")):
        pinned = spec.get("tools", {}).get(role, {}).get("sha256")
        require(pinned and worker.get(field) == pinned, "V2 receiver helper hash mismatch: " + role)
    wrapper_pid = worker.get("wrapperPid")
    require(type(wrapper_pid) is int and wrapper_pid > 0
            and isinstance(worker.get("wrapperCreationFileTimeUtc"), str) and worker.get("wrapperCreationFileTimeUtc").isdigit(),
            "V2 receiver wrapper identity is unavailable")
    caller = media.get("caller")
    require(isinstance(caller, dict) and caller.get("userDigest") == spec.get("expected_user_digest")
            and caller.get("session") == spec.get("expected_session") and caller.get("elevated") is False
            and caller.get("isAppContainer") is False and caller.get("pid") == wrapper_pid,
            "V2 receiver caller identity mismatch")
    sdk = media.get("sdk")
    require(isinstance(sdk, dict) and type(sdk.get("pid")) is int and sdk.get("pid") > 0
            and isinstance(sdk.get("creationFileTimeUtc"), str) and sdk.get("creationFileTimeUtc").isdigit()
            and isinstance(sdk.get("creationUtc"), str) and sdk.get("creationUtc")
            and isinstance(sdk.get("image"), str) and sdk.get("image")
            and sdk.get("userDigest") == spec.get("expected_user_digest") and sdk.get("session") == spec.get("expected_session")
            and sdk.get("elevated") is False and sdk.get("processHandleRetained") is True,
            "V2 receiver SDK process identity is incomplete")
    started = utc_epoch(media.get("startedUtc"), "startedUtc")
    ended = utc_epoch(media.get("endedUtc"), "endedUtc")
    utc_epoch(worker.get("terminalUtc"), "terminalUtc")
    require(0 < ended - started <= seconds + 2, "V2 receiver capture window is not bounded by its request")
    elapsed = media.get("captureElapsedMs")
    require(type(elapsed) is int and 0 < elapsed <= (seconds + 2) * 1000, "V2 receiver capture elapsed time is unbounded")
    cleanup = media.get("cleanup")
    require(isinstance(cleanup, dict) and cleanup and all(type(value) is int and value == 0 for value in cleanup.values()),
            "V2 receiver did not clean up every owned resource")
    require(media.get("complete") is True and media.get("incomplete") is False and media.get("cleanupClean") is True
            and media.get("stopReason") == "duration" and media.get("remoteDecoded") is False,
            "V2 receiver buffer admission is incomplete or unclean")
    require(media.get("pcmCommitPolicy") == "bounded-memory-until-final-admission-and-cleanup",
            "V2 receiver PCM commit policy changed")
    require(type(media.get("frames")) is int and media["frames"] > 0
            and type(media.get("packets")) is int and media["packets"] > 0, "V2 receiver captured no frames/packets")
    require(type(media.get("silentFrames")) is int and media.get("silentFrames") >= 0
            and type(media.get("timestampErrors")) is int and media.get("timestampErrors") == 0,
            "V2 receiver capture integrity counters are invalid")
    require(type(media.get("wavRate")) is int and 8000 <= media["wavRate"] <= 96000
            and type(media.get("wavChannels")) is int and media.get("wavChannels") in (1, 2),
            "V2 receiver WAV format is outside the bounded matcher contract")
    require(type(media.get("wavBytes")) is int and media["wavBytes"] > 0
            and isinstance(media.get("wavSha256"), str) and len(media["wavSha256"]) == 64
            and isinstance(media.get("wavPath"), str) and media.get("wavPath")
            and isinstance(worker.get("stopPath"), str) and worker.get("stopPath"),
            "V2 receiver capture artifact identity is unavailable")
    require(type(outer.get("deadlineSeconds")) is int and 1 <= outer["deadlineSeconds"] <= 300
            and type(outer.get("gracefulStopSeconds")) is int and 1 <= outer["gracefulStopSeconds"] <= 60,
            "V2 receiver supervisor bounds are invalid")
    require(outer.get("killed") is False and outer.get("timedOut") is False and outer.get("exited") is True
            and outer.get("childExitCode") == 0 and outer.get("terminalPresent") is True
            and outer.get("acceptableTermination") is True and outer.get("remoteDecoded") is False,
            "V2 receiver supervisor termination is not clean and bounded")
    require(outer.get("childPid") == wrapper_pid
            and outer.get("childCreationFileTimeUtc") == worker.get("wrapperCreationFileTimeUtc"),
            "V2 receiver supervisor is not bound to the actual wrapper process")
    require(utc_epoch(outer.get("endedUtc"), "outer endedUtc") >= ended, "V2 receiver supervisor ended before the capture")
    return {"backend": RECEIVER_BACKEND, "run": run, "started_at": started, "ended_at": ended,
            "wav_sha256": media["wavSha256"], "wav_bytes": media["wavBytes"],
            "wav_rate": media["wavRate"], "wav_channels": media["wavChannels"],
            "sdk": {"pid": sdk["pid"], "creation_utc": sdk["creationUtc"]}}


def native_receive(receipt, root, review, frames, config, sender, receiver, kind):
    proof = review.get("receive", {}).get(kind, {})
    require(proof.get("sender") == sender and proof.get("receiver") == receiver
            and proof.get("peer_participant_id") == config["clients"][sender]["participant_id"],
            "Wrong native sender/receiver/peer attribution")
    remote_hash = config["clients"][sender]["sources"][kind]["sha256"]
    local_hash = config["clients"][receiver]["sources"][kind]["sha256"]
    require(remote_hash != local_hash and proof.get("source_sha256") == remote_hash,
            "Peer source must be distinct from the local loopback source")
    if kind == "video":
        expected_marker = config["clients"][sender]["sources"]["video"].get("marker")
        require(proof.get("remote_tile") is True and expected_marker and proof.get("source_marker") == expected_marker
                and proof.get("evidence") == [frame["path"] for frame in frames],
                "Human attribution of both actual configured remote source markers is missing")
        a, b = [bmp_region(confined(root, frame["path"]), proof.get("roi")) for frame in frames]
        require(len(a) == len(b) and a and sum(abs(x - y) > 12 for x, y in zip(a, b)) / len(a) >= 0.01,
                "Reviewed remote tile did not visibly change")
    else:
        require(proof.get("actual_remote_playout_observed") is True, "Microphone/local helper capture alone is not app reception")
        require("audio-match.json" in receipt["files"], "Measured remote audio and local negative control are missing")
        match = load_json(root / "audio-match.json")
        require(match.get("schema") == "tier0-audio-match/v1" and match.get("sender") == sender
                and match.get("receiver") == receiver and match.get("run_id") == receipt["run_id"], "Audio direction/run mismatch")
        require(match.get("reference_sha256") == remote_hash and match.get("local_reference_sha256") == local_hash,
                "Wrong audio source/reference")
        require(match.get("capture_path") in receipt["files"]
                and match.get("capture_sha256") == receipt["files"][match["capture_path"]], "Measured audio file is absent/changed")
        require(receipt["files"].get("remote-reference.wav") == remote_hash
                and receipt["files"].get("local-reference.wav") == local_hash,
                "Both actual reference waveforms must accompany the receiver capture")
        spec = config["clients"][receiver]
        backend = spec.get("native_audio_backend")
        if backend == RECEIVER_BACKEND:
            require(match.get("backend") == RECEIVER_BACKEND, "Audio match does not cite the configured V2 receiver backend")
            worker = load_json(confined(root, "audio-receiver-result.json"))
            outer = load_json(confined(root, "audio-receiver-outer.json"))
            facts = validate_receiver_receipt_v2(worker, outer, spec)
            observed = receipt["identity"]["process"]
            require(facts["sdk"]["pid"] == observed.get("pid")
                    and facts["sdk"]["creation_utc"] == observed.get("start_id"),
                    "V2 receiver capture SDK process is not the observed native app")
            require(facts["wav_sha256"] == match.get("capture_sha256"), "V2 receiver WAV hash does not match the measured capture")
            require(confined(root, match["capture_path"]).stat().st_size == facts["wav_bytes"],
                    "V2 receiver WAV size does not match its recorded bounded buffer")
        elif backend is None:
            worker = load_json(confined(root, "audio-worker-result.json"))
            supervisor = load_json(confined(root, "audio-supervisor-result.json"))
            require(worker.get("run") == spec.get("helper_run_id") == supervisor.get("run")
                    and worker.get("operation") == "capture" and supervisor.get("operation") == "capture"
                    and worker.get("exit_code") == 0 and supervisor.get("exit_code") == 0
                    and worker.get("operation_started") is True and worker.get("buffer_completed") is True
                    and worker.get("explicit_endpoint") == spec.get("native_audio_endpoints", {}).get("capture")
                    and worker.get("capture_wav_sha256") == match["capture_sha256"]
                    and supervisor.get("media_stopped_confirmed") is True
                    and supervisor.get("volume_restoration", {}).get("restored") is True,
                    "Actual bounded native receiver-capture/restoration receipts are incomplete or mismatched")
        else:
            require(False, "Unknown Windows native audio backend: " + str(backend))
        measured = audio_match(root / "remote-reference.wav", root / "local-reference.wav", root / match["capture_path"])
        require(measured["decoded_seconds"] >= 1 and measured["remote_correlation"] >= 0.70
                and measured["local_correlation"] < 0.35, "Audio fails remote match/local-loopback negative control")
        require(frames[0]["at"] <= match.get("capture_started_at", 0) < match.get("capture_ended_at", 0)
                <= frames[-1]["at"], "Audio capture is outside the actual native membership/frame interval")


def audio_match(reference, local_reference, capture):
    import wave
    try:
        import numpy as np
    except ImportError as error:
        raise ValueError("Audio matching requires existing numpy; no install or success fallback") from error

    def pcm(path):
        try:
            with wave.open(str(path), "rb") as stream:
                require(stream.getsampwidth() == 2 and stream.getcomptype() == "NONE" and stream.getnchannels() in (1, 2),
                        "Audio matcher requires actual mono/stereo PCM16 WAV")
                rate = stream.getframerate()
                require(8000 <= rate <= 96000 and 1 <= stream.getnframes() / rate <= 30, "Bounded 1..30-second decoded PCM required")
                data = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype(np.float64)
                return rate, data.reshape(-1, stream.getnchannels()).mean(axis=1)
        except (wave.Error, EOFError) as error:
            raise ValueError("Actual PCM artifact is not a decodable WAV") from error

    rate, recorded = pcm(capture)
    require(float(np.std(recorded)) > 8, "Capture is silent/near-silent")

    def correlation(path):
        sample_rate, samples = pcm(path)
        require(sample_rate == rate, "Reference/capture sample rates differ; no guessed resampling")
        best, n = 0.0, rate
        centered = recorded - recorded.mean()
        energy = np.concatenate(([0.0], np.cumsum(centered * centered)))
        energy = energy[n:] - energy[:-n]
        size = 1 << (len(centered) + n - 2).bit_length()
        spectrum = np.fft.rfft(centered, size)
        for offset in range(0, len(samples) - n + 1, n):
            window = samples[offset:offset + n]
            window = window - window.mean()
            power = float(np.dot(window, window))
            if power <= n * 64:
                continue
            conv = np.fft.irfft(spectrum * np.fft.rfft(window[::-1], size), size)
            numerator = conv[n - 1:len(centered)]
            denominator = np.sqrt(np.maximum(energy * power, 1.0))
            score = float(np.max(np.abs(numerator) / denominator))
            best = max(best, min(score, 1.0))
        return best

    return {"decoded_seconds": len(recorded) / rate, "remote_correlation": correlation(reference),
            "local_correlation": correlation(local_reference)}


def native_initialization_status(record, endpoint, session):
    """Classify the actual initialization-only inspector, never app capture."""
    require(record.get("operation") == "exact-Senary-WASAPI-initialization-only"
            and record.get("phase") == "shared_native_format_initialize", "Unsupported native inspection receipt")
    require(endpoint and record.get("endpoint") == endpoint and record.get("same_user") is True
            and record.get("same_session") is True and record.get("session") == session
            and record.get("elevated") is False, "Native inspection endpoint/interactive identity mismatch")
    require(record.get("capture_started") is False and record.get("default_endpoint_used") is False
            and record.get("volume_changed") is False and record.get("peer_acceptance") is False,
            "Initialization-only receipt must not claim capture, fallback, setting changes or peer acceptance")
    code = int(record["initialize_hresult"], 16)
    require(0 <= code <= 0xffffffff and record.get("initialized") is (code == 0), "Inconsistent initialization result")
    return {"helper_initialization_status": "initialized" if code == 0 else "denied" if code == 0x80070005 else "failed",
            "helper_capture_status": "denied" if code == 0x80070005 else "not-started",
            "application_capture_status": "unmeasured", "capture_started": False,
            "initialize_hresult": record["initialize_hresult"], "native_mix_format": record.get("native_mix_format"),
            "automatic_api_or_device_fallback": False}


def prior_e2e(ledger, root):
    """Read the retained real r46 Tier-0 schema; never rewrite or promote it."""
    result = {name: {"passed": False, "historical": True} for name in ("search", "message", "file")}
    reference = ledger.get("existing_e2e", {})
    try:
        require(reference.get("format") == "welink-r46-tier0", "No supported retained real E2E ledger")
        path = confined(Path(root), reference["path"])
        require(file_hash(path) == reference["sha256"], "Retained original E2E ledger changed")
        record = load_json(path)
        require(record.get("run") == ledger["run_id"], "Historical E2E run mismatch")
        actual_ids = {item["clientId"] for item in record["devices"].values()}
        require(actual_ids == {item["client_id"] for item in ledger["config"]["clients"].values()}, "Historical E2E actors mismatch")
        search = record["search"]
        result["search"]["passed"] = (search.get("status") == "passed"
            and search.get("windowsSelfMatchesApprovedPeer") is True
            and search.get("windowsExactContactNameMatchCount") == 1
            and search.get("windowsExpectedRecipientNameMatches") is True
            and search.get("nonparticipantGroupExcluded") is True
            and all(search.get(key) for key in ("rinaEvidenceReused", "windowsSelfEvidence", "windowsSearchQueryEvidence", "windowsSearchResultEvidence")))
        message = record["message"]
        initial, confirmation, reverse = (message[key] for key in ("initialWindowsRequest", "initialRequestConfirmation", "onlineRoundTrip"))
        result["message"]["passed"] = (message.get("status") == "passed" and message.get("independentEndpointsUsed") is True
            and initial.get("recipientReceiptObserved") is True and initial.get("replyObserved") is True
            and initial.get("textSha256") == initial.get("recipientTextSha256") and bool(initial.get("textSha256"))
            and confirmation.get("echo") == initial.get("nonce") and bool(initial.get("nonce"))
            and confirmation.get("windowsReceivedFullReply") is True and bool(confirmation.get("windowsReceiptEvidence"))
            and reverse.get("windowsReceivedFullRequest") is True and reverse.get("rinaReceivedFullReply") is True
            and bool(reverse.get("windowsRequestReceiptEvidence")) and bool(reverse.get("rinaEvidence")))
        transfer = record["file"]
        fixture, downloaded = transfer["fixtures"]["B"], transfer["receiverDownloadReceipt"]
        result["file"]["passed"] = (transfer.get("status") == "passed" and transfer.get("newRinaReceivedFileCardObserved") is True
            and transfer.get("downloadCompletionObserved") is True and transfer.get("crossPeerHashMatchObserved") is True
            and transfer.get("receiverDestinationAbsentBeforeAction") is True and bool(transfer.get("receiverReceiptPath"))
            and downloaded.get("completionEventObserved") is True and downloaded.get("exists") is True
            and downloaded.get("symlink") is False and downloaded.get("matchesOriginal") is True
            and downloaded.get("sha256") == fixture.get("expectedSha256") == fixture.get("observedSource", {}).get("sha256")
            and bool(downloaded.get("sha256")) and downloaded.get("bytes", 0) > 0
            and downloaded.get("bytes") == fixture.get("expectedBytes") == fixture.get("observedSource", {}).get("bytes"))
    except (OSError, KeyError, TypeError, ValueError) as error:
        for value in result.values():
            value["passed"] = False
            value["reason"] = str(error)
    return result


def observation_interval(candidate):
    receipt, _root, payload, _membership, _identifier = candidate
    observations = payload if receipt["kind"] == "cdp" else payload[1]
    times = [item.get("at") for item in observations]
    require(len(times) >= 2 and all(number(value) for value in times)
            and all(right > left for left, right in zip(times, times[1:])), "Actual observation timestamps must strictly advance")
    require(times[-1] - times[0] >= 1, "Actual roster/frame observations must be separated by at least one second")
    return times[0], times[-1]


def pair_directions(chosen, config, overlap):
    result = {}
    for sender in config["clients"]:
        receiver = next(client for client in config["clients"] if client != sender)
        for kind in KINDS:
            key = sender + "->" + receiver + ":" + kind
            try:
                tx, rx = chosen[sender], chosen[receiver]
                require(tx[3]["rtc_user_id"] != rx[3]["rtc_user_id"], "Same RTC actor/local loopback")
                if tx[0]["kind"] == "cdp":
                    cdp_transmit(tx[2], config, sender, kind)
                else:
                    native_transmit(tx[0], tx[2][0], config, sender, kind)
                if rx[0]["kind"] == "cdp":
                    cdp_receive(rx[2], tx[3]["rtc_user_id"], kind)
                else:
                    native_receive(rx[0], rx[1], *rx[2], config, sender, receiver, kind)
                    if kind == "audio":
                        capture = load_json(rx[1] / "audio-match.json")
                        require(min(overlap[1], capture["capture_ended_at"]) -
                                max(overlap[0], capture["capture_started_at"]) >= 1,
                                "Actual native audio capture does not overlap the sender/receiver observations")
                result[key] = {"passed": True, "sender_evidence": tx[4], "receiver_evidence": rx[4]}
            except (OSError, KeyError, TypeError, ValueError) as error:
                result[key] = {"passed": False, "reason": str(error)}
    return result


def select_evidence_pair(valid, config):
    names = list(config["clients"])
    chosen, overlap, best_score = {}, None, None
    directions = {sender + "->" + receiver + ":" + kind: {"passed": False,
                  "reason": "Actual roster/frame observation intervals from both peers must overlap"}
                  for sender in names for receiver in names if sender != receiver for kind in KINDS}
    compatible = 0
    for left in valid[names[0]]:
        left_start, left_end = observation_interval(left)
        for right in valid[names[1]]:
            right_start, right_end = observation_interval(right)
            current_overlap = (max(left_start, right_start), min(left_end, right_end))
            if current_overlap[1] - current_overlap[0] < 1:
                continue
            compatible += 1
            current = dict(zip(names, (left, right)))
            checked = pair_directions(current, config, current_overlap)
            # Complete current proof wins over a newer partial collection or an
            # earlier equal-time unreviewed bundle. Recency breaks quality ties.
            score = (sum(item["passed"] for item in checked.values()), current_overlap[1], current_overlap[0])
            if best_score is None or score > best_score:
                chosen, directions, overlap, best_score = current, checked, current_overlap, score
    return chosen, directions, {"compatible_pairs_evaluated": compatible, "actual_overlap": overlap,
                                "selection_rule": "most validated directions, then newest actual overlap"}


def evaluate(ledger, root, now=None):
    now = time.time() if now is None else now
    require(ledger.get("schema") == SCHEMA, "Unsupported ledger")
    config = ledger["config"]
    require(len(config["clients"]) == 2 and set(config["clients"]) == set(ledger["clients"]), "Exactly two endpoints required")
    result = {"schema": "tier0-meeting-verdict/v1", "run_id": ledger["run_id"], "evaluated_at": now,
              "scope": "actual two-peer membership and direction-bound decoded audio/video",
              "clients": {}, "membership": {}, "directions": {}, "retained_local_evidence": [],
              "meetingPassedEndToEnd": False, "allFourPassedEndToEnd": False,
              "existingE2ERecords": ledger.get("existing_e2e", {}), "rejected_evidence": []}
    valid = {client: [] for client in config["clients"]}
    for client, state in ledger["clients"].items():
        try:
            active_identity(ledger, client, now)
            reason = None
        except (KeyError, TypeError, ValueError) as error:
            reason = str(error)
        result["clients"][client] = {"availability": state.get("availability", "unknown"), "pending": reason,
                                     "human_step": state.get("human_step"), "retry_after": state.get("retry_after")}
    for item in ledger.get("evidence", []):
        try:
            receipt, directory = read_bundle(Path(root) / item["directory"], item["sha256"])
            if receipt.get("kind") not in ("cdp", "windows-native"):
                local = {"id": item["id"], "kind": receipt["kind"], "client": receipt.get("client"),
                         "peer_acceptance": False, "historical": True, "usable_live_readiness": False}
                for field in ("helper_initialization_status", "helper_capture_status", "application_capture_status", "initialize_hresult"):
                    if field in receipt:
                        local[field] = receipt[field]
                if receipt.get("identity"):
                    try:
                        current = active_identity(ledger, receipt["client"], now)
                        require(same_identity(receipt["identity"], current)
                                and same_identity(receipt["identity"], receipt["identity_after"]), "Local live identity changed")
                        require(receipt.get("collector_completed") is True, "Local collection did not complete")
                        require(0 <= now - receipt["ended_at"] <= config["max_evidence_age_seconds"], "Local live receipt expired")
                        local["usable_live_readiness"] = True
                    except (KeyError, TypeError, ValueError) as error:
                        local["reason"] = str(error)
                result["retained_local_evidence"].append(local)
                continue
            client = receipt["client"]
            validate_live_bundle(receipt, ledger, client, now)
            if client == "linux":
                validate_linux_route(receipt, directory, config)
            if receipt["kind"] == "cdp":
                require("samples.json" in receipt["files"], "Missing actual receiver observations")
                observations = load_json(directory / "samples.json")
                validate_cdp_provenance(receipt, directory, observations)
                samples = observations["samples"]
                membership = validate_membership(samples, config, client)
                require(all(receipt["started_at"] <= sample["at"] <= receipt["ended_at"] for sample in samples),
                        "Samples outside collection window")
                payload = samples
            else:
                review, frames = native_review(receipt, directory, config, client)
                membership = review["membership"]
                payload = (review, frames)
            candidate = (receipt, directory, payload, membership, item["id"])
            _first, last = observation_interval(candidate)
            require(0 <= now - last <= config["max_evidence_age_seconds"], "Actual roster/frame evidence expired")
            valid[client].append(candidate)
        except (OSError, KeyError, TypeError, ValueError) as error:
            result["rejected_evidence"].append({"id": item.get("id"), "reason": str(error)})
    chosen, result["directions"], result["pair_selection"] = select_evidence_pair(valid, config)
    for client in config["clients"]:
        result["membership"][client] = {"passed": client in chosen,
            "reason": None if client in chosen else "Fresh overlapping actual membership observations from both peers are required"}
    result["meetingPassedEndToEnd"] = bool(chosen) and all(item["passed"] for item in result["directions"].values())
    result["prior_operations"] = prior_e2e(ledger, root)
    result["allFourPassedEndToEnd"] = result["meetingPassedEndToEnd"] and all(
        item["passed"] for item in result["prior_operations"].values())
    return result


def regression_samples():
    """In-memory counterexamples, never exported as live evidence."""
    result = []
    for index in (0, 1):
        stream = {"kind": "audio", "track_id": "remote-a", "ssrc": 99, "rtc_user_id": "peer",
                  "remote": True, "binding": "hrtc-user-ssrc-receiver-track", "stats_type": "inbound-rtp",
                  "ready_state": "live", "bytesReceived": index * 1000, "packetsReceived": index * 10,
                  "totalAudioEnergy": index * 0.5, "totalSamplesDuration": index * 2,
                  "transport": {"dtls_state": "connected", "pair_state": "succeeded", "nominated": True,
                                "remote_address": "192.0.2.10"}}
        result.append({"at": 100 + index * 2, "rtc_user_id": "self", "inbound": [stream]})
    return result


def regression_ledger():
    config = {"meeting_id": "regression-room", "meeting_origin": "https://example.invalid",
              "max_observation_age_seconds": 60, "max_evidence_age_seconds": 60,
              "clients": {name: {"client_id": name, "participant_id": name + "-member"} for name in ("linux", "windows")}}
    ledger = {"schema": SCHEMA, "run_id": "regression-only", "config": config, "clients": {}, "evidence": []}
    for name in config["clients"]:
        identity = {key: name + "-" + key for key in IDENTITY_FIELDS}
        identity.update(client_id=name, run_id=ledger["run_id"], observed_at=100,
                        process={"pid": 123, "start_id": name + "-start", "executable_sha256": name + "-image"},
                        client_config_sha256=client_config_hash(config, name))
        ledger["clients"][name] = {"availability": "online", "observation": identity}
    return ledger


def regression_candidates():
    config = regression_ledger()["config"]
    valid = {}
    for client, spec in config["clients"].items():
        spec["devices"] = {"audioinput": client + "-mic", "videoinput": client + "-camera", "audiooutput": client + "-speaker"}
    for client in config["clients"]:
        peer = next(name for name in config["clients"] if name != client)
        samples = regression_samples()
        for index, sample in enumerate(samples):
            sample.update(at=100 + index * 10, rtc_user_id=client + "-rtc", joined=True, room_joined=True,
                          connection="CONNECTED", meeting_id=config["meeting_id"], origin=config["meeting_origin"],
                          self_participant_id=client + "-member", session_key=client + "-session",
                          roster=["linux-member", "windows-member"], selected_devices=config["clients"][client]["devices"])
            audio = sample["inbound"][0]
            audio["rtc_user_id"] = peer + "-rtc"
            video = {**copy.deepcopy(audio), "kind": "video", "track_id": "remote-video", "ssrc": 100,
                     "framesDecoded": 10 + index * 5,
                     "surfaces": [{"element": "video:0", "visible": True, "paused": False,
                                   "width": 320, "height": 180, "frames": 10 + index * 5}]}
            sample["inbound"].append(video)
            sample["outbound"] = [{"kind": kind, "track_id": client + "-" + kind, "ssrc": 200 + position,
                "rtc_user_id": client + "-rtc", "local": True, "ready_state": "live", "enabled": True,
                "device_id": config["clients"][client]["devices"]["audioinput" if kind == "audio" else "videoinput"],
                "bytesSent": index * 1000, "packetsSent": index * 10} for position, kind in enumerate(KINDS)]
        receipt = {"kind": "cdp", "started_at": 80, "ended_at": 150}
        valid[client] = [(receipt, Path("."), samples, validate_membership(samples, config, client), client + "-complete")]
    return config, valid


class EvidenceRegressions(unittest.TestCase):
    def test_actual_direction_counters(self):
        cdp_receive(regression_samples(), "peer", "audio")

    def test_wrong_peer(self):
        with self.assertRaises(ValueError):
            cdp_receive(regression_samples(), "unrelated", "audio")

    def test_wrong_direction(self):
        samples = regression_samples()
        for sample in samples:
            sample["inbound"][0]["stats_type"] = "outbound-rtp"
        with self.assertRaises(ValueError):
            cdp_receive(samples, "peer", "audio")

    def test_local_loopback_as_peer(self):
        samples = regression_samples()
        for sample in samples:
            sample["inbound"][0]["rtc_user_id"] = "self"
        with self.assertRaises(ValueError):
            cdp_receive(samples, "self", "audio")

    def test_loopback_transport(self):
        samples = regression_samples()
        for sample in samples:
            sample["inbound"][0]["transport"]["remote_address"] = "127.0.0.1"
        with self.assertRaises(ValueError):
            cdp_receive(samples, "peer", "audio")

    def test_nonzero_bytes_without_reception(self):
        samples = regression_samples()
        samples[1]["inbound"] = copy.deepcopy(samples[0]["inbound"])
        with self.assertRaises(ValueError):
            cdp_receive(samples, "peer", "audio")

    def test_silence_is_not_decoded_peer_audio(self):
        samples = regression_samples()
        samples[1]["inbound"][0]["totalAudioEnergy"] = 0
        with self.assertRaises(ValueError):
            cdp_receive(samples, "peer", "audio")

    def test_track_replacement_is_not_counter_progress(self):
        samples = regression_samples()
        samples[1]["inbound"][0]["track_id"] = "other"
        with self.assertRaises(ValueError):
            cdp_receive(samples, "peer", "audio")

    def test_boot_run_build_device_source_staleness(self):
        base = {name: name for name in IDENTITY_FIELDS}
        base["process"] = {"pid": 12, "start_id": "one", "executable_sha256": "hash"}
        for field in IDENTITY_FIELDS:
            stale = copy.deepcopy(base)
            stale[field] = {"pid": 12, "start_id": "two", "executable_sha256": "hash"} if field == "process" else "changed"
            self.assertFalse(same_identity(base, stale), field)

    def test_video_requires_visible_advancing_surface(self):
        samples = regression_samples()
        for index, sample in enumerate(samples):
            stream = sample["inbound"][0]
            stream.update(kind="video", framesDecoded=10 + index * 5,
                          surfaces=[{"element": "video:0", "visible": True, "paused": False,
                                     "width": 320, "height": 180, "frames": 10 + index * 5}])
        cdp_receive(samples, "peer", "video")
        samples[1]["inbound"][0]["surfaces"][0]["visible"] = False
        with self.assertRaises(ValueError):
            cdp_receive(samples, "peer", "video")

    def test_stale_live_receipt_after_reboot_or_build_change(self):
        ledger = regression_ledger()
        receipt = {"client": "linux", "run_id": ledger["run_id"], "proof_scope": "real-two-peer", "kind": "cdp",
                   "collector_completed": True, "started_at": 101, "ended_at": 105,
                   "identity": copy.deepcopy(ledger["clients"]["linux"]["observation"]),
                   "identity_after": copy.deepcopy(ledger["clients"]["linux"]["observation"]),
                   "peer_identity": copy.deepcopy(ledger["clients"]["windows"]["observation"])}
        validate_live_bundle(receipt, ledger, "linux", 110)
        for endpoint in ("linux", "windows"):
            for field in ("boot_id", "build_sha256", "source_sha256", "devices_sha256"):
                changed_ledger = copy.deepcopy(ledger)
                changed_ledger["clients"][endpoint]["observation"][field] = "new-live-identity"
                with self.assertRaises(ValueError, msg=endpoint + "/" + field):
                    validate_live_bundle(receipt, changed_ledger, "linux", 110)

    def test_offline_peer_does_not_freeze_other_client(self):
        ledger = regression_ledger()
        ledger["clients"]["linux"].update(availability="offline", human_step="old permission dialog expired", retry_after=120)
        active_identity(ledger, "windows", 110)
        with self.assertRaises(ValueError):
            active_identity(ledger, "linux", 110)
        ledger["clients"]["linux"]["availability"] = "online"
        ledger["clients"]["linux"]["observation"]["boot_id"] = "fresh-reboot"
        active_identity(ledger, "linux", 110)  # No obsolete permission freeze.

    def test_expired_observation_cannot_be_relabelled_current(self):
        with self.assertRaises(ValueError):
            active_identity(regression_ledger(), "linux", 161)

    def test_join_request_and_wrong_roster_are_not_membership(self):
        config = regression_ledger()["config"]
        samples = [{"at": 100 + index * 2, "joined": True, "room_joined": True, "connection": "CONNECTED",
                    "meeting_id": config["meeting_id"], "origin": config["meeting_origin"],
                    "self_participant_id": "linux-member", "session_key": "room-lifetime", "rtc_user_id": "linux-rtc",
                    "roster": ["linux-member", "windows-member"]} for index in (0, 1)]
        validate_membership(samples, config, "linux")
        samples[1]["joined"] = False
        with self.assertRaises(ValueError):
            validate_membership(samples, config, "linux")
        samples[1]["joined"] = True
        samples[1]["roster"] = ["linux-member", "unrelated-member"]
        with self.assertRaises(ValueError):
            validate_membership(samples, config, "linux")

    def test_empty_or_producer_only_evidence_never_passes_all_four(self):
        verdict = evaluate(regression_ledger(), Path("."), now=110)
        self.assertFalse(verdict["meetingPassedEndToEnd"])
        self.assertFalse(verdict["allFourPassedEndToEnd"])
        ledger = regression_ledger()
        receipt = {"client": "linux", "run_id": ledger["run_id"], "proof_scope": "real-two-peer", "kind": "linux-local-media"}
        with self.assertRaises(ValueError):
            validate_live_bundle(receipt, ledger, "linux", 110)

    def test_audio_correlation_recomputes_actual_pcm_and_local_control(self):
        import tempfile
        import wave
        with tempfile.TemporaryDirectory(prefix="tier0-audio-regression-") as temporary:
            paths = []
            for frequency in (719, 1327):
                path = Path(temporary) / (str(frequency) + ".wav")
                with wave.open(str(path), "wb") as stream:
                    stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(8000)
                    stream.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(i * frequency * math.tau / 8000))) for i in range(16000)))
                paths.append(path)
            remote = audio_match(paths[0], paths[1], paths[0])
            self.assertGreaterEqual(remote["remote_correlation"], 0.70)
            self.assertLess(remote["local_correlation"], 0.35)
            loopback = audio_match(paths[0], paths[1], paths[1])
            self.assertLess(loopback["remote_correlation"], 0.35)
            self.assertGreaterEqual(loopback["local_correlation"], 0.70)

    def test_native_initializer_denial_is_not_application_capture_failure(self):
        record = {"operation": "exact-Senary-WASAPI-initialization-only", "phase": "shared_native_format_initialize",
                  "endpoint": "explicit-test-endpoint", "same_user": True, "same_session": True, "session": 1,
                  "elevated": False, "capture_started": False, "default_endpoint_used": False, "volume_changed": False,
                  "peer_acceptance": False, "initialize_hresult": "0x80070005", "initialized": False}
        status = native_initialization_status(record, "explicit-test-endpoint", 1)
        self.assertEqual(status["helper_capture_status"], "denied")
        self.assertEqual(status["application_capture_status"], "unmeasured")
        self.assertFalse(status["automatic_api_or_device_fallback"])
        with self.assertRaises(ValueError):
            native_initialization_status(record, "other-device", 1)
        record.update(initialize_hresult="0x00000000", initialized=True)
        status = native_initialization_status(record, "explicit-test-endpoint", 1)
        self.assertEqual(status["helper_capture_status"], "not-started")
        self.assertEqual(status["application_capture_status"], "unmeasured")
        record["capture_started"] = True
        with self.assertRaises(ValueError):
            native_initialization_status(record, "explicit-test-endpoint", 1)

    def test_disjoint_actual_observations_do_not_overlap_via_collection_envelopes(self):
        config, valid = regression_candidates()
        later = copy.deepcopy(valid["windows"][0])
        for sample in later[2]: sample["at"] += 20
        valid["windows"] = [later]
        chosen, directions, selection = select_evidence_pair(valid, config)
        self.assertFalse(chosen)
        self.assertEqual(selection["compatible_pairs_evaluated"], 0)
        self.assertFalse(any(item["passed"] for item in directions.values()))
        # Native wrappers can likewise begin long before the first PrintWindow.
        native = ({"kind": "windows-native", "started_at": 80, "ended_at": 150}, Path("."),
                  ({}, [{"at": 120}, {"at": 130}]), later[3], "native-disjoint")
        valid["windows"] = [native]
        self.assertEqual(observation_interval(native), (120, 130))
        self.assertFalse(select_evidence_pair(valid, config)[0])

    def test_incomplete_newer_pair_does_not_mask_complete_current_pair(self):
        config, valid = regression_candidates()
        old = valid["windows"][0]
        newer = copy.deepcopy(old)
        newer[0]["ended_at"] = 160
        for sample in newer[2]:
            sample["at"] += 5
            sample["inbound"] = []
        newer = (*newer[:4], "windows-newer-incomplete")
        valid["windows"] = [old, newer]
        chosen, directions, selection = select_evidence_pair(valid, config)
        self.assertEqual(selection["compatible_pairs_evaluated"], 2)
        self.assertEqual(chosen["windows"][4], "windows-complete")
        self.assertTrue(all(item["passed"] for item in directions.values()))

    def test_equal_time_revised_evidence_is_evaluated_not_first_match(self):
        config, valid = regression_candidates()
        complete = valid["windows"][0]
        partial = copy.deepcopy(complete)
        partial[2][-1]["inbound"][1]["surfaces"][0]["visible"] = False
        partial = (*partial[:4], "windows-first-incomplete")
        # Reviews retain the original native capture timestamps. Selection must
        # compare supported directions even when every ordering timestamp ties.
        valid["windows"] = [partial, complete]
        chosen, directions, selection = select_evidence_pair(valid, config)
        self.assertEqual(selection["compatible_pairs_evaluated"], 2)
        self.assertEqual(chosen["windows"][4], "windows-complete")
        self.assertTrue(all(item["passed"] for item in directions.values()))

    def test_equal_time_native_review_can_improve_supported_directions(self):
        import tempfile
        config, valid = regression_candidates()
        for index, client in enumerate(config["clients"]):
            config["clients"][client]["sources"] = {
                kind: {"sha256": str(index * 2 + position + 1) * 64, "marker": client + "-fixture-marker"}
                for position, kind in enumerate(KINDS)}
        with tempfile.TemporaryDirectory(prefix="tier0-native-pair-regression-") as temporary:
            root = Path(temporary)
            frames, files = [], {}
            for index in (0, 1):
                pixels = bytes([index * 255]) * (16 * 16 * 3)
                name = "window-" + str(index) + ".bmp"
                header = b"BM" + struct.pack("<IHHI", 54 + len(pixels), 0, 0, 54)
                bitmap = struct.pack("<IiiHHIIiiII", 40, 16, 16, 1, 24, 0, len(pixels), 0, 0, 0, 0)
                (root / name).write_bytes(header + bitmap + pixels)
                files[name] = file_hash(root / name)
                frames.append({"path": name, "at": 100 + index * 10})
            review = {"transmit": {}, "receive": {}}
            for kind in KINDS:
                device = "audioinput" if kind == "audio" else "videoinput"
                review["transmit"][kind] = {"selected_device": config["clients"]["windows"]["devices"][device],
                    "source_sha256": config["clients"]["windows"]["sources"][kind]["sha256"],
                    "actual_app_selection_observed": True, "evidence": ["window-0.bmp"]}
                review["receive"][kind] = {"sender": "linux", "receiver": "windows", "peer_participant_id": "linux-member",
                    "source_sha256": config["clients"]["linux"]["sources"][kind]["sha256"], "actual_remote_playout_observed": True}
            review["receive"]["video"].update(remote_tile=True, source_marker="linux-fixture-marker",
                roi=[0, 0, 16, 16], evidence=["window-0.bmp", "window-1.bmp"])
            receipt = {"kind": "windows-native", "started_at": 80, "ended_at": 150, "files": files}
            membership = valid["windows"][0][3]
            complete_video = (receipt, root, (review, frames), membership, "native-reviewed-video")
            partial_review = copy.deepcopy(review)
            partial_review["receive"]["video"]["source_marker"] = "unconfirmed"
            partial = (receipt, root, (partial_review, frames), membership, "native-first-incomplete")
            valid["windows"] = [partial, complete_video]
            chosen, directions, selection = select_evidence_pair(valid, config)
            self.assertEqual(selection["compatible_pairs_evaluated"], 2)
            self.assertEqual(chosen["windows"][4], "native-reviewed-video")
            self.assertTrue(directions["linux->windows:video"]["passed"])
            self.assertFalse(directions["linux->windows:audio"]["passed"])  # No fabricated capture.

    def test_invalid_pcm_is_a_rejected_pair_not_an_evaluator_abort(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="tier0-invalid-pcm-") as temporary:
            path = Path(temporary) / "not-a-wave.wav"
            path.write_bytes(b"not a WAV")
            with self.assertRaises(ValueError):
                audio_match(path, path, path)

    def test_identical_loopback_address_in_different_netns_is_not_the_app(self):
        caller = {"endpoint": "http://127.0.0.1:9222", "namespace": "net:[100]"}
        app = {"endpoint": "http://127.0.0.1:9222", "namespace": "net:[200]"}
        self.assertEqual(caller["endpoint"], app["endpoint"])
        with self.assertRaisesRegex(ValueError, "CDP_NAMESPACE_MISMATCH"):
            require_collector_netns(caller["namespace"], app["namespace"], app["namespace"])
        with self.assertRaisesRegex(ValueError, "CDP_NAMESPACE_MISMATCH"):
            require_collector_netns(app["namespace"], app["namespace"], caller["namespace"])
        self.assertEqual(require_collector_netns(app["namespace"], app["namespace"], app["namespace"]),
                         {"collector": app["namespace"], "listener": app["namespace"], "expected": app["namespace"]})

    def test_node_collector_namespace_must_match_retained_listener_binding(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="tier0-cdp-provenance-") as temporary:
            root = Path(temporary)
            request = {"cdp": "http://127.0.0.1:9222", "target_id": "actual-target"}
            namespaces = require_collector_netns("net:[200]", "net:[200]", "net:[200]")
            binding = {"schema": "tier0-cdp-binding/v1", "endpoint": request["cdp"], "listener_pid": 123,
                       "platform": "linux", "network_namespaces": namespaces}
            (root / "request.json").write_bytes(canonical(request))
            (root / "cdp-binding.json").write_bytes(canonical(binding))
            receipt = {"client": "linux", "files": {"request.json": "regression", "cdp-binding.json": "regression"},
                       "identity": {"process": {"pid": 123, "network_namespace": "net:[200]"}}}
            observations = {"target_id": "actual-target", "network_namespaces": namespaces}
            validate_cdp_provenance(receipt, root, observations)
            observations["network_namespaces"] = {"collector": "net:[100]", "listener": "net:[200]", "expected": "net:[200]"}
            with self.assertRaisesRegex(ValueError, "CDP_NAMESPACE_MISMATCH"):
                validate_cdp_provenance(receipt, root, observations)


class FormalInterfaceRegressions(unittest.TestCase):
    """Synthetic V2-receiver/inspector fixtures only; never live meeting evidence."""

    def setUp(self):
        import tempfile
        self.temporary = tempfile.TemporaryDirectory(prefix="tier0-formal-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def receiver_receipts(self):
        worker = {
            "run": "SYNTHETIC-RX-RUN", "mode": "live", "complete": True, "remoteDecoded": False,
            "permissionRequested": False, "endpointId": "{SYNTHETIC-STEAM-ENDPOINT}", "requestedSeconds": 2,
            "outerDeadlineUtc": "2026-12-01T00:00:45.0000000Z", "sourceSha256": "a" * 64, "wrapperSha256": "b" * 64,
            "wrapperPid": 300, "wrapperCreationFileTimeUtc": "134405295403628590",
            "stopPath": "C:\\synthetic\\ps-steam-rx-synthetic.stop",
            "caller": {"userDigest": "synthetic-digest", "session": 1, "elevated": False,
                       "isAppContainer": False, "pid": 300, "startUtc": "2026-12-01T00:00:00.0000000Z"},
            "capability": "Allowed",
            "media": {
                "cleanup": {"stop": 0, "reset": 0, "captureRelease": 0, "audioRelease": 0, "sessionRelease": 0},
                "complete": True, "remoteDecoded": False, "endpoint": "{SYNTHETIC-STEAM-ENDPOINT}",
                "scope": "endpoint loopback packets admitted by session metadata; synthetic regression fixture",
                "caller": {"userDigest": "synthetic-digest", "session": 1, "elevated": False,
                           "isAppContainer": False, "pid": 300, "startUtc": "2026-12-01T00:00:00.0000000Z"},
                "sdk": {"userDigest": "synthetic-digest", "session": 1, "elevated": False, "pid": 400,
                        "creationFileTimeUtc": "134404860100625998",
                        "creationUtc": "2026-11-30T04:20:10.0625998Z",
                        "image": "C:\\synthetic\\app.exe", "processHandleRetained": True,
                        "identityScope": "synthetic regression fixture, not a live process"},
                "wavRate": 8000, "wavChannels": 1,
                "pcmCommitPolicy": "bounded-memory-until-final-admission-and-cleanup",
                "startedUtc": "2026-12-01T00:00:02.0000000Z", "stopReason": "duration",
                "endedUtc": "2026-12-01T00:00:04.0000000Z", "captureElapsedMs": 2000,
                "wavPath": "C:\\synthetic\\ps-steam-rx-synthetic.wav", "wavBytes": 32044,
                "wavSha256": "d" * 64, "frames": 16000, "packets": 999, "silentFrames": 0,
                "discontinuities": 0, "timestampErrors": 0, "cleanupClean": True, "incomplete": False,
            },
            "exitCode": 0, "terminalUtc": "2026-12-01T00:00:04.0500000Z",
        }
        outer = {"deadlineSeconds": 45, "gracefulStopSeconds": 5, "killed": False, "timedOut": False,
                 "remoteDecoded": False, "childPid": 300, "childCreationFileTimeUtc": "134405295403628590",
                 "exited": True, "childExitCode": 0, "terminalPresent": True,
                 "acceptableTermination": True, "endedUtc": "2026-12-01T00:00:04.1000000Z"}
        spec = {"receiver_run_id": "SYNTHETIC-RX-RUN", "expected_user_digest": "synthetic-digest",
                "expected_session": 1, "native_audio_backend": RECEIVER_BACKEND,
                "native_audio_endpoints": {"capture": "{SYNTHETIC-STEAM-ENDPOINT}"},
                "tools": {"receiver_source": {"path": "C:\\synthetic\\ps-steam-rx.cs", "sha256": "a" * 64},
                          "receiver_wrapper": {"path": "C:\\synthetic\\ps-steam-rx.ps1", "sha256": "b" * 64},
                          "receiver_invoke": {"path": "C:\\synthetic\\invoke-steam-rx.ps1", "sha256": "c" * 64}}}
        return worker, outer, spec

    def test_receiver_receipt_v2_valid_and_rejections(self):
        worker, outer, spec = self.receiver_receipts()
        facts = validate_receiver_receipt_v2(worker, outer, spec)
        self.assertEqual(facts["backend"], RECEIVER_BACKEND)
        self.assertEqual(facts["sdk"]["pid"], 400)
        self.assertEqual(facts["wav_bytes"], 32044)
        mutations = [
            ("wrong run", lambda w, o, s: w.update(run="other-run")),
            ("wrong mode", lambda w, o, s: w.update(mode="probe")),
            ("not complete", lambda w, o, s: w.update(complete=False)),
            ("denied capability", lambda w, o, s: w.update(capability="Denied")),
            ("nonzero exit", lambda w, o, s: w.update(exitCode=2)),
            ("unbounded seconds", lambda w, o, s: w.update(requestedSeconds=31)),
            ("zero seconds", lambda w, o, s: w.update(requestedSeconds=0)),
            ("worker endpoint", lambda w, o, s: w.update(endpointId="{other}")),
            ("media endpoint", lambda w, o, s: w["media"].update(endpoint="{other}")),
            ("config endpoint", lambda w, o, s: s["native_audio_endpoints"].update(capture="{other}")),
            ("source pin", lambda w, o, s: w.update(sourceSha256="c" * 64)),
            ("wrapper pin", lambda w, o, s: w.update(wrapperSha256="c" * 64)),
            ("caller digest", lambda w, o, s: w["media"]["caller"].update(userDigest="other")),
            ("caller session", lambda w, o, s: w["media"]["caller"].update(session=2)),
            ("elevated caller", lambda w, o, s: w["media"]["caller"].update(elevated=True)),
            ("app-container caller", lambda w, o, s: w["media"]["caller"].update(isAppContainer=True)),
            ("caller pid", lambda w, o, s: w["media"]["caller"].update(pid=301)),
            ("sdk digest", lambda w, o, s: w["media"]["sdk"].update(userDigest="other")),
            ("sdk session", lambda w, o, s: w["media"]["sdk"].update(session=2)),
            ("sdk elevated", lambda w, o, s: w["media"]["sdk"].update(elevated=True)),
            ("sdk handle", lambda w, o, s: w["media"]["sdk"].update(processHandleRetained=False)),
            ("sdk pid", lambda w, o, s: w["media"]["sdk"].update(pid=0)),
            ("buffer incomplete", lambda w, o, s: w["media"].update(incomplete=True)),
            ("media not complete", lambda w, o, s: w["media"].update(complete=False)),
            ("dirty cleanup", lambda w, o, s: w["media"]["cleanup"].update(stop=1)),
            ("cleanup not clean", lambda w, o, s: w["media"].update(cleanupClean=False)),
            ("stop reason", lambda w, o, s: w["media"].update(stopReason="error")),
            ("timestamp errors", lambda w, o, s: w["media"].update(timestampErrors=1)),
            ("no frames", lambda w, o, s: w["media"].update(frames=0)),
            ("no packets", lambda w, o, s: w["media"].update(packets=0)),
            ("wav rate", lambda w, o, s: w["media"].update(wavRate=4000)),
            ("wav channels", lambda w, o, s: w["media"].update(wavChannels=3)),
            ("wav bytes", lambda w, o, s: w["media"].update(wavBytes=0)),
            ("wav hash length", lambda w, o, s: w["media"].update(wavSha256="d" * 63)),
            ("pcm policy", lambda w, o, s: w["media"].update(pcmCommitPolicy="unbounded")),
            ("window unbounded", lambda w, o, s: w["media"].update(endedUtc="2026-12-01T00:00:40.0000000Z")),
            ("started after ended", lambda w, o, s: w["media"].update(startedUtc="2026-12-01T00:00:05.0000000Z")),
            ("elapsed unbounded", lambda w, o, s: w["media"].update(captureElapsedMs=999999)),
            ("killed supervisor", lambda w, o, s: o.update(killed=True)),
            ("timed-out supervisor", lambda w, o, s: o.update(timedOut=True)),
            ("child exit", lambda w, o, s: o.update(childExitCode=1)),
            ("child pid", lambda w, o, s: o.update(childPid=301)),
            ("child filetime", lambda w, o, s: o.update(childCreationFileTimeUtc="134405295403628591")),
            ("unacceptable termination", lambda w, o, s: o.update(acceptableTermination=False)),
            ("supervisor before capture", lambda w, o, s: o.update(endedUtc="2026-12-01T00:00:01.0000000Z")),
            ("bad started stamp", lambda w, o, s: w["media"].update(startedUtc="2026-12-01T00:00:02Z")),
        ]
        for label, mutate in mutations:
            with self.subTest(label):
                worker, outer, spec = self.receiver_receipts()
                mutate(worker, outer, spec)
                with self.assertRaises(ValueError):
                    validate_receiver_receipt_v2(worker, outer, spec)

    def native_v2_bundle(self, mutate=None):
        import math
        import struct
        import wave

        def tone(frequency):
            return b"".join(struct.pack("<h", int(6000 * math.sin(index * frequency * math.tau / 8000)))
                            for index in range(16000))

        remote, local = tone(719), tone(1327)
        for name, data in (("remote-reference.wav", remote), ("local-reference.wav", local), ("received.wav", remote)):
            with wave.open(str(self.root / name), "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(8000)
                stream.writeframes(data)
        worker, outer, spec = self.receiver_receipts()
        capture_hash = file_hash(self.root / "received.wav")
        worker["media"].update(wavSha256=capture_hash, wavBytes=(self.root / "received.wav").stat().st_size,
                               wavPath=str(self.root).replace("\\", "/") + "/ps-steam-rx-synthetic.wav")
        worker.update(stopPath=str(self.root).replace("\\", "/") + "/ps-steam-rx-synthetic.stop")
        match = {"schema": "tier0-audio-match/v1", "backend": RECEIVER_BACKEND, "run_id": "regression-only",
                 "sender": "linux", "receiver": "windows", "capture_path": "received.wav",
                 "capture_sha256": worker["media"]["wavSha256"],
                 "reference_sha256": file_hash(self.root / "remote-reference.wav"),
                 "local_reference_sha256": file_hash(self.root / "local-reference.wav"),
                 "capture_started_at": utc_epoch(worker["media"]["startedUtc"], "startedUtc"),
                 "capture_ended_at": utc_epoch(worker["media"]["endedUtc"], "endedUtc")}
        if mutate:
            mutate(worker, outer, match)
        for name, payload in (("audio-receiver-result.json", worker), ("audio-receiver-outer.json", outer),
                              ("audio-match.json", match)):
            (self.root / name).write_text(json.dumps(payload), encoding="utf-8")
        config = {"meeting_id": "regression-room", "meeting_origin": "https://example.invalid",
                  "clients": {"linux": {"participant_id": "linux-member",
                                        "sources": {"audio": {"sha256": file_hash(self.root / "remote-reference.wav")}}},
                              "windows": {"participant_id": "windows-member", **spec,
                                          "sources": {"audio": {"sha256": file_hash(self.root / "local-reference.wav")}}}}}
        review = {"receive": {"audio": {"sender": "linux", "receiver": "windows",
                                        "peer_participant_id": "linux-member",
                                        "source_sha256": file_hash(self.root / "remote-reference.wav"),
                                        "actual_remote_playout_observed": True}}}
        receipt = {"kind": "windows-native", "run_id": "regression-only", "client": "windows",
                   "identity": {"process": {"pid": 400, "start_id": worker["media"]["sdk"]["creationUtc"],
                                            "executable_sha256": "synthetic"}},
                   "files": {name: file_hash(self.root / name) for name in
                             ("remote-reference.wav", "local-reference.wav", "received.wav",
                              "audio-receiver-result.json", "audio-receiver-outer.json", "audio-match.json")}}
        base_started = utc_epoch("2026-12-01T00:00:02.0000000Z", "fixture startedUtc")
        base_ended = utc_epoch("2026-12-01T00:00:04.0000000Z", "fixture endedUtc")
        frames = [{"at": base_started - 10, "path": "window-0.bmp"}, {"at": base_ended + 10, "path": "window-1.bmp"}]
        return {"receipt": receipt, "review": review, "frames": frames, "config": config,
                "worker": worker, "outer": outer, "match": match}

    def test_native_receive_v2_accepts_consistent_synthetic_capture(self):
        bundle = self.native_v2_bundle()
        native_receive(bundle["receipt"], self.root, bundle["review"], bundle["frames"],
                       bundle["config"], "linux", "windows", "audio")

    def test_native_receive_v2_rejections(self):
        cases = [
            ("wrong sdk pid", None, lambda b: b["receipt"]["identity"]["process"].update(pid=401)),
            ("wrong sdk start", None, lambda b: b["receipt"]["identity"]["process"].update(
                start_id="2026-11-30T04:20:11.0625998Z")),
            ("match backend", lambda w, o, m: m.pop("backend"), None),
            ("wav hash", lambda w, o, m: w["media"].update(wavSha256="0" * 64), None),
            ("wav bytes", lambda w, o, m: w["media"].update(wavBytes=999), None),
            ("capture outside frames", lambda w, o, m: m.update(capture_started_at=m["capture_ended_at"] + 500), None),
            ("supervisor killed", lambda w, o, m: o.update(killed=True), None),
            ("unbounded window", lambda w, o, m: w["media"].update(endedUtc="2026-12-01T00:00:40.0000000Z"), None),
            ("wrong endpoint", lambda w, o, m: w.update(endpointId="{other}"), None),
        ]
        for label, mutate, patch in cases:
            with self.subTest(label):
                bundle = self.native_v2_bundle(mutate)
                if patch:
                    patch(bundle)
                with self.assertRaises(ValueError):
                    native_receive(bundle["receipt"], self.root, bundle["review"], bundle["frames"],
                                   bundle["config"], "linux", "windows", "audio")

    def test_native_receive_v2_missing_receipt_files(self):
        bundle = self.native_v2_bundle()
        (self.root / "audio-receiver-outer.json").unlink()
        with self.assertRaises(ValueError):
            native_receive(bundle["receipt"], self.root, bundle["review"], bundle["frames"],
                           bundle["config"], "linux", "windows", "audio")

    def test_legacy_backend_still_requires_legacy_receipts(self):
        bundle = self.native_v2_bundle()
        bundle["config"]["clients"]["windows"].pop("native_audio_backend")
        with self.assertRaises(ValueError):
            native_receive(bundle["receipt"], self.root, bundle["review"], bundle["frames"],
                           bundle["config"], "linux", "windows", "audio")

    def test_altered_wav_rejected_through_bundle_hash_chain(self):
        self.native_v2_bundle()
        names = ("remote-reference.wav", "local-reference.wav", "received.wav",
                 "audio-match.json", "audio-receiver-result.json", "audio-receiver-outer.json")
        receipt = {"schema": BUNDLE_SCHEMA, "kind": "windows-native", "client": "windows",
                   "run_id": "regression-only", "files": {name: file_hash(self.root / name) for name in names}}
        (self.root / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        with (self.root / "received.wav").open("ab") as stream:
            stream.write(b"\x00")
        with self.assertRaisesRegex(ValueError, "Artifact hash mismatch"):
            read_bundle(self.root)

    def electron_fixtures(self):
        target_id = "11111111-2222-4333-8444-555555555555"
        process = {"pid": 100, "start_id": "10", "executable": "/opt/welink/electron",
                   "uid": 1000, "network_namespace": "net:[200]"}
        request = {"cdp": "http://127.0.0.1:9229", "target_id": target_id, "electron_web_contents_id": 7,
                   "meeting_origin": "https://meeting.test"}
        namespaces = {"collector": "net:[200]", "listener": "net:[200]", "expected": "net:[200]"}
        binding = {"schema": "tier0-cdp-binding/v1", "endpoint": request["cdp"], "listener_pid": 100,
                   "platform": "linux", "network_namespaces": namespaces}
        snapshot = {"web_contents_id": 7, "url": "https://meeting.test/webrtc/", "origin": "https://meeting.test",
                    "main_process": {**process, "creation_time_ms": 10000},
                    "renderer_process": {"pid": 200, "start_id": "20", "executable": "/opt/welink/electron",
                                         "uid": 1000, "network_namespace": "net:[200]", "creation_time_ms": 20000},
                    "main_frame": {"id": "frame-1", "loader_id": "loader-1", "url": "https://meeting.test/webrtc/"}}
        observations = {"target_id": target_id, "network_namespaces": namespaces,
                        "transport": "electron-main-inspector/webContents.debugger",
                        "electron_web_contents_id": 7,
                        "target_binding": {"inspector_target_id": target_id, "inspector_target_type": "node",
                                           "inspector_url": "file:///opt/welink/main.js",
                                           "inspector_websocket_url": "ws://127.0.0.1:9229/" + target_id,
                                           "debugger_cleanup": {"attached_by_collector": True,
                                                                "object_group_released": True, "detached": True},
                                           "before": snapshot, "after": copy.deepcopy(snapshot)}}
        receipt = {"client": "linux", "files": {"request.json": "synthetic", "cdp-binding.json": "synthetic"},
                   "identity": {"process": process}}
        return request, binding, observations, receipt

    def test_cdp_provenance_electron_valid_and_direct_unchanged(self):
        request, binding, observations, receipt = self.electron_fixtures()
        (self.root / "request.json").write_text(json.dumps(request), encoding="utf-8")
        (self.root / "cdp-binding.json").write_text(json.dumps(binding), encoding="utf-8")
        validate_cdp_provenance(receipt, self.root, observations)
        direct = copy.deepcopy(observations)
        for key in ("transport", "electron_web_contents_id", "target_binding"):
            direct.pop(key)
        direct_request = {key: value for key, value in request.items() if key != "electron_web_contents_id"}
        (self.root / "request.json").write_text(json.dumps(direct_request), encoding="utf-8")
        validate_cdp_provenance(receipt, self.root, direct)

    def test_cdp_provenance_electron_rejections(self):
        cases = [
            ("wrong transport", lambda o, r, q: o.update(transport="direct")),
            ("webContents mismatch", lambda o, r, q: o.update(electron_web_contents_id=8)),
            ("request id mismatch", lambda o, r, q: q.update(electron_web_contents_id=8)),
            ("target id", lambda o, r, q: o["target_binding"].update(inspector_target_id="other")),
            ("target type", lambda o, r, q: o["target_binding"].update(inspector_target_type="page")),
            ("socket port", lambda o, r, q: o["target_binding"].update(
                inspector_websocket_url="ws://127.0.0.1:9230/" + q["target_id"])),
            ("socket host", lambda o, r, q: o["target_binding"].update(
                inspector_websocket_url="ws://127.0.0.2:9229/" + q["target_id"])),
            ("cleanup incomplete", lambda o, r, q: o["target_binding"].update(
                debugger_cleanup={"attached_by_collector": True, "object_group_released": True, "detached": False})),
            ("no target binding", lambda o, r, q: o.pop("target_binding")),
            ("main pid", lambda o, r, q: o["target_binding"]["before"]["main_process"].update(pid=101)),
            ("main start", lambda o, r, q: o["target_binding"]["before"]["main_process"].update(start_id="11")),
            ("main executable", lambda o, r, q: o["target_binding"]["before"]["main_process"].update(
                executable="/opt/other")),
            ("renderer pid", lambda o, r, q: o["target_binding"]["before"]["renderer_process"].update(pid=100)),
            ("renderer image", lambda o, r, q: o["target_binding"]["before"]["renderer_process"].update(
                executable="/opt/other")),
            ("origin", lambda o, r, q: o["target_binding"]["before"].update(origin="https://unrelated.test")),
            ("webContents id", lambda o, r, q: o["target_binding"]["before"].update(web_contents_id=8)),
            ("frame url", lambda o, r, q: o["target_binding"]["before"]["main_frame"].update(
                url="https://unrelated.test/webrtc/")),
            ("navigation", lambda o, r, q: o["target_binding"]["after"]["main_frame"].update(loader_id="loader-2")),
        ]
        for label, mutate in cases:
            with self.subTest(label):
                request, binding, observations, receipt = self.electron_fixtures()
                mutate(observations, receipt, request)
                (self.root / "request.json").write_text(json.dumps(request), encoding="utf-8")
                (self.root / "cdp-binding.json").write_text(json.dumps(binding), encoding="utf-8")
                with self.assertRaises(ValueError):
                    validate_cdp_provenance(receipt, self.root, observations)

    def test_cdp_provenance_direct_mode_rejects_inspector_claims(self):
        request, binding, observations, receipt = self.electron_fixtures()
        request.pop("electron_web_contents_id")
        (self.root / "request.json").write_text(json.dumps(request), encoding="utf-8")
        (self.root / "cdp-binding.json").write_text(json.dumps(binding), encoding="utf-8")
        with self.assertRaises(ValueError):
            validate_cdp_provenance(receipt, self.root, observations)

    def test_make_request_writes_explicit_inspector_mode(self):
        import argparse
        import run_tier0_meeting as runner
        config = {"max_observation_age_seconds": 300, "meeting_origin": "https://example.invalid",
                  "clients": {"linux": {"client_id": "linux", "participant_id": "linux-member"},
                              "windows": {"client_id": "windows", "participant_id": "windows-member"}}}
        ledger = {"run_id": "regression-only", "config": config, "clients": {}}
        for name in config["clients"]:
            identity = {key: name + "-" + key for key in IDENTITY_FIELDS}
            identity.update(client_id=name, run_id=ledger["run_id"], observed_at=time.time() - 5,
                            process={"pid": 123, "start_id": name + "-start", "executable_sha256": name + "-image"},
                            client_config_sha256=client_config_hash(config, name))
            ledger["clients"][name] = {"availability": "online", "observation": identity}
        args = argparse.Namespace(collector="cdp", cdp="http://127.0.0.1:9229", target_id="target-1",
                                   seconds=5, electron_web_contents_id=7, hwnd=None)
        request = runner.make_request(ledger, "linux", args)
        self.assertEqual(request["electron_web_contents_id"], 7)
        self.assertEqual(request["schema"], runner.REQUEST_SCHEMA)
        with self.assertRaisesRegex(ValueError, "Linux"):
            runner.make_request(ledger, "windows", args)
        with self.assertRaises(ValueError):
            runner.make_request(ledger, "linux", argparse.Namespace(**{**vars(args), "electron_web_contents_id": 0}))
        plain = runner.make_request(ledger, "linux", argparse.Namespace(**{**vars(args), "electron_web_contents_id": None}))
        self.assertNotIn("electron_web_contents_id", plain)

    def test_sdk_filetime_matches_actual_windows_conversion(self):
        import run_tier0_meeting as runner
        observation = {"client_id": "linux", "run_id": "regression-only", "boot_id": "boot", "host": "host",
                       "build_sha256": "b", "source_sha256": "s", "devices_sha256": "d",
                       "client_config_sha256": "c", "observed_at": 1,
                       "process": {"pid": 36820, "start_id": "2026-11-30T04:20:10.0625998Z",
                                   "executable_sha256": "x"}}
        path = self.root / "observation.json"
        path.write_text(json.dumps(observation), encoding="utf-8")
        result = runner.sdk_filetime(path)
        self.assertEqual(result["sdk_pid"], 36820)
        self.assertEqual(result["sdk_creation_file_time_utc"], 134404860100625998)
        for bad in ("12345", "2026-11-30T04:20:10.062599Z", "2026-13-40T04:20:10.0625998Z"):
            observation["process"]["start_id"] = bad
            path.write_text(json.dumps(observation), encoding="utf-8")
            with self.assertRaises(ValueError):
                runner.sdk_filetime(path)

    def test_receiver_capture_files_binds_receipt_to_own_artifacts(self):
        import run_tier0_meeting as runner
        stem = "ps-steam-rx-" + "0123456789abcdef" * 2
        directory = str(self.root).replace("\\", "/")
        wav = self.root / (stem + ".wav")
        wav.write_bytes(b"synthetic-wav")
        (self.root / (stem + ".stop")).write_bytes(b"")
        (self.root / (stem + ".outer.json")).write_text("{}", encoding="utf-8")
        receipt_path = self.root / (stem + ".json")
        receipt_path.write_text("{}", encoding="utf-8")
        worker = {"media": {"wavPath": directory + "/" + stem + ".wav",
                            "stopPath": directory + "/" + stem + ".stop",
                            "wavSha256": file_hash(wav), "wavBytes": len(b"synthetic-wav")}}
        resolved, outer, captured, stop = runner.receiver_capture_files(receipt_path, worker)
        self.assertEqual((resolved, captured, stop),
                         (receipt_path.resolve(), wav, self.root / (stem + ".stop")))
        self.assertEqual(outer.name, stem + ".outer.json")
        rejections = [
            ("foreign wav", {"wavPath": directory + "/ps-steam-rx-other.wav"}),
            ("foreign stop", {"stopPath": directory + "/other.stop"}),
            ("hash", {"wavSha256": "0" * 64}),
            ("bytes", {"wavBytes": 999}),
        ]
        for label, patch in rejections:
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    runner.receiver_capture_files(receipt_path, {"media": {**worker["media"], **patch}})
        (self.root / (stem + ".outer.json")).unlink()
        with self.assertRaises(ValueError):
            runner.receiver_capture_files(receipt_path, worker)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("evaluate")
    check.add_argument("--ledger", type=Path, required=True, help="Ledger directory, not an existing E2E summary")
    sub.add_parser("self-test", help="Synthetic logic regression only; no live/client/media operations")
    args = parser.parse_args()
    if args.command == "self-test":
        suite = unittest.TestSuite()
        for case in (EvidenceRegressions, FormalInterfaceRegressions):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        print(json.dumps({"scope": "synthetic-regression-only", "tests": result.testsRun,
                          "passed": result.wasSuccessful(), "meetingPassedEndToEnd": False,
                          "allFourPassedEndToEnd": False}))
        return 0 if result.wasSuccessful() else 1
    result = evaluate(load_json(args.ledger / "ledger.json"), args.ledger)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result["meetingPassedEndToEnd"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, TypeError, ValueError) as error:
        print("REFUSED: " + str(error), file=sys.stderr)
        raise SystemExit(2)
