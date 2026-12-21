'use strict';
const path = require('path');

module.exports = function installIm({ app, ipcMain }, root, trusted) {
  let owner;
  let bindings;
  const shutdown = [];

  function load() {
    const ffi = require(path.join(root, 'libraries/node_extends/node-ffi/ffi-napi'));
    function callback(service) {
      const types = service === 'im' ? ['string', 'int'] : ['string'];
      return ffi.Callback('int', types, (text, type) => {
        if (!owner || !trusted(owner)) return 1;
        owner.senderFrame.send('welink:desktop-im-event', service, text, type);
        return 0;
      });
    }
    const im = ffi.Library('tup_im_logic_api', {
      SetLog: ['int', ['string']], RegistCallBack: ['int', ['pointer']],
      Startup: ['int', []], Shutdown: ['int', []]
    });
    const offline = ffi.Library('tup_offlinefile_logic_api', {
      OfflineFileInitService: ['int', ['string', 'pointer']], OfflineFileShutdown: ['void', []]
    });
    const sqlite = ffi.Library('tup_sqlite_logic_api', {
      InitSqliteService: ['int', ['string', 'string', 'string', 'pointer']], SqliteServiceShutdown: ['void', []]
    });
    const tools = ffi.Library('tup_nativetools_logic_api', {
      NativeToolsInitService: ['int', ['string', 'pointer']], NativeToolsShutdown: ['void', []]
    });
    const archive = ffi.Library('db_import_export_tools', {
      CallBack: ['int', ['pointer']], Shutdown: ['int', []]
    });
    const base = path.join(app.getPath('appData'), 'WeLink');
    const logs = path.join(base, 'log', 'imNew');
    const db = path.join(base, 'appdata', 'IM');
    return [
      [im.SetLog, [path.join(logs, 'tup')]],
      [im.RegistCallBack, [callback('im')]],
      [im.Startup, [], im.Shutdown],
      [offline.OfflineFileInitService, [logs, callback('offline')], offline.OfflineFileShutdown],
      [sqlite.InitSqliteService, [logs, base, db, callback('sqlite')], sqlite.SqliteServiceShutdown],
      [tools.NativeToolsInitService, [logs, callback('tools')], tools.NativeToolsShutdown],
      [archive.CallBack, [callback('archive')], archive.Shutdown]
    ];
  }

  function stop() {
    if (!owner) return;
    const { sender } = owner;
    owner = null;
    sender.removeListener('destroyed', stop);
    sender.removeListener('render-process-gone', stop);
    sender.removeListener('did-navigate', stop);
    let result;
    while (shutdown.length) result = shutdown.pop()();
    return result;
  }

  ipcMain.handle('welink:desktop-im-start', (event, ...args) => {
    if (!trusted(event) || args.length || owner) throw new Error('Invalid IM initialization');
    bindings ||= load();
    const { sender, senderFrame } = event;
    owner = { sender, senderFrame };
    sender.once('destroyed', stop);
    sender.once('render-process-gone', stop);
    sender.once('did-navigate', stop);
    let result;
    try {
      for (const [start, params, close] of bindings) {
        result = start(...params);
        if (result !== 0) {
          console.error('Desktop IM initialization failed', shutdown.length, result);
          stop();
          return { result };
        }
        if (close) shutdown.push(close);
      }
      return { result };
    } catch (error) {
      stop();
      throw error;
    }
  });
  ipcMain.on('welink:desktop-im-stop', (event, ...args) => {
    event.returnValue = trusted(event) && !args.length && owner?.senderFrame === event.senderFrame ? stop() : -1;
  });
  app.once('before-quit', stop);
};
