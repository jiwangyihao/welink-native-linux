#!/usr/bin/env python3
"""Tier-0 private synthetic graph; no activation on import or --help.

Invoked ONLY by launcher.py inside its proved common containment domain:
  python3 graph.py --plan PLAN --mode probe|run
      --deadline-monotonic ABSOLUTE_CLOCK_MONOTONIC
Plan: run_root, native_owner_exe, verifier_exe, fixture, seconds; optional
capture_seconds (1..30, default 5). Other launcher keys are left untouched.
stdin JSONL: {command: admit, pid, start_ticks}, {command: record, seconds},
{command: stop}. stdout JSONL reports actual observations, never peer reception.

The v9 exact-monitor verifier pins RX tier0.synthetic.rx. All endpoints are
absolute; only a private core with embedded Pulse, a bounded native null-adapter
owner/WAV writer, graph observer, and exact verifier are launched. No session
manager, hardware discovery, Pulse module loading, default capture fallback,
app launch, or global settings. Source fixture remains unchanged. Probe audio is
explicitly synthetic, not a substitute for app/meeting acceptance. Pulse stream
provenance is private-core/launch-boundary, NOT authenticated application PID.
"""
import argparse
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

ROOT = Path('/run/tier0-media')
ARTIFACT_PARENT = None
UID = None
IDENTITY = None
TX = 'tier0.synthetic.tx'
RX = 'tier0.synthetic.rx'
WRITER = 'tier0.synthetic.writer'
PROBE = 'tier0.synthetic.probe'
VERIFIER = 'tier0.synthetic.verifier'
DRIVER = 'tier0.synthetic.driver'
SOCKET = str(ROOT / 'pw/tier0-pw')
FIXTURE_HASH = None
VERIFIER_SOURCE_HASH = None
MODULES = {'libpipewire-module-' + name for name in (
    'protocol-native', 'metadata', 'spa-node-factory', 'client-node', 'adapter',
    'link-factory', 'access', 'protocol-pulse')}
SERVER_CONFIG = '''context.properties = {
 core.daemon = true
 core.name = tier0-pw
 support.dbus = false
 default.clock.rate = 48000
 default.clock.allowed-rates = [ 48000 ]
}
context.spa-libs = {
 audio.convert.* = audioconvert/libspa-audioconvert
 audio.adapt = audioconvert/libspa-audioconvert
 support.* = support/libspa-support
}
context.modules = [
 { name = libpipewire-module-protocol-native args = { sockets = [ { name = tier0-pw mode = "0600" } ] } }
 { name = libpipewire-module-metadata }
 { name = libpipewire-module-spa-node-factory }
 { name = libpipewire-module-client-node }
 { name = libpipewire-module-adapter }
 { name = libpipewire-module-link-factory }
 { name = libpipewire-module-access args = { access.socket = { tier0-pw = unrestricted } } }
 { name = libpipewire-module-protocol-pulse }
]
pulse.properties = {
 server.address = [ "unix:/run/tier0-media/pulse/native" ]
 server.dbus-name = ""
 pulse.allow-module-loading = false
}
pulse.cmd = []
stream.properties = {
 node.autoconnect = false
 node.dont-reconnect = true
 node.dont-fallback = true
 adapter.auto-port-config = { mode = dsp }
}
stream.rules = []
context.objects = [
 { factory = metadata args = {
   metadata.name = default
   metadata.values = [
   { key = default.audio.source type = "Spa:String:JSON" value = {"name":"tier0.synthetic.tx"} }
   { key = default.audio.sink type = "Spa:String:JSON" value = {"name":"tier0.synthetic.rx"} }
   ]
 } }
 { factory = spa-node-factory args = {
   factory.name = support.node.driver
   node.name = tier0.synthetic.driver
   node.group = tier0.synthetic
   priority.driver = 20000
 } }
]
context.exec = []
'''
NATIVE_CONFIG = '''context.properties = {
 core.daemon = false
 support.dbus = false
 remote.name = "/run/tier0-media/pw/tier0-pw"
 remote.intention = generic
}
context.spa-libs = { support.* = support/libspa-support }
context.modules = [
 { name = libpipewire-module-protocol-native }
 { name = libpipewire-module-client-node }
]
context.objects = []
context.exec = []
filter.properties = { node.autoconnect = false node.dont-reconnect = true node.dont-fallback = true }
filter.rules = []
'''
# Metadata marshaling is context-local. The observer needs this module even
# though the server has it; the owner/filter and v9 exact-monitor verifier do not.
OBSERVER_CONFIG = '''context.properties = {
 core.daemon = false
 support.dbus = false
 remote.name = "/run/tier0-media/pw/tier0-pw"
 remote.intention = manager
}
context.modules = [
 { name = libpipewire-module-protocol-native }
 { name = libpipewire-module-metadata }
]
context.objects = []
context.exec = []
'''
PULSE_CONFIG = f'''default-server = unix:/run/tier0-media/pulse/native
default-source = {TX}
default-sink = {RX}
autospawn = no
auto-connect-localhost = no
auto-connect-display = no
'''
ENV = {
    'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C',
    'XDG_RUNTIME_DIR': str(ROOT / 'xdg'),
    'XDG_CONFIG_HOME': str(ROOT / 'config'), 'XDG_DATA_HOME': str(ROOT / 'state'),
    'PIPEWIRE_CONFIG_DIR': str(ROOT / 'config'),
    'PIPEWIRE_CONFIG_NAME': str(ROOT / 'config/native-client.conf'),
    'PIPEWIRE_RUNTIME_DIR': str(ROOT / 'pw'), 'PIPEWIRE_STATE_DIR': str(ROOT / 'state'),
    'PIPEWIRE_REMOTE': SOCKET, 'PIPEWIRE_DAEMON': 'false',
    'PULSE_RUNTIME_PATH': str(ROOT / 'pulse'), 'PULSE_SERVER': 'unix:' + str(ROOT / 'pulse/native'),
    'PULSE_CLIENTCONFIG': str(ROOT / 'config/pulse-client.conf'),
    'PULSE_SOURCE': TX, 'PULSE_SINK': RX, 'ALSA_CONFIG_PATH': str(ROOT / 'config/alsa-empty.conf'),
}


def configure(plan):
    global UID, IDENTITY, ARTIFACT_PARENT, FIXTURE_HASH, VERIFIER_SOURCE_HASH
    UID, IDENTITY = plan['config']['uid'], plan['identity']
    ARTIFACT_PARENT = Path(plan['config']['artifact_parent'])
    FIXTURE_HASH, VERIFIER_SOURCE_HASH = (plan['sha256'][key] for key in ('fixture', 'verifier_source'))
    ENV.update(HOME=plan['config']['home'], USER=plan['config']['user'], LOGNAME=plan['config']['user'])
    # A privately extracted matching distribution is an explicit host-proof input,
    # never an inherited LD_LIBRARY_PATH or a system installation/fallback.
    if plan.get('pipewire_sysroot'):
        sysroot = Path(plan['pipewire_sysroot'])
        require(sysroot.is_absolute() and sysroot.resolve(strict=True) == sysroot, 'canonical PipeWire sysroot required')
        lib = sysroot / 'usr/lib/x86_64-linux-gnu'
        ENV.update(LD_LIBRARY_PATH=str(lib), PIPEWIRE_MODULE_DIR=str(lib / 'pipewire-0.3'),
                   SPA_PLUGIN_DIR=str(lib / 'spa-0.2'))


class BoundaryError(RuntimeError):
    pass


def require(ok, message):
    if not ok:
        raise BoundaryError(message)


def integer(value, label, minimum=0, maximum=2**63 - 1):
    require(not isinstance(value, bool), f'{label}: boolean is not an integer')
    text = str(value)
    require(text.isascii() and text.isdecimal(), f'{label}: invalid integer')
    number = int(text)
    require(minimum <= number <= maximum, f'{label}: outside bounds')
    return number


def props(obj):
    return obj.get('info', {}).get('props', obj.get('props', {})) or {}


def text(value):
    return ('true' if value else 'false') if isinstance(value, bool) else str(value)


def is_type(obj, kind):
    return obj.get('type') == 'PipeWire:Interface:' + kind


def identity(pid):
    pid = integer(pid, 'pid', 1, 2**31 - 1)
    proc = Path('/proc') / str(pid)
    first = (proc / 'stat').read_text()
    fields = first[first.rfind(')') + 2:].split()
    require(len(fields) >= 20 and fields[0] not in ('Z', 'X'), 'process not live')
    start = integer(fields[19], 'start_ticks', 1)
    uids = None
    for line in (proc / 'status').read_text().splitlines():
        if line.startswith('Uid:'):
            uids = [int(value) for value in line.split()[1:]]
    require(uids == [UID] * 4, 'process UID is not the rina desktop UID')
    second = (proc / 'stat').read_text()
    require(second[second.rfind(')') + 2:].split()[19] == str(start), 'process identity changed')
    return {'pid': pid, 'uid': UID, 'start_ticks': start}


def same(expected):
    require(identity(expected['pid']) == expected, 'pinned process identity/lifetime lost')


def descendant(pid, root):
    seen = set()
    while pid not in seen and pid > 1:
        seen.add(pid)
        current = identity(pid)
        if pid == root['pid']:
            return current == root
        fields = (Path('/proc') / str(pid) / 'stat').read_text()
        pid = int(fields[fields.rfind(')') + 2:].split()[1])
    return False


def hash_fd(fd):
    digest = hashlib.sha256()
    offset = 0
    while True:
        chunk = os.pread(fd, 1024 * 1024, offset)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)
        offset += len(chunk)


def open_regular(path):
    require(Path(path).is_absolute(), 'artifact path must be absolute')
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    require(stat.S_ISREG(os.fstat(fd).st_mode), 'artifact is not a regular file')
    return fd


def exclusive(path, body):
    with path.open('x', encoding='utf-8') as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())


def save_json(path, value):
    exclusive(path, json.dumps(value, sort_keys=True, indent=2) + '\n')


def mount_filesystems():
    result = {}
    for row in Path('/proc/self/mountinfo').read_text().splitlines():
        before, after = row.split(' - ', 1)
        result[before.split()[4]] = after.split()[0]
    return result


def socket_peer(path, expected, private_mode=False):
    st = Path(path).lstat()
    require(stat.S_ISSOCK(st.st_mode) and st.st_uid == UID, 'wrong private socket type/UID')
    if private_mode:
        require(stat.S_IMODE(st.st_mode) == 0o600, 'native socket permissions changed')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.5)
        conn.connect(str(path))
        pid, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    require(pid == expected['pid'] and uid == UID, 'private socket peer is not owned core')
    same(expected)
    return {'path': str(path), 'inode': st.st_ino, 'device': st.st_dev, 'peer': expected}


class Child:
    def __init__(self, graph, role, argv, input_pipe=False, pass_fds=(), extra_env=None):
        self.role = role
        self.buffer = ''
        self.eof = False
        self.output = graph.log(role + '.log' if role != 'observer' else 'observer.jsonl')
        self.error = graph.log(role + '.stderr.log')
        env = {**ENV, **(extra_env or {})}
        parent = os.getpid()
        bound = graph.deadline

        def guard():
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
                os._exit(126)
            signal.alarm(max(1, math.ceil(bound - time.monotonic()) + 1))

        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE if input_pipe else subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=self.error, env=env,
                                        close_fds=True, pass_fds=pass_fds, start_new_session=True,
                                        preexec_fn=guard)
        self.pidfd = os.pidfd_open(self.process.pid)
        self.identity = identity(self.process.pid)
        os.set_blocking(self.process.stdout.fileno(), False)
        graph.selector.register(self.process.stdout, selectors.EVENT_READ, self)
        graph.children[role] = self
        graph.event('child_started', role=role, argv=argv, identity=self.identity)

    def send(self, command):
        require(self.process.poll() is None and self.process.stdin is not None, self.role + ' control unavailable')
        self.process.stdin.write((command + '\n').encode())
        self.process.stdin.flush()

    def signal(self, number):
        if self.process.poll() is None:
            signal.pidfd_send_signal(self.pidfd, number)


class Graph:
    def __init__(self, args, plan):
        self.args = args
        self.plan = plan
        self.deadline = args.deadline_monotonic
        self.started = time.monotonic()
        self.startup_deadline = self.started + 12
        self.selector = selectors.DefaultSelector()
        self.children = {}
        self.logs = []
        self.objects = {}
        self.first_seen = {}
        self.pins = {}
        self.port_pins = {}
        self.stream_pins = {}
        self.requests = {}
        self.ticket = 0
        self.ready = False
        self.owner_ready = None
        self.owner_progress = {}
        self.writer_started = False
        self.app = None
        self.stdin_buffer = ''
        self.stop_requested = False
        self.capture_started = None
        self.capture_receipt = None
        self.capture_waiting = False
        self.capture_armed = None
        self.verifier_gone = None
        self.route_signature = None
        self.missing = {}
        self.retiring = {}
        self.link_pins = {}
        self.fixture_fd = None
        self.events = None
        self.state = ROOT / 'state'
        self.parent = identity(os.getppid())
        self.capture_seconds = integer(plan.get('capture_seconds', 5), 'capture_seconds', 1, 30)

    def log(self, name):
        stream = (self.state / ('graph-' + name)).open('xb', buffering=0)
        self.logs.append(stream)
        return stream

    def event(self, name, **values):
        row = {'event': name, 'identity': IDENTITY, 'monotonic': time.monotonic(), 'mode': self.args.mode, **values}
        line = (json.dumps(row, sort_keys=True) + '\n').encode()
        if self.events is not None:
            self.events.write(line)
        sys.stdout.write(line.decode())
        sys.stdout.flush()
        return row

    def prepare(self):
        require(os.geteuid() == UID, 'rina configured UID required')
        require(math.isfinite(self.deadline) and self.started + 20 <= self.deadline <= self.started + 1800,
                'shared deadline must leave 20..1800 seconds')
        require(integer(self.plan['seconds'], 'seconds', 20, 1800) <= 1800, 'invalid plan duration')
        require(Path(self.plan['run_root']).is_relative_to(ARTIFACT_PARENT), 'run_root outside owned artifact parent')
        for name in ('config', 'state', 'pw', 'pulse', 'xdg'):
            path = ROOT / name
            st = path.lstat()
            require(stat.S_ISDIR(st.st_mode) and st.st_uid == UID and stat.S_IMODE(st.st_mode) & 0o077 == 0,
                    'private directory missing/unsafe: ' + name)
        mounts = mount_filesystems()
        for name in ('pw', 'pulse', 'xdg'):
            require(mounts.get(str(ROOT / name)) == 'tmpfs', 'socket/runtime directory is not namespace-private tmpfs: ' + name)
            require(not any((ROOT / name).iterdir()), 'private runtime directory not fresh: ' + name)
        self.events = self.log('events.jsonl')
        for name, body in (('private-server.conf', SERVER_CONFIG), ('native-client.conf', NATIVE_CONFIG),
                           ('observer-client.conf', OBSERVER_CONFIG),
                           ('pulse-client.conf', PULSE_CONFIG), ('alsa-empty.conf', '# Deliberately no ALSA PCM, hooks, includes or null capture.\n')):
            exclusive(ROOT / 'config' / name, body)
        require(not any((ROOT / 'config').glob('*.conf.d')), 'configuration drop-ins forbidden')
        fixture = Path(self.plan['fixture'])
        require(fixture == ROOT / 'fixture.wav' or fixture.resolve().is_relative_to(ARTIFACT_PARENT),
                'fixture must be the exact launcher bind or owned original artifact')
        self.fixture_fd = open_regular(str(fixture))
        require(hash_fd(self.fixture_fd) == FIXTURE_HASH, 'existing WAV fixture hash mismatch')
        self.fixture_stat = os.fstat(self.fixture_fd)
        binaries = {}
        for key in ('native_owner_exe', 'verifier_exe'):
            fd = open_regular(self.plan[key])
            try:
                require(os.fstat(fd).st_mode & 0o111, key + ' not executable')
                binaries[key] = {'path': self.plan[key], 'sha256': hash_fd(fd)}
            finally:
                os.close(fd)
        self.event('prepared', fixture={'path': str(fixture), 'sha256': FIXTURE_HASH, 'channels': 1, 'rate': 48000,
                                       'sample_format': 'S16LE', 'frames': 576000}, binaries=binaries,
                   verifier_source_sha256=VERIFIER_SOURCE_HASH,
                   pulse_provenance='private-core/launch-boundary; not authenticated app PID',
                   hostile_same_uid_host_exclusion_claimed=False,
                   channel_policy='fixture MONO duplicated FL/FR; app MONO capture selects identical TX FL; playback MONO duplicates FL/FR')
        os.set_blocking(sys.stdin.fileno(), False)
        self.selector.register(sys.stdin, selectors.EVENT_READ, 'parent')
        pipewire = str(Path(self.plan['pipewire_sysroot']) / 'usr/bin/pipewire') if self.plan.get('pipewire_sysroot') else '/usr/bin/pipewire'
        Child(self, 'core', [pipewire, '-c', str(ROOT / 'config/private-server.conf')],
              extra_env={'PIPEWIRE_CONFIG_NAME': str(ROOT / 'config/private-server.conf'), 'PIPEWIRE_DAEMON': 'true'})

    def startup(self):
        core = self.children['core']
        while not (Path(SOCKET).exists() and (ROOT / 'pulse/native').exists()):
            self.pump(0.05)
            self.check_lifetimes()
            require(time.monotonic() < self.startup_deadline, 'private core sockets not ready')
        self.socket_proofs = [socket_peer(SOCKET, core.identity, True),
                              socket_peer(ROOT / 'pulse/native', core.identity)]
        dump = str(Path(self.plan['pipewire_sysroot']) / 'usr/bin/pw-dump') if self.plan.get('pipewire_sysroot') else '/usr/bin/pw-dump'
        Child(self, 'observer', [dump, '-m', '-N', '-r', SOCKET],
              extra_env={'PIPEWIRE_CONFIG_NAME': str(ROOT / 'config/observer-client.conf')})
        Child(self, 'owner', [self.plan['native_owner_exe'], '--serve', self.args.mode,
                             str(core.identity['pid']), str(core.identity['start_ticks']),
                             str(self.deadline), str(self.fixture_fd)], input_pipe=True, pass_fds=(self.fixture_fd,))

    def pump(self, wait=0.05):
        for key, _ in self.selector.select(wait):
            actor = key.data
            if actor == 'parent':
                data = os.read(sys.stdin.fileno(), 4096)
                require(data, 'launcher control pipe closed')
                self.stdin_buffer += data.decode('utf-8', 'strict')
                require(len(self.stdin_buffer) <= 65536, 'launcher input exceeded bound')
                while '\n' in self.stdin_buffer:
                    line, self.stdin_buffer = self.stdin_buffer.split('\n', 1)
                    self.parent_command(json.loads(line))
                continue
            data = os.read(actor.process.stdout.fileno(), 65536)
            if not data:
                actor.eof = True
                self.selector.unregister(actor.process.stdout)
                continue
            actor.output.write(data)
            if actor.role == 'core':
                continue
            actor.buffer += data.decode('utf-8', 'strict')
            require(len(actor.buffer) < 8 * 1024 * 1024, 'helper output exceeded parse bound')
            if actor.role == 'observer':
                decoder = json.JSONDecoder()
                while actor.buffer.strip():
                    actor.buffer = actor.buffer.lstrip()
                    try:
                        batch, end = decoder.raw_decode(actor.buffer)
                    except json.JSONDecodeError:
                        break
                    actor.buffer = actor.buffer[end:]
                    self.update_graph(batch)
            else:
                while '\n' in actor.buffer:
                    line, actor.buffer = actor.buffer.split('\n', 1)
                    if actor.role == 'owner':
                        self.owner_event(json.loads(line))
                    else:
                        self.verifier_event(line)

    def parent_command(self, command):
        require(isinstance(command, dict), 'launcher command must be an object')
        name = command.get('command')
        if name == 'stop':
            self.stop_requested = True
        elif name == 'admit':
            require(self.args.mode == 'run' and self.ready and self.app is None, 'app admission out of order')
            candidate = identity(command.get('pid'))
            require(candidate['start_ticks'] == integer(command.get('start_ticks'), 'admitted start_ticks', 1),
                    'launcher app identity mismatch')
            require(descendant(candidate['pid'], self.parent), 'app is not descended from containing launcher')
            require(candidate['pid'] not in {c.identity['pid'] for c in self.children.values()}, 'helper cannot be app')
            self.app = candidate
            self.event('admitted', app=self.app, pulse_app_pid_authenticated=False)
        elif name == 'record':
            require(self.args.mode == 'run' and self.app is not None and self.ready, 'record before app admission')
            seconds = integer(command.get('seconds', self.capture_seconds), 'capture seconds', 1, 30)
            routes = self.validate_graph()
            require(any(route['route'] == 'app-playback-to-RX' and route['negotiated'] for route in routes),
                    'record requires negotiated admitted playback route')
            self.begin_capture(seconds)
        else:
            raise BoundaryError('unknown launcher command')

    def owner_event(self, event):
        name = event.get('event')
        if name == 'owner_ready':
            require(self.owner_ready is None, 'owner repeated readiness')
            owner = self.children['owner'].identity
            require(event.get('pid') == owner['pid'] and event.get('start_ticks') == owner['start_ticks'],
                    'owner readiness identity mismatch')
            self.owner_ready = event
        elif name == 'owner_progress':
            self.owner_progress = event
        elif name == 'link_bound':
            matching = [req for req in self.requests.values() if req['ticket'] == event.get('ticket')]
            require(len(matching) == 1 and matching[0]['id'] is None, 'unknown/rebound controller link')
            matching[0]['id'] = integer(event.get('id'), 'bound link id')
        elif name == 'link_removed':
            for req in self.requests.values():
                if req['ticket'] == event.get('ticket'):
                    req['removed'] = time.monotonic()
        elif name == 'owner_started':
            require(self.writer_started, 'unsolicited writer activation')
        elif name == 'owner_exit':
            require(self.stop_requested, 'native owner exited unexpectedly')
        else:
            raise BoundaryError('unknown native owner event')

    def update_graph(self, batch):
        require(isinstance(batch, list) and len(batch) <= 4096, 'invalid graph monitor batch')
        for obj in batch:
            oid = integer(obj.get('id'), 'global id')
            deleted = ('info' in obj and obj['info'] is None) or ('props' in obj and obj['props'] is None)
            if deleted:
                old = self.objects.pop(oid, None)
                if old and is_type(old, 'Node') and props(old).get('node.name') in (TX, RX, WRITER, PROBE, DRIVER):
                    raise BoundaryError('owned node lifetime lost')
                if oid in self.port_pins:
                    raise BoundaryError('owned port lifetime lost')
                affected = set()
                if old and is_type(old, 'Node'):
                    affected.add(oid)
                elif old and is_type(old, 'Port'):
                    affected.add(integer(props(old).get('node.id'), 'retiring port node'))
                elif old and is_type(old, 'Client'):
                    affected.update(nid for nid, pin in self.stream_pins.items() if pin['client_id'] == oid)
                elif old and is_type(old, 'Link'):
                    info = old.get('info', {})
                    affected.update((integer(info.get('output-node-id'), 'retiring output'),
                                     integer(info.get('input-node-id'), 'retiring input')))
                    self.link_pins.pop(oid, None)
                    fixed_request = next((req for req in self.requests.values() if req['id'] == oid and
                                          req['route'] not in ('TX-to-app-capture', 'app-playback-to-RX')), None)
                    require(fixed_request is None, 'fixed owned link disappeared')
                for nid in affected:
                    role = self.stream_pins.get(nid, {}).get('role')
                    if role in ('app-capture', 'app-playback', VERIFIER):
                        self.retiring.setdefault(nid, (time.monotonic(), role))
                        if role == VERIFIER:
                            self.verifier_gone = self.verifier_gone or time.monotonic()
            else:
                require('type' in obj, 'incomplete graph object')
                self.objects[oid] = obj
                self.first_seen.setdefault(oid, time.monotonic())
        require(len(self.objects) <= 4096, 'graph object capacity exceeded')
        # pw-dump emits removals individually. Only previously pinned app/verifier
        # objects may drain; a bounded grace never permits a new or changed edge.
        self.validate_graph(create_links=False)

    def owner_identity(self, node):
        cid = integer(props(node).get('client.id'), 'node owner client')
        client = self.objects.get(cid)
        require(client and is_type(client, 'Client'), 'node owner missing from private graph')
        values = props(client)
        require(integer(values.get('pipewire.sec.uid'), 'native credential uid') == UID, 'wrong client UID')
        pid = integer(values.get('pipewire.sec.pid'), 'native credential pid', 1)
        return cid, values, pid

    def stream_role(self, node):
        values = props(node)
        name = values.get('node.name')
        cid, client, pid = self.owner_identity(node)
        serial = integer(values.get('object.serial'), 'node serial', 1)
        media = values.get('media.class')
        if name in (TX, RX, WRITER, PROBE):
            require('owner' in self.children and pid == self.children['owner'].identity['pid'] and
                    client.get('client.api') != 'pipewire-pulse', 'owned node lacks genuine native owner')
            same(self.children['owner'].identity)
            expected = {TX: 'Audio/Source/Virtual', RX: 'Audio/Sink', WRITER: 'Stream/Output/Audio', PROBE: 'Stream/Input/Audio'}[name]
            require(media == expected, 'owned node class changed')
            if name in (TX, RX):
                require(values.get('factory.name') == 'support.null-audio-sink', 'owned adapter factory changed')
            else:
                require(text(values.get('node.autoconnect')) == 'false' and text(values.get('node.dont-reconnect')) == 'true'
                        and text(values.get('node.dont-fallback')) == 'true', 'owned filter fallback policy changed')
            require(name != PROBE or self.args.mode == 'probe', 'probe appeared in app mode')
            role, provenance = name, 'authenticated-native-owner'
        elif name == VERIFIER:
            require('verifier' in self.children and pid == self.children['verifier'].identity['pid'] and
                    client.get('client.api') != 'pipewire-pulse' and media == 'Stream/Input/Audio', 'unexpected verifier identity')
            require(text(values.get('node.autoconnect')) == 'false' and text(values.get('node.dont-reconnect')) == 'true'
                    and text(values.get('node.dont-fallback')) == 'true', 'verifier fallback policy changed')
            role, provenance = VERIFIER, 'authenticated-native-verifier'
        else:
            require(self.args.mode == 'run' and self.ready and self.app is not None, 'stream before app admission')
            require(media in ('Stream/Input/Audio', 'Stream/Output/Audio'), 'unexpected non-audio app node')
            same(self.app)
            if client.get('client.api') == 'pipewire-pulse':
                require(pid == self.children['core'].identity['pid'] and client.get('pulse.server.type') == 'unix',
                        'Pulse stream is not from the exact owned embedded private frontend')
                provenance = 'private-core/launch-boundary; proxy PID is not app PID'
            else:
                require(descendant(pid, self.app), 'native app stream not owned by admitted process tree')
                provenance = 'authenticated-native-app-descendant'
            role = 'app-capture' if media == 'Stream/Input/Audio' else 'app-playback'
        native_identity = next((child.identity for child in self.children.values() if child.identity['pid'] == pid), None)
        if native_identity is None:
            native_identity = identity(pid)
        binding = {'id': node['id'], 'serial': serial, 'client_id': cid, 'client_serial': integer(client.get('object.serial'), 'client serial', 1),
                   'authenticated_native_pid': pid, 'authenticated_native_identity': native_identity,
                   'role': role, 'media_class': media, 'provenance': provenance}
        previous = self.stream_pins.get(node['id'])
        require(previous is None or previous == binding, 'stream/native owner identity changed')
        self.stream_pins[node['id']] = binding
        return binding

    def ports_for(self, node, direction, channels=None, monitor=None, fixed=False):
        found = {}
        for port in self.objects.values():
            if not is_type(port, 'Port') or integer(props(port).get('node.id'), 'port node') != node['id']:
                continue
            values = props(port)
            require(values.get('port.direction') in ('in', 'out'), 'port direction metadata missing')
            if values['port.direction'] != direction:
                continue
            channel = values.get('audio.channel')
            require(channel in ('FL', 'FR', 'MONO') and channel not in found, 'unexpected/duplicate channel layout')
            marked = text(values.get('port.monitor', False))
            require(marked in ('true', 'false'), 'ambiguous monitor flag')
            if monitor is not None:
                require(marked == text(monitor), 'wrong monitor port class')
            pin = {'id': port['id'], 'serial': integer(values.get('object.serial'), 'port serial', 1),
                   'node': node['id'], 'direction': direction, 'channel': channel, 'monitor': marked}
            if fixed:
                previous = self.port_pins.get(port['id'])
                require(previous is None or previous == pin, 'owned port identity changed')
                self.port_pins[port['id']] = pin
            found[channel] = pin
        if channels is not None and set(found) != set(channels):
            return None
        return found

    def metadata(self):
        defaults = []
        for obj in self.objects.values():
            if is_type(obj, 'Device'):
                raise BoundaryError('device/discovery object forbidden')
            if is_type(obj, 'Module'):
                require(obj.get('info', {}).get('name') in MODULES, 'unexpected server module')
            if is_type(obj, 'Metadata') and props(obj).get('metadata.name') == 'default':
                values = {}
                for entry in obj.get('metadata', []):
                    if entry.get('subject') != 0:
                        continue
                    key, value = entry.get('key'), entry.get('value')
                    if isinstance(value, str):
                        value = json.loads(value)
                    values[key] = value
                require(values == {'default.audio.source': {'name': TX}, 'default.audio.sink': {'name': RX}},
                        'private defaults changed or incomplete')
                defaults.append(obj['id'])
        require(len(defaults) <= 1, 'duplicate private defaults')
        if self.ready:
            require(len(defaults) == 1, 'private defaults disappeared')
        return bool(defaults)

    def validate_graph(self, create_links=False):
        defaults = self.metadata()
        nodes = [obj for obj in self.objects.values() if is_type(obj, 'Node')]
        roles, named = {}, {}
        for node in nodes:
            values = props(node)
            name = values.get('node.name')
            if name == DRIVER:
                require(name not in named and values.get('factory.name') == 'support.node.driver', 'driver identity changed')
                named[name] = node
                continue
            if node['id'] in self.retiring:
                binding = self.stream_pins.get(node['id'])
                require(binding is not None and binding['serial'] == integer(values.get('object.serial'), 'retiring node serial', 1)
                        and binding['client_id'] == integer(values.get('client.id'), 'retiring client')
                        and binding['media_class'] == values.get('media.class'), 'retiring node was replaced')
            else:
                binding = self.stream_role(node)
            roles[node['id']] = binding
            if binding['role'] in (TX, RX, WRITER, PROBE, VERIFIER):
                require(name not in named, 'duplicate owned node name')
                named[name] = node
        live_nodes = {node['id'] for node in nodes}
        all_ports = [obj for obj in self.objects.values() if is_type(obj, 'Port')]
        require(len(all_ports) <= 256, 'bounded native/verifier port registry capacity exceeded')
        for port in all_ports:
            require(integer(props(port).get('node.id'), 'port owner') in live_nodes | self.retiring.keys(),
                    'unexpected orphan audio port')
        for oid, (since, role) in list(self.retiring.items()):
            remaining = oid in live_nodes or any(
                (is_type(obj, 'Link') and oid in (obj.get('info', {}).get('input-node-id'),
                                                obj.get('info', {}).get('output-node-id'))) or
                (is_type(obj, 'Port') and integer(props(obj).get('node.id'), 'retiring port owner') == oid)
                for obj in self.objects.values())
            if remaining:
                require(time.monotonic() - since < (2 if role == VERIFIER else 0.5),
                        'stream topology lost without completed node teardown')
            else:
                del self.retiring[oid]
        for oid in list(self.stream_pins):
            if oid not in live_nodes:
                del self.stream_pins[oid]
                self.first_seen.pop(oid, None)
        required = {TX, RX, WRITER, DRIVER} | ({PROBE} if self.args.mode == 'probe' else set())
        for name in required & named.keys():
            node = named[name]
            pin = (node['id'], integer(props(node).get('object.serial'), 'owned node serial', 1))
            require(name not in self.pins or self.pins[name] == pin, 'owned node replaced')
            self.pins[name] = pin
        if self.ready:
            require(required <= named.keys(), 'owned graph lost a required node')
        if not required <= named.keys():
            require(not any(is_type(obj, 'Link') for obj in self.objects.values()), 'links before owned nodes exist')
            return []
        require(not self.ports_for(named[DRIVER], 'in') and not self.ports_for(named[DRIVER], 'out'), 'driver exposed audio ports')
        fixed = {}
        for name in required - {DRIVER}:
            node = named[name]
            directions = ('out',) if name == WRITER else ('in',) if name == PROBE else ('in', 'out')
            for direction in directions:
                monitor = True if name == RX and direction == 'out' else None if name == TX and direction == 'out' else False
                found = self.ports_for(node, direction, ('FL', 'FR'), monitor, True)
                if found is None:
                    require(not self.ready, 'fixed channel layout changed')
                    return []
                fixed[name, direction] = found
            for direction in {'in', 'out'} - set(directions):
                require(not self.ports_for(node, direction), 'owned filter has an unexpected side port')
        if self.owner_ready:
            for key, name in (('tx_id', TX), ('rx_id', RX), ('writer_id', WRITER)):
                require(self.owner_ready[key] == named[name]['id'], 'native owner and registry disagree')
        allowed = {}

        def add(output, input_port, route, controller=True):
            pair = output['id'], input_port['id']
            require(pair not in allowed, 'duplicate intended route')
            allowed[pair] = {'output': output, 'input': input_port, 'route': route, 'controller': controller}

        for channel in ('FL', 'FR'):
            add(fixed[WRITER, 'out'][channel], fixed[TX, 'in'][channel], 'writer-to-TX')
            if self.args.mode == 'probe':
                add(fixed[TX, 'out'][channel], fixed[PROBE, 'in'][channel], 'TX-to-synthetic-probe')
                add(fixed[WRITER, 'out'][channel], fixed[RX, 'in'][channel], 'synthetic-probe-playback-to-RX')
        for node in nodes:
            binding = roles.get(node['id'], {})
            role = binding.get('role')
            if role not in ('app-capture', 'app-playback', VERIFIER):
                continue
            if node['id'] in self.retiring:
                continue
            direction = 'out' if role == 'app-playback' else 'in'
            require(not self.ports_for(node, 'in' if direction == 'out' else 'out'), 'stream has side ports')
            channels = self.ports_for(node, direction, monitor=False)
            if not channels:
                require(time.monotonic() - self.first_seen[node['id']] < 3, 'stream has no usable audio ports')
                continue
            if set(channels) not in ({'MONO'}, {'FL', 'FR'}):
                require(set(channels) <= {'FL', 'FR'} and time.monotonic() - self.first_seen[node['id']] < 3,
                        'unsupported stream channel layout')
                continue
            if role == VERIFIER:
                require(set(channels) == {'FL', 'FR'}, 'verifier must be exact stereo')
                for channel in channels:
                    add(fixed[RX, 'out'][channel], channels[channel], 'RX-monitor-to-verifier', False)
            elif role == 'app-capture':
                for channel in channels:
                    add(fixed[TX, 'out']['FL' if channel == 'MONO' else channel], channels[channel], 'TX-to-app-capture')
            else:
                for channel in ('FL', 'FR'):
                    add(channels['MONO' if 'MONO' in channels else channel], fixed[RX, 'in'][channel], 'app-playback-to-RX')
        actual, routes = {}, []
        for obj in self.objects.values():
            if not is_type(obj, 'Link'):
                continue
            info, values = obj.get('info', {}), props(obj)
            pair = (integer(info.get('output-port-id'), 'link output port'), integer(info.get('input-port-id'), 'link input port'))
            fingerprint = (pair, integer(info.get('output-node-id'), 'link output node'),
                           integer(info.get('input-node-id'), 'link input node'),
                           integer(values.get('object.serial'), 'link serial', 1))
            require(pair not in actual, 'duplicate graph edge')
            if pair not in allowed:
                require(self.link_pins.get(obj['id']) == fingerprint and
                        (fingerprint[1] in self.retiring or fingerprint[2] in self.retiring),
                        'unexpected graph edge')
                actual[pair] = obj
                continue
            require(obj['id'] not in self.link_pins or self.link_pins[obj['id']] == fingerprint,
                    'link identity/endpoints changed')
            self.link_pins[obj['id']] = fingerprint
            route = allowed[pair]
            for label, port in (('output', route['output']), ('input', route['input'])):
                require(integer(info.get(label + '-node-id'), 'link node') == port['node'], 'link endpoint owner mismatch')
            require(info.get('state') != 'error', 'audio link negotiation error')
            serial = integer(values.get('object.serial'), 'link serial', 1)
            if route['controller']:
                req = self.requests.get(pair)
                require(req is not None, 'unrequested link even though endpoints are allowed')
                if req['id'] is not None:
                    require(req['id'] == obj['id'], 'controller link identity replaced')
                require(req['serial'] in (None, serial), 'controller link serial changed')
                req['serial'] = serial
            elif self.capture_armed is not None:
                require(obj['id'] in self.capture_armed['links'], 'verifier link not owned by exact native proof')
            actual[pair] = obj
            routes.append({'id': obj['id'], 'serial': serial, 'route': route['route'],
                           'output': route['output'], 'input': route['input'],
                           'negotiated': info.get('state') in ('paused', 'active')})
        now = time.monotonic()
        for pair, req in list(self.requests.items()):
            endpoints_alive = req['output_node'] in live_nodes and req['input_node'] in live_nodes
            if pair not in allowed or pair not in actual and req['id'] is not None:
                if not endpoints_alive:
                    require(req['route'] in ('TX-to-app-capture', 'app-playback-to-RX'), 'fixed graph lifetime lost')
                    if pair not in actual:
                        del self.requests[pair]
                        self.missing.pop(pair, None)
                    continue
                # Native destroy notifications may precede the app node removal.
                self.missing.setdefault(pair, now)
                require(now - self.missing[pair] < 0.5, 'owned link/port disappeared while endpoint remained live')
            else:
                self.missing.pop(pair, None)
            if req['id'] is None:
                require(now - req['since'] < 3, 'native link bind timed out')
        if create_links:
            for pair, route in allowed.items():
                if route['controller'] and pair not in self.requests:
                    self.ticket += 1
                    out, inp = route['output'], route['input']
                    self.requests[pair] = {'ticket': self.ticket, 'id': None, 'serial': None, 'since': now,
                                           'route': route['route'], 'output_node': out['node'], 'input_node': inp['node']}
                    self.children['owner'].send(f"LINK {self.ticket} {out['id']} {out['serial']} {inp['id']} {inp['serial']}")
            fixed_routes = [route for route in allowed.values() if route['controller'] and route['route'] not in ('TX-to-app-capture', 'app-playback-to-RX')]
            fixed_bound = all((r['output']['id'], r['input']['id']) in actual and
                              self.requests[r['output']['id'], r['input']['id']]['id'] is not None for r in fixed_routes)
            if fixed_bound and self.owner_ready and not self.writer_started:
                self.writer_started = True
                self.children['owner'].send('START')
            fixed_negotiated = all(route['negotiated'] for route in routes if route['route'] not in ('TX-to-app-capture', 'app-playback-to-RX', 'RX-monitor-to-verifier'))
            if not self.ready and defaults and fixed_bound and fixed_negotiated and self.owner_progress.get('writer_frames', 0) > 0:
                if self.args.mode == 'probe' and self.owner_progress.get('probe_nonzero', 0) == 0:
                    return routes
                self.ready = True
                row = self.event('ready', core=self.children['core'].identity, native_owner=self.children['owner'].identity,
                                 socket_proofs=self.socket_proofs, nodes=self.pins, routes=routes,
                                 owner_progress=self.owner_progress, app_started=False)
                save_json(self.state / 'graph-ready.json', row)
        return routes

    def begin_capture(self, seconds):
        require(self.capture_started is None, 'only one exact capture per graph run')
        require(time.monotonic() + seconds + 10 < self.deadline, 'insufficient shared deadline for bounded verifier')
        rx_id, _ = self.pins[RX]
        rx = self.objects[rx_id]
        cid, _, pid = self.owner_identity(rx)
        require(pid == self.children['owner'].identity['pid'], 'RX owner proof lost before control')
        self.capture_seconds = seconds
        self.capture_started = time.monotonic()
        Child(self, 'verifier', [self.plan['verifier_exe'], '--control'], input_pipe=True)
        self.event('capture_requested', seconds=seconds, rx={'id': rx_id, 'serial': props(rx)['object.serial'], 'client_id': cid},
                   peer_reception_claimed=False)

    def verifier_event(self, line):
        prefix, separator, payload = line.partition(' ')
        require(separator, 'unexpected verifier output')
        value = json.loads(payload)
        verifier = self.children['verifier']
        if prefix == 'TIER0_RX_VERIFIER_WAITING':
            require(not self.capture_waiting and value.get('pid') == verifier.identity['pid'] and
                    value.get('uid') == UID and value.get('start_ticks') == verifier.identity['start_ticks'] and
                    value.get('measurement_started') is False, 'verifier inert identity mismatch')
            self.capture_waiting = True
            rx_id, serial = self.pins[RX]
            cid, _, _ = self.owner_identity(self.objects[rx_id])
            core, owner = self.children['core'].identity, self.children['owner'].identity
            verifier.send(f"RECORD {SOCKET} {core['pid']} {core['start_ticks']} {rx_id} {serial} {cid} {owner['pid']} {owner['start_ticks']} {self.capture_seconds}")
        elif prefix == 'TIER0_RX_CLIENT_CONFIG':
            require(value.get('owned_full_config') is True and value.get('named_connect_forbidden') is True, 'verifier config policy missing')
            self.event('verifier_config', **value)
        elif prefix == 'TIER0_RX_MONITOR_ARMED':
            require(self.capture_armed is None and value.get('pid') == verifier.identity['pid'] and
                    (value.get('node_id'), value.get('node_serial')) == self.pins[RX] and
                    value.get('peer_reception_claimed') is False, 'verifier arm identity mismatch')
            require(len(value.get('links', [])) == 2 and len(value.get('monitor_ports', [])) == 2, 'verifier exact stereo proof missing')
            self.capture_armed = value
            self.event('verifier_armed', **value)
        elif prefix == 'TIER0_RX_CAPTURE_COMPLETE':
            require(self.capture_armed is not None and self.capture_receipt is None and value.get('peer_reception_claimed') is False,
                    'unsolicited/duplicate capture receipt')
            require(value.get('rate') == 48000 and value.get('channels') == 2 and integer(value.get('frames'), 'captured frames', 1) > 0,
                    'invalid exact capture format')
            path = Path(value['path'])
            require(path.parent.parent == ROOT / 'state' and path.parent.name.startswith('rx-verifier-') and path.name == 'capture.wav',
                    'verifier artifact escaped owned parent')
            fd = open_regular(str(path))
            try:
                require(os.fstat(fd).st_size == 44 + value['frames'] * 4, 'saved capture size mismatch')
                value['sha256'] = hash_fd(fd)
                value['identity'] = IDENTITY
            finally:
                os.close(fd)
            self.capture_receipt = value
        else:
            raise BoundaryError('unknown verifier output record')

    def check_lifetimes(self):
        same(self.parent)
        if self.app:
            same(self.app)
        if self.fixture_fd is not None:
            current = os.fstat(self.fixture_fd)
            require((current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) ==
                    (self.fixture_stat.st_dev, self.fixture_stat.st_ino, self.fixture_stat.st_size,
                     self.fixture_stat.st_mtime_ns, self.fixture_stat.st_ctime_ns), 'pinned fixture changed')
        for proof in getattr(self, 'socket_proofs', []):
            current = Path(proof['path']).lstat()
            require(stat.S_ISSOCK(current.st_mode) and current.st_uid == UID and
                    (current.st_dev, current.st_ino) == (proof['device'], proof['inode']),
                    'private socket identity/lifetime lost')
        for role, child in self.children.items():
            status = child.process.poll()
            if role == 'verifier' and status is not None:
                if not child.eof:
                    continue
                require(status == 0 and self.capture_receipt is not None and self.capture_armed is not None,
                        'verifier exited without complete exact capture')
                if not self.capture_receipt.get('exit_verified'):
                    self.capture_receipt['exit_verified'] = True
                    self.capture_receipt['exit_code'] = status
                    save_json(self.state / 'graph-capture.json', self.capture_receipt)
                    self.event('receipt', capture=self.capture_receipt, synthetic_probe=self.args.mode == 'probe',
                               app=self.app, peer_reception_claimed=False)
            else:
                require(status is None, role + ' exited unexpectedly')
                same(child.identity)
        if self.capture_started:
            require(self.capture_receipt is not None or time.monotonic() < self.capture_started + self.capture_seconds + 10,
                    'bounded capture did not complete')
        if self.verifier_gone:
            require(self.capture_receipt is not None or time.monotonic() - self.verifier_gone < 2,
                    'verifier node vanished without completion')

    def run(self):
        self.prepare()
        self.startup()
        while not self.stop_requested and time.monotonic() < self.deadline - 5:
            self.pump()
            self.check_lifetimes()
            routes = self.validate_graph(create_links=True)
            if not self.ready:
                require(time.monotonic() < self.startup_deadline, 'private synthetic source not ready within 12 seconds')
                continue
            signature = tuple((r['id'], r['serial'], r['negotiated']) for r in routes)
            if signature != self.route_signature:
                self.route_signature = signature
                self.event('routes', routes=routes, streams=list(self.stream_pins.values()))
            if self.capture_started is None and self.args.mode == 'probe':
                self.begin_capture(self.capture_seconds)
            if self.args.mode == 'probe' and self.capture_receipt and self.capture_receipt.get('exit_verified'):
                break
        require(self.ready and self.capture_receipt and self.capture_receipt.get('exit_verified'),
                'graph ended without complete exact monitor capture')
        return {'ok': True, 'reason': 'synthetic-probe-complete' if self.args.mode == 'probe' else 'parent-stop' if self.stop_requested else 'shared-deadline',
                'capture': self.capture_receipt, 'app': self.app, 'owner_progress': self.owner_progress,
                'peer_reception_claimed': False}

    def cleanup(self):
        self.stop_requested = True
        exits = {}
        # No host cleanup or process-name searches: only the owned child pidfds.
        for role in ('verifier', 'owner', 'observer', 'core'):
            child = self.children.get(role)
            if child is None:
                continue
            if child.process.poll() is None:
                try:
                    if role == 'owner':
                        child.send('STOP')
                    else:
                        child.signal(signal.SIGTERM)
                    child.process.wait(timeout=0.75)
                except (subprocess.TimeoutExpired, BrokenPipeError, ProcessLookupError):
                    child.signal(signal.SIGKILL)
                    child.process.wait(timeout=1)
            exits[role] = {'identity': child.identity, 'exit_code': child.process.returncode}
            # Retain final bytes without interpreting cleanup-induced removals.
            try:
                while True:
                    data = os.read(child.process.stdout.fileno(), 65536)
                    if not data:
                        break
                    child.output.write(data)
            except BlockingIOError:
                pass
            child.process.stdout.close()
            if child.process.stdin:
                child.process.stdin.close()
            os.close(child.pidfd)
        if self.fixture_fd is not None:
            os.close(self.fixture_fd)
        self.selector.close()
        return exits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', required=True)
    parser.add_argument('--mode', choices=('probe', 'run'), required=True)
    parser.add_argument('--deadline-monotonic', type=float, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    plan = json.loads(Path(args.plan).read_text())
    configure(plan)
    graph = Graph(args, plan)
    libc = ctypes.CDLL(None, use_errno=True)
    require(libc.prctl(1, signal.SIGKILL, 0, 0, 0) == 0 and os.getppid() == graph.parent['pid'], 'controller parent guard failed')
    signal.alarm(max(1, math.ceil(graph.deadline - time.monotonic()) + 3))

    def interrupted(number, frame):
        del frame
        raise BoundaryError('controller interrupted by signal ' + str(number))

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    outcome = {'ok': False}
    try:
        outcome = graph.run()
    except Exception as error:
        outcome = {'ok': False, 'error': type(error).__name__ + ': ' + str(error), 'peer_reception_claimed': False}
        graph.event('error', **outcome)
    finally:
        try:
            outcome['children'] = graph.cleanup()
        except Exception as error:
            outcome['ok'] = False
            outcome['cleanup_error'] = type(error).__name__ + ': ' + str(error)
        signal.alarm(0)
        if graph.events is not None:
            outcome['identity'] = IDENTITY
            save_json(graph.state / 'graph-closed.json', outcome)
        graph.event('closed', **outcome)
        for stream in graph.logs:
            stream.close()
    return 0 if outcome['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
