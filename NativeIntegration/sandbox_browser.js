'use strict';
(() => {
  const data = window.desktopBootstrap;
  if (!data) throw new Error('Missing desktop configuration');
  const { root } = data;
  const env = { ...data.env, APPDATA: data.env._USER_DEFINED_APPDATA };
  window.global = window;
  window.process = { env, platform: 'linux', arch: 'ia32', type: 'renderer',
    resourcesPath: root.slice(0, root.lastIndexOf('/')), execPath: data.execPath };
  window.__dirname = data.plugin ? root + '/plugin/' + data.plugin.slice(0, data.plugin.lastIndexOf('/')) : root + '/pedestal';
  function join(...parts) {
    const name = parts.filter(Boolean).join('/');
    const result = [];
    for (const part of name.split('/')) {
      if (!part || part === '.') continue;
      if (part === '..' && result.length && result.at(-1) !== '..') result.pop();
      else if (part !== '..' || !name.startsWith('/')) result.push(part);
    }
    return ((name.startsWith('/') ? '/' : '') + result.join('/')) || '.';
  }
  const path = { sep: '/', delimiter: ':', join,
    resolve(...parts) { return parts.reduce((base, part) => join(part.startsWith('/') ? '' : base, part), root); },
    dirname(name) { const i = name.lastIndexOf('/'); return i < 0 ? '.' : name.slice(0, i) || '/'; },
    basename(name) { return name.split('/').pop(); } };
  const Events = window.desktopEvents;
  const ipc = new Events();
  const warn = console.warn.bind(console);
  const denied = new Set();
  ipc.invoke = async (channel, request) => {
    const operation = request?.moduleList?.join('.') || channel;
    if (operation === 'app.getPath' && request.args?.length === 1 &&
        Object.hasOwn(desktopPlatform.directories, request.args[0])) return desktopPlatform.directories[request.args[0]];
    warn('Denied desktop invocation', operation);
    throw new DOMException('Desktop invocation not permitted', 'NotAllowedError');
  };
  ipc.send = (channel, request) => {
    if (channel === 'ipc:local_zoomFactor') return desktopZoom.set(Number(request.zoomFactor || 1));
    if (channel === 'ipc:send_to_main_proc_route_change') return desktopPlatform.loginRoute(request.route);
    if (channel === 'getIsDevMode' && request === false) return desktopPlatform.production();
    if (channel === 'startNetworkChangeListener') return desktopPlatform.network(value => ipc.emit('networkChange', null, value));
    if (channel === 'ipc:send_to_main_proc_for_request') {
      const schema = String(request.schema).split('?')[0];
      if (!data.plugin && ['ui://conference/main', 'ui://oneWiFi/main', 'method://hwaUt/addHwaUtData'].includes(schema)) {
        const result = schema === 'ui://conference/main' ? desktopPlatform.conference() :
          schema === 'ui://oneWiFi/main' ? desktopPlatform.wifi() : desktopPlatform.usage(request.payload?.eventId);
        const reply = response => ipc.emit(request.requestId, null, { requestId: request.requestId, response });
        result.then(reply, () => reply({ result: -1, reason: 'Plugin unavailable' }));
        return;
      }
      if (schema === 'method://mainprocess/setLoginPagePosition') {
        desktopPlatform.resize().then(response => ipc.emit(request.requestId, null, { requestId: request.requestId, response }));
        return;
      }
      if (!denied.has(schema)) {
        denied.add(schema);
        warn('Denied desktop request', schema);
      }
      queueMicrotask(() => ipc.emit(request.requestId, null, {
        requestId: request.requestId, response: { result: -1, reason: 'Not permitted' }
      }));
      return;
    }
    throw new Error('Unsupported desktop channel: ' + channel);
  };
  const webFrame = { setVisualZoomLevelLimits(min, max) {
    if (min !== 1 || max !== 1) throw new RangeError('Invalid zoom limits');
    return desktopZoom.lock();
  } };
  // Retain severity counts only. Renderer log arguments can contain private data.
  const levels = new Map();
  window.desktopLog = {
    configure({ categories }) {
      for (const name of Object.keys(categories)) if (!levels.has(name)) levels.set(name, new Map());
    },
    getLogger(name = 'default') {
      const context = new Map();
      const logger = { addContext(key, value) { context.set(key, value); } };
      for (const level of ['trace', 'debug', 'info', 'warn', 'error', 'fatal']) {
        logger[level] = () => {
          const counts = levels.get(name);
          if (!counts) throw new Error('Unregistered log category');
          const key = [context.get('module'), level].join(':');
          counts.set(key, (counts.get(key) || 0) + 1);
        };
      }
      return logger;
    }
  };
  const config = root + '/pedestal/resources/config/';
  function forbidden() { throw new DOMException('Host operation denied', 'NotAllowedError'); }
  const modules = new Map([
    ['./resources/language/i18n', {
      getLanguage: code => wifiLanguages[code]?.(), getExistLangs: () => data.languages
    }],
    ['querystring', {
      parse(text) {
        const values = Object.create(null);
        for (const [key, value] of new URLSearchParams(text)) {
          values[key] = key in values ? [].concat(values[key], value) : value;
        }
        return values;
      },
      stringify(values) {
        const pairs = [];
        for (const [key, value] of Object.entries(values)) {
          for (const item of [].concat(value)) pairs.push(encodeURIComponent(key) + '=' + encodeURIComponent(item ?? ''));
        }
        return pairs.join('&');
      },
      escape: encodeURIComponent, unescape: decodeURIComponent
    }],
    ['child_process', Object.freeze({ exec: forbidden, execFile: forbidden, spawn: forbidden,
      execSync: forbidden, spawnSync: forbidden, fork: forbidden })],
    ['net', Object.freeze({ createServer: forbidden, connect: forbidden, Socket: forbidden })],
    [root + '/pedestal/resources/language/i18n', {
      getLanguage: code => desktopLanguages[code]?.(), getExistLangs: () => data.languages
    }],
    ['constants', Object.freeze({ O_RDONLY: 0, O_WRONLY: 1, O_RDWR: 2 })],
    [root + '/native/update_renderer.js', { async unsupportedAsync() {
      throw Object.assign(new Error('Windows installer unavailable on Linux'), { code: 'ENOTSUP' });
    } }],
    ['fs', {
      constants: Object.freeze({ F_OK: 0, R_OK: 4 }),
      existsSync(name) { return assets.has(name); },
      access(name, mode, callback) {
        if (typeof mode === 'function') { callback = mode; mode = 0; }
        if (typeof callback !== 'function') throw new TypeError('Resource access requires a callback');
        const error = (mode === 0 || mode === 4) && assets.has(name) ? null :
          Object.assign(new Error('Resource not permitted'), { code: 'EACCES' });
        queueMicrotask(() => callback(error));
      }
    }],
    ['util', { isNullOrUndefined: value => value == null }],
    ['path', path], ['events', Events], ['electron', { ipcRenderer: ipc, webFrame }],
    ['crypto', { randomFillSync: bytes => crypto.getRandomValues(bytes) }],
    ['os', { platform: () => 'linux', arch: () => 'ia32', release: () => data.release, EOL: '\n' }],
    [config + 'moduleConfig.js', structuredClone(data.modules)],
    [config + 'userConfig.json', structuredClone(data.client)],
    [config + 'serverConfig.json', structuredClone(data.server)]
  ]);
  const assets = new Set([...modules.keys()].filter(name => name.startsWith(config)));
  window.desktopCommand = async (service, data) => {
    if (service === 'common_utils_send_msg' && data.cmd === 2) return desktopPlatform.registry();
    if (service === 'tup_sqlite_send_msg' && data.cmd === 79) return desktopPlatform.storage();
    if (service === 'common_utils_send_msg' && data.cmd === 7) return desktopPlatform.device();
    if (service === 'welink_login_send_msg' && data.cmd === 12) return desktopPlatform.locale(data.param.language);
    if (service === 'tup_sqlite_send_msg' && data.cmd === 1 && data.param?._useraccount === 'public') return desktopPlatform.openPublic();
    if (service === 'tup_sqlite_send_msg' && data.cmd === 80) return desktopPlatform.integrity();
    const code = Number.isSafeInteger(data.cmd) ? data.cmd : 'invalid';
    warn('Denied desktop operation', service, code);
    throw new DOMException('Desktop operation not permitted', 'NotAllowedError');
  };
  window.require = name => {
    if (name === root + '/native/update_renderer' && window.desktopUpdate) return window.desktopUpdate;
    if (name === root + '/native/platform' || name === root + '/native/platform.js') return window.desktopPlatformAdapter;
    if (!modules.has(name)) {
      const id = typeof name === 'string' && /^[a-z_]+$/.test(name) ? name : 'external';
      const error = new Error('Unsupported desktop module: ' + id);
      warn(error.stack.replace(/file:.*?\//g, '/').split('\n').slice(0, 6).join(' '));
      throw error;
    }
    return modules.get(name);
  };
})();
