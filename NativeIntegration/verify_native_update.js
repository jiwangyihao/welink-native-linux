#!/usr/bin/env node
'use strict';

// Parent-run regression: --app points at an assembled private application, not
// checked-in vendor code. Executes the real HwUpgrade consumer, Linux facade,
// renderer IPC and authenticated main provider. Electron I/O is a fixture;
// the ordinary probe also omits unused Darwin/Windows UI imports, not methods.
// A separate genuine Electron/live-GitHub surface check is still required.
const assert = require('assert').strict;
const fs = require('fs');
const os = require('os');
const path = require('path');
const vm = require('vm');
const { EventEmitter } = require('events');
const { createRequire } = require('module');
const { pathToFileURL, fileURLToPath } = require('url');
const acorn = require(process.env.WELINK_QA_ACORN || 'acorn');
const index = process.argv.indexOf('--app');
assert(index >= 0 && process.argv[index + 1], 'Supply --app ASSEMBLED_APP');
const appRoot = fs.realpathSync(process.argv[index + 1]);
const config = require(path.join(appRoot, 'native/update_config'));
const { parseBuild, parseVersion } = require(path.join(appRoot, 'native/native_product'));
const installedIdentity = parseBuild(JSON.parse(fs.readFileSync(path.join(appRoot, 'native/build.json'), 'utf8')).build);
assert(installedIdentity, 'Supply a supported native product image');
const product = installedIdentity.product;
const crypto = require('crypto');
const { publicKey: testPublicKey, privateKey: testPrivateKey } = crypto.generateKeyPairSync('ed25519');
const manifestProtocol = require(path.join(appRoot, 'native/update_manifest'));
let signatureCorrupt = false, manifestChange = value => value, nativeInstalls = 0, normalExits = 0;
function loadMain(name, overrides) {
  const filename = path.join(appRoot, 'native', name);
  const module = { exports: {} }, original = createRequire(filename);
  const wrapper = vm.runInThisContext('(function(require,module,exports,__filename,__dirname){' + fs.readFileSync(filename, 'utf8') + '\n})', { filename });
  wrapper(name => Object.prototype.hasOwnProperty.call(overrides, name) ? overrides[name] : original(name), module, module.exports, filename, path.dirname(filename));
  return module.exports;
}
// Synthetic publisher keys exist only in this test's module loader. Production
// modules have no environment, URL, IPC or command-line trust-key override.
const testedUpdater = loadMain('update_main.js', {
  './update_manifest': { ...manifestProtocol, verifyManifest(bytes, signature, _key, context) {
    return manifestProtocol.verifyManifest(bytes, signature, testPublicKey.export({ type: 'spki', format: 'pem' }), context);
  } },
  './update_install': { async installUpdate({ verified }) {
    ++nativeInstalls;
    assert(verified.bytes && verified.signature, 'Native installation must receive the verified manifest, never a renderer URL');
    return { status: 'staged', action: 'restart-required', version: verified.version };
  } }
});
const { installPlatformMain } = loadMain('platform_main.js', { './update_main': testedUpdater });
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'welink-native-updater-'));
const plain = value => JSON.parse(JSON.stringify(value));
const requests = [], dialogs = [], opened = [], errors = [], uiLoading = [];
const replies = [], choices = [];
let shellError = false;
let groups = 0;

function response(items, extra = {}) { return { body: JSON.stringify(items), ...extra }; }
const signedManifests = new Map();
function channel(version, extra = {}) {
  const current = JSON.parse(fs.readFileSync(path.join(appRoot, 'native/build.json'), 'utf8')).build;
  const installed = parseBuild(current), target = parseVersion(version);
  const installedVersion = installed.version;
  const baseVersion = target.revision > installed.revision ? installedVersion : 'r' + product.versionMajor + '.' + (target.revision - 1);
  const base = product.buildPrefix + '-' + baseVersion;
  const checker = crypto.createHash('sha256').update(fs.readFileSync(path.join(appRoot, 'native/lib/sqlite_plugin.dll.so'))).digest('hex');
  const manifest = manifestChange({ format: 1, version, build: product.buildPrefix + '-' + version, sourceCommit: 'a'.repeat(40),
    name: 'Native ' + version, notes: extra.notes === undefined ? 'Native release notes for ' + version : extra.notes,
    installers: [{ base, baseCheckerSha256: checker, asset: 'install-' + version + '-from-' + baseVersion + '.py', size: 1, sha256: 'b'.repeat(64) }],
    integration: { asset: 'install_desktop.py', size: 1, sha256: 'c'.repeat(64) } });
  const bytes = Buffer.from(JSON.stringify(manifest));
  const signature = crypto.sign(null, bytes, testPrivateKey);
  if (signatureCorrupt) signature[0] ^= 1;
  signedManifests.set(version, { bytes, signature: Buffer.from(signature.toString('base64') + '\n') });
  return { body: bytes, ...extra };
}

// Transport fixture follows the Electron 22 ClientRequest/IncomingMessage
// event contract, including abort, errors, body streaming and redirects.
const net = { request(options) {
  const asset = /\/releases\/download\/(r(?:45|46)\.[0-9]+)\/native-update\.(json|sig)$/.exec(options.url);
  const signed = asset && signedManifests.get(asset[1]);
  const plan = asset ? signed && { body: asset[2] === 'json' ? signed.bytes : signed.signature } : replies.shift();
  assert(plan, 'Unexpected network request or automatic retry');
  const request = new EventEmitter();
  request.options = options;
  request.headers = {};
  request.setHeader = (name, value) => { request.headers[name] = value; };
  request.abort = () => { request.aborted = true; request.emit('abort'); };
  const deliver = () => {
    if (request.aborted || plan.hang) return;
    if (plan.error) { request.emit('error', new Error(plan.error)); return; }
    const stream = new EventEmitter();
    stream.statusCode = plan.status || 200;
    stream.headers = { 'content-type': ['application/json; charset=utf-8'], ...plan.headers };
    request.emit('response', stream);
    if (request.aborted) return;
    for (const chunk of plan.chunks || [Buffer.from(plan.body)]) {
      stream.emit('data', chunk);
      if (request.aborted) return;
    }
    if (plan.incomplete) stream.emit('close');
    else { stream.emit('end'); stream.emit('close'); }
  };
  request.followRedirect = () => queueMicrotask(deliver);
  request.end = () => queueMicrotask(() => plan.redirect ? request.emit('redirect', 302, 'GET', plan.redirect) : deliver());
  requests.push(request);
  return request;
} };

const handlers = new Map();
const ipcMain = new EventEmitter();
ipcMain.handle = (channel, handler) => handlers.set(channel, handler);
ipcMain.removeHandler = channel => handlers.delete(channel);
const frame = { url: pathToFileURL(path.join(appRoot, 'pedestal/index.html')).href, parent: null, send() {} };
const contents = new EventEmitter();
contents.mainFrame = frame;
contents.isDestroyed = () => false;
contents.session = { fixture: 'owner session with proxy policy' };
const win = new EventEmitter();
win.isDestroyed = () => false;
for (const directory of ['profile', 'user', 'logs']) fs.mkdirSync(path.join(temp, directory), { mode: 0o700 });
const appPaths = { appData: path.join(temp, 'profile'), userData: path.join(temp, 'user'),
  logs: path.join(temp, 'logs'), exe: process.execPath, home: temp };
const profileGate = require(path.join(appRoot, 'native/update_profile_gate')).acquireProfileGate({ profile: appPaths.appData, product });
let systemIdleSeconds = 1800, systemIdleCalls = 0;
const electron = { net, ipcMain,
  app: { getAppPath: () => appRoot, getPath: key => appPaths[key], getName: () => 'Updater regression' },
  BrowserWindow: { fromWebContents: value => value === contents ? win : null },
  globalShortcut: { unregister() {} },
  powerMonitor: { getSystemIdleTime() { ++systemIdleCalls; return systemIdleSeconds; } },
  dialog: { async showMessageBox(owner, options) {
    assert.equal(owner, win);
    dialogs.push(options);
    return { response: choices.length ? choices.shift() : 0 };
  } },
  shell: { async openExternal(url) { if (shellError) throw new Error('browser refused'); opened.push(url); } }
};
const provider = installPlatformMain({ electron, appRoot, prepareExit: async () => { throw new Error('Updater must not quit the application'); } });
const event = () => ({ sender: contents, senderFrame: frame });
const ipcRenderer = new EventEmitter();
ipcRenderer.sendSync = (channel, message) => {
  const call = event();
  ipcMain.emit(channel, call, message);
  return call.returnValue;
};
ipcRenderer.invoke = (channel, message) => handlers.get(channel)(event(), message);
const listeners = new Map();
const window = { langcode: '1033', navigator: { language: 'en' },
  addEventListener(name, listener) { listeners.set(name, listener); },
  dispatchEvent(value) { errors.push(value); },
  CustomEvent: class CustomEvent { constructor(type, options) { this.type = type; this.detail = options.detail; } },
  coreUi: { loadingfunc: value => uiLoading.push(value) } };
window.appService = { async exitApp() { ++normalExits; } };
function loadNative(name, overrides) {
  const filename = path.join(appRoot, 'native', name);
  const realRequire = createRequire(filename);
  const module = { exports: {} };
  const fn = vm.runInNewContext('(function(require,module,exports,__filename,__dirname){' + fs.readFileSync(filename, 'utf8') + '\n})', {
    window, process: { platform: 'linux', type: 'renderer', env: {} }, Buffer, console: { error: (...args) => errors.push(args), info() {} }
  }, { filename, timeout: 10000 });
  fn(name => Object.prototype.hasOwnProperty.call(overrides, name) ? overrides[name] : realRequire(name), module, module.exports, filename, path.dirname(filename));
  return module.exports;
}
const platform = loadNative('platform.js', { electron: { ipcRenderer } });
const native = loadNative('update_renderer.js', { './platform': platform });
const pageRequire = createRequire(path.join(appRoot, 'pedestal/index.html'));
const rendererElectron = { ipcRenderer };
window.require = name => {
  if (name === 'electron') return rendererElectron;
  return pageRequire.resolve(name) === path.join(appRoot, 'native/update_renderer.js') ? native : pageRequire(name);
};
window.window = window;
window.global = window;
window.process = { platform: 'linux', resourcesPath: path.dirname(appRoot), env: { NODE_ENV: process.env.NODE_ENV } };
window.Pedestal = { appRootPath: path.join(temp, 'profile-appdata'), logRootPath: path.join(temp, 'logs'), viewID: 'pedestal' };
window.console = { error: (...args) => errors.push(args) };
window.coreLogger = { getLogger: () => () => ({ info() {}, error() {}, debug() {} }) };
window.coreCommon = {
  ModuleCache: class ModuleCache { constructor() { throw new Error('Linux must not initialize the Windows upgrade model'); } },
  registeModuleListener(name, listener) { listeners.set('module:' + name, listener); }
};
const consumerContext = vm.createContext(window);
vm.runInContext('Object.type = { isFunction: value => typeof value === "function" };', consumerContext);
async function loadOrdinaryUpgrade() {
  const directory = path.join(appRoot, 'pedestal/js');
  const pageDirectory = path.dirname(directory);
  const pageUrl = pathToFileURL(path.join(pageDirectory, 'index.html')).href;
  const filename = path.join(directory, 'WelinkPedestalRemoteEntry.js');
  const source = fs.readFileSync(filename, 'utf8');
  const tree = acorn.parse(source, { ecmaVersion: 'latest' });
  const exposures = [];
  visit(tree, node => {
    if (node.type === 'Property' && node.key.value === './HwUpgrade') exposures.push(node.value);
  });
  assert.equal(exposures.length, 1, 'The ordinary container must expose one real upgrade entry');
  const chunks = [];
  let requestName;
  visit(exposures[0], node => {
    if (node.type !== 'CallExpression' || node.arguments.length !== 1 || node.arguments[0].type !== 'Literal') return;
    if (node.callee.type === 'MemberExpression' &&
        (node.callee.property.value === 'e' || node.callee.property.name === 'e')) {
      requestName = node.callee.object.name;
      chunks.push(node.arguments[0].value);
    }
  });
  const entries = [], loaders = [];
  visit(exposures[0], node => {
    if (node.type === 'CallExpression' && node.callee.name === requestName &&
        node.arguments.length === 1 && node.arguments[0].type === 'Literal') entries.push(node.arguments[0].value);
  });
  visit(tree, node => {
    if (['FunctionExpression', 'ArrowFunctionExpression'].includes(node.type) &&
        node.body.type === 'BlockStatement' && node.params.some(parameter => parameter.name === requestName) &&
        node.start <= exposures[0].start && node.end >= exposures[0].end) loaders.push(node);
  });
  assert.equal(entries.length, 1);
  assert.equal(loaders.length, 1);
  assert(chunks.length > 0);
  let position = loaders[0].body.start + 1;
  for (const statement of loaders[0].body.body) {
    if (!statement.directive) break;
    position = statement.end;
  }
  const instrumented = source.slice(0, position) + ';window.__nativeUpdaterRequire=' + requestName + ';' + source.slice(position);
  window.self = window;
  const initial = Array.from(fs.readFileSync(path.join(pageDirectory, 'index.html'), 'utf8').matchAll(/<script\b[^>]*\bsrc="([^"]+)"/g), match => match[1]);
  const vendors = initial.filter(value => path.posix.basename(value) === 'vendor.js');
  assert.equal(vendors.length, 1, 'Use the real initial vendor script from the page');
  vm.runInContext(fs.readFileSync(path.resolve(pageDirectory, vendors[0]), 'utf8'), consumerContext, { timeout: 10000 });
  // Local script reads are fixture I/O; the original runtime must still resolve
  // virtual remote chunks and initialize the actual consumer.
  const document = Object.getOwnPropertyDescriptor(window, 'document');
  const elements = [];
  let scriptError;
  function localScript(value) {
    const url = new URL(value, pageUrl);
    const target = url.protocol === 'file:' ? fileURLToPath(url) :
      url.protocol === 'welink-resource:' ? path.resolve(appRoot, url.hostname, decodeURIComponent(url.pathname).replace(/^\/+/, '')) : null;
    assert(target, 'Only local packaged script protocols may load');
    const relative = path.relative(appRoot, target);
    assert(relative && !relative.startsWith('..') && !path.isAbsolute(relative), 'A loaded script cannot escape the image');
    return target;
  }
  const head = {
    appendChild(element) {
      elements.push(element); element.parentNode = head;
      queueMicrotask(() => {
        try {
          const target = localScript(element.src || element.href);
          const text = fs.readFileSync(target, 'utf8');
          if (element.tagName === 'SCRIPT') vm.runInContext(text, consumerContext, { filename: target, timeout: 10000 });
          if (element.onload) element.onload({ type: 'load', target: element });
        } catch (error) {
          scriptError = error;
          if (element.onerror) element.onerror({ type: 'error', target: element });
          else throw error;
        }
      });
      return element;
    },
    removeChild(element) {
      const index = elements.indexOf(element);
      assert(index >= 0, 'Only a staged loader element may be removed');
      elements.splice(index, 1); element.parentNode = null;
      return element;
    }
  };
  window.document = { baseURI: pageUrl, head,
    currentScript: { tagName: 'SCRIPT', src: pathToFileURL(filename).href },
    getElementsByTagName(tag) { return tag === 'head' ? [head] : elements.filter(item => item.tagName.toLowerCase() === tag); },
    createElement(tag) {
      assert(['script', 'link'].includes(tag), 'This fixture supplies script I/O, not a fake UI');
      const attributes = new Map();
      return { tagName: tag.toUpperCase(), parentNode: null,
        setAttribute(name, value) { attributes.set(name, value); if (name === 'src' || name === 'href') this[name] = value; },
        getAttribute(name) { return attributes.get(name) ?? this[name] ?? null; }
      };
    }
  };
  window.setTimeout = setTimeout;
  window.clearTimeout = clearTimeout;
  let request;
  try {
    vm.runInContext(instrumented, consumerContext, { filename, timeout: 10000 });
    request = window.__nativeUpdaterRequire;
    delete window.__nativeUpdaterRequire;
    assert.equal(typeof request, 'function');
    for (const id of new Set(chunks)) {
      const url = new URL(request.p + request.u(id), pageUrl);
      assert.equal(url.protocol, 'file:', 'Only packaged local chunks may load');
      const chunk = fileURLToPath(url), relative = path.relative(pageDirectory, chunk);
      assert(relative && !relative.startsWith('..') && !path.isAbsolute(relative), 'A chunk cannot escape the packaged page');
      if (fs.existsSync(chunk))
        vm.runInContext(fs.readFileSync(chunk, 'utf8'), consumerContext, { filename: chunk, timeout: 10000 });
    }
    await Promise.all([...new Set(chunks)].map(id => request.e(id)));
    if (scriptError) throw scriptError;
  } finally {
    if (document) Object.defineProperty(window, 'document', document);
    else delete window.document;
  }
  const factoryText = request.m[entries[0]].toString();
  const parsedFactory = acorn.parse('(' + factoryText + ')', { ecmaVersion: 'latest' }).body[0].expression;
  const factoryRequire = parsedFactory.params[2].name, omitted = [];
  const isImport = (node, id) => node && node.type === 'CallExpression' && node.callee.name === factoryRequire &&
    node.arguments.length === 1 && node.arguments[0].value === id;
  for (const statement of parsedFactory.body.body) {
    if (statement.type === 'VariableDeclaration') {
      const index = statement.declarations.findIndex(item => isImport(item.init, 87876));
      if (index >= 0) {
        assert(index > 0, 'The unused Darwin model import remains in its original declaration');
        omitted.push([statement.declarations[index - 1].end - 1, statement.declarations[index].end - 1]);
      }
    } else if (statement.type === 'ExpressionStatement') {
      let unusedWindowsUi = false;
      visit(statement, node => { if (isImport(node, 83094)) unusedWindowsUi = true; });
      if (unusedWindowsUi) omitted.push([statement.start - 1, statement.end - 1]);
    }
  }
  assert.equal(omitted.length, 2, 'Only the original unused platform UI imports may be omitted');
  let isolatedFactory = factoryText;
  for (const [start, end] of omitted.sort((left, right) => right[0] - left[0]))
    isolatedFactory = isolatedFactory.slice(0, start) + isolatedFactory.slice(end);
  request.m[entries[0]] = vm.runInContext('(' + isolatedFactory + ')', consumerContext, { timeout: 10000 });
  request(entries[0]);
}
const consumerReady = (async () => {
  if (product.id === 'welink') await loadOrdinaryUpgrade();
  else vm.runInContext(fs.readFileSync(path.join(appRoot, 'pedestal/js/HwUpgrade.js'), 'utf8'), consumerContext, { timeout: 10000 });
  assert.equal(typeof window.coreUpgrade.checkUpgrade, 'function', 'The real vendor consumer must initialize');
  vm.runInContext(fs.readFileSync(path.join(appRoot, 'libraries/js/httpWithRsSdk.js'), 'utf8'), consumerContext, { timeout: 10000 });
})();

const sources = new Map();
function visit(node, callback) {
  if (!node || typeof node.type !== 'string') return;
  callback(node);
  for (const value of Object.values(node)) {
    if (Array.isArray(value)) value.forEach(child => visit(child, callback));
    else if (value && typeof value === 'object') visit(value, callback);
  }
}
function expression(relative, predicate) {
  if (!sources.has(relative)) {
    const text = fs.readFileSync(path.join(appRoot, relative), 'utf8');
    sources.set(relative, { text, tree: acorn.parse(text, { ecmaVersion: 'latest' }) });
  }
  const { text, tree } = sources.get(relative), found = [];
  visit(tree, node => { if (predicate(node, text.slice(node.start, node.end))) found.push(node); });
  assert.equal(found.length, 1, 'Unique consumer function: ' + relative);
  return text.slice(found[0].start, found[0].end);
}
function evaluate(text, additions = {}) {
  return vm.runInNewContext('(' + text + ')', { window, Pedestal: window.Pedestal, process: window.process, ...additions }, { timeout: 10000 });
}
async function manual(plan, expected, expectedRequests = expected === 'available' || expected === 'current' ? 3 : 1) {
  const before = requests.length;
  replies.push(plan);
  const result = await window.coreUpgrade.checkUpgrade({ entry: 'aboutPage', isUserClick: true });
  assert(result, 'Vendor consumer must return the native receipt');
  assert.equal(result.status, expected);
  assert.equal(requests.length, before + expectedRequests, 'Only metadata/signature requests are allowed during a check');
  assert.equal(replies.length, 0);
  return result;
}

async function run() {
  await consumerReady;
  let nativeActions = native.actions;
  if (product.id === 'welink') {
    // Execute the actual assembled module factory, not the adapter selected by
    // this test. Wiring module 66631 to HIT actions must fail these assertions.
    const property = expression('pedestal/js/3094.chunk.js', node => node.type === 'Property' &&
      String(node.key.value) === '66631' && ['FunctionExpression', 'ArrowFunctionExpression'].includes(node.value.type));
    const installedModule = { exports: {} };
    evaluate(property.slice(property.indexOf(':') + 1))(installedModule, installedModule.exports, () => {
      throw new Error('The ordinary Linux updater must not initialize vendor Windows module dependencies');
    });
    nativeActions = installedModule.exports;
    assert.equal(nativeActions.AUTO_UPGRADE_IDLE_SECONDS, 1800, 'The assembled ordinary module must expose its actual idle threshold');
    assert.equal(typeof nativeActions.checkIsIDLE, 'function');
    window.coreTup = { utilSDK: platform.sdkMethods };
    const callsBefore = systemIdleCalls;
    systemIdleSeconds = 1800;
    assert.equal(await nativeActions.checkIsIDLE({ thresholdSeconds: 1800, entry: 'native-updater-regression' }), false);
    systemIdleSeconds = 1801;
    assert.equal(await nativeActions.checkIsIDLE({ thresholdSeconds: 1800, entry: 'native-updater-regression' }), true);
    assert.equal(systemIdleCalls - callsBefore, 2, 'Both probes must reach the real idle IPC provider');
    ++groups;
  }
  assert(nativeActions && typeof nativeActions.checkUpgrade === 'function', 'The installed product action contract must exist');
  const currentVersion = installedIdentity.version, revision = installedIdentity.revision;
  const versionPrefix = 'r' + product.versionMajor + '.';
  const nextVersion = versionPrefix + (revision + 1);
  const boundary = 10 ** String(revision).length;
  const numericNewer = versionPrefix + boundary;
  choices.push(1);
  const available = await manual(channel(numericNewer), 'available');
  assert.equal(available.latest.version, numericNewer, 'Native versions must compare numerically across digit boundaries');
  assert.equal(available.action, 'release-page-opened');
  assert.deepEqual(opened, [config.releasePage + numericNewer]);
  assert(dialogs.at(-1).detail.includes(currentVersion));
  assert(dialogs.at(-1).detail.includes('Native release notes for ' + numericNewer));
  assert.equal(available.signed, true);
  assert(!('assets' in available.latest), 'Executable URLs must not enter renderer update metadata');
  ++groups;

  for (const body of ['Preview heading\n' + 'wrapped content '.repeat(600) + '\nEnd of full notes',
    'Preview heading\n' + 'short line\n'.repeat(900) + 'End of full notes']) {
    const result = await manual(channel(nextVersion, { notes: body }), 'available');
    assert(dialogs.at(-1).detail.includes('Preview heading'));
    assert(!dialogs.at(-1).detail.includes('End of full notes'), 'Long notes must not push native dialog controls off screen');
    assert.equal(result.latest.notes, body, 'The receipt retains the full release notes');
  }
  ++groups;

  if (revision > 0) {
    const current = await manual(channel(currentVersion), 'current');
    assert.equal(current.signed, true, 'Current status still requires publisher verification');
  }
  if (revision > 1) {
    const older = await manual(channel(versionPrefix + (revision - 1)), 'error', 3);
    assert.equal(older.error.code, 'EPROTO', 'A stale signed channel cannot be treated as current');
  }
  assert.equal(nativeInstalls, 0, 'An old signed release cannot cause a downgrade');
  ++groups;

  for (const [plan, code] of [
    [response({}), 'EPROTO'],
    [response({ version: 4510 }), 'EPROTO'],
    [{ error: 'net::ERR_CERT_AUTHORITY_INVALID' }, 'ENETWORK'],
    [{ body: '{broken' }, 'EPROTO'],
    [response({ version: product.id === 'hit' ? 'r46.1' : 'r45.1' }), 'EPROTO'],
    [response({ version: versionPrefix + '10-beta' }), 'EPROTO'],
    [response({}, { status: 429 }), 'EHTTP'],
    [response({}, { status: 403 }), 'EHTTP'],
    [response({}, { status: 404 }), 'EHTTP'],
    [{ redirect: 'https://example.invalid/WindowsPackage.exe' }, 'EPROTO'],
    [{ body: '<html>not a manifest</html>' }, 'EPROTO'],
    [response({}, { headers: { 'content-length': [String(config.maxManifestBytes + 1)] } }), 'ESIZE'],
    [{ chunks: [Buffer.alloc(config.maxManifestBytes), Buffer.from('x')] }, 'ESIZE'],
    [response({}, { incomplete: true }), 'ENETWORK']
  ]) {
    const before = opened.length;
    const result = await manual(plan, 'error');
    assert.equal(result.error.code, code);
    assert.equal(dialogs.at(-1).type, 'error');
    assert.equal(opened.length, before, 'Failed checks cannot open a browser');
  }
  ++groups;

  const mismatched = channel(nextVersion);
  signedManifests.get(nextVersion).bytes = Buffer.from('{}');
  const mismatch = await manual(mismatched, 'error', 2);
  assert.equal(mismatch.error.code, 'EPROTO', 'Discovery must match the canonical tag bytes');
  const redirected = channel(nextVersion, { redirect: manifestProtocol.assetUrl(nextVersion, 'native-update.json') });
  await manual(redirected, 'available');
  ++groups;

  const beforeSilent = { dialogs: dialogs.length, opened: opened.length };
  const beforeLoginCheck = product.id === 'welink' ? async () => {
    const result = await window.coreUpgrade.checkUpgradeUnion({ entry: 'startup' });
    assert(Array.isArray(result) && result.length === 2, 'The real union consumer must retain its result contract');
    assert.equal(result[1], undefined, 'The upstream Windows-only plugin updater stays inactive on Linux');
    return result[0];
  } : () => window.coreUpgrade.checkUpdateBeforeLogin();
  for (const check of [() => window.coreUpgrade.checkUpgrade({ entry: 'startup' }),
    beforeLoginCheck, () => nativeActions.showPcUpdateModel(),
    () => native.transport.upgradeByHttp()]) {
    replies.push(channel(nextVersion));
    assert.equal((await check()).status, 'available');
  }
  assert.equal(dialogs.length, beforeSilent.dialogs, 'Automatic checks must not display upgrade UI');
  assert.equal(opened.length, beforeSilent.opened, 'Automatic checks must not open browsers');
  const beforeConcurrent = { requests: requests.length, dialogs: dialogs.length };
  replies.push(channel(nextVersion));
  const concurrent = await Promise.all([window.coreUpgrade.checkUpgrade({ isUserClick: true }), window.coreUpgrade.checkUpgrade({ isUserClick: true })]);
  assert(concurrent.every(item => item.status === 'available'));
  assert.equal(requests.length, beforeConcurrent.requests + 3);
  assert.equal(dialogs.length, beforeConcurrent.dialogs + 1);
  ++groups;

  for (const fn of [nativeActions.clickConfirmUpdate]) {
    replies.push(channel(nextVersion));
    assert.equal((await fn()).status, 'available');
  }
  for (const fn of [nativeActions.startDownload, nativeActions.startInstallNewVer,
    nativeActions.cancelDownload, nativeActions.dealDownloadFailed, nativeActions.dealInstallFailed,
    native.transport.downloadFromHttp]) await assert.rejects(fn(), { code: 'ENOTSUP' });
  assert.throws(() => native.transport.getDownloadSuccessVersionCode(), { code: 'ENOTSUP' });
  ++groups;

  const updaterFiles = product.id === 'welink' ? [
    ['pedestal/js/3094.chunk.js', { unsupported: 2, unsupportedAsync: 2 }],
    ['pedestal/js/3807.chunk.js', { unsupported: 0, unsupportedAsync: 2 }],
    ['pedestal/js/7503.chunk.js', { unsupported: 0, unsupportedAsync: 2 }]
  ] : [
    ['pedestal/js/HwUpgrade.js', { unsupported: 2, unsupportedAsync: 2 }],
    ['pedestal/js/HwMiddleGround.js', { unsupported: 0, unsupportedAsync: 2 }],
    ['pedestal/js/HwLazyLoad.js', { unsupported: 0, unsupportedAsync: 2 }]
  ];
  for (const [file, expected] of updaterFiles) {
    const source = fs.readFileSync(path.join(appRoot, file), 'utf8');
    const tree = acorn.parse(source, { ecmaVersion: 'latest' }), guards = [];
    visit(tree, node => {
      if (!['FunctionExpression', 'ArrowFunctionExpression', 'FunctionDeclaration'].includes(node.type) || node.body.type !== 'BlockStatement') return;
      const first = node.body.body.find(statement => !statement.directive);
      if (!first || first.type !== 'IfStatement' || first.consequent.type !== 'ReturnStatement') return;
      const call = first.consequent.argument;
      if (!call || call.type !== 'CallExpression' || call.callee.type !== 'MemberExpression') return;
      const method = call.callee.computed ? call.callee.property.value : call.callee.property.name;
      if (!Object.prototype.hasOwnProperty.call(expected, method) || !source.slice(call.start, call.end).includes('native/update_renderer')) return;
      guards.push({ method, text: source.slice(node.start, node.end) });
    });
    for (const [method, count] of Object.entries(expected))
      assert.equal(guards.filter(guard => guard.method === method).length, count, file + ' real guarded ' + method + ' consumers');
    for (const guard of guards) {
      const invoke = () => evaluate(guard.text)({ versionDownloadUrl: 'https://example.invalid/WindowsPackage.exe', filePath: '/tmp/WindowsPackage.exe' });
      if (guard.method === 'unsupportedAsync') await assert.rejects(invoke(), { code: 'ENOTSUP' });
      else assert.throws(invoke, { code: 'ENOTSUP' });
    }
  }
  for (const name of ['downloadUpgradeFile', 'cancelDownloadUpgradeFile']) {
    const property = expression('libraries/js/httpWithRsSdk.js', node => node.type === 'Property' && (node.key.name === name || node.key.value === name) && node.value.type === 'ConditionalExpression');
    const value = property.slice(property.indexOf(':') + 1);
    const conditional = acorn.parseExpressionAt(value, 0, { ecmaVersion: 'latest' });
    assert.equal(conditional.alternate.type, 'Identifier', 'The original non-Linux SDK consumer must be retained');
    await assert.rejects(window.coreRsHttp[name]({ versionDownloadUrl: 'https://example.invalid/WindowsPackage.exe' }), { code: 'ENOTSUP' });
    for (const platformName of ['win32', 'darwin']) {
      const original = () => 'original-' + name;
      assert.equal(evaluate(value, { process: { platform: platformName }, [conditional.alternate.name]: original })(), 'original-' + name);
    }
  }
  ++groups;

  choices.push(1);
  shellError = true;
  const openFailure = await manual(channel(nextVersion), 'error', 3);
  shellError = false;
  assert.match(openFailure.error.message, /browser refused/);
  assert.equal(openFailure.action, undefined, 'Browser launch failure cannot claim success');
  const denied = await handlers.get('welink-native-platform-v1')(event(), { owner: 'forged', operation: 'update-check', args: { manual: true, locale: 'en' } });
  assert.equal(denied.error.code, 'EACCES');
  ++groups;
  const beforeInstall = nativeInstalls;
  for (const change of [
    value => ({ ...value, build: product.buildPrefix + '-' + versionPrefix + '0' }),
    value => ({ ...value, installers: [...value.installers, value.installers[0]] }),
    value => ({ ...value, installers: [{ ...value.installers[0], baseCheckerSha256: '0'.repeat(64) }] }),
    value => ({ ...value, integration: { ...value.integration, asset: '../install_desktop.py' } }),
    value => ({ ...value, notes: 123 })
  ]) {
    manifestChange = change;
    replies.push(channel(nextVersion));
    const failed = await window.coreUpgrade.checkUpgrade({ isUserClick: true });
    assert.equal(failed.status, 'error');
    assert(['EPROTO', 'EBASE'].includes(failed.error.code));
  }
  manifestChange = value => value;
  signatureCorrupt = true;
  replies.push(channel(nextVersion));
  assert.equal((await window.coreUpgrade.checkUpgrade({ isUserClick: true })).error.code, 'ESIGNATURE');
  signatureCorrupt = false;
  assert.equal(nativeInstalls, beforeInstall, 'Failed signatures/compatibility cannot reach native execution');
  assert.equal(normalExits, 0, 'Checking never exits the application');
  choices.push(2);
  replies.push(channel(nextVersion));
  const staged = await window.coreUpgrade.checkUpgrade({ isUserClick: true });
  assert.equal(staged.status, 'staged', 'Staging is not installation success');
  assert.equal(staged.action, 'restart-required');
  assert.equal(nativeInstalls, beforeInstall + 1);
  assert.equal(normalExits, 1, 'The dedicated native action requests the real renderer exit provider');
  ++groups;

  const timeout = await manual({ hang: true }, 'error');
  assert.equal(timeout.error.code, 'ETIMEDOUT');
  assert(requests.at(-1).aborted);
  replies.push({ hang: true });
  const canceled = window.coreUpgrade.checkUpgrade({ entry: 'startup' });
  contents.emit('did-start-navigation', {}, 'about:blank', false, true);
  assert.equal((await canceled).error.code, 'ECANCELED');
  assert(requests.at(-1).aborted);
  ++groups;

  for (const request of requests) {
    assert(request.options.url === product.channelManifest ||
      new RegExp('^https://github\\.com/jiwangyihao/welink-native-linux/releases/download/r' + product.versionMajor + '\\.[0-9]+/native-update\\.(json|sig)$').test(request.options.url));
    assert.equal(request.options.session, contents.session);
    assert.equal(request.options.redirect, 'manual');
    assert.equal(request.options.credentials, 'omit');
    assert.equal(request.options.useSessionCookies, false);
  }
  assert(uiLoading.length > 0 && uiLoading.every(value => value === false));
  assert.equal(replies.length, 0);
  console.log(JSON.stringify({ status: 'passed', groups, requests: requests.length,
    boundary: 'Real assembled consumers and native IPC; deterministic Electron I/O fixtures, not live network or desktop evidence.' }));
}
run().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => {
  provider.dispose();
  fs.closeSync(profileGate.fd);
  fs.rmSync(temp, { recursive: true, force: true });
});
