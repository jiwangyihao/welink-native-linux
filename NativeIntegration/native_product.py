"""Product identities shared by build, installation and signed update tools."""
import errno
import json
import os
from pathlib import Path
import re
import stat
import tempfile

PRODUCTS = json.loads(Path(__file__).with_name("native_products.json").read_text(encoding="utf-8"))


def parse_version(version):
    if not isinstance(version, str):
        return None
    match = re.fullmatch(r"r(45|46)\.(0|[1-9][0-9]*)", version)
    if not match:
        return None
    revision = int(match[2])
    if revision > 9007199254740991:
        return None
    product = next(value for value in PRODUCTS.values() if value["versionMajor"] == int(match[1]))
    return {"product": product, "version": version, "revision": revision}


def parse_build(build):
    if not isinstance(build, str):
        return None
    for product in PRODUCTS.values():
        prefix = product["buildPrefix"] + "-"
        if build.startswith(prefix):
            parsed = parse_version(build[len(prefix):])
            return parsed if parsed and parsed["product"] is product else None
    return None


def for_vendor(value):
    for product in PRODUCTS.values():
        if isinstance(value, dict) and value.get("productName") == product["vendorProduct"] and value.get("version") == product["vendorVersion"]:
            return product
    raise ValueError("Unsupported upstream product/version")


def parse_metadata(metadata, vendor_package):
    parsed = parse_build(metadata.get('build')) if isinstance(metadata, dict) else None
    if (not parsed or metadata.get('platform') != 'linux' or metadata.get('arch') != 'ia32' or
            for_vendor(vendor_package) != parsed['product']):
        raise ValueError('Native build platform/product does not match its pinned upstream package')
    product = parsed['product']
    upstream = metadata.get('upstream')
    if (((product['id'] != 'hit' or 'product' in metadata) and metadata.get('product') != product['id']) or
            ((product['id'] != 'hit' or 'upstream' in metadata) and (not isinstance(upstream, dict) or
             upstream.get('product') != product['vendorProduct'] or upstream.get('version') != product['vendorVersion']))):
        raise ValueError('Native build product/upstream metadata is missing or inconsistent')
    return parsed


def assert_profile_product(profile, product, apm_package=None, *, home=None, claim=False):
    """Bind a canonical native profile to one product/package before any writes."""
    profile = Path(profile)
    home = Path(home).resolve() if home is not None else Path.home().resolve()
    if product not in PRODUCTS.values() or apm_package not in (None, product['packageName'] + '.apm'):
        raise ValueError('Native profile product/package identity is invalid')
    if not profile.is_absolute() or profile.resolve() != profile:
        raise ValueError('Native profile must be canonical and absolute')
    if profile.exists() and (not profile.is_dir() or profile.stat().st_uid != os.getuid()):
        raise ValueError('Native profile must be a user-owned directory')
    config = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
    if not config.is_absolute():
        raise ValueError('XDG_CONFIG_HOME must be absolute')
    for value in PRODUCTS.values():
        for apm in (False, True):
            state = value['stateName'] + ('-apm' if apm else '')
            package = value['packageName'] + ('.apm' if apm else '')
            for reserved, allowed in ((home / '.local/share' / state, state == product['stateName'] + ('-apm' if apm_package else '')),
                                      (config / package, package == (apm_package or product['packageName']))):
                if not allowed and profile.is_relative_to(reserved.resolve()):
                    raise ValueError('Cannot share another native product or package profile')
    marker = profile / '.native-product.json'
    expected = {'format': 1, 'product': product['id'], 'apmPackage': apm_package}
    try:
        descriptor = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if profile.exists() and any(profile.iterdir()):
            # Another claimant may have published after our missing-file read.
            # Validate its complete marker rather than classifying its new data
            # as an unmarked foreign profile.
            if marker.exists() or marker.is_symlink():
                return assert_profile_product(profile, product, apm_package, home=home, claim=claim)
            legacy = False
            if product['id'] == 'hit':
                managed = ((home / '.local/share' / (product['stateName'] + ('-apm' if apm_package else '')) / 'profile').resolve(),
                           (config / (apm_package or product['packageName'])).resolve())
                legacy = profile in managed
                if not legacy:
                    try:
                        old = os.open(profile / '.welink-native-profile', os.O_RDONLY | os.O_NOFOLLOW)
                    except FileNotFoundError:
                        pass
                    else:
                        with os.fdopen(old, 'rb') as stream:
                            info = os.fstat(stream.fileno())
                            legacy = (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
                                      info.st_size == len(b'welink-native-profile-v1\n') and stream.read(128) == b'welink-native-profile-v1\n')
            if not legacy:
                raise ValueError('Cannot adopt an unmarked existing profile without matching native ownership evidence')
        if not claim:
            return
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Keep incomplete claims outside the profile. A crash before publication
        # must leave an empty profile eligible for a subsequent first launch.
        descriptor, name = tempfile.mkstemp(prefix='.native-product-', dir=profile.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump(expected, stream, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            assert_profile_product(profile, product, apm_package, home=home)
            try:
                os.link(temporary, marker)
            except OSError as error:
                if error.errno == errno.EXDEV:
                    raise ValueError('Profile ownership cannot be published across filesystem mounts; use a private subdirectory of the mount as the native profile') from error
                if error.errno != errno.EEXIST:
                    raise
        finally:
            temporary.unlink()
        directory = os.open(profile, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return assert_profile_product(profile, product, apm_package, home=home)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 4096:
            raise ValueError('Invalid native profile product marker')
        value = json.loads(stream.read(4097))
        if not isinstance(value, dict) or type(value.get('format')) is not int or value != expected:
            raise ValueError('Native profile belongs to another product or package')
