'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { spawnSync } = require('child_process');
const os = require('os');
const { products } = require('./native_product');

function productEnvironment(product) {
  if (!product || products[product.id] !== product) throw new Error('Unknown native profile product');
  const apmPackage = process.env.WELINK_NATIVE_APM_PACKAGE || null;
  if (apmPackage ? apmPackage !== product.packageName + '.apm' || process.env.IS_ACE_ENV !== '1' || process.env.APM_PKG_NAME !== apmPackage :
    process.env.IS_ACE_ENV === '1' || process.env.APM_PKG_NAME)
    throw new Error('Native product does not match the active package environment');
  return apmPackage;
}

function assertProfileProduct({ profile, product, apmPackage = productEnvironment(product), claim = false }) {
  if (!product || products[product.id] !== product || apmPackage !== null && apmPackage !== product.packageName + '.apm')
    throw new Error('Native profile product/package identity is invalid');
  if (!path.isAbsolute(profile) || canonicalProfile(profile) !== profile)
    throw new Error('Native profile must be canonical and absolute');
  if (fs.existsSync(profile) && (!fs.statSync(profile).isDirectory() || fs.statSync(profile).uid !== process.getuid()))
    throw new Error('Native profile must be a user-owned directory');
  const home = fs.realpathSync(os.homedir());
  const expectedState = product.stateName + (apmPackage ? '-apm' : '');
  const expectedPackage = apmPackage || product.packageName;
  const configHome = process.env.XDG_CONFIG_HOME || path.join(home, '.config');
  if (!path.isAbsolute(configHome)) throw new Error('XDG_CONFIG_HOME must be absolute');
  for (const value of Object.values(products)) {
    for (const apm of [false, true]) {
      const state = value.stateName + (apm ? '-apm' : '');
      const packageName = value.packageName + (apm ? '.apm' : '');
      for (const [reserved, allowed] of [[path.join(home, '.local/share', state), state === expectedState],
        [path.join(configHome, packageName), packageName === expectedPackage]]) {
        const canonical = canonicalProfile(reserved);
        if (!allowed && (profile === canonical || profile.startsWith(canonical + path.sep)))
          throw new Error('Cannot share another native product or package profile');
      }
    }
  }
  const filename = path.join(profile, '.native-product.json');
  const expected = { format: 1, product: product.id, apmPackage };
  let fd;
  try { fd = fs.openSync(filename, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW); }
  catch (error) {
    if (error.code !== 'ENOENT') throw error;
    if (fs.existsSync(profile) && fs.readdirSync(profile).length) {
      // A complete concurrent claim may have appeared after open returned ENOENT.
      if (fs.existsSync(filename)) return assertProfileProduct({ profile, product, apmPackage, claim });
      let legacy = false;
      if (product.id === 'hit') {
        legacy = [path.join(home, '.local/share', expectedState, 'profile'), path.join(configHome, expectedPackage)]
          .some(directory => canonicalProfile(directory) === profile);
        if (!legacy) {
          let old;
          try { old = fs.openSync(path.join(profile, '.welink-native-profile'), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW); }
          catch (error) { if (error.code !== 'ENOENT') throw error; }
          if (old !== undefined) {
            try {
              const info = fs.fstatSync(old);
              legacy = info.isFile() && info.uid === process.getuid() && info.size === Buffer.byteLength('welink-native-profile-v1\n') &&
                fs.readFileSync(old, 'utf8') === 'welink-native-profile-v1\n';
            } finally { fs.closeSync(old); }
          }
        }
      }
      if (!legacy) throw new Error('Cannot adopt an unmarked existing profile without matching native ownership evidence');
    }
    if (!claim) return;
    fs.mkdirSync(profile, { recursive: true, mode: 0o700 });
    // Stage beside the profile: incomplete/crashed claims must not make an
    // otherwise empty ordinary profile look like foreign application data.
    const temporary = path.join(path.dirname(profile), '.native-product-' + crypto.randomBytes(16).toString('hex'));
    const marker = fs.openSync(temporary, 'wx', 0o600);
    try {
      fs.writeFileSync(marker, JSON.stringify(expected) + '\n');
      fs.fsyncSync(marker);
      assertProfileProduct({ profile, product, apmPackage });
      try { fs.linkSync(temporary, filename); }
      catch (error) {
        if (error.code === 'EXDEV')
          error.message = 'Profile ownership cannot be published across filesystem mounts; use a private subdirectory of the mount as the native profile';
        if (error.code !== 'EEXIST') throw error;
      }
    } finally { fs.closeSync(marker); fs.unlinkSync(temporary); }
    const directory = fs.openSync(profile, fs.constants.O_RDONLY | fs.constants.O_DIRECTORY);
    try { fs.fsyncSync(directory); } finally { fs.closeSync(directory); }
    return assertProfileProduct({ profile, product, apmPackage });
  }
  try {
    const info = fs.fstatSync(fd);
    if (!info.isFile() || info.uid !== process.getuid() || (info.mode & 0o077) || info.size > 4096)
      throw new Error('Invalid native profile product marker');
    const marker = JSON.parse(fs.readFileSync(fd, 'utf8'));
    if (!marker || Object.keys(marker).length !== 3 || marker.format !== 1 || marker.product !== expected.product || marker.apmPackage !== expected.apmPackage)
      throw new Error('Native profile belongs to another product or package');
  } finally { fs.closeSync(fd); }
}

function canonicalProfile(directory) {
  if (!path.isAbsolute(directory)) throw new Error('The native profile must be absolute');
  const suffix = [];
  let existing = path.resolve(directory);
  while (!fs.existsSync(existing)) {
    suffix.unshift(path.basename(existing));
    const parent = path.dirname(existing);
    if (parent === existing) throw new Error('The native profile has no existing filesystem ancestor');
    existing = parent;
  }
  return path.join(fs.realpathSync(existing), ...suffix);
}

function acquireProfileGate({ profile, product }) {
  const profileRoot = canonicalProfile(profile);
  const apmPackage = productEnvironment(product);
  const directory = path.join(path.dirname(profileRoot), '.welink-native-profile-gates');
  fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
  const state = fs.lstatSync(directory);
  if (!state.isDirectory() || state.uid !== process.getuid() || (state.mode & 0o077) || fs.realpathSync(directory) !== directory)
    throw new Error('The native profile gate directory must be private, canonical and user-owned');
  const filename = path.join(directory, crypto.createHash('sha256').update(profileRoot).digest('hex') + '.lock');
  const fd = fs.openSync(filename, fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_NOFOLLOW, 0o600);
  try {
    const info = fs.fstatSync(fd);
    if (!info.isFile() || info.uid !== process.getuid() || info.nlink !== 1 || (info.mode & 0o077))
      throw new Error('The native profile gate is not a private owned regular file');
    // flock(1) acquires SH on the inherited open-file description. Its exit
    // does not unlock the descriptor retained by this Electron main process.
    // Do not trust an inherited environment boolean or close this FD during
    // prepareExit/dispose: it protects the profile until actual process exit.
    const result = spawnSync('/usr/bin/flock', ['--shared', '3'], {
      stdio: ['ignore', 'ignore', 'pipe', fd], timeout: 180000,
      env: { PATH: '/usr/bin:/bin', LANG: 'C' }
    });
    if (result.error || result.status !== 0) throw new Error('Could not acquire the native profile startup gate: ' +
      (result.error ? result.error.message : String(result.stderr || '').trim()));
    const current = fs.lstatSync(filename);
    if (!current.isFile() || current.dev !== info.dev || current.ino !== info.ino || current.nlink !== 1)
      throw new Error('The native profile gate changed while startup was waiting');
    assertProfileProduct({ profile: profileRoot, product, apmPackage, claim: true });
    return { profileRoot, fd };
  } catch (error) {
    fs.closeSync(fd);
    throw error;
  }
}
module.exports = { acquireProfileGate, assertProfileProduct, productEnvironment };
