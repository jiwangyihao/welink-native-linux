#!/usr/bin/env python3
"""Private, explicitly hash-pinned ordinary WeLink candidate deployment.

This is not the signed public release installer. It never publishes, discovers
an alternate package, starts the app, grants media permission, or claims runtime
readiness. The existing packaged installer owns profile locking and activation.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

PACKAGE = "io.github.jiwangyihao.welink.native"
PACKAGE_ROOT = Path("/opt/apps") / PACKAGE / "files"
SHA = re.compile(r"[0-9a-f]{64}\Z")
MAX_TOOLS_BYTES = 32 * 1024 * 1024
MAX_TOOL_FILES = 1024


def require(value, message):
    if not value:
        raise RuntimeError(message)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def regular(path):
    path = Path(path)
    info = path.lstat()
    require(path.is_absolute() and path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode),
            "Input must be a canonical regular file: " + str(path))
    return path


def trusted_directory(path, uid):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, "Directory must be canonical: " + str(path))
    for current in (path, *path.parents):
        info = current.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, uid), "Untrusted directory owner: " + str(current))
        if info.st_mode & 0o022:
            require(current != path and info.st_uid == 0 and info.st_mode & stat.S_ISVTX,
                    "Writable directory ancestor is not protected: " + str(current))


def checked(path, expected):
    path = regular(path)
    require(SHA.fullmatch(expected), "An explicit SHA256 is required")
    require(digest(path) == expected, "Approved artifact SHA256 differs: " + str(path))
    return path


def save_new(path, value):
    path = Path(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def inspect_package(path, expected):
    path = checked(path, expected)
    text = subprocess.check_output(["dpkg-deb", "--field", str(path), "Package", "Version", "Architecture"], text=True)
    fields = dict(line.split(": ", 1) for line in text.splitlines())
    require(fields.get("Package") == PACKAGE and fields.get("Architecture") == "amd64",
            "Only the ordinary WeLink amd64 package is accepted")
    prefix = "opt/apps/" + PACKAGE + "/files/"
    bootstrap = {}
    seed_bytes = None
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(["dpkg-deb", "--fsys-tarfile", str(path)], stdout=subprocess.PIPE, stderr=errors)
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    name = member.name.removeprefix("./")
                    if not name.startswith(prefix):
                        continue
                    relative = name[len(prefix):]
                    if not relative or relative.startswith("payload/") or member.isdir():
                        continue
                    require(member.isfile() and member.size <= MAX_TOOLS_BYTES,
                            "Unexpected package bootstrap member: " + relative)
                    require(relative not in bootstrap, "Duplicate package bootstrap member")
                    stream = archive.extractfile(member)
                    if relative == "seed.json":
                        seed_bytes = stream.read()
                        bootstrap[relative] = hashlib.sha256(seed_bytes).hexdigest()
                    else:
                        bootstrap[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
            process.stdout.close()
            code = process.wait(timeout=120)
            errors.seek(0)
            require(code == 0, "Package archive extraction failed: " + errors.read(32768).decode(errors="replace"))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout and not process.stdout.closed:
                process.stdout.close()
    require(seed_bytes is not None and {"seed.py", "package_install.py", "sandbox_helper.py"} <= set(bootstrap),
            "Package bootstrap or seed is incomplete")
    recipe = json.loads(seed_bytes)
    version = recipe.get("version", "")
    require(re.fullmatch(r"r46\.(0|[1-9][0-9]*)", version) and
            recipe.get("build") == "welink-native-linux-ia32-" + version and
            fields["Version"] == version[1:] + "-1", "Package and ordinary image identities disagree")
    return {"schema": "tier0-candidate-package/v1", "package": fields["Package"], "version": fields["Version"],
            "architecture": fields["Architecture"], "build": recipe["build"], "sha256": expected,
            "seed_sha256": bootstrap["seed.json"], "bootstrap_sha256": bootstrap,
            "image_entries": len(recipe.get("files", {})), "source_commit": recipe.get("sourceCommit"),
            "installed": False, "app_launch_requested": False, "runtime_readiness": False}


def stage_tools(archive_path, expected, destination):
    archive_path = regular(archive_path)
    require(SHA.fullmatch(expected), "An explicit tools archive SHA256 is required")
    destination = Path(destination)
    require(destination.is_absolute() and destination.parent.resolve(strict=True) == destination.parent,
            "Tool destination requires an absolute canonical parent")
    trusted_directory(destination.parent, os.geteuid())
    destination.mkdir(mode=0o700)
    frozen = destination / "approved-tools.tar.gz"
    with archive_path.open("rb") as source, frozen.open("xb") as output:
        copied = 0
        while chunk := source.read(1024 * 1024):
            copied += len(chunk)
            require(copied <= MAX_TOOLS_BYTES, "Compressed tools archive exceeds its bound")
            output.write(chunk)
    frozen.chmod(0o600)
    require(digest(frozen) == expected, "Approved tools archive SHA256 differs")
    hashes = {}
    total = 0
    with tarfile.open(frozen, "r:gz") as archive:
        for member in archive:
            relative = PurePosixPath(member.name)
            require(member.isfile() and not relative.is_absolute() and ".." not in relative.parts and
                    str(relative) == member.name and "\\" not in member.name and
                    (member.name.startswith("NativeBuild/validation/") or
                     member.name in ("docs/BUILD.md", "Packaging/deploy_candidate.py")),
                    "Unexpected tools archive member: " + member.name)
            require(member.name not in hashes and len(hashes) < MAX_TOOL_FILES, "Duplicate or excessive tool members")
            total += member.size
            require(0 <= member.size <= MAX_TOOLS_BYTES and total <= MAX_TOOLS_BYTES, "Tools archive exceeds its bound")
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = archive.extractfile(member)
            with target.open("xb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
            target.chmod(0o700 if member.mode & 0o111 else 0o600)
            hashes[member.name] = digest(target)
    require("NativeBuild/validation/tier0_media/cli.py" in hashes and
            "NativeBuild/validation/run_tier0_meeting.py" in hashes, "Tools archive lacks its actual entrypoints")
    return {"path": str(destination), "archive_sha256": expected, "files": hashes,
            "source_only": True, "target_native_build_required": True, "runtime_readiness": False}


VERIFY_INSTALLED = r'''
import importlib.util, json, os, pathlib, sys, types
root=pathlib.Path(sys.argv[1]); expected_build=sys.argv[2]
sys.path.insert(0,str(root))
spec=importlib.util.spec_from_file_location("tier0_packaged_install",root/"package_install.py")
installer=importlib.util.module_from_spec(spec); spec.loader.exec_module(installer)
manifest,product=installer.package_identity(types.SimpleNamespace(product="welink",input_lock=None))
if manifest["build"]!=expected_build:raise RuntimeError("Installed package recipe changed")
home,install,profile,launcher,apm=installer.context(product)
if apm:raise RuntimeError("Ordinary candidate deployment cannot masquerade as APM")
current=installer.installed_image(launcher,install,product)
if current is None:raise RuntimeError("No actual installed user image")
image=current[0]
if current[1]!=int(manifest["version"].split(".")[1]):raise RuntimeError("User image differs from the approved build; no downgrade or substitution")
installer.seed.verify(image,manifest,False)
print(json.dumps({"build":expected_build,"image":str(image),"launcher":str(launcher),"profile":str(profile),"image_entries_verified":len(manifest["files"]),"full_image_verified":True,"app_launch_requested":False,"runtime_readiness":False}))
'''


def verify_installed(root, package):
    root = Path(root)
    require(root.is_absolute() and root.resolve(strict=True) == root, "Package root is not canonical")
    trusted_directory(root, 0)
    for relative, expected in package["bootstrap_sha256"].items():
        path = regular(root / relative)
        info = path.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022 and digest(path) == expected,
                "Installed package bootstrap differs or is writable: " + relative)
    value = subprocess.check_output([sys.executable, "-I", "-B", "-c", VERIFY_INSTALLED,
                                     str(root), package["build"]], text=True)
    return json.loads(value)


def deploy(args):
    require(platform.system() == "Linux" and platform.machine() == "x86_64", "Linux x86-64 is required")
    require(os.getuid() == os.geteuid() == args.expected_uid and args.expected_uid > 0,
            "Run as the explicitly expected desktop UID, not root")
    require(platform.node() == args.expected_host, "Wrong target host")
    require(not any(os.environ.get(key) for key in ("IS_ACE_ENV", "APM_PKG_NAME", "WELINK_NATIVE_APM_PACKAGE")),
            "This ordinary candidate deployment cannot run through an APM identity")
    home = Path.home().absolute()
    require(home.resolve() == home and home.stat().st_uid == os.getuid(), "HOME must be canonical and owned")
    trusted_directory(home, os.getuid())
    work = args.work
    require(work.is_absolute() and work.is_relative_to(home) and work != home and
            work.parent.resolve(strict=True) == work.parent, "New private work directory must be below this HOME")
    trusted_directory(work.parent, os.getuid())
    work.mkdir(mode=0o700)
    result = {"schema": "tier0-candidate-deployment/v1", "host": platform.node(), "uid": os.getuid(),
              "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "installed": False,
              "app_launch_requested": False, "runtime_readiness": False, "peer_acceptance": False}
    try:
        original = checked(args.package, args.package_sha256)
        staged = work / "candidate.deb"
        with original.open("rb") as source, staged.open("xb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
        staged.chmod(0o600)
        package = inspect_package(staged, args.package_sha256)
        result["package"] = package
        result["tools"] = stage_tools(args.tools_archive, args.tools_sha256, work / "tools")
        current = subprocess.run(["dpkg-query", "--show", "--showformat=${Status}\t${Version}", PACKAGE],
                                 capture_output=True, text=True)
        installed_version = None
        if current.returncode == 0 and current.stdout.startswith("install ok installed\t"):
            installed_version = current.stdout.split("\t", 1)[1]
            if subprocess.run(["dpkg", "--compare-versions", installed_version, "gt", package["version"]]).returncode == 0:
                raise RuntimeError("A newer system package exists; refusing downgrade")
        if installed_version != package["version"]:
            require(args.install_package, "Exact candidate is not installed; --install-package is required")
            with (work / "package-manager.log").open("xb") as log:
                subprocess.run(["sudo", "-n", "apt-get", "--no-remove", "--no-install-recommends", "-y", "install", str(staged)],
                               stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=True)
            result["package_manager_invoked"] = True
        else:
            result["package_manager_invoked"] = False
        trusted_directory(PACKAGE_ROOT, 0)
        for relative, expected in package["bootstrap_sha256"].items():
            path = regular(PACKAGE_ROOT / relative)
            require(path.stat().st_uid == 0 and not path.stat().st_mode & 0o022 and digest(path) == expected,
                    "System package bootstrap does not match the approved candidate: " + relative)
        command = [sys.executable, "-I", "-B", str(PACKAGE_ROOT / "package_install.py"),
                   "--product", "welink", "--no-launch", "--no-gui"]
        if args.accept_vendor_terms:
            command.append("--accept-vendor-terms")
        for key in ("vendor_installer", "hrtc_bundle", "background_archive", "background_license", "cache"):
            value = getattr(args, key)
            if value is not None:
                command += ["--" + key.replace("_", "-"), str(value)]
        environment = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME") if key in os.environ}
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        if args.profile:
            require(args.profile.is_absolute() and args.profile.is_relative_to(home) and args.profile.resolve() == args.profile,
                    "Explicit profile must be canonical and beneath HOME")
            environment["WELINK_NATIVE_PROFILE_DIR"] = str(args.profile)
        with (work / "user-install.log").open("xb") as log:
            subprocess.run(command, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=True)
        previous_profile = os.environ.get("WELINK_NATIVE_PROFILE_DIR")
        try:
            if args.profile:
                os.environ["WELINK_NATIVE_PROFILE_DIR"] = str(args.profile)
            else:
                os.environ.pop("WELINK_NATIVE_PROFILE_DIR", None)
            result["user_installation"] = verify_installed(PACKAGE_ROOT, package)
        finally:
            if previous_profile is None:
                os.environ.pop("WELINK_NATIVE_PROFILE_DIR", None)
            else:
                os.environ["WELINK_NATIVE_PROFILE_DIR"] = previous_profile
        require(Path("/proc/sys/kernel/random/boot_id").read_text().strip() == result["boot_id"], "Boot identity changed")
        result["installed"] = True
        result["next_step"] = "Build native media helpers for this target, prepare fresh isolated proofs, then create an approved cold run; do not launch the ordinary desktop entry for this acceptance session"
    except BaseException as error:
        result["error"] = str(error)
        raise
    finally:
        save_new(work / "deployment.json", result)
        print(json.dumps({"receipt": str(work / "deployment.json"), **result}, ensure_ascii=False, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--package", type=Path, required=True)
    inspect.add_argument("--package-sha256", required=True)
    verify = commands.add_parser("verify-installed")
    verify.add_argument("--package", type=Path, required=True)
    verify.add_argument("--package-sha256", required=True)
    verify.add_argument("--package-root", type=Path, default=PACKAGE_ROOT)
    apply = commands.add_parser("deploy")
    apply.add_argument("--package", type=Path, required=True)
    apply.add_argument("--package-sha256", required=True)
    apply.add_argument("--tools-archive", type=Path, required=True)
    apply.add_argument("--tools-sha256", required=True)
    apply.add_argument("--work", type=Path, required=True)
    apply.add_argument("--expected-host", required=True)
    apply.add_argument("--expected-uid", type=int, required=True)
    apply.add_argument("--install-package", action="store_true")
    apply.add_argument("--accept-vendor-terms", action="store_true")
    apply.add_argument("--profile", type=Path)
    for name in ("vendor-installer", "hrtc-bundle", "background-archive", "background-license", "cache"):
        apply.add_argument("--" + name, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "inspect":
        print(json.dumps(inspect_package(args.package, args.package_sha256), sort_keys=True, indent=2))
    elif args.command == "verify-installed":
        print(json.dumps(verify_installed(args.package_root, inspect_package(args.package, args.package_sha256)), sort_keys=True, indent=2))
    else:
        deploy(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(json.dumps({"event": "deployment_refused", "error": str(error), "app_launch_requested": False,
                          "runtime_readiness": False, "peer_acceptance": False}), file=sys.stderr)
        raise SystemExit(1)
