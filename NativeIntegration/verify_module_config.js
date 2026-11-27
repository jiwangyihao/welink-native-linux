#!/usr/bin/env node
'use strict';

// Parent-run only: node NativeIntegration/verify_module_config.js --image FINAL_IMAGE
// Runs the image's genuine ia32 Electron/FFI/checker without launching the vendor
// app. All negative mutations happen in a private copy, never the sealed image.
const assert = require('assert').strict;
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const { execFileSync, spawnSync } = require('child_process');

const API = 'welink_security_addon_legal_read_configjson_list';
const CONFIG = 'pedestal/config.json';
const MAX_BYTES = 4 * 1024 * 1024;
const ERROR_CODES = Object.freeze({ digest: 101, utf8: 101, empty: 101,
  oversize: 102, missing: 102, symlink: 102, directory: 102, 'parent-symlink': 102 });

function response(read, carrier) {
  const text = read(carrier);
  assert.equal(typeof text, 'string', 'The original ABI returns JSON synchronously, not an object or Promise');
  const value = JSON.parse(text);
  assert.deepEqual(Object.keys(value).sort(), ['jsonList', 'lastErrorCode', 'message', 'result']);
  return value;
}

function assertRejected(value, code) {
  assert.equal(value.result, 1, 'Failure must not become module-registration success');
  assert.equal(value.jsonList, '', 'Unverified bytes must not reach the caller');
  assert.equal(value.lastErrorCode, code, 'Preserve the actual native failure code');
  assert.equal(typeof value.message, 'string');
  assert.ok(value.message.length);
}

function nativeReader(appRoot) {
  const ffiRoot = path.join(appRoot, 'libraries/node_extends/node-ffi');
  const ffi = require(path.join(ffiRoot, 'ffi-napi'));
  const ref = require(path.join(ffiRoot, 'node_modules/ref-napi'));
  assert.equal(ref.sizeof.pointer, 4);
  const flags = ffi.DynamicLibrary.FLAGS;
  const handle = new ffi.DynamicLibrary(path.join(appRoot, 'native/lib/sqlite_plugin.dll.so'),
    flags.RTLD_NOW | (flags.RTLD_NODELETE || 0));
  const native = { handle,
    read: ffi.ForeignFunction(handle.get('pedestal_integrity_read_asset'), 'int', ['string', 'size_t', 'pointer', 'pointer']),
    release: ffi.ForeignFunction(handle.get('pedestal_integrity_release_asset'), 'void', ['pointer']) };
  return (relative, maxBytes = MAX_BYTES) => {
    const output = ref.alloc(ref.refType(ref.types.void), ref.NULL);
    const length = ref.alloc(ref.types.size_t, 17);
    try {
      const code = native.read(relative, maxBytes, output, length);
      const pointer = output.deref(), size = length.deref();
      if (code !== 0) {
        assert.equal(ref.isNull(pointer), true, 'Native failure must clear the output pointer');
        assert.equal(size, 0, 'Native failure must clear the output length');
        return { code };
      }
      assert.equal(ref.isNull(pointer), false);
      assert.ok(Number.isSafeInteger(size) && size > 0 && size <= maxBytes);
      return { code, bytes: Buffer.from(ref.reinterpret(pointer, size, 0)) };
    } finally {
      const pointer = output.deref();
      if (!ref.isNull(pointer)) native.release(pointer);
    }
  };
}

function probe(scenario, image) {
  assert.equal(process.platform, 'linux');
  assert.equal(process.arch, 'ia32', 'Use the assembled image executable, not the host Node runtime');
  assert.equal(process.versions.electron, '22.3.26');
  assert.equal(process.execPath, path.join(image, 'electron'));
  const appRoot = path.join(image, 'resources/app');
  const { createModuleConfigReader } = require(path.join(appRoot, 'native/module_config.js'));
  const options = { appRoot, executable: process.execPath };
  if (scenario === 'identity') {
    assert.throws(() => createModuleConfigReader(options), error => error.code === 101);
    return { scenario, rejected: true, code: 101 };
  }
  const namespace = createModuleConfigReader(options);
  assert.equal(Object.isFrozen(namespace), true);
  assert.deepEqual(Object.getOwnPropertyNames(namespace), [API]);
  const read = namespace[API];
  const carrier = path.join(image, 'resources/bin/pedestal/wk_login.dll');
  const readNative = nativeReader(appRoot);
  const value = response(read, carrier);
  if (Object.prototype.hasOwnProperty.call(ERROR_CODES, scenario)) {
    const code = ERROR_CODES[scenario];
    assertRejected(value, code);
    assert.equal(readNative(CONFIG).code, code);
    return { scenario, rejected: true, code };
  }
  assert.equal(scenario, 'clean');
  assert.equal(fs.existsSync(carrier), false, 'The carrier must stay logical; do not ship or fake a Windows binary');
  assert.equal(value.result, 0, value.message);
  assert.equal(value.lastErrorCode, 0);
  assert.equal(value.message, '');
  const expected = fs.readFileSync(path.join(appRoot, CONFIG));
  assert.deepEqual(Buffer.from(value.jsonList, 'utf8'), expected, 'Return the exact verified bytes, with no runtime path rewriting');
  const config = JSON.parse(value.jsonList);
  assert.equal(config.views.length, 130, 'Ordinary 7.59.1 must retain all recovered module definitions');
  assert.deepEqual(readNative(CONFIG), { code: 0, bytes: expected });
  assert.equal(response(read, carrier).jsonList, value.jsonList, 'A released native buffer must not invalidate the returned string');

  const invalidCalls = [[], [carrier, null], [carrier, () => {}], [undefined], [null], [0], [true],
    [{}], [[]], [Buffer.from(carrier)], [new String(carrier)]];
  for (const args of invalidCalls) assert.throws(() => read(...args), TypeError);
  const invalidPaths = ['', 'wk_login.dll', process.execPath, path.join(appRoot, CONFIG),
    path.join(image, 'unins000.exe'), path.join(appRoot, 'wk_login.dll'),
    image + '/resources/bin/pedestal/./wk_login.dll', image + '//resources/bin/pedestal/wk_login.dll',
    image + '/resources/bin/../bin/pedestal/wk_login.dll',
    path.join(image, 'resources/bin/pedestal/wk_login.DLL'), carrier + '\0ignored',
    carrier.replace(/\//g, '\\'), '/resources/bin/pedestal/wk_login.dll'];
  for (const filename of invalidPaths) assertRejected(response(read, filename), 102);
  assert.throws(() => createModuleConfigReader({ ...options, appRoot: path.dirname(appRoot) }), error => error.code === 102);
  assert.throws(() => createModuleConfigReader({ ...options, executable: process.execPath + '.other' }), error => error.code === 102);
  assert.equal(readNative(CONFIG, 1).code, 102, 'The C boundary must enforce its caller byte limit');
  for (const relative of ['../package.json', '/pedestal/config.json', 'pedestal/./config.json',
    'pedestal\\config.json', 'native/module-config-not-in-manifest.json'])
    assert.equal(readNative(relative).code, 102, 'Reject invalid or unregistered native asset paths');
  return { scenario, verified: true, views: config.views.length, bytes: expected.length,
    sha256: crypto.createHash('sha256').update(expected).digest('hex'),
    invalidCalls: invalidCalls.length, invalidPaths: invalidPaths.length };
}

function run(image, scenario, privateRoot) {
  const environment = { ...process.env };
  for (const name of ['LD_PRELOAD', 'LD_AUDIT', 'LD_LIBRARY_PATH', 'NODE_PATH', 'NODE_OPTIONS',
    'PREBUILDS_ONLY', 'FFI_NAPI_PREBUILD', 'REF_NAPI_PREBUILD', 'OPENSSL_CONF', 'OPENSSL_MODULES',
    'WELINK_NATIVE_PROFILE_DIR', 'WELINK_NATIVE_PROFILE_GATE_FD']) delete environment[name];
  Object.assign(environment, { ELECTRON_RUN_AS_NODE: '1', HOME: privateRoot,
    XDG_CONFIG_HOME: path.join(privateRoot, 'config'), XDG_CACHE_HOME: path.join(privateRoot, 'cache'),
    XDG_DATA_HOME: path.join(privateRoot, 'data'), XDG_RUNTIME_DIR: privateRoot,
    LD_LIBRARY_PATH: image + ':' + path.join(image, 'resources/app/native/lib/runtime') });
  const child = spawnSync(path.join(image, 'electron'), [__filename, '--child', scenario, image], {
    cwd: privateRoot, env: environment, encoding: 'utf8', timeout: 30000, maxBuffer: 1024 * 1024
  });
  if (child.error) throw child.error;
  assert.equal(child.signal, null, scenario + ' terminated by ' + child.signal);
  assert.equal(child.status, 0, scenario + ': ' + child.stderr + child.stdout);
  return JSON.parse(child.stdout);
}

function main() {
  assert.equal(process.platform, 'linux');
  assert.equal(process.argv.length, 4, 'Usage: node verify_module_config.js --image FINAL_IMAGE');
  assert.equal(process.argv[2], '--image');
  const image = fs.realpathSync(process.argv[3]);
  const appRoot = path.join(image, 'resources/app');
  let unsupportedHostRejected = false;
  if (process.arch !== 'ia32') {
    const { createModuleConfigReader } = require(path.join(appRoot, 'native/module_config.js'));
    assert.throws(() => createModuleConfigReader({ appRoot, executable: path.join(image, 'electron') }), /Linux ia32/);
    unsupportedHostRejected = true;
  }
  const privateRoot = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'welink-module-config-')));
  fs.chmodSync(privateRoot, 0o700);
  try {
    const results = [run(image, 'clean', privateRoot)];
    const fixture = path.join(privateRoot, 'image');
    // Reflinks (or real copies), never hardlinks back to the immutable source.
    execFileSync('cp', ['-a', '--reflink=auto', '--', image, fixture]);
    const fixtureApp = path.join(fixture, 'resources/app');
    const configPath = path.join(fixtureApp, CONFIG);
    const source = fs.statSync(path.join(appRoot, CONFIG)), copy = fs.lstatSync(configPath);
    assert.ok(copy.isFile());
    assert.ok(source.dev !== copy.dev || source.ino !== copy.ino, 'Never mutate an inode from the sealed image');
    const original = fs.readFileSync(configPath);
    fs.chmodSync(configPath, 0o600);
    results.push({ ...run(fixture, 'clean', privateRoot), relocatedImage: true });

    fs.appendFileSync(configPath, '\n');
    results.push(run(fixture, 'digest', privateRoot));
    fs.writeFileSync(configPath, Buffer.from([0xc3, 0x28]));
    results.push(run(fixture, 'utf8', privateRoot));
    fs.writeFileSync(configPath, '{"views":[]}');
    results.push(run(fixture, 'empty', privateRoot));
    fs.writeFileSync(configPath, original);
    fs.truncateSync(configPath, MAX_BYTES + 1);
    results.push(run(fixture, 'oversize', privateRoot));
    fs.unlinkSync(configPath);
    results.push(run(fixture, 'missing', privateRoot));

    const symlinkTarget = path.join(privateRoot, 'verified-config.json');
    fs.writeFileSync(symlinkTarget, original, { flag: 'wx', mode: 0o600 });
    fs.symlinkSync(symlinkTarget, configPath);
    results.push(run(fixture, 'symlink', privateRoot));
    fs.unlinkSync(configPath);
    fs.mkdirSync(configPath, { mode: 0o700 });
    results.push(run(fixture, 'directory', privateRoot));
    fs.rmdirSync(configPath);
    fs.writeFileSync(configPath, original, { flag: 'wx', mode: 0o600 });

    const pedestal = path.join(fixtureApp, 'pedestal'), displaced = path.join(fixtureApp, 'pedestal-private');
    fs.renameSync(pedestal, displaced);
    fs.symlinkSync(path.basename(displaced), pedestal);
    results.push(run(fixture, 'parent-symlink', privateRoot));
    fs.unlinkSync(pedestal);
    fs.renameSync(displaced, pedestal);

    const metadataPath = path.join(fixtureApp, 'native/build.json');
    const metadata = JSON.parse(fs.readFileSync(metadataPath, 'utf8'));
    fs.writeFileSync(metadataPath, JSON.stringify({ ...metadata, product: 'hit' }));
    results.push(run(fixture, 'identity', privateRoot));
    return { passed: true, image, unsupportedHostRejected, results,
      scope: 'Actual module-config adapter and compiled native checker; not a Windows signature or full UI-readiness claim' };
  } finally {
    fs.rmSync(privateRoot, { recursive: true, force: true });
  }
}

try {
  const result = process.argv[2] === '--child' ? probe(process.argv[3], fs.realpathSync(process.argv[4])) : main();
  console.log(JSON.stringify(result));
} catch (error) {
  console.error(error.stack || error);
  process.exitCode = 1;
}
