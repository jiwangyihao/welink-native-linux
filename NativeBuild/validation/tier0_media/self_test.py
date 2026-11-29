#!/usr/bin/env python3
"""Offline fail-closed policy/graph cases; never opens media or launches a process.

The scheduling harness models only the I/O edges of the existing graph loop;
it does not stand in for live graph, renderer or peer acceptance. The separate
C executable exercises the actual v9 verifier callbacks without a device.
"""
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace


def load(name):
    spec = importlib.util.spec_from_file_location("tier0_cases_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def rejects(action, errors=(RuntimeError, ValueError, KeyError, TypeError), contains=None):
    try:
        action()
    except errors as error:
        check(contains is None or contains in str(error), "Wrong refusal: " + str(error))
    else:
        raise AssertionError("Fail-closed edge was accepted")


def scheduling_cases(module):
    class SchedulingHarness(module.Graph):
        def __init__(self, mode, arm=False, playback=True):
            self.args = SimpleNamespace(mode=mode)
            self.deadline = time.monotonic() + 60
            self.stop_requested = False
            self.ready = True
            self.capture_started = None
            self.capture_receipt = None
            self.capture_seconds = 5
            self.route_signature = None
            self.stream_pins = {}
            self.app = {"test_identity_only": True}
            self.owner_progress = {}
            self.arm, self.playback, self.iterations = arm, playback, 0
            self.capture_calls = []

        def prepare(self):
            check(self.capture_started is None, "Test scheduler starts inert")

        def startup(self):
            check(self.ready, "Test-only scheduling precondition")

        def check_lifetimes(self):
            check(self.deadline > time.monotonic(), "Test scheduler deadline elapsed")

        def event(self, *args, **kwargs):
            return {"event": args[0], **kwargs}

        def validate_graph(self, create_links=False):
            return [{"id": 1, "serial": 101, "route": "TX-to-app-capture", "negotiated": True},
                    {"id": 2, "serial": 102, "route": "app-playback-to-RX", "negotiated": self.playback}]

        def pump(self, wait=0.05):
            self.iterations += 1
            if self.iterations == 2:
                if self.arm:
                    self.parent_command({"command": "record", "seconds": 3})
                self.stop_requested = True

        def begin_capture(self, seconds):
            check(self.capture_started is None, "Only one scheduled capture")
            self.capture_calls.append(seconds)
            self.capture_started = time.monotonic()
            self.capture_receipt = {"exit_verified": True}

    idle = SchedulingHarness("run")
    rejects(idle.run, contains="without complete exact monitor capture")
    check(idle.capture_calls == [], "App readiness must not start recording")
    armed = SchedulingHarness("run", arm=True)
    check(armed.run()["ok"] is True and armed.capture_calls == [3], "Explicit record duration was not honored")
    probe = SchedulingHarness("probe")
    check(probe.run()["ok"] is True and probe.capture_calls == [5], "Synthetic probe scheduling changed")
    unavailable = SchedulingHarness("run", playback=False)
    rejects(lambda: unavailable.parent_command({"command": "record", "seconds": 3}), contains="negotiated admitted playback")
    check(unavailable.capture_calls == [], "Unnegotiated route started capture")
    for value in (True, 0, 31, -1, "default"):
        rejects(lambda value=value: SchedulingHarness("run").parent_command({"command": "record", "seconds": value}))
    early = SchedulingHarness("run")
    early.app = None
    rejects(lambda: early.parent_command({"command": "record", "seconds": 3}), contains="before app admission")
    rejects(lambda: early.parent_command({"command": "fallback"}), contains="unknown launcher command")
    return 11


def main():
    policy, graph = load("policy"), load("graph")
    count = 0
    config = {"schema": policy.SCHEMA, "run_id": "OFFLINE-CASE", "uid": 1234, "hostname": "case-host", "user": "case-user",
              "home": "/home/case-user", "artifact_parent": "/home/case-user/artifacts", "image": "/home/case-user/image",
              "profile": "/home/case-user/profile", "xauthority": "/run/user/1234/auth", "display": ":7",
              "video_device": "/dev/video97", "video_label": "Tier0 case loopback", "network_helper": "/opt/case/slirp4netns",
              "ffmpeg": "/usr/bin/ffmpeg", "guest_cidr": "10.221.231.0/24", "build_dir": "/opt/case/build",
              "pins": {key: "a" * 64 for key in set(policy.PIN_PATHS) | {"network_helper", "ffmpeg"}}}
    check(policy.validate_config(config) == config, "Valid explicit config rejected")
    count += 1
    for key, value in (("uid", 0), ("uid", True), ("video_device", "default"), ("video_device", "/dev/snd/pcmC0D0c"),
                       ("video_device", "/dev/video1/../video0"), ("video_label", ""), ("display", "remote:0"),
                       ("guest_cidr", "0.0.0.0/0"), ("artifact_parent", config["profile"]),
                       ("run_id", "bad'filter"), ("pins", {}), ("sandbox_disabled", True)):
        changed = copy.deepcopy(config)
        changed[key] = value
        rejects(lambda: policy.validate_config(changed))
        count += 1
    missing = copy.deepcopy(config)
    del missing["video_device"]
    rejects(lambda: policy.validate_config(missing))
    count += 1
    boot = "12345678-1234-1234-1234-123456789abc"
    identity = {"run_id": "OFFLINE-CASE", "boot_id": boot, "session_id": "a" * 32,
                **{key: "a" * 64 for key in ("source_sha256", "build_sha256", "image_sha256", "config_sha256")}}
    policy.check_fresh(identity, 160, identity, boot, 100)
    count += 1
    for expiry in (100, 99, float("nan"), float("inf"), True, 7301):
        rejects(lambda expiry=expiry: policy.check_fresh(identity, expiry, identity, boot, 100))
        count += 1
    rejects(lambda: policy.check_fresh(identity, 160, identity, "87654321-1234-1234-1234-123456789abc", 100))
    count += 1
    for key in ("run_id", "session_id", "source_sha256", "build_sha256", "image_sha256", "config_sha256"):
        changed = dict(identity)
        changed[key] = "b" * (32 if key == "session_id" else 64)
        rejects(lambda: policy.check_fresh(changed, 160, identity, boot, 100))
        count += 1
    capture = {"identity": identity, "exit_verified": True, "sha256": "c" * 64,
               "frames": 240000, "rate": 48000, "channels": 2}
    match = {"identity": identity, "exact_stereo_match": True, "capture_sha256": capture["sha256"],
             "fixture_sha256": "d" * 64, "frames": 240000, "rate": 48000, "channels": 2, "sample_offset": 5120}
    check(policy.probe_match_passed(match, capture, identity, "d" * 64), "Complete bound exact-match result rejected")
    count += 1
    for bad_match in (None, {**match, "exact_stereo_match": False}, {**match, "identity": {**identity, "session_id": "b" * 32}},
                      {**match, "capture_sha256": "e" * 64}, {**match, "fixture_sha256": "e" * 64},
                      {**match, "frames": 1}):
        check(not policy.probe_match_passed(bad_match, capture, identity, "d" * 64),
              "Completed capture without a successful identity/hash-bound match became a probe pass")
        count += 1
    with tempfile.TemporaryDirectory(prefix="tier0-offline-cases-") as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        for text in ('{"x":1,"x":2}', '{"x":NaN}', '[]'):
            path = root / ("json-" + str(count))
            with path.open("x") as stream:
                stream.write(text)
            path.chmod(0o600)
            rejects(lambda: policy.load_json(path, private=True))
            count += 1
        path = root / "private.json"
        policy.exclusive(path, {"x": 1})
        rejects(lambda: policy.exclusive(path, {"x": 2}), errors=(FileExistsError,))
        count += 1
        path.chmod(0o644)
        rejects(lambda: policy.load_json(path, private=True))
        count += 1
        linked = root / "link.json"
        linked.symlink_to(path)
        rejects(lambda: policy.load_json(linked))
        count += 1
        image = root / "image"
        image.mkdir(mode=0o700)
        extra = image / "renderer.js"
        extra.write_text("first", encoding="utf-8")
        extra.chmod(0o600)
        old = policy.image_digest({"image": str(image)})
        extra.write_text("second", encoding="utf-8")
        check(policy.image_digest({"image": str(image)}) != old, "Non-entry app bytes escaped image identity")
        count += 1
        (image / "outside").symlink_to(path)
        rejects(lambda: policy.image_digest({"image": str(image)}))
        count += 1
    observer = object.__new__(graph.Graph)
    observer.ready = True
    defaults = {"id": 1, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
                "metadata": [{"subject": 0, "key": "default.audio.source", "value": {"name": graph.TX}},
                             {"subject": 0, "key": "default.audio.sink", "value": {"name": graph.RX}}]}
    observer.objects = {1: defaults}
    check(observer.metadata(), "Exact private defaults rejected")
    count += 1
    for extra in ({"type": "PipeWire:Interface:Device"},
                  {"type": "PipeWire:Interface:Module", "info": {"name": "libpipewire-module-alsa-source"}},
                  {**copy.deepcopy(defaults), "id": 2}):
        observer.objects = {1: defaults, 2: extra}
        rejects(observer.metadata)
        count += 1
    changed = copy.deepcopy(defaults)
    changed["metadata"][0]["value"]["name"] = "alsa_input.physical"
    observer.objects = {1: changed}
    rejects(observer.metadata)
    count += 1
    observer.objects = {}
    rejects(observer.metadata)
    count += 1
    count += scheduling_cases(graph)
    print(json.dumps({"cases_passed": count, "media_opened": False, "processes_started": False,
                      "live_readiness": False, "peer_acceptance": False,
                      "scope": "boot/session/source/config and graph fail-closed policy; not hardware proof"}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
