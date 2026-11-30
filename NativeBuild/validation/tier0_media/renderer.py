#!/usr/bin/python3
"""Run a genuine empty-profile renderer workload through the frozen media boundary.
The original launcher, network gate, boundary checks and finite guardian are reused.
Only the workload command factory is adapted. The outer owner supplies synthetic
video; the genuine renderer uses an empty profile and never requests capture.
"""
import argparse
import fcntl
import importlib.util
import json
import math
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys


def load_launcher(path):
    spec = importlib.util.spec_from_file_location("rina_renderer_boundary", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inside(m, fd, deadline):
    m.require(Path(__file__).resolve() == m.NS / "code/renderer-proof.py", "Wrong internal proof entry")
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
        result["network"] = ack["receipt"]
        witness.close()
        m.exclusive(m.NS / "state/proof-identity.json", m.encoded({"uid": m.UID, "identity": m.IDENTITY}))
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
        m.require(evidence.get("gpuProcessFailures") == [], "GPU process failed during renderer proof")
        m.require(proof.get("NoNewPrivs") == 1 and proof.get("Seccomp") == 2 and all(proof.get(k) is True for k in ("nested_user","nested_pid","nested_net")), "Renderer sandbox evidence incomplete")
        m.require(evidence.get("identity") == m.IDENTITY, "Renderer fixture identity mismatch")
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
