#!/usr/bin/env python3
"""Finite synthetic V4L2 writer, adapted from the previously observed FFmpeg route.

No module/ACL provisioning and no capture reads. Only a named virtual loopback
node is opened, then queried with QUERYCAP/G_FMT. Real readiness requires output
frames and the exclusive capture-only YU12 format, never FFmpeg startup alone.
"""
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import struct
import subprocess
import time


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def save(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def query(fd, live):
    cap = bytearray(104)
    fcntl.ioctl(fd, 0x80685600, cap, True)
    values = struct.unpack("=16s32s32sIII3I", cap)
    caps = values[5] if values[4] & 0x80000000 else values[4]
    require(bool(caps & 1) == live and bool(caps & 2) != live,
            "Loopback is not exclusive idle-output/live-capture; preserve existing producer")
    result = {"effective_caps": caps, "video_capture": bool(caps & 1), "video_output": bool(caps & 2)}
    if live:
        fmt = bytearray(208)
        struct.pack_into("=I", fmt, 0, 1)
        fcntl.ioctl(fd, 0xC0D05604, fmt, True)
        width, height, fourcc, field, stride, size = struct.unpack_from("=6I", fmt, 8)
        require((width, height, struct.pack("=I", fourcc), stride, size) == (640, 360, b"YU12", 640, 345600),
                "Loopback format differs from the synthetic producer")
        result["format"] = {"width": width, "height": height, "fourcc": "YU12", "field": field,
                            "bytes_per_line": stride, "size_image": size}
    return result


class Writer:
    def __init__(self, plan, root, deadline, verify_video, proc_info):
        self.plan, self.root, self.deadline = plan, root, deadline
        self.verify_video, self.proc_info = verify_video, proc_info
        self.process = self.selector = self.log = self.journal = None
        self.device_fd = self.fixture_fd = self.lock_fd = None
        self.pending = bytearray()
        self.progress = {}
        self.frames = 0
        self.out_time_us = 0
        self.last_progress = time.monotonic()
        self.ready = False
        self.receipt = None
        self.identity = None
        self.producer = None
        try:
            self.launch()
        except BaseException:
            self.close()
            raise

    def launch(self):
        config = self.plan["config"]
        self.verify_video(expected=self.plan["_video"])
        device = Path(config["video_device"])
        lock = Path(config["artifact_parent"]) / (device.name + ".writer.lock")
        self.lock_fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        info = os.fstat(self.lock_fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == config["uid"] and info.st_nlink == 1 and not info.st_mode & 0o077,
                "Unsafe writer lock")
        fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.device_fd = os.open(device, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        info = os.fstat(self.device_fd)
        require({"device": info.st_dev, "inode": info.st_ino, "rdev": info.st_rdev} ==
                {key: self.plan["_video"][key] for key in ("device", "inode", "rdev")}, "Loopback changed during open")
        before = query(self.device_fd, False)
        self.fixture_fd = os.open(self.plan["video_fixture"], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        fixture_stat = os.fstat(self.fixture_fd)
        require(stat.S_ISREG(fixture_stat.st_mode), "Video fixture is not a regular file")
        digest = hashlib.sha256()
        while True:
            data = os.read(self.fixture_fd, 1024 * 1024)
            if not data:
                break
            digest.update(data)
        require(digest.hexdigest() == self.plan["sha256"]["video_fixture"], "Video fixture changed")
        os.lseek(self.fixture_fd, 0, os.SEEK_SET)
        remaining = self.deadline - time.monotonic()
        require(remaining > 25, "Insufficient finite video budget")
        argv = [config["ffmpeg"], "-nostdin", "-hide_banner", "-loglevel", "warning", "-nostats", "-stats_period", "1",
                "-progress", "pipe:1", "-re", "-stream_loop", "-1", "-i", f"/proc/self/fd/{self.fixture_fd}",
                "-map", "0:v:0", "-an", "-t", str(remaining), "-r", "15", "-pix_fmt", "yuv420p", "-f", "v4l2",
                f"/proc/self/fd/{self.device_fd}"]
        supervised = ["/usr/bin/timeout", "--signal=TERM", "--kill-after=3s", str(remaining) + "s", *argv]
        parent = os.getpid()
        libc = ctypes.CDLL(None, use_errno=True)
        def guard():
            if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
                os._exit(125)
        self.log = (self.root / "logs/video-stderr.log").open("xb")
        self.journal = (self.root / "state/video-progress.jsonl").open("x", encoding="utf-8")
        self.process = subprocess.Popen(supervised, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self.log,
                                        env={"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": config["home"]},
                                        close_fds=True, pass_fds=(self.device_fd, self.fixture_fd),
                                        start_new_session=True, preexec_fn=guard)
        self.identity = self.proc_info(self.process.pid)
        require(self.identity is not None, "Video supervisor vanished")
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        save(self.root / "state/video-launch.json", {"identity": self.plan["identity"], "argv": supervised,
             "device": self.plan["_video"], "before": before, "supervisor": self.identity,
             "deadline_monotonic": self.deadline, "fixture_sha256": digest.hexdigest(), "peer_reception_claimed": False})
        startup = min(self.deadline, time.monotonic() + 20)
        while not self.ready:
            require(time.monotonic() < startup, "No verified video output within startup deadline")
            self.consume(0.2)
            require(self.process.poll() is None, "Video producer exited during startup")
            if self.frames >= 15 and self.out_time_us > 0:
                live = query(self.device_fd, True)
                self.verify_video(expected=self.plan["_video"])
                children = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children").read_text().split()
                require(len(children) == 1, "No unique owned FFmpeg producer")
                self.producer = self.proc_info(int(children[0]))
                require(self.producer is not None and os.readlink(f"/proc/{self.producer['pid']}/exe") == config["ffmpeg"],
                        "Unexpected owned video executable")
                self.receipt = {"identity": self.plan["identity"], "device": self.plan["_video"], "live": live,
                    "supervisor": self.identity, "producer": self.producer, "deadline_monotonic": self.deadline,
                    "fixture_sha256": digest.hexdigest(), "frames": self.frames, "out_time_us": self.out_time_us,
                    "frame_output_observed": True,
                    "physical_capture_performed": False, "peer_reception_claimed": False}
                save(self.root / "state/video-ready.json", self.receipt)
                self.ready = True

    def consume(self, timeout):
        for key, _ in self.selector.select(timeout):
            chunk = os.read(key.fileobj.fileno(), 65536)
            require(chunk, "Video progress pipe closed")
            self.pending.extend(chunk)
            require(len(self.pending) <= 65536, "Oversized video progress line")
            while b"\n" in self.pending:
                line, _, rest = self.pending.partition(b"\n")
                self.pending[:] = rest
                name, separator, value = line.decode("ascii", "strict").strip().partition("=")
                if not separator:
                    continue
                self.progress[name] = value.strip()
                if name == "progress":
                    frames = int(self.progress.get("frame", "0"))
                    self.out_time_us = int(self.progress.get("out_time_us", "0"))
                    require(frames >= self.frames, "Video frame counter moved backwards")
                    if frames > self.frames:
                        self.last_progress = time.monotonic()
                    self.frames = frames
                    self.journal.write(json.dumps({"monotonic": time.monotonic(), **self.progress}) + "\n")
                    self.journal.flush()
                    self.progress.clear()

    def check(self):
        require(self.process.poll() is None and self.proc_info(self.process.pid) == self.identity,
                "Owned video lifetime lost")
        require(self.proc_info(self.producer["pid"]) == self.producer, "Owned FFmpeg identity changed")
        self.consume(0)
        require(time.monotonic() - self.last_progress < 8, "Synthetic video frame output stalled")
        current = Path(self.plan["config"]["video_device"]).lstat()
        require((current.st_dev, current.st_ino, current.st_rdev) == tuple(self.plan["_video"][k] for k in ("device", "inode", "rdev")),
                "Verified loopback node replaced")

    def close(self):
        if self.process is not None and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=3)
        if self.selector is not None:
            self.selector.close()
        if self.process is not None and self.process.stdout is not None:
            self.process.stdout.close()
        for stream in (self.log, self.journal):
            if stream is not None:
                stream.close()
        for fd in (self.fixture_fd, self.device_fd, self.lock_fd):
            if fd is not None:
                os.close(fd)
        self.fixture_fd = self.device_fd = self.lock_fd = None
        if self.process is not None:
            save(self.root / "state/video-closed.json", {"identity": self.plan["identity"], "ready": self.ready,
                 "frames": self.frames, "exit_code": self.process.returncode, "closed_monotonic": time.monotonic(),
                 "peer_reception_claimed": False})


def start(plan, root, deadline, verify_video, proc_info):
    return Writer(plan, root, deadline, verify_video, proc_info)
