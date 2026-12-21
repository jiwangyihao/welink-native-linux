'use strict';
const { contextBridge, ipcRenderer, webFrame } = require('electron');
if (process.isMainFrame && process.sandboxed && location.protocol === 'file:') {
  const data = ipcRenderer.sendSync('welink:pedestal-bootstrap');
  if (!data) throw new Error('Rejected desktop bootstrap');
  contextBridge.exposeInMainWorld('desktopBootstrap', data);
  if (!data.plugin || data.plugin === 'conference/dist/hwmService.html') {
    contextBridge.exposeInMainWorld('desktopHttp', {
      async configure() {
        const result = await ipcRenderer.invoke('welink:desktop-configure-http');
        console.info('Desktop HTTP configuration result', result);
        return result;
      }
    });
  }
  if (data.plugin) return;
  const channel = 'welink-native-platform-v1';
  const unpack = reply => {
    if (!reply?.ok) throw new Error(reply?.error?.code || 'Platform request failed');
    return reply.value;
  };
  const { owner, paths } = unpack(ipcRenderer.sendSync(channel, { operation: 'register' }));
  const read = (operation, args) => unpack(ipcRenderer.sendSync(channel, { owner, operation, args }));
  const change = (operation, args) => ipcRenderer.invoke(channel, { owner, operation, args }).then(unpack);
  function plugin(schema, eventId) {
    const id = 'requestId-' + crypto.randomUUID();
    return new Promise((resolve, reject) => {
      function receive(_event, reply) {
        clearTimeout(timer);
        resolve(reply?.response);
      }
      const timer = setTimeout(() => {
        ipcRenderer.removeListener(id, receive);
        reject(new Error('Plugin response timeout'));
      }, 8000);
      ipcRenderer.once(id, receive);
      ipcRenderer.send('welink:desktop-plugin', id, schema, eventId);
    });
  }
  let imListener;
  function detachIm() {
    if (imListener) ipcRenderer.removeListener('welink:desktop-im-event', imListener);
    imListener = null;
  }
  contextBridge.exposeInMainWorld('desktopPlatform', {
    async startIm(receive) {
      if (imListener || typeof receive !== 'function') throw new Error('Invalid IM subscription');
      imListener = (_event, service, text, type) => receive(service, text, type);
      ipcRenderer.on('welink:desktop-im-event', imListener);
      try {
        const receipt = await ipcRenderer.invoke('welink:desktop-im-start');
        console.info('Desktop IM initialization result', receipt.result);
        if (receipt.result !== 0) detachIm();
        return receipt;
      } catch (error) {
        detachIm();
        throw error;
      }
    },
    stopIm() {
      detachIm();
      return ipcRenderer.sendSync('welink:desktop-im-stop');
    },
    loginRoute(route) {
      if (!['', 'login', 'login/WPFirstTimeAuthentication/empty'].includes(route)) throw new Error('Invalid route');
      ipcRenderer.send('ipc:send_to_main_proc_route_change', { route });
    },
    conference: () => plugin('ui://conference/main'),
    wifi: () => plugin('ui://oneWiFi/main'),
    usage: id => plugin('method://hwaUt/addHwaUtData', id),
    production() { ipcRenderer.send('getIsDevMode', false); },
    network(listener) {
      if (typeof listener !== 'function') throw new TypeError('Invalid network listener');
      ipcRenderer.on('networkChange', (_event, value) => listener(value));
      ipcRenderer.send('startNetworkChangeListener');
    },
    directories: { appData: paths.profileRoot, userData: paths.userData, logs: paths.logs, exe: paths.execPath },
    checkUpdate: manual => change('update-check', { manual: manual === true, locale: navigator.language.slice(0, 32) }),
    tenant: () => ipcRenderer.invoke('welink:desktop-tenant'),
    registry: () => ipcRenderer.invoke('welink:desktop-registry'),
    storage: () => ipcRenderer.invoke('welink:desktop-storage'),
    paths: { appRoot: paths.appRoot, execPath: paths.execPath, certificate: paths.certificate,
      kmc: paths.kmc, installVerify: paths.installVerify },
    device: () => ipcRenderer.invoke('welink:desktop-device'),
    locale: language => ipcRenderer.invoke('welink:desktop-locale', language),
    openPublic: () => ipcRenderer.invoke('welink:desktop-open-public'),
    integrity: () => ipcRenderer.invoke('welink:desktop-integrity'),
    language(code) {
      if (code !== '1033' && code !== '2052') throw new RangeError('Invalid language');
      const appName = code === '2052' ? data.client.NEW_APP_CHINEASE_NAME : data.client.NEW_APP_NAME;
      return read('language', { code, appName: appName || 'WeLink' });
    },
    theme: () => read('theme'),
    capabilities: () => read('capabilities'),
    autostart: () => read('autostart-get'),
    disableShortcuts: () => read('window-disable-shortcuts'),
    show: () => change('window-show', {}),
    hide: () => change('window-hide', {}),
    minimum: () => change('window-minimum', { width: 1060, height: 704 }),
    resize: () => change('window-resize', { width: 1060, height: 704, isRestore: false })
  });
  contextBridge.exposeInMainWorld('desktopZoom', {
    lock() { return webFrame.setVisualZoomLevelLimits(1, 1); },
    set(value) {
      if (!Number.isFinite(value) || value < 0.5 || value > 2) throw new RangeError('Invalid desktop zoom');
      webFrame.setZoomFactor(value);
    }
  });
}
