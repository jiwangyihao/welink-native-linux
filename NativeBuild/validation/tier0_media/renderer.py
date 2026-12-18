#!/usr/bin/python3
"""Actual persistent application observation and separate legacy fixture proof.

Persistent runs attach a guest-local inspector to the normal unchanged entry.
The observer never creates a window/profile or acts on application controls.
The isolated renderer fixture remains available only for non-persistent plans.
"""
import argparse
import base64
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import selectors
import re
import socket
import subprocess
import sys
import struct
import time


class Inspector:
    """Bounded RFC6455 client for the owned loopback-only Node inspector."""
    def __init__(self, boundary, endpoint, deadline, lifetime=None):
        self.m, self.deadline, self.serial, self.buffer = boundary, deadline, 0, bytearray()
        self.lifetime = lifetime
        match = re.fullmatch(r"ws://127\.0\.0\.1:([0-9]{1,5})(/[a-f0-9-]{36})", endpoint)
        boundary.require(match is not None and 0 < int(match[1]) < 65536, "Inspector endpoint is not private guest loopback")
        self.socket = socket.create_connection(("127.0.0.1", int(match[1])), timeout=2)
        self.socket.settimeout(0.2)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = f"GET {match[2]} HTTP/1.1\r\nHost: 127.0.0.1:{match[1]}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            self.socket.sendall(request.encode("ascii"))
            while b"\r\n\r\n" not in self.buffer:
                self._receive()
                boundary.require(len(self.buffer) <= 16384, "Oversized inspector handshake")
            headers, _, rest = self.buffer.partition(b"\r\n\r\n")
            self.buffer = bytearray(rest)
            lines = headers.decode("ascii").split("\r\n")
            fields = {key.lower(): value.strip() for key, value in (line.split(":", 1) for line in lines[1:])}
            expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            boundary.require(lines[0] == "HTTP/1.1 101 Switching Protocols" and fields.get("sec-websocket-accept") == expected and
                             fields.get("upgrade", "").lower() == "websocket", "Inspector upgrade was not authenticated")
        except BaseException:
            self.close()
            raise

    def _receive(self):
        while True:
            self.m.require(not self.m.STOP and self.m.now() < self.deadline, "Actual application inspector deadline/control stop")
            if self.lifetime is not None:
                self.lifetime()
            try:
                data = self.socket.recv(65536)
            except socket.timeout:
                continue
            self.m.require(bool(data), "Actual application inspector closed")
            self.buffer.extend(data)
            return

    def _read(self, size):
        while len(self.buffer) < size:
            self._receive()
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def _send(self, opcode, payload):
        self.m.require(len(payload) <= self.m.MAX_JSON, "Oversized inspector command")
        if len(payload) < 126:
            header = bytes([0x80 | opcode, 0x80 | len(payload)])
        elif len(payload) < 65536:
            header = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack("!H", len(payload))
        else:
            header = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack("!Q", len(payload))
        mask = os.urandom(4)
        self.socket.sendall(header + mask + bytes(value ^ mask[index % 4] for index, value in enumerate(payload)))

    def _message(self):
        message, started = bytearray(), False
        while True:
            first, second = self._read(2)
            opcode, length = first & 15, second & 127
            self.m.require(not first & 0x70 and not second & 0x80, "Unexpected inspector WebSocket extension/mask")
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            self.m.require(length <= self.m.MAX_JSON and len(message) + length <= self.m.MAX_JSON, "Oversized inspector response")
            payload = self._read(length)
            if opcode == 9:
                self.m.require(first & 0x80 and length <= 125, "Invalid inspector ping")
                self._send(10, payload)
                continue
            if opcode == 10:
                continue
            self.m.require((opcode == 1 and not started) or (opcode == 0 and started), "Inspector closed or sent an unexpected frame")
            started = True
            message.extend(payload)
            if first & 0x80:
                return json.loads(message)

    def evaluate(self, expression, deadline):
        self.deadline = deadline
        self.serial += 1
        self._send(1, json.dumps({"id": self.serial, "method": "Runtime.evaluate", "params": {
            "expression": expression, "awaitPromise": True, "returnByValue": True}}).encode())
        for _ in range(256):
            reply = self._message()
            if reply.get("id") != self.serial:
                continue
            result = reply.get("result", {})
            self.m.require("error" not in reply and "exceptionDetails" not in result,
                           "Actual application inspector evaluation failed: " + json.dumps(reply.get("error", result.get("exceptionDetails"))))
            return result.get("result", {}).get("value")
        raise self.m.Refusal("Inspector event queue exceeded its bound")

    def close(self):
        self.socket.close()


def require_role(boundary, renderer):
    """No SSO-existence gate: only instantiated untrusted roles need Chromium sandboxing."""
    role = renderer.get("role")
    boundary.require(role in ("trusted-vendor", "untrusted", "uncommitted"), "Unknown actual renderer role")
    if role == "untrusted":
        prefs = renderer.get("preferences", {})
        boundary.require(prefs.get("sandbox") is True and prefs.get("nodeIntegration") is False and
                         prefs.get("contextIsolation") is True and prefs.get("webSecurity") is True,
                         "Actual untrusted/SSO view lacks its mandatory sandbox preferences")
    if renderer.get("pid", 0) > 0:
        proof = renderer.get("process", {})
        boundary.require(proof.get("NoNewPrivs") == 1 and proof.get("CapEff") == 0,
                         "Actual renderer lost NNP or gained capabilities")
        if role == "untrusted" or renderer.get("preferences", {}).get("sandbox") is True:
            boundary.require(proof.get("Seccomp") == 2 and all(proof.get(key) is True for key in ("nested_user", "nested_pid", "nested_net")),
                             "Actual sandboxed renderer lacks genuine nested namespaces/seccomp")


def renderer_process(boundary, main_pid, pid, owned):
    """An SSO view closing during observation is not a missing-sandbox failure."""
    current = boundary.proc_info(pid)
    if current is None:
        return None
    boundary.require(current == owned.get(pid), "Renderer is not an owned original Electron descendant")
    try:
        boundary.require(os.readlink(f"/proc/{pid}/exe") == str(boundary.IMAGE / "electron"), "Renderer executable changed")
        status = boundary.status_fields(pid)
        proof = {"identity": current, "NoNewPrivs": int(status.get("NoNewPrivs", "-1")),
                 "Seccomp": int(status.get("Seccomp", "-1")), "CapEff": int(status.get("CapEff", "-1"), 16),
                 **{"nested_" + name: boundary.namespace(pid, name) != boundary.namespace(main_pid, name) for name in ("user", "pid", "net")}}
    except FileNotFoundError:
        boundary.require(boundary.proc_info(pid) is None, "Renderer changed during process observation")
        return None
    latest = boundary.proc_info(pid)
    if latest is None:
        return None
    boundary.require(latest == current, "Renderer PID identity changed during observation")
    return proof


class ActualApplication:
    def __init__(self, boundary, plan, app, deadline, lifetime):
        self.m, self.plan, self.app, self.deadline = boundary, plan, app, deadline
        self.inspector, self.next_check, self.last_roles, self.roles_fd = None, 0, None, None
        self.observer = "process.mainModule.require('/run/tier0-media/code/renderer.cjs')"
        self.lifetime = lifetime
        self.main_identity = boundary.proc_info(app.pid)

    def validate(self, value):
        m, config = self.m, self.plan["config"]
        m.require(isinstance(value, dict) and value.get("schema") == "tier0-persistent-application/v1" and
                  value.get("identity") == self.plan["identity"] and value.get("mainPid") == self.app.pid and
                  m.proc_info(self.app.pid) == self.main_identity, "Actual application process/evidence identity changed")
        m.require(value.get("accountProfileUsed") is True and value.get("entryOverlayUsed") is False and
                  value.get("observerRequestedMedia") is False and value.get("executable") == str(m.IMAGE / "electron") and
                  value.get("loadedMain") == str(m.IMAGE / "resources/app/main.js") and
                  value.get("appRoot") == str(m.IMAGE / "resources/app") and value.get("home") == str(m.HOME) and
                  value.get("profile") == str(m.PROFILE) and value.get("userData") == str(m.PROFILE / "runtime"),
                  "Actual application used a substituted entry, HOME or profile")
        product = value.get("product", {})
        m.require(product.get("product") == "welink" and product.get("build") == config["persistent"]["build"], "Actual app product/build mismatch")
        m.require(value.get("disabledSandboxFlags") == [] and value.get("failures") == [] and
                  value.get("renderFlags") == list(m.RENDER_FLAGS), "Actual application changed sandbox/graphics policy or reported a failure")
        m.require_graphics_environment(value.get("graphicsEnvironment"))
        m.require(value.get("gpuFeatureStatus", {}).get("gpu_compositing") == "disabled_software", "Actual application CPU compositor was not applied")
        main_status = m.status_fields(self.app.pid)
        m.require(main_status.get("NoNewPrivs") == "1" and int(main_status.get("CapEff", "-1"), 16) == 0,
                  "Actual app main lost NNP or gained capabilities")
        owned = {row["pid"]: row for row in m.descendants(self.app.pid)}
        renderers = value.get("renderers")
        m.require(isinstance(renderers, list) and len(renderers) <= 128, "Actual app renderer inventory missing or oversized")
        for renderer in renderers:
            if renderer.get("role") == "trusted-vendor":
                document = Path(renderer.get("document") or "/")
                m.require(document.is_relative_to(m.IMAGE / "resources/app") and document.resolve(strict=True) == document and
                          document.is_file(), "Privileged renderer is not a pinned local vendor document")
            pid = renderer.get("pid")
            m.require(type(pid) is int and pid >= 0, "Invalid actual renderer PID")
            require_role(m, {**renderer, "pid": 0})
            if pid:
                renderer["process"] = renderer_process(m, self.app.pid, pid, owned)
                if renderer["process"] is None:
                    renderer["lifecycle"] = "exited-during-observation"
                    continue
            require_role(m, renderer)
        roles = m.encoded(renderers)
        if roles != self.last_roles:
            self.last_roles = roles
            os.write(self.roles_fd, m.encoded({"identity": m.IDENTITY, "monotonic": m.now(), "renderers": renderers}))
        return value

    def prove(self):
        m = self.m
        end = min(self.deadline - 10, m.now() + 90)
        m.require(end > m.now() + 5, "Finite budget is too short to inspect the actual app")
        log = m.NS / "logs/app.log"
        endpoint = None
        while not m.STOP and self.app.poll() is None and m.now() < min(end, self.deadline - 10):
            self.lifetime()
            with log.open("rb") as stream:
                data = stream.read(1024 * 1024 + 1)
            m.require(len(data) <= 1024 * 1024, "Actual app startup log exceeded its bound")
            matches = re.findall(rb"^Debugger listening on (ws://127\.0\.0\.1:[0-9]+/[a-f0-9-]{36})\r?$", data, re.MULTILINE)
            if matches:
                m.require(len(matches) == 1, "Actual app inspector endpoint is ambiguous")
                endpoint = matches[0].decode("ascii")
                break
            time.sleep(0.1)
        m.require(endpoint is not None, "Normal WeLink did not expose its owned guest-local inspector")
        self.inspector = Inspector(m, endpoint, min(end, m.now() + 5), self.lifetime)
        self.roles_fd = os.open(m.NS / "state/application-renderers.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        # The inspector can be listening before the normal entry configures its profile.
        ready = ("Boolean(process.mainModule && process.mainModule.filename === " + json.dumps(str(m.IMAGE / "resources/app/main.js")) +
                 " && process.mainModule.require('electron').app.isReady())")
        while not self.inspector.evaluate(ready, min(end, m.now() + 2)):
            m.require(self.app.poll() is None and m.now() < end and not m.STOP, "Normal WeLink never reached app.ready")
            self.lifetime()
            time.sleep(0.1)
        binding = {"uid": m.UID, "identity": m.IDENTITY, "home": str(m.HOME), "profile": str(m.PROFILE),
                   "appRoot": str(m.IMAGE / "resources/app"), "graphicsEnvironment": m.GRAPHICS_ENV,
                   "renderFlags": list(m.RENDER_FLAGS), "imagePath": str(m.NS / "state/chromium-renderer-surface.png"),
                   "waitMilliseconds": max(1, int((end - m.now() - 1) * 1000))}
        value = self.inspector.evaluate(self.observer + ".observe(" + json.dumps(binding) + ")", end)
        evidence = self.validate(value)
        m.require(evidence.get("success") is True, "Actual persistent application surface was not ready")
        m.require_renderer_presentation(evidence)
        m.require(any(row["pid"] == evidence.get("visibleRendererPid") and row["role"] == "trusted-vendor" for row in evidence["renderers"]),
                  "Visible application surface is not the owned original vendor renderer")
        surface = m.NS / "state/chromium-renderer-surface.png"
        m.require(surface.stat().st_size > 0, "Actual application screenshot missing")
        evidence["surface_sha256"] = m.digest(surface)
        m.exclusive(m.NS / "state/chromium-renderer-evidence.json", m.encoded(evidence))
        self.next_check = m.now() + 0.5
        self.inspector.lifetime = None
        return evidence

    def check(self, force=False):
        if force or self.m.now() >= self.next_check:
            value = self.inspector.evaluate(self.observer + ".snapshot()", min(self.deadline, self.m.now() + 2))
            self.validate(value)
            self.next_check = self.m.now() + 0.5

    def close(self):
        if self.inspector is not None:
            self.inspector.close()
        if self.roles_fd is not None:
            os.close(self.roles_fd)
            self.roles_fd = None


def load_launcher(path):
    spec = importlib.util.spec_from_file_location("rina_renderer_boundary", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inside(m, fd, deadline):
    m.require(Path(__file__).resolve() == m.NS / "code/renderer-proof.py", "Wrong internal proof entry")
    m.close_inherited_descriptors(fd)
    m.require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & 15 == 15, "Unsealed internal proof plan")
    os.lseek(fd, 0, os.SEEK_SET)
    plan = json.loads(os.read(fd, m.MAX_JSON))
    os.close(fd)
    m.configure(plan)
    m.require(math.isfinite(deadline) and m.now() < deadline <= m.now() + 1800, "Invalid proof deadline")
    m.install_signals()
    m.prctl(36, 1)
    identity = m.proc_info(os.getpid())
    m.emit("network_wait", **identity, user_namespace=m.namespace(os.getpid(), "user"), network_namespace=m.namespace(os.getpid(), "net"))
    selector = selectors.DefaultSelector()
    selector.register(0, selectors.EVENT_READ)
    pending = bytearray()
    gate_deadline = min(deadline, m.now() + 15)
    while b"\n" not in pending:
        m.require(not m.STOP and m.now() < gate_deadline, "Proof network gate timed out")
        for _key, _mask in selector.select(0.2):
            data = os.read(0, 4096)
            m.require(data and len(pending) + len(data) <= m.MAX_JSON, "Proof network gate lost")
            pending.extend(data)
    selector.close()
    ack = json.loads(pending)
    m.require(ack.get("command") == "network_ready" and ack.get("pid") == os.getpid() and ack.get("start_ticks") == identity["start_ticks"], "Proof network acknowledgement mismatch")
    witness = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    witness.bind("\0" + plan["_abstract"])
    witness.listen(1)
    abi = m.landlock_scope()
    result = {"mode":"renderer-proof", "run":m.RUN, "identity":m.IDENTITY, "success":False, "launcher_sha256":plan["sha256"]["launcher"], "landlock_abi":abi,
              "account_app_started":False, "account_profile_used":False, "media_requested":False}
    try:
        result["boundary"] = m.boundary_probe(plan)
        # boundary_probe supplies APM context only after installed-runtime proof;
        # the renderer therefore cannot accidentally certify host libraries.
        result["network"] = ack["receipt"]
        witness.close()
        m.exclusive(m.NS / "state/proof-identity.json", m.encoded({"uid": m.UID, "identity": m.IDENTITY, "graphicsEnvironment": m.GRAPHICS_ENV}))
        m.exclusive(m.NS / "config/alsa-empty.conf", b"# No PCM devices, hooks, includes or null fallback.\n")
        m.exclusive(m.NS / "config/pulse-client.conf", b"default-server = unix:/run/tier0-media/pulse/native\nautospawn = no\nauto-connect-localhost = no\nauto-connect-display = no\n")
        env = dict(m.BASE_ENV, **m.MEDIA_ENV, DISPLAY=m.DISPLAY, XAUTHORITY=str(m.XAUTH),
                   DBUS_SESSION_BUS_ADDRESS="unix:path="+str(m.NS/"bus"), DBUS_SYSTEM_BUS_ADDRESS="unix:path="+str(m.NS/"no-system-bus"),
                   LD_LIBRARY_PATH=str(m.IMAGE)+":"+str(m.IMAGE/"resources/app/native/lib/runtime"),
                   XDG_CONFIG_HOME=str(m.HOME/".config"), XDG_DATA_HOME=str(m.HOME/".local/share"), XDG_CACHE_HOME=str(m.HOME/".cache"),
                   NO_AT_BRIDGE="1", GTK_USE_PORTAL="0")
        m.require(m.digest(Path(plan["_renderer_proof"]["entry"])) == plan["_renderer_proof"]["page_sha256"], "Renderer fixture is not the actual packaged entry in this namespace")
        with open(m.NS/"logs/chromium-renderer-proof.log", "xb", buffering=0) as log:
            process = subprocess.Popen([str(m.IMAGE/"electron"), "--disable-setuid-sandbox", *m.RENDER_FLAGS], env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True)
            result["renderer_workload_pid"] = process.pid
            result["renderer_workload_exit"] = process.wait(timeout=min(25, max(1, deadline-m.now()-5)))
        evidence = m.read_json(m.NS/"state/chromium-renderer-evidence.json")
        proof = evidence.get("chromium", {})
        m.require(result["renderer_workload_exit"] == 0 and evidence.get("success") is True, "Genuine renderer proof did not succeed")
        m.require(evidence.get("executable") == str(m.IMAGE/"electron") and evidence.get("accountProfileUsed") is False and evidence.get("mediaRequested") is False, "Wrong renderer proof scope")
        m.require(evidence.get("renderFlags") == list(m.RENDER_FLAGS), "Actual renderer graphics flags differ from the contained app")
        m.require_graphics_environment(evidence.get("graphicsEnvironment"))
        m.require_renderer_presentation(evidence)
        m.require(evidence.get("gpuProcessFailures") == [], "GPU process failed during renderer proof")
        m.require(proof.get("NoNewPrivs") == 1 and proof.get("Seccomp") == 2 and all(proof.get(k) is True for k in ("nested_user","nested_pid","nested_net")), "Renderer sandbox evidence incomplete")
        m.require(evidence.get("identity") == m.IDENTITY, "Renderer fixture identity mismatch")
        if "apm" in plan["config"]:
            m.policy_module().apm_module().require_receipt(plan["config"], result["boundary"], m.policy_module())
        m.require((m.NS / "state/chromium-renderer-surface.png").stat().st_size > 0, "Rendered PNG missing")
        result["renderer"] = evidence
        result["renderer_evidence_sha256"] = m.digest(m.NS/"state/chromium-renderer-evidence.json")
        result["success"] = True
        m.emit("renderer_proof", chromium=proof, evidence_sha256=result["renderer_evidence_sha256"], account_app_started=False, media_requested=False)
    except BaseException as error:
        result["error"] = str(error)
        m.emit("error", scope="renderer-proof", error=str(error))
    finally:
        witness.close()
        survivors = m.clean_descendants()
        if survivors:
            result["success"] = False
            result["cleanup_survivors"] = survivors
        result["closed_monotonic"] = m.now()
        m.exclusive(m.NS/"state/launcher-inside-receipt.json", m.encoded(result))
        m.emit("inside_closed", success=result["success"], error=result.get("error"), mode="renderer-proof")
    return 0 if result["success"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--inside", type=int)
    parser.add_argument("--deadline-monotonic", type=float)
    args = parser.parse_args()
    os.umask(0o077)
    if args.inside is not None:
        module = load_launcher(Path("/run/tier0-media/code/launcher.py"))
        return inside(module, args.inside, args.deadline_monotonic)
    if args.launcher is None or args.plan is None:
        parser.error("--launcher and --plan are required outside the boundary")
    module = load_launcher(args.launcher.resolve(strict=True))
    plan = module.validate(args.plan, "renderer")
    runner = Path(__file__).resolve(strict=True)
    page = runner.with_suffix(".cjs")
    for value in (runner, page):
        module.require(value.parent == args.launcher.resolve(strict=True).parent, "Proof inputs must be packaged source siblings")
    package_path = module.IMAGE / "resources/app/package.json"
    package = module.read_json(package_path)
    module.require(package.get("main") == "main.js", "Reviewed packaged Electron entry changed")
    entry = module.IMAGE / "resources/app/main.js"
    plan["_renderer_proof"] = {"runner":str(runner), "runner_sha256":module.digest(runner), "page":str(page), "page_sha256":module.digest(page),
                                "entry":str(entry), "entry_sha256":module.digest(entry), "package_sha256":module.digest(package_path),
                                "electron_sha256":module.digest(module.IMAGE/"electron")}
    module.exclusive(Path(plan["run_root"])/"renderer-proof-inputs.json", module.encoded(plan["_renderer_proof"]))
    original_factory = module.build_command
    def renderer_command(current, _mode, deadline, proxy, plan_fd, opened):
        # Keep the reviewed probe mounts/environment and all real outer checks.
        # Only substitute the explicitly hash-pinned local renderer workload.
        argv = original_factory(current, "probe", deadline, proxy, plan_fd, opened)
        split = max(index for index, value in enumerate(argv) if value == "--")
        prefix = argv[:split]
        inputs = current["_renderer_proof"]
        module.require(module.digest(Path(inputs["entry"])) == inputs["entry_sha256"], "Original packaged entry changed before the proof overlay")
        for key, destination in (("runner", module.NS/"code/renderer-proof.py"), ("page", Path(inputs["entry"]))):
            fd = module.regular_fd(Path(inputs[key]))
            module.require(module.digest_fd(fd) == inputs[key+"_sha256"], "Renderer proof source changed")
            opened.append(fd)
            prefix += ["--ro-bind-fd", str(fd), str(destination)]
        return prefix + ["--", "/usr/bin/python3", "-I", "-B", str(module.NS/"code/renderer-proof.py"), "--inside", str(current["_inside_fd"]), "--deadline-monotonic", str(deadline)]
    module.build_command = renderer_command
    return module.finite_guard(plan, "renderer-proof", False)


if __name__ == "__main__":
    raise SystemExit(main())
