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
import socket
import struct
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


def apm_cases(config, policy):
    apm = load("apm")
    count = 0
    descriptor = {name: {} for name in apm.FIELDS}
    descriptor.update(schema=apm.SCHEMA, package_root="/var/lib/apm/case.apm", tools_root="/home/case-user/tools",
                      package="case.apm", build="case-r1", product="case", state_name="case")
    changed = dict(config, schema=policy.APM_SCHEMA, apm=descriptor)
    check(policy.validate_config(changed) == changed, "Explicit APM schema rejected")
    for invalid in (dict(config, apm=descriptor), dict(config, schema=policy.APM_SCHEMA),
                    dict(changed, apm={**descriptor, "environment_proves_apm": True}),
                    dict(changed, apm={**descriptor, "schema": "unknown"}),
                    dict(changed, apm={**descriptor, "tools_root": "/bad:overlay"})):
        rejects(lambda invalid=invalid: policy.validate_config(invalid))
        count += 1
    check(apm.environment(descriptor) == {"IS_ACE_ENV": "1", "APM_PKG_NAME": "case.apm",
                                        "WELINK_NATIVE_APM_PACKAGE": "case.apm"}, "APM environment is not exact")
    rejects(lambda: apm.require_receipt(changed, {"runtime": {"kind": "native"}}, policy))
    rejects(lambda: apm.require_receipt(changed, {"runtime": {"kind": "apm-installed-layers",
                                                               "descriptor_sha256": "a" * 64}}, policy))
    apm.require_receipt(changed, {"runtime": {"kind": "apm-installed-layers", "package": "case.apm", "build": "case-r1",
                                              "descriptor_sha256": policy.object_hash(descriptor)}}, policy)
    rejects(lambda: apm.require_receipt(config, {"runtime": {"kind": "apm-installed-layers"}}, policy))
    count += 6
    check(apm.pipewire_versions("pipewire\nCompiled with libpipewire 1.4.2\nLinked with libpipewire 1.4.2\n", "1.4.2", policy) ==
          {"Compiled": "1.4.2", "Linked": "1.4.2"}, "Matching installed runtime versions rejected")
    for text in ("Compiled with libpipewire 1.6.9\nLinked with libpipewire 1.4.2",
                 "Compiled with libpipewire 1.4.2\nLinked with libpipewire 1.6.9", "IS_ACE_ENV=1",
                 "Compiled with libpipewire 1.4.2\nCompiled with libpipewire 1.4.2\nLinked with libpipewire 1.4.2"):
        rejects(lambda text=text: apm.pipewire_versions(text, "1.4.2", policy))
        count += 1
    count += 1
    with tempfile.TemporaryDirectory(prefix="tier0-apm-cases-") as temporary:
        root = Path(temporary)
        core, base, tools = (root / name for name in ("core", "base", "tools"))
        for layer in (core, base, tools):
            (layer / "usr/bin").mkdir(parents=True, mode=0o700)
            layer.chmod(0o700)
        for layer in (core, base):
            (layer / "etc").mkdir()
            (layer / "opt").mkdir()
        for name in ("bin", "sbin", "lib", "lib64"):
            (base / name).symlink_to("usr/" + name)
        (base / "usr/bin/version").write_text("base")
        (core / "usr/bin/version").write_text("core")
        (base / "usr/bin/link").symlink_to("/usr/bin/version")
        (tools / "usr/bin/pw-dump").write_text("test-only inert fixture")
        fixture = dict(descriptor, layers=[{"path": str(layer), "trees": {
            name: apm.directory_record(layer / name) for name in apm.SYSTEM_TREES}} for layer in (core, base)],
                       tools_root=str(tools), tool_tree=apm.directory_record(tools / "usr"))
        inventory = apm.tools_inventory(tools, fixture["layers"], os.getuid(), policy)
        check(set(inventory) == {"usr/bin/pw-dump"}, "Private runtime tool inventory is incomplete")
        source, resolved = apm.resolve_file([tools, core, base], "/usr/bin/link", policy)
        check(source == core / "usr/bin/version" and resolved == "/usr/bin/version", "Absolute guest symlink used host resolution")
        (tools / "usr/bin/version").write_text("replacement")
        rejects(lambda: apm.tools_inventory(tools, fixture["layers"], os.getuid(), policy), contains="replaces installed")
        (tools / "usr/bin/version").unlink()
        (tools / "usr/bin/escape").symlink_to("/outside/missing")
        rejects(lambda: apm.tools_inventory(tools, fixture["layers"], os.getuid(), policy))
        (tools / "usr/bin/escape").unlink()
        (tools / "usr/bin/pw-dump").chmod(0o666)
        rejects(lambda: apm.tools_inventory(tools, fixture["layers"], os.getuid(), policy), contains="Unsafe private")
        (tools / "usr/bin/pw-dump").chmod(0o600)
        opened = []
        try:
            argv = apm.mount_arguments(fixture, policy, opened)
            check([os.readlink(argv[i]) for i in (1, 3, 5)] == [str(base / "usr"), str(core / "usr"), str(tools / "usr")]
                  and argv[6:8] == ["--ro-overlay", "/usr"], "Pinned APM layer priority changed")
            changed_source = copy.deepcopy(fixture)
            changed_source["tool_tree"]["ino"] += 1
            rejects(lambda: apm.mount_arguments(changed_source, policy, opened), contains="source directory changed")
            count += 1
        finally:
            for fd in opened:
                os.close(fd)
        check(["--ro-bind", "/usr", "/usr"] != argv[:3] and "--tmp-overlay" not in argv and "--overlay" not in argv,
              "APM mounts permit a host/writable runtime fallback")
        layout = apm.mount_layout(fixture)
        records = apm.mount_records("1 0 0:1 / /usr ro,nodev - overlay overlay ro,lowerdir=tools:core:base,userxattr\n"
                                   "2 0 0:2 / /etc ro,nodev - overlay overlay ro,lowerdir=core:base,userxattr\n"
                                   "3 0 0:3 / /opt ro,nodev - overlay overlay ro,lowerdir=core:base,userxattr\n")
        check(set(apm.verify_mounts(layout, records, policy)) == {"/usr", "/etc", "/opt"}, "Read-only installed topology rejected")
        for mutation in ({"options": ["rw"]}, {"type": "ext4"}, {"super_options": ["lowerdir=host"]},
                         {"super_options": ["lowerdir=tools:core:base", "upperdir=mutable"]}):
            bad = copy.deepcopy(records)
            bad["/usr"].update(mutation)
            rejects(lambda bad=bad: apm.verify_mounts(layout, bad, policy))
            count += 1
        launcher = load("launcher")
        launcher.UID, launcher.GATE = os.getuid(), root / "gates/profile.lock"
        launcher.prepare_profile_gate()
        inode = launcher.GATE.stat().st_ino
        launcher.prepare_profile_gate()
        check(launcher.GATE.stat().st_ino == inode and launcher.GATE.stat().st_mode & 0o777 == 0o600,
              "Profile gate creation replaced the original lock inode")
        launcher.GATE.chmod(0o644)
        rejects(launcher.prepare_profile_gate, contains="gate metadata")
        launcher.GATE.unlink()
        launcher.GATE.symlink_to(root / "unrelated")
        rejects(launcher.prepare_profile_gate, errors=(OSError,))
        count += 3
        count += 8
    return count


def graphics_cases(config, policy):
    launcher = load("launcher")
    expected = {"LIBGL_ALWAYS_SOFTWARE": "1", "GBM_ALWAYS_SOFTWARE": "1", "GALLIUM_DRIVER": "llvmpipe"}
    check(launcher.GRAPHICS_ENV == expected, "Explicit CPU Mesa policy changed")
    check(launcher.RENDER_FLAGS == tuple(policy.RENDER_FLAGS), "Renderer/account Chromium flags diverged")
    check("--disable-gpu-compositing" in launcher.RENDER_FLAGS and not {
        "--disable-gpu", "--disable-gpu-sandbox", "--no-sandbox", "--disable-seccomp-filter-sandbox",
        "--disable-namespace-sandbox"}.intersection(launcher.RENDER_FLAGS), "CPU compositor policy weakened sandboxing")
    original = {name: os.environ.get(name) for name in expected}
    count = 3
    try:
        os.environ.update(LIBGL_ALWAYS_SOFTWARE="0", GBM_ALWAYS_SOFTWARE="0", GALLIUM_DRIVER="radeonsi")
        for apm in (False, True):
            current = dict(config, schema=policy.APM_SCHEMA, apm={"package": "case.apm"}) if apm else config
            launcher.configure({"config": current, "identity": {},
                                "sha256": {"fixture": "a" * 64, "verifier_source": "b" * 64}})
            actual = {name: launcher.BASE_ENV.get(name) for name in expected}
            check(actual == expected, "Sanitized proof/account environment inherited host graphics selection")
            launcher.require_graphics_environment(actual)
            count += 1
    finally:
        for name, value in original.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    for invalid in (None, {}, {**expected, "GBM_ALWAYS_SOFTWARE": "0"},
                    {**expected, "GALLIUM_DRIVER": "radeonsi"}, {**expected, "LD_PRELOAD": "foreign"}):
        rejects(lambda invalid=invalid: launcher.require_graphics_environment(invalid), contains="graphics environment")
        count += 1
    presentation = {"gpuFeatureStatus": {"gpu_compositing": "disabled_software"},
                    "windowVisible": True, "surface": {"visibility": "visible"}}
    launcher.require_renderer_presentation(presentation)
    count += 1
    for invalid in ({}, {**presentation, "gpuFeatureStatus": None},
                    {**presentation, "gpuFeatureStatus": {"gpu_compositing": "enabled"}},
                    {**presentation, "gpuFeatureStatus": {"gpu_compositing": "unavailable_software"}},
                    {**presentation, "windowVisible": False}, {**presentation, "surface": None},
                    {**presentation, "surface": {"visibility": "hidden"}}):
        rejects(lambda invalid=invalid: launcher.require_renderer_presentation(invalid))
        count += 1
    return count



def network_notification_cases():
    launcher = load("launcher")

    def attribute(kind, value):
        data = struct.pack("=HH", len(value) + 4, kind) + value
        return data + b"\0" * (-len(data) % 4)

    name = attribute(3, b"wlp4s0\0")
    wireless = attribute(11, b"\0" * 16)

    def packet(kind=16, index=3, change=0, attributes=None, sender=0, flags=0):
        body = struct.pack("=BBHiII", 0, 0, 1, index, 69699, change)
        body += name + wireless if attributes is None else attributes
        return struct.pack("=IHHII", len(body) + 16, kind, flags, 0, sender) + body

    valid = packet()
    check(launcher.wireless_status_only(valid, 0, {3}), "Pure observed WEXT status was rejected")
    check(launcher.wireless_status_only(valid + valid, 0, {3}), "Complete status-only batch was rejected")
    count = 2
    invalid = [
        (valid, 42, {3}), (valid, 0, {4}),
        (packet(change=1), 0, {3}), (packet(sender=42), 0, {3}), (packet(flags=2), 0, {3}),
        (packet(kind=17), 0, {3}), (packet(kind=20), 0, {3}), (packet(kind=21), 0, {3}),
        (packet(attributes=name), 0, {3}), (packet(attributes=wireless), 0, {3}),
        (packet(attributes=name + wireless + attribute(4, struct.pack("=I", 1500))), 0, {3}),
        (packet(attributes=name + name + wireless), 0, {3}),
        (packet(attributes=attribute(3, b"wlp4s0") + wireless), 0, {3}),
        (packet(attributes=name + attribute(11, b"")), 0, {3}),
        (valid[:-1], 0, {3}), (valid + b"\0", 0, {3}), (b"", 0, {3}),
        (valid + packet(kind=20), 0, {3}),
    ]
    for data, sender, interfaces in invalid:
        check(not launcher.wireless_status_only(data, sender, interfaces),
              "Topology, unknown-origin or malformed network event was ignored")
        count += 1

    address = socket.inet_pton(socket.AF_INET6, "2001:db8::7")
    known_ipv6 = frozenset({(3, 64, address)})
    cache = attribute(6, struct.pack("=IIII", 1800, 3600, 1, 2))
    address_attribute = attribute(1, address)
    address_flags = attribute(8, struct.pack("=I", 0))

    def renewal(kind=20, index=3, prefix=64, family=socket.AF_INET6, addr_flags=0,
                scope=0, sender=0, flags=0, sequence=0, attributes=None):
        body = struct.pack("=BBBBI", family, prefix, addr_flags, scope, index)
        body += address_attribute + cache + address_flags if attributes is None else attributes
        return struct.pack("=IHHII", len(body) + 16, kind, flags, sequence, sender) + body

    refresh = renewal()
    check(launcher.ipv6_lifetime_refresh_only(refresh, 0, known_ipv6),
          "Known IPv6 lifetime renewal invalidated the unchanged deny set")
    check(launcher.ipv6_lifetime_refresh_only(refresh + refresh, 0, known_ipv6),
          "Complete known-address renewal batch was rejected")
    no_prefix_refresh = renewal(attributes=address_attribute + cache + attribute(8, struct.pack("=I", 0x200)))
    check(launcher.ipv6_lifetime_refresh_only(no_prefix_refresh, 0, known_ipv6),
          "Observed IFA_F_NOPREFIXROUTE renewal invalidated the frozen deny set")
    count += 3
    new_address = renewal(attributes=attribute(1, socket.inet_pton(socket.AF_INET6, "2001:db8::8")) + cache + address_flags)
    invalid_renewals = [
        (refresh, 42, known_ipv6), (refresh, 0, frozenset()),
        (renewal(sender=42), 0, known_ipv6), (renewal(flags=2), 0, known_ipv6),
        (renewal(sequence=1), 0, known_ipv6), (renewal(kind=21), 0, known_ipv6),
        (renewal(index=4), 0, known_ipv6), (renewal(prefix=63), 0, known_ipv6),
        (renewal(family=socket.AF_INET), 0, known_ipv6), (renewal(addr_flags=1), 0, known_ipv6),
        (renewal(scope=253), 0, known_ipv6), (new_address, 0, known_ipv6),
        (renewal(attributes=address_attribute + cache), 0, known_ipv6),
        (renewal(attributes=address_attribute + address_flags), 0, known_ipv6),
        (renewal(attributes=address_attribute + address_attribute + cache + address_flags), 0, known_ipv6),
        (renewal(attributes=address_attribute + cache + address_flags + attribute(2, address)), 0, known_ipv6),
        (renewal(attributes=attribute(1, address[:-1]) + cache + address_flags), 0, known_ipv6),
        (renewal(attributes=address_attribute + cache + attribute(8, struct.pack("=I", 1))), 0, known_ipv6),
        (renewal(attributes=address_attribute + cache + attribute(8, struct.pack("=I", 0x4000))), 0, known_ipv6),
        (renewal(attributes=attribute(1, socket.inet_pton(socket.AF_INET6, "2001:db8::8")) + cache + attribute(8, struct.pack("=I", 0x200))), 0, known_ipv6),
        (renewal(attributes=address_attribute + attribute(6, struct.pack("=IIII", 3601, 3600, 1, 2)) + address_flags), 0, known_ipv6),
        (renewal(attributes=address_attribute + attribute(6, struct.pack("=IIII", 0, 0, 1, 2)) + address_flags), 0, known_ipv6),
        (refresh[:-1], 0, known_ipv6), (refresh + b"\0", 0, known_ipv6), (b"", 0, known_ipv6),
        (refresh + new_address, 0, known_ipv6), (refresh + valid, 0, known_ipv6),
    ]
    for data, sender, frozen in invalid_renewals:
        check(not launcher.ipv6_lifetime_refresh_only(data, sender, frozen),
              "Unknown address, changed identity or malformed renewal bypassed the frozen deny set")
        count += 1

    class Watcher:
        def __init__(self, messages):
            self.messages = iter(messages)

        def recvmsg(self, *_args):
            try:
                return next(self.messages)
            except StopIteration:
                raise BlockingIOError()

    status = (valid, [], 0, (0, 1))
    address_status = (refresh, [], 0, (0, 0x100))
    check(launcher.drain_host_network_events(Watcher([status, status]), {3}, known_ipv6) == (2, 0),
          "Status-only queue did not drain without invalidating policy")
    check(launcher.drain_host_network_events(Watcher([status, address_status, (no_prefix_refresh, [], 0, (0, 0x100))]), {3}, known_ipv6) == (1, 2),
          "Wireless and known-address renewal evidence was conflated")
    bad_messages = [
        [status, (packet(kind=20), [], 0, (0, 16))],
        [(valid, [], socket.MSG_TRUNC, (0, 1))],
        [(valid, [], 0, (42, 1))],
        [address_status, (new_address, [], 0, (0, 0x100))],
        [(refresh, [], socket.MSG_TRUNC, (0, 0x100))],
        [(refresh, [], socket.MSG_CTRUNC, (0, 0x100))],
        [(refresh, [], 0, (0, 1))],
        [(refresh, [], 0, (42, 0x100))],
        [address_status] * 64,
    ]
    for messages in bad_messages:
        rejects(lambda messages=messages: launcher.drain_host_network_events(
            Watcher(messages), {3}, known_ipv6), errors=(launcher.Refusal,))
    return count + 2 + len(bad_messages)


def persistent_cases(config, policy):
    launcher, renderer, cli = load("launcher"), load("renderer"), load("cli")
    home = Path(config["home"])
    profile = home / ".local/share/welink-native/profile"
    image = home / ".local/opt/welink-native-r46.3/image"
    current = dict(config, schema=policy.PERSISTENT_SCHEMA, image=str(image), profile=str(profile),
                   video_device="/dev/video42", video_label="WeLink-T0-2F27FC00")
    directories = {str(path): {"dev": 1, "ino": index + 1, "uid": config["uid"], "mode": 0o700} for index, path in
                   enumerate((home, home / ".config", home / ".cache", profile.parent, profile, profile / "runtime"))}
    descriptor = {"schema": policy.PERSISTENT_RUNTIME, "product": "welink", "package": policy.WELINK_PACKAGE,
                  "build": "welink-native-linux-ia32-r46.3", "directories": directories,
                  "marker_sha256": "b" * 64, "build_sha256": "c" * 64,
                  "launcher": {"path": str(home / ".local/bin/welink-native"), "sha256": "d" * 64},
                  "blocked_home": {str(home / ".local/share/hit-welink-native"): "directory",
                                   str(home / ".local/bin/hit-welink-native"): "file"}}
    current["persistent"] = descriptor
    check(policy.validate_config(current) == current, "Normal persistent WeLink config rejected")
    count = 1
    for field, invalid in (("profile", str(home / "blank-profile")), ("profile", str(home / ".local/share/welink-native-apm/profile")),
                           ("profile", str(home / ".local/share/hit-welink-native/profile")),
                           ("image", str(home / ".local/opt/hit-welink-native-r45.23/image")),
                           ("image", str(home / ".local/opt/welink-native-apm/r46.3/image")),
                           ("video_device", "/dev/video0"), ("video_label", "default"),
                           ("schema", policy.SCHEMA), ("apm", {})):
        rejects(lambda field=field, invalid=invalid: policy.validate_config({**current, field: invalid}))
        count += 1
    for field, invalid in (("product", "hit"), ("package", "cn.edu.hit.welink.native"), ("build", "welink-native-linux-ia32-r46.2"),
                           ("directories", {}), ("marker_sha256", ""), ("blocked_home", {"/tmp/fake": "directory"}),
                           ("launcher", {"path": "/usr/bin/welink-native", "sha256": "d" * 64})):
        rejects(lambda field=field, invalid=invalid: policy.validate_config({**current, "persistent": {**descriptor, field: invalid}}))
        count += 1
    boundary = {"persistent": {"descriptor_sha256": policy.object_hash(descriptor), "directories": directories,
                                "real_home_bound": True, "protected_home_masked": True}}
    policy.require_persistent_receipt(current, boundary)
    for field in ("descriptor_sha256", "directories", "real_home_bound", "protected_home_masked"):
        wrong = copy.deepcopy(boundary)
        wrong["persistent"][field] = None
        rejects(lambda wrong=wrong: policy.require_persistent_receipt(current, wrong))
        count += 1
    cli.policy.load_session = lambda _path: {"config": current}
    rejects(lambda: cli.plan(SimpleNamespace(session="unused", mode="renderer")), contains="never launches the empty renderer")
    count += 1
    with tempfile.TemporaryDirectory(prefix="tier0-persistent-cases-") as temporary:
        root = Path(temporary)
        inode = policy.directory_identity(root, os.getuid())
        check(inode["ino"] == root.stat().st_ino, "Real directory inode was not recorded")
        alias = root / "alias"
        alias.symlink_to(root, target_is_directory=True)
        rejects(lambda: policy.directory_identity(alias, os.getuid()), contains="Unsafe persistent directory")
        source = root / "inert-input"
        source.write_bytes(b"Offline case input; never executed.\n")
        source.chmod(0o700)
        digest = policy.digest(source)
        plan = {"config": current, "identity": {}, "run_root": str(root), "_inside_fd": 99,
                "sha256": {name: digest for name in ("launcher", "graph_script", "native_owner_exe", "verifier_exe", "fixture", "verifier_source")},
                "_inputs": {name: str(source) for name in ("launcher", "graph_script", "native_owner_exe", "verifier_exe", "fixture")},
                "_persistent_sources": {name: policy.digest(Path(__file__).with_name(name)) for name in ("policy.py", "apm.py", "renderer.py", "renderer.cjs")}}
        launcher.configure(plan)
        launcher.UID = os.getuid()  # Offline input files belong to the test runner, not a desktop account.
        def has(argv, *sequence):
            return any(argv[index:index + len(sequence)] == list(sequence) for index in range(len(argv)))
        for mode in ("probe", "run"):
            opened = []
            try:
                argv = launcher.build_command(plan, mode, 100, root / "proxy", 98, opened)
            finally:
                for fd in opened:
                    os.close(fd)
            check(has(argv, "--ro-bind", str(home), str(home)), "Persistent HOME was not bound in place")
            check(not any(has(argv, "--dir", str(path)) for path in (home, home / ".config", home / ".cache")), "Persistent HOME/config/cache was fabricated")
            check(has(argv, "--bind", str(profile.parent), str(profile.parent)) == (mode == "run"), "Probe/account profile write gate changed")
            check(has(argv, "--tmpfs", str(home / ".local/share/hit-welink-native")) and
                  has(argv, "--ro-bind", "/dev/null", str(home / ".local/bin/hit-welink-native")), "HIT roots/entrypoints were not masked")
            check(has(argv, "--dev-bind", "/dev/video42", "/dev/video42") and
                  not any(path in argv for path in ("/dev/snd", "/dev/video0", "/dev/dri", "/run/user/1234/pulse/native")), "Host/physical media fallback leaked")
            check(not any(argv[index:index + 3][-1:] == [str(image / "resources/app/main.js")] and argv[index] == "--ro-bind-fd"
                          for index in range(len(argv))), "Actual app entry was replaced")
            count += 6
        count += 2
    vendor = {"role": "trusted-vendor", "pid": 100, "preferences": {"sandbox": False, "nodeIntegration": True, "contextIsolation": False},
              "process": {"NoNewPrivs": 1, "CapEff": 0, "Seccomp": 0, "nested_user": False, "nested_pid": False, "nested_net": False}}
    renderer.require_role(launcher, vendor)
    renderer.require_role(launcher, {"role": "uncommitted", "pid": 0})
    count += 2  # Logged-in local UI is accepted without inventing a sandboxed SSO view.
    untrusted = {**vendor, "role": "untrusted", "preferences": {"sandbox": True, "nodeIntegration": False, "contextIsolation": True, "webSecurity": True},
                 "process": {"NoNewPrivs": 1, "CapEff": 0, "Seccomp": 2, "nested_user": True, "nested_pid": True, "nested_net": True}}
    renderer.require_role(launcher, untrusted)
    rejects(lambda: renderer.require_role(launcher, {**vendor, "role": "untrusted"}), contains="sandbox preferences")
    count += 2
    for field, invalid in (("NoNewPrivs", 0), ("CapEff", 1), ("Seccomp", 0), ("nested_user", False), ("nested_pid", False), ("nested_net", False)):
        rejects(lambda field=field, invalid=invalid: renderer.require_role(launcher, {**untrusted, "process": {**untrusted["process"], field: invalid}}))
        count += 1
    for field, invalid in (("sandbox", False), ("nodeIntegration", True), ("contextIsolation", False), ("webSecurity", False)):
        rejects(lambda field=field, invalid=invalid: renderer.require_role(launcher, {**untrusted, "preferences": {**untrusted["preferences"], field: invalid}}))
        count += 1
    rejects(lambda: renderer.require_role(launcher, {**vendor, "process": {**vendor["process"], "NoNewPrivs": 0}}))
    rejects(lambda: renderer.require_role(launcher, {**vendor, "role": "pretend-sandbox"}))
    count += 2
    class MemorySocket:
        def __init__(self, incoming=b""):
            self.incoming, self.sent = incoming, bytearray()

        def recv(self, size):
            value, self.incoming = self.incoming[:size], self.incoming[size:]
            return value

        def sendall(self, value):
            self.sent.extend(value)

    inspector = object.__new__(renderer.Inspector)
    inspector.m, inspector.deadline, inspector.buffer, inspector.lifetime = launcher, time.monotonic() + 3, bytearray(), None
    for length in (1, 125, 126, 65535, 65536):
        inspector.socket = MemorySocket()
        data = b"x" * length
        inspector._send(1, data)
        frame = inspector.socket.sent
        offset = 2 if length < 126 else 4 if length < 65536 else 10
        mask = frame[offset:offset + 4]
        decoded = bytes(value ^ mask[index % 4] for index, value in enumerate(frame[offset + 4:]))
        check(frame[0] == 0x81 and frame[1] & 0x80 and decoded == data, "Inspector client framing/masking changed")
        count += 1
    inspector.socket = MemorySocket(b'\x01\x05{"id"\x89\x01x\x80\x03:1}')
    check(inspector._message() == {"id": 1} and inspector.socket.sent[0] == 0x8a, "Inspector fragmentation/ping handling changed")
    inspector.socket = MemorySocket(b"\x81\x7f" + struct.pack("!Q", launcher.MAX_JSON + 1))
    rejects(inspector._message, contains="Oversized inspector response")
    inspector.socket = MemorySocket()
    rejects(inspector._receive, contains="inspector closed")
    def parent_stop():
        raise RuntimeError("owned parent stop")
    inspector.lifetime = parent_stop
    rejects(inspector._receive, contains="owned parent stop")
    closed_view = SimpleNamespace(proc_info=lambda _pid: None, require=launcher.require)
    check(renderer.renderer_process(closed_view, 10, 100, {}) is None,
          "A naturally closed SSO view was treated as a missing-sandbox failure")
    unrelated = SimpleNamespace(proc_info=lambda pid: {"pid": pid, "start_ticks": 9}, require=launcher.require)
    rejects(lambda: renderer.renderer_process(unrelated, 10, 100, {}), contains="owned original Electron")
    count += 2
    count += 4
    return count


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
    count += apm_cases(config, policy)
    count += graphics_cases(config, policy)
    count += network_notification_cases()
    count += persistent_cases(config, policy)
    print(json.dumps({"cases_passed": count, "media_opened": False, "processes_started": False,
                      "live_readiness": False, "peer_acceptance": False,
                      "scope": "boot/session/source/config, persistent HOME/product/mounts and actual renderer roles, installed APM topology, software graphics and graph fail-closed policy; not hardware proof"}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
