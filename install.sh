#!/bin/bash
# Fresh package installation is separate from the native baseline-delta updater.
set -euo pipefail

usage() {
    cat <<'USAGE'
Usage: bash install.sh [--product hit|welink] [--apm] [--version r45.N|r46.N] [--verify-only]
       bash install.sh --help

Install the signed Linux amd64 package from jiwangyihao/welink-native-linux.
The default remains the HIT DEB at r45.18. --product welink selects the ordinary
signed WeLink channel; --apm selects that product's isolated APM package.
Explicit canonical r45.N/r46.N versions select their product unless --product
was supplied, in which case the product must match. No leading zeroes in N.

  --apm           Use sudo apm install instead of sudo apt-get install.
  --product ID    Select hit or welink; ordinary defaults to its signed channel.
  --version TAG   Select an explicit release, for example r45.18.
  --verify-only   Download and authenticate the selected package, print its
                  SHA256 and size, then remove downloads without installing.
  --help          Show this help.

Requirements: Linux, Debian amd64, Bash, curl, python3, and OpenSSL 3 or newer
with Ed25519 pkeyutl -rawin support. Installation also requires sudo and the
selected package manager. Nothing is installed to satisfy prerequisites.
Run installation as your desktop user, never with sudo/root; only the package
manager is elevated. Root may use --help or --verify-only, not installation.
Downloads use a private directory under trusted /tmp; TMPDIR is ignored.
APM installation stages the verified package privately beneath /home and cleans it up.
No application is launched and no user profile is downloaded or changed here.
USAGE
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

version=r45.18
version_set=0
product=hit
product_set=0
kind=deb
verify_only=0
while (( $# )); do
    case "$1" in
        --help) usage; exit 0 ;;
        --apm) kind=apm; shift ;;
        --verify-only) verify_only=1; shift ;;
        --product)
            if (( $# < 2 || product_set )); then fail '--product requires one value and may appear only once.'; fi
            [[ $2 == hit || $2 == welink ]] || fail 'Product must be hit or welink.'
            product=$2
            product_set=1
            shift 2
            ;;
        --version)
            if (( $# < 2 || version_set )); then
                printf 'Error: --version requires one value and may appear only once.\n' >&2
                exit 2
            fi
            version=$2
            version_set=1
            shift 2
            ;;
        *) printf 'Error: Unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done
if (( version_set )); then
    [[ $version =~ ^r(45|46)\.(0|[1-9][0-9]{0,15})$ ]] || fail 'Version must be a canonical r45.N or r46.N release.'
    selected=hit
    [[ ${BASH_REMATCH[1]} == 45 ]] || selected=welink
    (( ! product_set )) || [[ $product == "$selected" ]] || fail 'Release belongs to a different product.'
    product=$selected
    revision=${version#*.}
    (( 10#$revision <= 9007199254740991 )) || fail 'Release revision exceeds the supported exact-integer range.'
elif [[ $product == welink ]]; then
    version=
fi
if (( EUID == 0 && ! verify_only )); then
    fail 'Run as your desktop user without sudo. Only --verify-only is allowed as root.'
fi

require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
        printf 'Error: Required command not found: %s. Nothing was installed.\n' "$1" >&2
        exit 127
    fi
}
for program in curl python3 openssl dpkg dpkg-deb dpkg-query uname mktemp rm mv cat; do
    require_command "$program"
done
system=$(uname -s)
[[ $system == Linux ]] || fail 'Only Linux systems are supported.'
architecture=$(dpkg --print-architecture)
[[ $architecture == amd64 ]] || fail 'Only Debian amd64 systems are supported.'
manager=apt-get
if [[ $kind == apm ]]; then manager=apm; fi
if (( ! verify_only )); then
    require_command sudo
    require_command "$manager"
fi

umask 077
work_dir=''
apm_dir=''
cleanup() {
    local status=$? directory
    trap - EXIT
    for directory in "$apm_dir" "$work_dir"; do
        if [[ -n $directory ]] && ! rm -rf -- "$directory"; then
            printf 'Error: Could not remove temporary directory: %s\n' "$directory" >&2
            if (( status == 0 )); then status=1; fi
        fi
    done
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
# The package manager later reopens the verified file by pathname. A private
# child alone is insufficient if another user can rename entries in its parent.
# Ignore TMPDIR and require a root-owned, non-symlink system temporary directory.
python3 -I - <<'PY'
import os
import stat
import sys

for directory in ("/", "/tmp"):
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
        sys.exit("Error: Temporary storage requires a root-owned, non-symlink directory: " + directory)
    if info.st_mode & 0o022 and (directory == "/" or not info.st_mode & stat.S_ISVTX):
        sys.exit("Error: Unsafe writable parent of temporary storage: " + directory)
PY
work_dir=$(mktemp -d -- /tmp/welink-native-install.XXXXXXXXXX)

download() {
    printf 'Downloading %s for %s...\n' "$1" "$product"
    # Validate every redirect before requesting it; only the exact repository
    # entry point and GitHub's release asset CDN hosts are allowed.
    python3 -I - "$base_url/$1" "$2" "$3" <<'DOWNLOAD'
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urljoin, urlsplit

initial, destination, maximum = sys.argv[1:]
url = initial
headers = Path(destination + '.headers')
for attempt in range(6):
    parsed = urlsplit(url)
    channel_redirect = (initial.startswith('https://github.com/jiwangyihao/welink-native-linux/releases/download/welink-native-channel/') and
        re.fullmatch(r'/jiwangyihao/welink-native-linux/releases/download/r46\.(0|[1-9][0-9]*)/native-update\.(json|sig)', parsed.path) and
        parsed.path.rsplit('/', 1)[-1] == initial.rsplit('/', 1)[-1] and not parsed.query)
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port or parsed.fragment or
            parsed.hostname not in ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com') or
            parsed.hostname == 'github.com' and url != initial and not channel_redirect):
        sys.exit('Error: Release redirected outside the exact product/repository HTTPS boundary.')
    subprocess.run(['curl', '--disable', '--fail', '--silent', '--show-error', '--proto', '=https',
                    '--tlsv1.2', '--max-filesize', maximum, '--dump-header', str(headers),
                    '--output', destination, url], check=True)
    blocks = re.split(rb'\r?\n\r?\n', headers.read_bytes())
    response = next((block for block in reversed(blocks) if block.startswith(b'HTTP/')), b'')
    lines = response.decode('iso-8859-1').splitlines()
    status = int(lines[0].split()[1]) if lines else 0
    if status == 200:
        if not 0 < Path(destination).stat().st_size <= int(maximum):
            sys.exit('Error: Release download size is outside the allowed range.')
        headers.unlink()
        break
    locations = [line.partition(':')[2].strip() for line in lines[1:] if line.lower().startswith('location:')]
    if status not in (301, 302, 303, 307, 308) or len(locations) != 1 or attempt == 5:
        sys.exit('Error: Invalid release HTTP response or redirect chain.')
    url = urljoin(url, locations[0])
else:
    sys.exit('Error: Too many release redirects.')
DOWNLOAD
}
cat > "$work_dir/trusted-public-key.pem" <<'PUBLIC_KEY'
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA9h/lwDPg2F8O9Us+A5JwlKw3d4eOUo5XmghfNRZpc70=
-----END PUBLIC KEY-----
PUBLIC_KEY

# Decode only the signature here. No descriptor is consumed before verification.
verify_manifest() {
local prefix=$1 maximum=${2:-65536}
python3 -I - "$prefix.json" "$prefix.sig" "$maximum" > "$prefix.sig.bin" <<'PY'
import base64
import pathlib
import re
import sys

manifest, signature = map(pathlib.Path, sys.argv[1:3])
if not 0 < manifest.stat().st_size <= int(sys.argv[3]):
    sys.exit("Error: Signed manifest size is outside the allowed range.")
if signature.stat().st_size != 89:
    sys.exit("Error: Invalid Ed25519 signature length.")
encoded = signature.read_bytes()
if re.fullmatch(rb"[A-Za-z0-9+/]{86}==\n", encoded) is None:
    sys.exit("Error: Invalid Ed25519 signature encoding.")
signature_bytes = base64.b64decode(encoded[:-1], validate=True)
if len(signature_bytes) != 64 or base64.b64encode(signature_bytes) + b"\n" != encoded:
    sys.exit("Error: Noncanonical Ed25519 signature encoding.")
sys.stdout.buffer.write(signature_bytes)
PY
if openssl pkeyutl -verify -pubin -inkey "$work_dir/trusted-public-key.pem" \
    -rawin -in "$prefix.json" \
    -sigfile "$prefix.sig.bin" >/dev/null; then
    :
else
    status=$?
    printf 'Error: Publisher signature verification failed; nothing was installed. OpenSSL with Ed25519/-rawin support (3 or newer) is required.\n' >&2
    exit "$status"
fi
}

channel_commit=
if [[ -z $version ]]; then
    base_url=https://github.com/jiwangyihao/welink-native-linux/releases/download/welink-native-channel
    download native-update.json "$work_dir/channel.json" 262144
    download native-update.sig "$work_dir/channel.sig" 89
    verify_manifest "$work_dir/channel" 262144
    python3 -I - "$work_dir/channel.json" > "$work_dir/channel-identity" <<'PY'
import json, pathlib, re, sys
def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value: raise ValueError('Duplicate channel field')
        value[key] = item
    return value
value = json.loads(pathlib.Path(sys.argv[1]).read_bytes(), object_pairs_hook=unique,
                   parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid JSON constant')))
version = value.get('version', '')
match = re.fullmatch(r'r46\.(0|[1-9][0-9]*)', version)
if (type(value.get('format')) is not int or value['format'] != 1 or not match or
        int(match[1]) > 9007199254740991 or value.get('build') != 'welink-native-linux-ia32-' + version or
        not re.fullmatch(r'[a-f0-9]{40}', value.get('sourceCommit', ''))):
    sys.exit('Error: Signed channel does not identify a canonical ordinary WeLink release.')
print(version)
print(value['sourceCommit'])
PY
    mapfile -t channel < "$work_dir/channel-identity"
    version=${channel[0]}
    channel_commit=${channel[1]}
fi
base_url="https://github.com/jiwangyihao/welink-native-linux/releases/download/$version"
download native-packages.json "$work_dir/native-packages.json" 65536
download native-packages.sig "$work_dir/native-packages.sig" 89
verify_manifest "$work_dir/native-packages"

python3 -I - "$work_dir/native-packages.json" "$version" "$kind" "$product" "$channel_commit" \
    > "$work_dir/selected-package" <<'PY'
import json
import pathlib
import re
import sys


def fail(message):
    sys.exit("Error: " + message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError("Non-JSON numeric constant")


filename, version, selected_kind, product, channel_commit = sys.argv[1:]
try:
    manifest = json.loads(pathlib.Path(filename).read_bytes().decode("utf-8"),
                          object_pairs_hook=unique_object, parse_constant=reject_constant)
except (UnicodeError, ValueError):
    fail("The signed package manifest is not unambiguous UTF-8 JSON.")
if type(manifest) is not dict or set(manifest) != {"format", "version", "sourceCommit", "packages"}:
    fail("Unexpected signed package manifest fields.")
if type(manifest["format"]) is not int or manifest["format"] != 1 or manifest["version"] != version:
    fail("The signed package manifest format or release does not match.")
if type(manifest["sourceCommit"]) is not str or re.fullmatch(r"[a-f0-9]{40}", manifest["sourceCommit"]) is None:
    fail("Invalid signed source commit.")
if channel_commit and manifest['sourceCommit'] != channel_commit:
    fail("Versioned package and signed product channel source identities differ.")
if type(manifest["packages"]) is not list or len(manifest["packages"]) != 2:
    fail("The signed manifest must contain exactly one DEB and one APM package.")
debian_version = version[1:] + "-1"
package_name = 'cn.edu.hit.welink.native' if product == 'hit' else 'io.github.jiwangyihao.welink.native'
expected_assets = {
    "deb": package_name + "_" + debian_version + "_amd64.deb",
    "apm": package_name + ".apm_" + debian_version + "-apm_amd64.deb",
}
packages = {}
for item in manifest["packages"]:
    if type(item) is not dict or set(item) != {"kind", "architecture", "asset", "size", "sha256"}:
        fail("Unexpected signed package descriptor fields.")
    kind = item["kind"]
    if type(kind) is not str or kind not in expected_assets or kind in packages:
        fail("Invalid or duplicate signed package kind.")
    if item["architecture"] != "amd64" or item["asset"] != expected_assets[kind]:
        fail("Signed package architecture or canonical asset name does not match.")
    if type(item["size"]) is not int or not 0 < item["size"] <= 9007199254740991:
        fail("Invalid signed package size.")
    if type(item["sha256"]) is not str or re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) is None:
        fail("Invalid signed package SHA256.")
    packages[kind] = item
for field in ("asset", "size", "sha256"):
    print(packages[selected_kind][field])
PY
mapfile -t descriptor < "$work_dir/selected-package"
asset=${descriptor[0]}
size=${descriptor[1]}
sha256=${descriptor[2]}
package_path="$work_dir/$asset"
download "$asset" "$package_path" "$size"
python3 -I - "$package_path" "$size" "$sha256" <<'PY'
import hashlib
import pathlib
import sys

filename, expected_size, expected_hash = sys.argv[1:]
package = pathlib.Path(filename)
if package.stat().st_size != int(expected_size):
    sys.exit("Error: Downloaded package size does not match the signed manifest; nothing was installed.")
hash_value = hashlib.sha256()
with package.open("rb") as stream:
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        hash_value.update(block)
if hash_value.hexdigest() != expected_hash:
    sys.exit("Error: Downloaded package SHA256 does not match the signed manifest; nothing was installed.")
PY
python3 -I - "$package_path" "$product" "$version" "$kind" "$work_dir/native-packages.json" <<'PY'
import hashlib, json, pathlib, subprocess, sys, tarfile
filename, product, version, kind, manifest_path = sys.argv[1:]
package = 'cn.edu.hit.welink.native' if product == 'hit' else 'io.github.jiwangyihao.welink.native'
prefix = 'hit-native-linux-ia32-' if product == 'hit' else 'welink-native-linux-ia32-'
lock_name = 'image-inputs.lock.json' if product == 'hit' else 'image-inputs.welink.lock.json'
name = package + ('.apm' if kind == 'apm' else '')
debian_version = version[1:] + '-1' + ('-apm' if kind == 'apm' else '')
metadata = subprocess.check_output(['dpkg-deb', '--show', '--showformat=${Package}\n${Version}\n${Architecture}\n', filename], text=True)
if metadata != name + '\n' + debian_version + '\namd64\n':
    sys.exit('Error: Authenticated package control identity does not match the selected product/release.')
root = ('var/lib/apm/' + name + '/files/core/' if kind == 'apm' else '') + 'opt/apps/' + package + '/files/'
names = {root + 'seed.json', root + 'payload/resources/app/native/build.json', root + 'tools/' + lock_name}
found = {}
with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', filename], stdout=subprocess.PIPE) as process:
    with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
        for item in archive:
            path = item.name.removeprefix('./')
            if path in names:
                if path in found or not item.isfile() or not 0 < item.size <= 16 * 1024 * 1024:
                    sys.exit('Error: Invalid package recipe identity record.')
                found[path] = archive.extractfile(item).read()
    process.stdout.close()
    if process.wait() != 0:
        sys.exit('Error: Cannot inspect authenticated package recipe.')
if set(found) != names:
    sys.exit('Error: Missing authenticated package recipe identity.')
seed = json.loads(found[root + 'seed.json'])
build_bytes = found[root + 'payload/resources/app/native/build.json']
build = json.loads(build_bytes)
manifest = json.loads(pathlib.Path(manifest_path).read_bytes())
if (seed.get('format') != 1 or seed.get('version') != version or seed.get('product', product) != product or
        seed.get('build') != prefix + version or build.get('build') != prefix + version or
        seed.get('sourceCommit') != manifest['sourceCommit']):
    sys.exit('Error: Authenticated recipe does not match the selected product/release/source.')
record = seed['files']['resources/app/native/build.json']
if record.get('source') != 'payload' or record.get('size') != len(build_bytes) or record.get('sha256') != hashlib.sha256(build_bytes).hexdigest():
    sys.exit('Error: Authenticated build bytes do not match the recipe.')
vendor = json.loads(found[root + 'tools/' + lock_name])['vendor']
expected = ('HIT APP', '7.47.6') if product == 'hit' else ('WeLink', '7.59.1')
if (vendor.get('product'), vendor.get('packageVersion')) != expected:
    sys.exit('Error: Authenticated recipe acquisition lock belongs to another upstream product.')
if (build.get('platform') != 'linux' or build.get('arch') != 'ia32' or
        (product != 'hit' or 'product' in build) and build.get('product') != product):
    sys.exit('Error: Authenticated native platform/product metadata is inconsistent.')
if product != 'hit' or 'upstream' in build:
    upstream = build.get('upstream')
    if not isinstance(upstream, dict) or (upstream.get('product'), upstream.get('version')) != expected:
        sys.exit('Error: Authenticated native upstream metadata is inconsistent.')
PY
printf 'Authenticated %s (%s bytes, SHA256 %s).\n' "$asset" "$size" "$sha256"
if (( verify_only )); then
    printf 'Verification complete; no package manager was invoked. Temporary downloads will be removed.\n'
    exit 0
fi
if [[ $kind == apm ]]; then
    # APM mounts /home, not the host's /tmp. Keep all verification in trusted
    # /tmp, then move only the authenticated package to a protected visible path.
    apm_dir=$(python3 -I - <<'PY'
import os
from pathlib import Path
import stat
import sys
import tempfile

home = Path(os.environ.get("HOME", ""))
uid = os.getuid()
if not home.is_absolute() or not home.is_relative_to("/home") or home.resolve() != home:
    sys.exit("Error: APM installation requires a canonical HOME beneath /home.")
if home.stat().st_uid != uid:
    sys.exit("Error: APM staging HOME must belong to the installing user.")
for directory in (home, *home.parents):
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid):
        sys.exit("Error: Unsafe APM staging parent: " + str(directory))
    if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
        sys.exit("Error: Writable APM staging parent: " + str(directory))
print(tempfile.mkdtemp(prefix=".welink-native-install.", dir=home))
PY
    )
    mv -- "$package_path" "$apm_dir/$asset"
    package_path="$apm_dir/$asset"
fi
package_name=cn.edu.hit.welink.native
[[ $product == hit ]] || package_name=io.github.jiwangyihao.welink.native
package_version=${version#r}-1
if [[ $kind == apm ]]; then package_name+=.apm; package_version+=-apm; fi
# The package's control, seed and acquisition identities were checked above,
# before --verify-only can succeed or a package manager can receive any bytes.
installed_version=$(dpkg-query -W -f='${Version}' "$package_name" 2>/dev/null) || installed_version=
if [[ -n $installed_version ]] && ! dpkg --compare-versions "$package_version" ge "$installed_version"; then
    fail 'Refusing to downgrade the installed product.'
fi
printf 'Installing the authenticated package with sudo %s install...\n' "$manager"
sudo -- "$manager" install "$package_path"
printf 'Package manager completed successfully. Launch WeLink from your desktop as your normal user.\n'
