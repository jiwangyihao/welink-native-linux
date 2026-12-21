'use strict';
const path = require('path');
const { pathToFileURL } = require('url');
const os = require('os');

module.exports = function createSandbox({ ipcMain }, root) {
  const owned = new WeakSet();
  const entry = pathToFileURL(path.join(root, 'pedestal/index.html')).href;
  const plugins = new Map(['hwaUt/dist/index.html', 'OneWIFI/dist/index.html',
    'conference/dist/index.html', 'conference/dist/hwmService.html'].map(file =>
      [pathToFileURL(path.join(root, 'plugin', file)).href, file]));
  const original = path.join(root, 'pedestal/js/viewruntime.js');
  function trusted(event, target = entry) {
    const frame = event.senderFrame;
    return owned.has(event.sender) && frame && frame === event.sender.mainFrame &&
      frame.url.split(/[?#]/, 1)[0] === target;
  }
  const servicePage = pathToFileURL(path.join(root, 'plugin/conference/dist/hwmService.html')).href;
  const { app } = require('electron');
  const { APP_ID } = require(path.join(root, 'pedestal/resources/config/userConfig.json'));
  const directory = APP_ID === 'cn.edu.hit.welink' ? APP_ID : 'WeLink';
  const host = { app, ipcMain, base: path.join(app.getPath('appData'), directory) };
  require('./sandbox_services')(host, root, trusted,
    event => trusted(event) || trusted(event, servicePage));
  require('./sandbox_im')(host, root, trusted);
  require('./sandbox_conference')(host, root, owned);
  const catalog = require(path.join(root, 'pedestal/resources/language/i18n.js'));
  ipcMain.on('welink:desktop-plugin', (event, id, schema, eventId, ...rest) => {
    if (!trusted(event) || rest.length || typeof id !== 'string' ||
        !/^requestId-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(id)) return;
    const telemetry = schema === 'method://hwaUt/addHwaUtData';
    if (telemetry ? typeof eventId !== 'string' || !/^[a-zA-Z0-9_.-]{1,100}$/.test(eventId) :
        !['ui://conference/main', 'ui://oneWiFi/main'].includes(schema) || eventId !== undefined) return;
    function route(apiName, target, payload, options) {
      ipcMain.emit('ipc:send_to_main_proc_for_request', event, {
        apiName, schema: target, payload, options, reqViewID: 'pedestal',
        req_view_send: Date.now(), requestId: target === schema ? id : 'requestId-' + require('crypto').randomUUID()
      });
    }
    if (schema === 'ui://conference/main') {
      route('startView', schema, {}, { toShow: false });
      route('callMethod', 'ui://private_conference/hwmService', {});
    } else route(telemetry ? 'callMethod' : 'startView', schema, telemetry ? { eventId } : {});
  });
  ipcMain.on('welink:pedestal-bootstrap', (event, ...args) => {
    const frame = event.senderFrame;
    const plugin = owned.has(event.sender) && frame && frame === event.sender.mainFrame &&
      plugins.get(frame.url.split(/[?#]/, 1)[0]);
    if (args.length || (!plugin && !trusted(event))) {
      event.returnValue = null;
      return;
    }
    const env = {};
    for (const name of ['_USER_DEFINED_APPID', '_USER_DEFINED_APPDATA', '_USER_DEFINED_HOMEDATA',
                        'versionType', 'isSafeFeature', '_APPENV']) env[name] = process.env[name];
    const config = path.join(root, 'pedestal/resources/config');
    event.returnValue = { root, plugin: plugin || null, env, release: os.release(), execPath: process.execPath,
      languages: Object.fromEntries(Object.entries(catalog.getExistLangs()).filter(([, code]) =>
        ['1033', '2052'].includes(String(code)))),
      client: require(path.join(config, 'userConfig.json')),
      server: require(path.join(config, 'serverConfig.json')),
      modules: require(path.join(config, 'moduleConfig.js')) };
  });
  return function create(Target, args) {
    const options = args[0];
    if (options?.webPreferences?.preload !== original) return Reflect.construct(Target, args);
    const webPreferences = { ...options.webPreferences, preload: path.join(__dirname, 'sandbox_preload.js'),
      nodeIntegration: false, nodeIntegrationInSubFrames: false, nodeIntegrationInWorker: false,
      sandbox: true, contextIsolation: true, webSecurity: true, webviewTag: false };
    const owner = new Target({ ...options, webPreferences });
    owned.add(owner.webContents);
    return owner;
  };
};
