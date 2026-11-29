#!/usr/bin/env python3
"""Rehearse the real packaged user installer in an owned isolated HOME.

Requires root only to construct private mount/PID/network namespaces and to
select an existing non-root test user. No system package is registered. The
ordinary packaged installer, its real protected sandbox-copy path and full
image verification run unchanged. All artifacts are retained.
"""
import argparse
import hashlib
import stat
import importlib.util
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

HERE = Path(__file__).resolve().parent
PACKAGE = "io.github.jiwangyihao.welink.native"

DRIVER = r'''
import hashlib, importlib.util, json, os, pathlib, subprocess, sys
home=pathlib.Path.home()
plan=json.loads(pathlib.Path('/tmp/rehearsal-plan.json').read_text())
assert os.getuid()==plan['uid'] and os.geteuid()==plan['uid']
resuming=plan.get('resume_after_first_install',False)
report_name=plan.get('report_file','verification.json')
if pathlib.Path(report_name).name!=report_name or not report_name.startswith('verification') or not report_name.endswith('.json'):raise RuntimeError('Invalid rehearsal report name')
pkg=pathlib.Path('/opt/apps')/plan['package']['package']/'files'
spec=importlib.util.spec_from_file_location('candidate_deployer','/tmp/deploy_candidate.py')
d=importlib.util.module_from_spec(spec);spec.loader.exec_module(d)
config=home/'.config'
mime=config/'mimeapps.list'
original_mime='[Default Applications]\nx-scheme-handler/hwwelink=retained-rehearsal.desktop;\n'
if resuming:
    if not mime.is_file() or mime.read_text()!=original_mime:raise RuntimeError('Completed installation did not preserve the original MIME fixture')
else:
    config.mkdir(mode=0o700)
    mime.write_text(original_mime)
mime_hash=d.digest(mime)
command=[sys.executable,'-I','-B',str(pkg/'package_install.py'),'--product','welink','--no-launch','--no-gui','--accept-vendor-terms']
for option,path in plan['input_files'].items():command += ['--'+option,path]
result={'scope':'real-packaged-user-installation-rehearsal','uid':os.getuid(),'host':os.uname().nodename,
        'namespaces':{name:os.readlink('/proc/self/ns/'+name) for name in ('mnt','pid','net','ipc','uts')},
        'system_package_registered':False,'application_launch_requested':False,'peer_acceptance':False,'success':False}
result['resuming_completed_install']=resuming
try:
    if not resuming:
        with (home/'first-install.log').open('xb') as log:
            subprocess.run(command,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=210)
    actual=d.verify_installed(pkg,plan['package'])
    result['installation']=actual
    profile=pathlib.Path(actual['profile'])
    sys.path.insert(0,str(pkg/'tools'))
    from native_product import PRODUCTS, assert_profile_product
    assert_profile_product(profile,PRODUCTS['welink'],home=home,claim=True)
    sentinel=profile/'tier0-preservation-sentinel.bin';sentinel.write_bytes(os.urandom(64))
    sentinel_hash=d.digest(sentinel)
    launcher=pathlib.Path(actual['launcher']);launcher_hash=d.digest(launcher)
    with (home/'repeat-install.log').open('xb') as log:
        subprocess.run(command,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=20)
    if d.digest(sentinel)!=sentinel_hash or d.digest(launcher)!=launcher_hash or d.digest(mime)!=mime_hash:
        raise RuntimeError('Repeated installation changed preserved profile/launcher/defaults')
    result['repeat_preserved_profile_and_launcher']=True
    result['default_associations_preserved']=True
    image=pathlib.Path(actual['image']);target=image/'LICENSE';original=target.read_bytes()
    try:
        target.write_bytes(original+b'\nTIER0-OWNED-INTEGRITY-REHEARSAL\n')
        try:d.verify_installed(pkg,plan['package'])
        except subprocess.CalledProcessError:result['same_version_corruption_rejected']=True
        else:raise RuntimeError('Corrupted same-version image passed postflight verification')
    finally:target.write_bytes(original)
    result['restored_image']=d.verify_installed(pkg,plan['package'])
    sys.path.insert(0,str(pkg))
    installer_spec=importlib.util.spec_from_file_location('packaged_install_check',pkg/'package_install.py')
    installer=importlib.util.module_from_spec(installer_spec);installer_spec.loader.exec_module(installer)
    processes=installer.supervisor_module(image).profile_processes(profile)
    if processes:raise RuntimeError('Application unexpectedly runs for the rehearsal profile')
    result['application_processes_observed']=[]
    result['success']=True
except BaseException as error:
    result['error']=str(error)
    raise
finally:
    with (home/report_name).open('x') as output:json.dump(result,output,indent=2)
    print(json.dumps(result,sort_keys=True))
'''


def require(value, message):
    if not value:
        raise RuntimeError(message)


def save(path, value):
    with Path(path).open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2)
        output.write("\n")


def bind(source, destination, readonly=False):
    source, destination = Path(source), Path(destination)
    if source.is_dir():
        destination.mkdir(parents=True, exist_ok=True, mode=0o755)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        destination.touch(exist_ok=False)
    subprocess.run(["mount", "--bind", str(source), str(destination)], check=True)
    if readonly:
        subprocess.run(["mount", "-o", "remount,bind,ro", str(destination)], check=True)


def inner(path):
    plan = json.loads(path.read_text())
    require(os.geteuid() == 0 and os.getpid() == 1, "Inner installer rehearsal requires its new root-owned PID namespace")
    for name in ("mnt", "pid", "net", "ipc", "uts"):
        require(os.readlink("/proc/self/ns/" + name) != plan["outer_namespaces"][name], "Refusing a host namespace mount operation")
    os.umask(0o022)  # Namespace-only public package paths; the bound test HOME stays private.
    subprocess.run(["mount", "--make-rprivate", "/"], check=True)
    for target, mode in (("/tmp", "1777"), ("/run", "0755"), ("/opt", "0755"), ("/dev", "0755")):
        subprocess.run(["mount", "-t", "tmpfs", "-o", "mode=" + mode, "tmpfs", target], check=True)
    for name, major, minor in (("null", 1, 3), ("zero", 1, 5), ("random", 1, 8), ("urandom", 1, 9), ("tty", 5, 0)):
        subprocess.run(["mknod", "-m", "666", "/dev/" + name, "c", str(major), str(minor)], check=True)
    Path("/dev/pts").mkdir(mode=0o755)
    subprocess.run(["mount", "-t", "devpts", "-o", "newinstance,ptmxmode=0666,mode=0620", "devpts", "/dev/pts"], check=True)
    Path("/dev/ptmx").symlink_to("pts/ptmx")
    Path("/dev/fd").symlink_to("/proc/self/fd")
    for name, number in (("stdin", 0), ("stdout", 1), ("stderr", 2)):
        Path("/dev/" + name).symlink_to("/proc/self/fd/" + str(number))
    bind(plan["home"], plan["user_home"])
    Path("/opt/apps").mkdir(mode=0o755)
    bind(plan["package_root"], Path("/opt/apps") / PACKAGE, True)
    bind(plan["offline_archives"], "/tmp/offline-inputs", True)
    bind(plan["deployer"], "/tmp/deploy_candidate.py", True)
    Path("/tmp/rehearsal-driver.py").write_text(DRIVER)
    Path("/tmp/rehearsal-driver.py").chmod(0o644)
    save("/tmp/rehearsal-plan.json", plan)
    Path("/tmp/rehearsal-plan.json").chmod(0o644)
    environment = ["HOME=" + plan["user_home"], "USER=" + plan["user"], "LOGNAME=" + plan["user"],
                   "PATH=/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8", "PYTHONDONTWRITEBYTECODE=1"]
    command = ["runuser", "-u", plan["user"], "--", "env", "-i", *environment,
               "/usr/bin/python3", "-I", "-B", "/tmp/rehearsal-driver.py"]
    return subprocess.run(command).returncode


def retire_helpers(plan):
    root = Path(plan["owned_root"])
    require(root.is_absolute() and root.resolve(strict=True) == root and root.stat().st_uid == 0
            and not root.stat().st_mode & 0o077, "Helper retirement requires the private root-owned rehearsal directory")
    package_root, home = Path(plan["package_root"]), Path(plan["home"])
    require(all(path.is_relative_to(root) and path != root and path.resolve() == path
                for path in (package_root, home)), "Retirement paths escaped the owned rehearsal")
    expected = plan["package"]["bootstrap_sha256"]["chrome-sandbox"]
    targets = [package_root / "files/chrome-sandbox"]
    if (home / ".local/opt").is_dir():
        targets.extend((home / ".local/opt").glob("*/image/chrome-sandbox"))
    retired = []
    for path in targets:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            continue
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and path.resolve(strict=True) == path,
                    "Unexpected linked or special rehearsal helper")
            before = stat.S_IMODE(info.st_mode)
            if not before & 0o6000:
                continue
            require(info.st_uid == 0 and info.st_nlink == 1
                    and hashlib.file_digest(stream, "sha256").hexdigest() == expected,
                    "Privileged helper identity differs; refusing unrelated chmod")
            os.fchmod(stream.fileno(), before & ~0o6000)
            after = stat.S_IMODE(os.fstat(stream.fileno()).st_mode)
            require(not after & 0o6000, "Rehearsal helper privilege bits remain")
            retired.append({"path": str(path), "inode": info.st_ino, "sha256": expected,
                            "before_mode": oct(before), "after_mode": oct(after)})
    return {"scope": "Only hash/inode-verified rehearsal copies; original inputs and installed systems untouched",
            "helpers": retired, "success": True, "artifacts_retained": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--package-sha256")
    parser.add_argument("--offline-archives", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--user", default="ubuntu")
    parser.add_argument("--inner", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.inner is not None:
        return inner(args.inner)
    require(os.geteuid() == 0, "Root is required only for the isolated rehearsal namespaces")
    require(all((args.package, args.package_sha256, args.offline_archives, args.out)), "All explicit rehearsal inputs are required")
    account = pwd.getpwnam(args.user)
    require(account.pw_uid > 0 and Path(account.pw_dir).is_dir(), "An existing non-root user with a real home path is required")
    require(args.out.is_absolute() and args.out.parent.resolve(strict=True) == args.out.parent,
            "New rehearsal output must have a canonical absolute parent")
    specification = importlib.util.spec_from_file_location("candidate_deployer", HERE / "deploy_candidate.py")
    deployer = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(deployer)
    package = deployer.inspect_package(args.package, args.package_sha256)
    require(args.offline_archives.is_absolute() and args.offline_archives.resolve(strict=True) == args.offline_archives,
            "Offline archive directory must be canonical")
    args.out.mkdir(mode=0o700)
    extracted = args.out / "package-root"
    subprocess.run(["dpkg-deb", "--extract", str(args.package), str(extracted)], check=True)
    input_root = args.out / "offline-inputs"
    input_root.mkdir(mode=0o700)
    os.chown(input_root, account.pw_uid, account.pw_gid)
    lock = json.loads((extracted / "opt/apps" / PACKAGE / "files/tools/image-inputs.welink.lock.json").read_text())
    records = {"vendor-installer": lock["vendor"], "hrtc-bundle": lock["hrtc"],
               "background-archive": lock["background"], "background-license": lock["background"]["license"]}
    input_files = {}
    for option, record in records.items():
        name = record["archive"]
        require(Path(name).name == name and name not in ("", ".", ".."), "Expected a flat pinned archive name")
        source = deployer.regular(args.offline_archives / name)
        destination = input_root / name
        subprocess.run(["cp", "--reflink=auto", "--", str(source), str(destination)], check=True)
        require(destination.stat().st_size == record["size"] and deployer.digest(destination) == record["sha256"],
                "Staged offline input differs from the package's immutable lock")
        os.chown(destination, account.pw_uid, account.pw_gid)
        destination.chmod(0o400)
        input_files[option] = "/tmp/offline-inputs/" + name
    home = args.out / "home"
    home.mkdir(mode=0o700)
    os.chown(home, account.pw_uid, account.pw_gid)
    plan = {"owned_root": str(args.out), "package": package, "package_root": str(extracted / "opt/apps" / PACKAGE), "home": str(home),
            "user": args.user, "uid": account.pw_uid, "gid": account.pw_gid, "user_home": account.pw_dir,
            "offline_archives": str(input_root), "input_files": input_files, "deployer": str(HERE / "deploy_candidate.py"),
            "outer_namespaces": {name: os.readlink("/proc/self/ns/" + name) for name in ("mnt", "pid", "net", "ipc", "uts")}}
    plan_path = args.out / "plan.json"
    save(plan_path, plan)
    command = ["timeout", "--kill-after=5", "300", "unshare", "--mount", "--pid", "--fork", "--kill-child=KILL",
               "--net", "--ipc", "--uts", "--mount-proc", sys.executable, "-I", "-B", str(Path(__file__).resolve()),
               "--inner", str(plan_path)]
    try:
        with (args.out / "rehearsal.log").open("xb") as log:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    finally:
        retirement = retire_helpers(plan)
        save(args.out / "helper-retirement.json", retirement)
    receipt_path = home / "verification.json"
    receipt = json.loads(receipt_path.read_text()) if receipt_path.is_file() else None
    print(json.dumps({"output": str(args.out), "exit_code": result.returncode, "verification": receipt,
                      "log": str(args.out / "rehearsal.log"), "system_package_registered": False,
                      "helper_retirement": retirement, "fixture_requires_new_sandbox_setup": True}, indent=2))
    return result.returncode or (0 if receipt and receipt.get("success") is True else 1)


if __name__ == "__main__":
    raise SystemExit(main())
