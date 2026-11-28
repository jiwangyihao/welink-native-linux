'use strict';

// The ordinary webpack export is the addon object itself, not { searchSdk }.
// Keep loading lazy: BLUE sessions import the module but never initialize FTS.
const path = require('path');
const owner = require('./ffi');
let sdk;

function bindings() {
  if (!sdk) {
    const ffi = require(path.join(__dirname, '../libraries/node_extends/node-ffi/ffi-napi'));
    sdk = owner.createLibrary('wesearch_fts.dll', {
      init_fts: ['int', ['string']],
      build_fts_index: ['int', ['string']],
      query_fts_index: ['string', ['string', 'int', 'int']],
      search_fts_error: ['string', []],
      search_fts_shutdown: ['void', []]
    }, null, ffi);
    if (!sdk) throw new Error('The ordinary search provider requires Linux');
  }
  return sdk;
}

function nativeError(library, operation, status) {
  const error = new Error(`${operation}: ${library.search_fts_error() || 'native search failed'}`);
  error.code = status;
  return error;
}

function text(value, name) {
  if (typeof value !== 'string' || value.includes('\0'))
    throw new TypeError(`${name} must be a string without NUL characters`);
  return value;
}

module.exports = Object.freeze({
  InitFts(configurationJson) {
    const library = bindings();
    let configuration;
    try {
      configuration = JSON.parse(text(configurationJson, 'Search configuration'));
      if (!configuration || typeof configuration !== 'object' || Array.isArray(configuration))
        throw new TypeError('Search configuration must be an object');
    } catch (error) {
      // A rejected account switch must not keep the preceding account live.
      library.search_fts_shutdown();
      throw error;
    }
    // This is packaged licensed dictionary data, not the Windows DLL directory
    // supplied by the unchanged ordinary frontend.
    configuration.dllPath = path.join(__dirname, 'vendor', 'globalSearch');
    const status = library.init_fts(JSON.stringify(configuration));
    if (status !== 0) throw nativeError(library, 'InitFts', status);
    return status;
  },

  BuildFtsIndex(contactArrayJson) {
    const library = bindings();
    const status = library.build_fts_index(text(contactArrayJson, 'Search contacts'));
    if (status !== 0) throw nativeError(library, 'BuildFtsIndex', status);
    return status;
  },

  QueryFtsIndex(queryKey, pageNumber, pageSize) {
    text(queryKey, 'Search key');
    for (const [name, value] of [['pageNumber', pageNumber], ['pageSize', pageSize]]) {
      if (!Number.isInteger(value) || value < -2147483648 || value > 2147483647)
        throw new TypeError(`${name} must be a signed 32-bit integer`);
    }
    const library = bindings();
    const result = library.query_fts_index(queryKey, pageNumber, pageSize);
    if (result === null) throw nativeError(library, 'QueryFtsIndex', 'SEARCH_QUERY_FAILED');
    return result;
  }
});
