'use strict';

const fs = require('fs');
const path = require('path');
const { TextDecoder } = require('util');
const { parseMetadata } = require('./native_product');

const MAX_BYTES = 4 * 1024 * 1024;
const CONFIG = 'pedestal/config.json';

function failure(code, message) {
  const error = new Error(message);
  error.code = code;
  return error;
}

function rejected(error) {
  try { fs.writeSync(2, 'Native module configuration refused: ' + error.code + ' ' + String(error.message).slice(0, 768) + '\n'); } catch (_) {}
  return JSON.stringify({ result: 1, jsonList: '',
    lastErrorCode: Number.isInteger(error.code) && error.code !== 0 ? error.code : 102,
    message: error.message });
}

function createModuleConfigReader({ appRoot, executable }) {
  if (process.platform !== 'linux' || process.arch !== 'ia32')
    throw failure(102, 'Native module configuration requires the Linux ia32 runtime');
  if (typeof appRoot !== 'string' || typeof executable !== 'string' ||
      !path.isAbsolute(executable) || executable !== process.execPath ||
      fs.realpathSync(executable) !== executable ||
      appRoot !== path.join(path.dirname(executable), 'resources/app') || fs.realpathSync(appRoot) !== appRoot)
    throw failure(102, 'Native module configuration must belong to the running application image');

  const libraryPath = path.join(appRoot, 'native/lib/sqlite_plugin.dll.so');
  if (fs.realpathSync(libraryPath) !== libraryPath || !fs.lstatSync(libraryPath).isFile())
    throw failure(102, 'Native module configuration requires its own regular-file integrity checker');
  const ffiRoot = path.join(appRoot, 'libraries/node_extends/node-ffi');
  const ffi = require(path.join(ffiRoot, 'ffi-napi'));
  const ref = require(path.join(ffiRoot, 'node_modules/ref-napi'));
  const flags = ffi.DynamicLibrary.FLAGS;
  const handle = new ffi.DynamicLibrary(libraryPath, flags.RTLD_NOW | (flags.RTLD_NODELETE || 0));
  // Retain the actual library alongside its synchronous functions. This API has
  // no SDK initialization, callback, completion pump or event-loop dependency.
  const native = { handle,
    read: ffi.ForeignFunction(handle.get('pedestal_integrity_read_asset'), 'int', ['string', 'size_t', 'pointer', 'pointer']),
    release: ffi.ForeignFunction(handle.get('pedestal_integrity_release_asset'), 'void', ['pointer']) };
  const pointerType = ref.refType(ref.types.void);
  const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });

  function readVerified(relative) {
    const data = ref.alloc(pointerType, ref.NULL);
    const length = ref.alloc(ref.types.size_t, 0);
    try {
      const result = native.read(relative, MAX_BYTES, data, length);
      if (result !== 0) throw failure(result, result === 101 ?
        'Native image integrity digest mismatch: ' + relative :
        'Native image integrity could not read a trusted asset (' + result + '): ' + relative);
      const pointer = data.deref(), size = length.deref();
      if (ref.isNull(pointer) || !Number.isSafeInteger(size) || size <= 0 || size > MAX_BYTES)
        throw failure(102, 'Native image integrity returned an invalid asset buffer: ' + relative);
      // Decoding copies into a JS string while the verified allocation is live.
      // Never re-open the file after verification or retain a native buffer view.
      return decoder.decode(ref.reinterpret(pointer, size, 0));
    } finally {
      const pointer = data.deref();
      if (!ref.isNull(pointer)) native.release(pointer);
    }
  }

  // These records describe identity, not a mutable trust baseline. Authenticate
  // both against the compiled native manifest before interpreting their fields.
  const identity = parseMetadata(JSON.parse(readVerified('native/build.json')),
    JSON.parse(readVerified('package.json')));
  if (identity.product.id !== 'welink')
    throw failure(102, 'Native module configuration is only implemented for ordinary WeLink');
  const carrier = path.join(path.dirname(executable), 'resources/bin/pedestal/wk_login.dll');

  return Object.freeze({
    welink_security_addon_legal_read_configjson_list(filename) {
      if (arguments.length !== 1) throw new TypeError('Wrong number of arguments');
      if (typeof filename !== 'string') throw new TypeError('Invalid argument types');
      // The original carrier is a logical same-image identity only. It is not
      // present or opened on Linux; this is not Windows signature verification.
      // Exact comparison deliberately rejects aliases, traversal and separators
      // that could otherwise turn this adapter into an arbitrary file reader.
      if (filename !== carrier)
        return rejected(failure(102, 'Module configuration carrier does not match the running application image: ' +
          JSON.stringify(filename).slice(0, 256) + ' != ' + JSON.stringify(carrier).slice(0, 256)));
      try {
        const jsonList = readVerified(CONFIG);
        const config = JSON.parse(jsonList);
        if (!config || Array.isArray(config) || !Array.isArray(config.views) || !config.views.length ||
            config.views.some(view => !view || typeof view !== 'object' || Array.isArray(view) ||
              typeof view.viewID !== 'string' || !view.viewID))
          throw failure(102, 'Verified module configuration has no valid nonempty views list');
        return JSON.stringify({ result: 0, jsonList, lastErrorCode: 0, message: '' });
      } catch (error) {
        return rejected(error);
      }
    }
  });
}

module.exports = { createModuleConfigReader };
