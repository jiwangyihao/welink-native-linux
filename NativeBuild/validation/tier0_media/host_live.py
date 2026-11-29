#!/usr/bin/env python3
"""Finite real-host r46.2 SDK proof with a private PipeWire graph and kernel vivid.

Run as host root, never against a user's desktop or profile:
  python3 -I -B NativeBuild/validation/tier0_media/host_live.py \
    --image /absolute/r46.2/image --deps /absolute/pipewire/sysroot \
    --build /absolute/tier0/native --out /absolute/new-evidence-directory

Only the new namespace contains Xvfb, app, graph and sockets. A signed exact-
kernel vivid module is loaded only if absent, creates only the chosen video
capture node, and is unloaded in finally. No persistent installation or system
media defaults are changed. The SDK path is local and has no conference/account.
"""
import argparse
import array
import ctypes
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
import wave

HERE = Path(__file__).resolve().parent
UID = 61742
ROOT = Path('/run/tier0-media')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def save(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.writing')
    with temporary.open('x') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
    os.link(temporary, path)
    temporary.unlink()


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def copy_runtime_file(source, destination):
    # Persistent staging retains executable bits, never setuid/setgid or xattrs.
    shutil.copyfile(source, destination)
    os.chmod(destination, stat.S_IMODE(Path(source).stat().st_mode) & 0o777)
    return destination


def load_module(name):
    spec = importlib.util.spec_from_file_location('host_live_' + name, HERE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def command(argv, **kwargs):
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, **kwargs)


def identity(pid):
    text = Path(f'/proc/{pid}/stat').read_text()
    return {'pid': pid, 'start_ticks': int(text[text.rfind(')') + 2:].split()[19])}


def video_controls(device):
    controls, changed = [], []
    with open(device, 'rb+', buffering=0) as stream:
        capability = bytearray(104)
        fcntl.ioctl(stream, 0x80685600, capability, True)
        driver, card, bus, version, caps, device_caps = struct.unpack_from('16s32s32sIII', capability)
        require(driver.rstrip(b'\0') == b'vivid', 'New node is not the kernel virtual test driver')
        query = 0x80000000
        for _ in range(512):
            data = bytearray(struct.pack('II32siiiiIII', query, 0, b'', 0, 0, 0, 0, 0, 0, 0))
            try:
                fcntl.ioctl(stream, 0xc0445624, data, True)
            except OSError as error:
                if error.errno == 22:
                    break
                raise
            cid, kind, raw, minimum, maximum, step, default, flags, _, _ = struct.unpack('II32siiiiIII', data)
            name = raw.split(b'\0')[0].decode()
            controls.append({'id': cid, 'name': name, 'type': kind, 'minimum': minimum, 'maximum': maximum, 'default': default, 'flags': flags})
            if 'Horizontal Movement' in name and not flags & 1:
                value = min(maximum, max(minimum, 3))
                fcntl.ioctl(stream, 0xc008561c, struct.pack('Ii', cid, value))
                changed.append({'id': cid, 'name': name, 'value': value})
            query = cid | 0x80000000
    return {'driver': driver.rstrip(b'\0').decode(), 'card': card.rstrip(b'\0').decode(), 'bus': bus.rstrip(b'\0').decode(),
            'capabilities': caps, 'deviceCapabilities': device_caps, 'controls': controls, 'changedControls': changed}


def correlation(fixture, sample_path, channels=1):
    # FFT correlation observes the DSP path; it never demands byte identity after
    # HRTC's ordinary echo cancellation/noise suppression/gain control.
    import numpy as np
    with wave.open(str(fixture), 'rb') as wav:
        reference = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype(np.float64)
    if str(sample_path).endswith('.wav'):
        with wave.open(str(sample_path), 'rb') as wav:
            channels = wav.getnchannels()
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').reshape(-1, channels).astype(np.float64)
    else:
        samples = np.fromfile(sample_path, dtype='<i2').reshape(-1, channels).astype(np.float64)
    source = np.tile(reference, 3)
    results = []
    for channel in range(channels):
        captured = samples[:, channel]
        count = min(len(captured), 48000 * 6)
        require(count >= 48000, 'Too little captured audio for controlled sample correlation')
        captured = captured[len(captured) - count:]
        captured = captured - captured.mean()
        fft_size = 1 << (len(source) + count - 1).bit_length()
        dot = np.fft.irfft(np.fft.rfft(source, fft_size) * np.conj(np.fft.rfft(captured, fft_size)), fft_size)[:len(source) - count + 1]
        cumulative = np.concatenate(([0.0], np.cumsum(source * source)))
        energies = cumulative[count:] - cumulative[:-count]
        denominator = np.sqrt(np.maximum(energies * np.dot(captured, captured), 1.0))
        values = dot / denominator
        offset = int(np.argmax(values))
        results.append({'channel': channel, 'normalizedCorrelation': float(values[offset]), 'referenceOffset': offset % len(reference),
                        'samplesCompared': count, 'rmsS16': float(np.sqrt(np.mean(captured * captured))), 'peakS16': float(np.max(np.abs(captured)))})
    return {'method': 'FFT normalized cross-correlation against session-coded source; actual HRTC DSP, no codec/peer claim',
            'channels': results, 'passed': all(row['normalizedCorrelation'] > 0.65 and row['rmsS16'] > 30 for row in results)}


def namespace_root(args):
    # Same root-construction/non-root-runtime split as run_meeting_regressions.
    # No LSM policy changes: use the packaged SUID sandbox, not a bypass flag.
    require(os.geteuid() == 0, 'Root is required only for private namespace construction')
    os.umask(0o022)
    out = Path(args.out)
    stage = out / 'stage'
    root = stage / 'root'
    root.mkdir(mode=0o755)
    command(['/usr/bin/mount', '-t', 'tmpfs', '-o', 'mode=755', 'tmpfs', str(root)], check=True)
    def mount(source, destination, readonly=True):
        target = root / destination.lstrip('/')
        target.parent.mkdir(parents=True, exist_ok=True)
        if Path(source).is_dir():
            target.mkdir(exist_ok=True)
        elif not target.exists():
            target.touch()
        command(['/usr/bin/mount', '--bind', str(source), str(target)], check=True)
        if readonly:
            command(['/usr/bin/mount', '-o', 'remount,bind,ro', str(target)], check=True)
    # The exact verifier deliberately clears its environment. Expose the pinned
    # modules at their distribution default paths inside this namespace only;
    # do not weaken its clearenv/fallback policy or alter the host's /usr.
    overlay = stage / 'usr-overlay'
    library = overlay / 'lib/x86_64-linux-gnu'
    library.mkdir(parents=True)
    for name in ('pipewire-0.3', 'spa-0.2'):
        (library / name).symlink_to('/deps/usr/lib/x86_64-linux-gnu/' + name)
    (root / 'usr').mkdir()
    command(['/usr/bin/mount', '-t', 'overlay', '-o', 'ro,lowerdir=' + str(overlay) + ':/usr', 'overlay', str(root / 'usr')], check=True)
    for name in ('bin', 'sbin', 'lib', 'lib64'):
        (root / name).symlink_to('usr/' + name)
    mount('/etc', '/etc')
    for name in ('proc', 'dev', 'tmp', 'run', 'sys'):
        (root / name).mkdir()
    command(['/usr/bin/mount', '-t', 'proc', '-o', 'nosuid,nodev,noexec', 'proc', str(root / 'proc')], check=True)
    command(['/usr/bin/mount', '-t', 'tmpfs', '-o', 'mode=755,nosuid', 'tmpfs', str(root / 'dev')], check=True)
    for name, major, minor in (('null', 1, 3), ('zero', 1, 5), ('full', 1, 7), ('random', 1, 8), ('urandom', 1, 9), ('tty', 5, 0)):
        os.mknod(root / 'dev' / name, stat.S_IFCHR | 0o666, os.makedev(major, minor))
        os.chmod(root / 'dev' / name, 0o666)
    for name, target in (('fd', '/proc/self/fd'), ('stdin', '/proc/self/fd/0'), ('stdout', '/proc/self/fd/1'), ('stderr', '/proc/self/fd/2')):
        (root / 'dev' / name).symlink_to(target)
    (root / 'dev/shm').mkdir(mode=0o1777)
    os.chmod(root / 'dev/shm', 0o1777)
    command(['/usr/bin/mount', '-t', 'tmpfs', '-o', 'mode=1777,nosuid,nodev', 'tmpfs', str(root / 'tmp')], check=True)
    command(['/usr/bin/mount', '-t', 'tmpfs', '-o', 'mode=755,nosuid,nodev', 'tmpfs', str(root / 'run')], check=True)
    mount('/dev/video' + str(args.video_number), '/dev/video' + str(args.video_number), False)
    mount('/sys', '/sys')
    mount(stage / 'image', '/image')
    mount(stage / 'image/resources/app', '/payload')
    # The only privileged helper inode lives on this namespace's tmpfs root.
    # The retained host staging copy is always ordinary 0755, including failures.
    helper_directory = root / 'sandbox'
    helper_directory.mkdir(mode=0o700)
    private_helper = helper_directory / 'chrome-sandbox'
    shutil.copyfile(stage / 'image/chrome-sandbox', private_helper)
    os.chown(private_helper, 0, 0)
    os.chmod(private_helper, 0o4755)
    mount(private_helper, '/image/chrome-sandbox')
    mount(stage / 'testapp', '/image/resources/app')
    for name in ('deps', 'native', 'code'):
        mount(stage / name, '/' + name)
    mount(out, '/evidence', False)
    for name in ('state', 'config'):
        mount(out / name, str(ROOT / name), False)
    mount(out / 'fixtures/fixture.wav', str(ROOT / 'fixture.wav'))
    for name in ('pw', 'pulse', 'xdg'):
        directory = root / str(ROOT / name).lstrip('/')
        directory.mkdir()
        command(['/usr/bin/mount', '-t', 'tmpfs', '-o', f'mode=700,uid={UID},gid={UID},nosuid,nodev', 'tmpfs', str(directory)], check=True)
    command(['/usr/bin/ip', 'link', 'set', 'lo', 'up'], check=True)
    command(['/usr/bin/hostname', 'tier0-host-live'], check=True)
    os.chroot(root)
    os.chdir('/')
    child = os.fork()
    if child:
        request = Path('/evidence/sandbox-request.json')
        proof = Path('/evidence/sandbox-proof.json')
        while True:
            ended, status = os.waitpid(child, os.WNOHANG)
            if ended:
                return os.waitstatus_to_exitcode(status)
            if request.exists() and not proof.exists():
                try:
                    wanted = json.loads(request.read_text())
                    observation = {'observer': 'root namespace init; read-only proc metadata', 'processes': {}}
                    for role in ('main', 'renderer'):
                        pid = wanted[role]['pid']
                        require(type(pid) is int and pid > 1 and identity(pid) == wanted[role], 'Sandbox process identity changed')
                        ancestor = pid
                        while ancestor != child and ancestor > 1:
                            text = Path(f'/proc/{ancestor}/stat').read_text()
                            ancestor = int(text[text.rfind(')') + 2:].split()[1])
                        require(ancestor == child, 'Sandbox observer refuses non-owned processes')
                        fields = dict(line.split(':', 1) for line in Path(f'/proc/{pid}/status').read_text().splitlines() if ':' in line)
                        fields = {key: value.strip() for key, value in fields.items() if key in ('Uid', 'Gid', 'CapEff', 'NoNewPrivs', 'Seccomp', 'NSpid')}
                        require([int(value) for value in fields['Uid'].split()] == [UID] * 4, 'Unexpected sandbox process UID')
                        observation['processes'][role] = {**identity(pid), 'status': fields,
                            'namespaces': {name: os.readlink(f'/proc/{pid}/ns/{name}') for name in ('mnt', 'user', 'pid', 'net', 'ipc')}}
                    helper = Path('/image/chrome-sandbox').stat()
                    helper_mount = next(line for line in Path('/proc/self/mountinfo').read_text().splitlines()
                                        if line.split()[4] == '/image/chrome-sandbox')
                    helper_filesystem = helper_mount.split(' - ', 1)[1].split()[0]
                    require(helper_filesystem == 'tmpfs' and helper.st_uid == 0 and stat.S_IMODE(helper.st_mode) == 0o4755,
                            'Privileged sandbox helper is not confined to namespace-private tmpfs')
                    observation['helper'] = {'uid': helper.st_uid, 'gid': helper.st_gid, 'mode': oct(stat.S_IMODE(helper.st_mode)),
                        'sha256': digest('/image/chrome-sandbox'), 'filesystem': helper_filesystem, 'mountInfo': helper_mount,
                        'device': helper.st_dev, 'inode': helper.st_ino, 'namespacePrivateTmpfs': True}
                    save(proof, observation)
                except Exception as error:
                    save(proof, {'error': str(error)})
            time.sleep(0.02)
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    os.execve('/usr/bin/python3', ['python3', '-I', '-B', '/code/host_live.py', '--inside'], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})


def inside():
    require(os.geteuid() == UID, 'Wrong isolated runtime UID')
    os.umask(0o077)
    Path('/tmp/.X11-unix').mkdir(mode=0o1777)
    os.chmod('/tmp/.X11-unix', 0o1777)
    deadline = time.monotonic() + 85
    out = Path('/evidence')
    plan = json.loads((out / 'plan.json').read_text())
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/evidence/home', 'USER': 'tier0-live', 'LOGNAME': 'tier0-live',
           'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'XDG_RUNTIME_DIR': str(ROOT / 'xdg'), 'DISPLAY': ':73',
           'XAUTHORITY': str(out / 'Xauthority'), 'PYTHONDONTWRITEBYTECODE': '1'}
    children, logs = {}, []
    receipt = {'success': False, 'uid': os.geteuid(), 'supervisor': identity(os.getpid()), 'cleanup': {}}
    def spawn(role, argv, custom=None, control=False):
        log = (out / (role + '.log')).open('xb', buffering=0)
        logs.append(log)
        parent = os.getpid()
        def guard():
            libc = ctypes.CDLL(None)
            if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
                os._exit(126)
        child = subprocess.Popen(argv, env={**env, **(custom or {})}, stdin=subprocess.PIPE if control else subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, start_new_session=True, preexec_fn=guard)
        children[role] = (child, identity(child.pid))
        return child
    def send(child, value):
        child.stdin.write((json.dumps(value) + '\n').encode())
        child.stdin.flush()
    def until(predicate, label, seconds=15):
        end = min(deadline, time.monotonic() + seconds)
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            for role, (child, _) in children.items():
                require(child.poll() is None, role + ' exited before ' + label)
            time.sleep(0.05)
        raise RuntimeError('Timed out: ' + label)
    try:
        receipt['boundary'] = {'status': Path('/proc/self/status').read_text(), 'mounts': Path('/proc/self/mountinfo').read_text(),
            'devices': sorted(str(p) for p in Path('/dev').rglob('*')), 'network': command(['/usr/bin/ip', '-j', 'address']).stdout,
            'routes': command(['/usr/bin/ip', '-j', 'route']).stdout, 'profileInitiallyEmpty': not any((out / 'home').iterdir()),
            'hostHomeMounted': Path('/root').exists(), 'physicalSoundMounted': Path('/dev/snd').exists()}
        require(receipt['boundary']['profileInitiallyEmpty'] and not receipt['boundary']['hostHomeMounted'] and not receipt['boundary']['physicalSoundMounted'], 'Boundary/profile exclusion failed')
        cookie = secrets.token_hex(16)
        command(['/usr/bin/xauth', '-f', env['XAUTHORITY'], 'add', ':73', '.', cookie], env=env, check=True)
        spawn('xvfb', ['/usr/bin/Xvfb', ':73', '-screen', '0', '1280x960x24', '-noreset', '-nolisten', 'tcp', '-auth', env['XAUTHORITY']])
        until(lambda: command(['/usr/bin/xprop', '-root'], env=env).returncode == 0, 'private X server')
        spawn('openbox', ['/usr/bin/openbox'])
        graph = spawn('graph', ['/usr/bin/python3', '-I', '-B', '/code/graph.py', '--plan', '/evidence/plan.json', '--mode', 'run', '--deadline-monotonic', str(deadline)], control=True)
        until(lambda: (out / 'state/graph-ready.json').is_file(), 'private native graph')
        appenv = {'LD_LIBRARY_PATH': '/image:/payload/native/lib/runtime', 'LIBGL_ALWAYS_SOFTWARE': '1',
                  'PULSE_SERVER': 'unix:' + str(ROOT / 'pulse/native'), 'PULSE_CLIENTCONFIG': str(ROOT / 'config/pulse-client.conf'),
                  'PULSE_RUNTIME_PATH': str(ROOT / 'pulse'), 'ALSA_CONFIG_PATH': str(ROOT / 'config/alsa-empty.conf'),
                  'XDG_CONFIG_HOME': '/evidence/home/config', 'XDG_CACHE_HOME': '/evidence/home/cache', 'XDG_DATA_HOME': '/evidence/home/data'}
        # No PULSE_SOURCE/SINK and no explicit device IDs: the SDK must use the
        # private server's normal defaults, while graph proof resolves real links.
        sdk = spawn('sdk', ['/image/electron', '--use-gl=angle', '--use-angle=swiftshader', '--disable-dev-shm-usage',
                           '--disable-gpu-memory-buffer-video-frames', '--disable-background-networking', '--disable-component-update',
                           '--autoplay-policy=no-user-gesture-required', '--ozone-platform=x11'], appenv)
        send(graph, {'command': 'admit', **identity(sdk.pid)})
        until(lambda: (out / 'sdk-capturing.json').exists() or (out / 'sdk-workload-done').exists(), 'actual SDK capture', 30)
        if (out / 'sdk-capturing.json').exists():
            # The capture marker follows completed SDK play and actual sink API.
            time.sleep(0.4)
            send(graph, {'command': 'record', 'seconds': 6})
            until(lambda: (out / 'state/graph-capture.json').exists(), 'exact private RX capture', 15)
        until(lambda: (out / 'sdk-workload-done').exists(), 'SDK observations', 20)
        receipt['sdk'] = json.loads((out / 'sdk-result.json').read_text())
        send(graph, {'command': 'stop'})
        receipt['graphExit'] = graph.wait(timeout=8)
        (out / 'sdk-exit').touch(mode=0o600)
        receipt['sdkExit'] = sdk.wait(timeout=8)
        receipt['success'] = receipt['sdk']['success'] and receipt['graphExit'] == receipt['sdkExit'] == 0
    except BaseException as error:
        receipt['error'] = str(error)
    finally:
        for role, (child, pinned) in reversed(list(children.items())):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)
            receipt['cleanup'][role] = {**pinned, 'exitCode': child.returncode, 'live': Path(f'/proc/{child.pid}').exists()}
        for log in logs:
            log.close()
        save(out / 'runtime-result.json', receipt)
    return 0 if receipt['success'] else 1


def outer(args):
    require(os.geteuid() == 0, 'Run the namespace/provisioning controller as root; runtime is unprivileged')
    os.umask(0o077)
    image, deps, native = [Path(value).resolve(strict=True) for value in (args.image, args.deps, args.build)]
    out = Path(args.out).absolute()
    require(not out.exists(), 'Evidence directory must be new')
    require(not Path('/sys/module/vivid').exists(), 'Refusing to borrow an existing/shared vivid module')
    device = Path('/dev/video' + str(args.video_number))
    require(not device.exists(), 'Requested virtual node already exists')
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit():
            try:
                require(entry.stat().st_uid != UID, 'Selected private runtime UID already has host processes')
            except FileNotFoundError:
                pass
    build = json.loads((image / 'resources/app/native/build.json').read_text())
    require(build['build'] == 'welink-native-linux-ia32-r46.2' and build['arch'] == 'ia32', 'Wrong actual image identity')
    out.mkdir(mode=0o700)
    stage = out / 'stage'
    stage.mkdir(mode=0o755)
    for name in ('state', 'config', 'home'):
        (out / name).mkdir(mode=0o700)
    shutil.copytree(image, stage / 'image', symlinks=True, copy_function=copy_runtime_file)
    shutil.copytree(deps, stage / 'deps', symlinks=True, copy_function=copy_runtime_file)
    shutil.copytree(native, stage / 'native', symlinks=True, copy_function=copy_runtime_file)
    (stage / 'code').mkdir()
    for name in ('host_live.py', 'host_sdk.cjs', 'graph.py'):
        shutil.copyfile(HERE / name, stage / 'code' / name)
    (stage / 'testapp').mkdir()
    (stage / 'testapp/package.json').write_text(json.dumps({'name': 'tier0-real-hrtc-host', 'version': '1.0.0', 'main': 'main.js'}))
    (stage / 'testapp/main.js').write_text("require('/code/host_sdk.cjs');\n")
    (stage / 'code/host_sdk.html').write_text('<!doctype html><meta charset="utf-8"><title>r46.2 genuine HRTC host media</title>'
        '<style>body{font:18px sans-serif;background:#18202b;color:white;margin:28px}#sdk-player{width:800px;height:500px;background:black}</style>'
        '<h1>r46.2 packaged HRTC — isolated synthetic-only live media</h1><p id="stage">SDK acquisition pending</p><div id="sdk-player"></div>'
        '<script src="file:///payload/native/vendor/hrtc-12.eb3d2838.js"></script>'
        '<script src="file:///payload/native/meeting_offline_media.js"></script><script src="file:///payload/native/meeting_audio_output.js"></script>')
    for directory, dirs, files in os.walk(stage):
        os.chmod(directory, 0o755)
        for name in files:
            p = Path(directory) / name
            if not p.is_symlink():
                mode = stat.S_IMODE(p.stat().st_mode)
                os.chmod(p, mode | 0o444 | (0o111 if mode & 0o111 else 0))
    fixture_root = out / 'fixtures'
    fixture_root.mkdir(mode=0o700)
    nonce = secrets.token_hex(16)
    fixtures, fixture_argv = load_module('cli')._write_fixtures({'run_id': out.name, 'ffmpeg': '/usr/bin/ffmpeg', 'home': str(out)}, nonce, fixture_root)
    manifest = {'image': str(image), 'candidateBuild': build['build'], 'upstream': build['upstream'], 'electron': build['electron'],
                'runId': out.name, 'nonce': nonce, 'kernel': os.uname().release, 'pipewireSysroot': str(deps), 'nativeBuild': str(native),
                'imageHashes': {name: digest(image / name) for name in ('electron', 'resources/app/package.json', 'resources/app/main.js', 'resources/app/native/build.json',
                    'resources/app/native/distribution-sha256.json', 'resources/app/native/vendor/hrtc-12.eb3d2838.js', 'resources/app/native/meeting_offline_media.js', 'resources/app/native/meeting_audio_output.js')},
                'toolHashes': {name: digest(HERE / name) for name in ('host_live.py', 'host_sdk.cjs', 'graph.py')},
                'nativeHashes': {name: digest(native / name) for name in ('native-owner', 'exact-rx-verifier', 'build.json')},
                'pipewireHash': digest(deps / 'usr/bin/pipewire'), 'fixture': fixtures, 'fixtureCommand': fixture_argv,
                'hostModulesBefore': Path('/proc/modules').read_text(), 'moduleInfo': command(['/sbin/modinfo', 'vivid']).stdout,
                'moduleDependencies': command(['/sbin/modprobe', '--show-depends', 'vivid']).stdout,
                'loopbackAvailability': command(['/sbin/modinfo', 'v4l2loopback']).stderr, 'physicalCapture': False, 'profileCopied': False}
    save(out / 'inputs.json', manifest)
    plan = {'config': {'uid': UID, 'home': '/evidence/home', 'user': 'tier0-live', 'artifact_parent': '/evidence'},
            'identity': {'runId': out.name, 'nonce': nonce, 'imageSha256': manifest['imageHashes']['resources/app/native/distribution-sha256.json']},
            'run_root': '/evidence/state', 'fixture': '/run/tier0-media/fixture.wav', 'native_owner_exe': '/native/native-owner',
            'verifier_exe': '/native/exact-rx-verifier', 'pipewire_sysroot': '/deps', 'seconds': 85, 'capture_seconds': 6,
            'sha256': {'fixture': fixtures['audio']['sha256'], 'verifier_source': digest(HERE / 'exact_rx_verifier.c')}}
    save(out / 'plan.json', plan)
    for directory, dirs, files in os.walk(out):
        if Path(directory).is_relative_to(stage):
            continue
        os.chown(directory, UID, UID)
        for name in files:
            os.chown(Path(directory) / name, UID, UID)
    argv = ['/usr/bin/unshare', '--mount', '--net', '--pid', '--ipc', '--uts', '--fork', '--kill-child=SIGKILL', '--mount-proc', '--propagation', 'private',
            '/usr/bin/python3', '-I', '-B', str(HERE / 'host_live.py'), '--namespace-root', '--out', str(out), '--video-number', str(args.video_number)]
    save(out / 'command.json', argv)
    result = {'success': False, 'out': str(out), 'productionV4L2': False, 'cleanup': {}}
    loaded = False
    try:
        module_argv = ['/sbin/modprobe', 'vivid', 'n_devs=1', 'node_types=1', 'vid_cap_nr=' + str(args.video_number),
                       'num_inputs=1', 'input_types=0', 'no_error_inj=1']
        loaded_result = command(module_argv)
        save(out / 'module-load.json', {'argv': module_argv, 'exitCode': loaded_result.returncode, 'stdout': loaded_result.stdout, 'stderr': loaded_result.stderr})
        loaded = Path('/sys/module/vivid').exists()
        require(loaded_result.returncode == 0 and loaded, 'Exact-kernel signed vivid module could not be provisioned: ' + loaded_result.stderr)
        for _ in range(100):
            if device.exists():
                break
            time.sleep(0.05)
        require(device.exists(), 'Requested uniquely scoped vivid video node did not appear')
        os.chown(device, UID, UID)
        os.chmod(device, 0o600)
        save(out / 'video-native.json', {'path': str(device), 'sysfs': os.path.realpath('/sys/class/video4linux/' + device.name), **video_controls(device)})
        with (out / 'namespace.log').open('xb') as log:
            run = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=105)
        result['namespaceExit'] = run.returncode
        if (out / 'runtime-result.json').exists():
            result['runtime'] = json.loads((out / 'runtime-result.json').read_text())
        if (out / 'sdk-microphone.s16le').exists():
            result['microphoneCorrelation'] = correlation(fixture_root / 'fixture.wav', out / 'sdk-microphone.s16le')
        if (out / 'state/graph-capture.json').exists():
            capture = json.loads((out / 'state/graph-capture.json').read_text())
            result['outputCorrelation'] = correlation(fixture_root / 'fixture.wav', out / 'state' / Path(capture['path']).parent.name / 'capture.wav')
        result['productionV4L2'] = bool(result.get('runtime', {}).get('sdk', {}).get('success'))
        result['success'] = run.returncode == 0 and result.get('microphoneCorrelation', {}).get('passed', False) and result.get('outputCorrelation', {}).get('passed', False)
    except BaseException as error:
        result['error'] = str(error)
    finally:
        if loaded:
            unloaded = command(['/sbin/rmmod', 'vivid'])
            result['cleanup']['vivid'] = {'exitCode': unloaded.returncode, 'stdout': unloaded.stdout, 'stderr': unloaded.stderr,
                                          'moduleAbsent': not Path('/sys/module/vivid').exists(), 'nodeAbsent': not device.exists()}
            before = {line.split()[0] for line in manifest['hostModulesBefore'].splitlines()}
            expected = {Path(line.split()[1]).name.split('.ko')[0].replace('-', '_')
                        for line in manifest['moduleDependencies'].splitlines() if line.startswith('insmod ')}
            introduced = ({line.split()[0] for line in Path('/proc/modules').read_text().splitlines()} - before) & expected
            retired = []
            for _ in range(len(introduced)):
                changed = False
                for name in sorted(introduced):
                    count = Path('/sys/module') / name / 'refcnt'
                    if count.exists() and count.read_text().strip() == '0':
                        removal = command(['/sbin/rmmod', name])
                        if removal.returncode == 0:
                            retired.append(name)
                            introduced.remove(name)
                            changed = True
                if not changed:
                    break
            result['cleanup']['introducedModules'] = {'retired': retired, 'remaining': sorted(introduced)}
        survivors = []
        for entry in Path('/proc').iterdir():
            if entry.name.isdigit():
                try:
                    if entry.stat().st_uid == UID:
                        survivors.append(identity(int(entry.name)))
                except FileNotFoundError:
                    pass
        result['cleanup']['ownedUidSurvivors'] = survivors
        staged_helper = stage / 'image/chrome-sandbox'
        helper_status = staged_helper.stat()
        result['cleanup']['hostStagedSandbox'] = {'path': str(staged_helper), 'uid': helper_status.st_uid,
            'gid': helper_status.st_gid, 'mode': oct(stat.S_IMODE(helper_status.st_mode)),
            'privilegedBitsAbsent': not bool(helper_status.st_mode & 0o6000), 'sha256': digest(staged_helper),
            'namespaceHelperAbsentOnHost': not (stage / 'root/sandbox/chrome-sandbox').exists()}
        result['cleanup']['hostModulesAfter'] = Path('/proc/modules').read_text()
        result['success'] = (result['success'] and not survivors and result['cleanup'].get('vivid', {}).get('moduleAbsent', not loaded)
                             and not result['cleanup'].get('introducedModules', {}).get('remaining')
                             and result['cleanup']['hostStagedSandbox']['privilegedBitsAbsent']
                             and result['cleanup']['hostStagedSandbox']['namespaceHelperAbsentOnHost'])
        save(out / 'result.json', result)
    print(json.dumps({'out': str(out), 'success': result['success'], 'error': result.get('error'), 'namespaceExit': result.get('namespaceExit')}))
    return 0 if result['success'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--image')
    parser.add_argument('--deps')
    parser.add_argument('--build')
    parser.add_argument('--out')
    parser.add_argument('--video-number', type=int, default=73)
    parser.add_argument('--namespace-root', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--inside', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.namespace_root:
        return namespace_root(args)
    if args.inside:
        return inside()
    require(all((args.image, args.deps, args.build, args.out)), 'Explicit image, matching deps, native build and fresh evidence root required')
    require(10 <= args.video_number <= 200, 'Use an explicit high virtual video node number')
    return outer(args)


if __name__ == '__main__':
    raise SystemExit(main())
