'use strict';
const path = require('path');
const { pathToFileURL } = require('url');

module.exports = function installConference({ app, ipcMain }, root, owned) {
  const entry = pathToFileURL(path.join(root, 'plugin/conference/dist/hwmService.html')).href;
  const native = require('./ffi');
  let library, binding, owner, callback, current;
  function live(frame) {
    return frame && !frame.detached && frame.url.split(/[?#]/, 1)[0] === entry;
  }
  function start(frame) {
    if (owner === frame) return;
    if (live(owner)) throw new Error('Conference service already owned');
    if (!library) {
      const ffi = require(path.join(root, 'libraries/node_extends/node-ffi/ffi-napi'));
      library = ffi.Library('meeting_adapter.dll.so', {
        js2c_sendmsg: ['int', ['string']], set_c2js_callback: ['int', ['pointer']],
        init_config: ['int', ['string']]
      });
      callback = ffi.Callback('void', ['string'], raw => {
        const message = JSON.parse(raw);
        if (current && message.sno === current.sno && !message.notify) current.reply = message;
        else if (live(owner)) owner.send('welink:conference-notify', message);
      });
    }
    const directory = path.join(app.getPath('logs'), 'conference');
    const status = library.init_config(JSON.stringify({ param: { nativelogpath: directory } }));
    if (status !== 0) throw new Error('Meeting log configuration failed: ' + status);
    if (!native.isStarted('meeting_adapter') && library.set_c2js_callback(callback) !== 2)
      throw new Error('Meeting callback registration failed');
    binding = native.meetingBindings();
    owner = frame;
  }
  function execute(frame, action, value) {
    if (action === 'start') {
      start(frame);
      return binding.deviceId();
    }
    if (owner !== frame || !native.isStarted('meeting_adapter')) throw new Error('Conference owner retired');
    switch (action) {
      case 'configure': return binding.initializeAuth(value);
      case 'engine': return binding.webState(value);
      case 'reset': return binding.resetAuth();
      case 'request': {
        const { cmd, sno, param } = value;
        if (![50, 1001, 1030, 1032].includes(cmd) || !Number.isSafeInteger(sno) || sno < 1)
          throw new Error('Invalid conference operation');
        // The adapter acknowledges synchronously, even when completion is queued.
        current = { sno };
        try {
          const result = library.js2c_sendmsg(JSON.stringify({ cmd, sno, param }));
          if (!current.reply) throw new Error('Missing meeting acknowledgement: ' + result);
          return current.reply;
        } finally { current = null; }
      }
      default: throw new Error('Unknown conference operation');
    }
  }
  ipcMain.on('welink:conference-native', (event, action, value, ...rest) => {
    const frame = event.senderFrame;
    if (rest.length || !owned.has(event.sender) || frame !== event.sender.mainFrame || !live(frame)) {
      event.returnValue = null;
      return;
    }
    try {
      const first = action === 'start' && owner !== frame;
      const result = execute(frame, action, value);
      if (first) {
        const contents = event.sender;
        function release() {
          contents.removeListener('destroyed', release);
          contents.removeListener('render-process-gone', release);
          contents.removeListener('did-start-navigation', navigate);
          if (owner !== frame) return;
          owner = null;
          binding.resetAuth();
        }
        function navigate(_event, url, inPlace, mainFrame) {
          if (typeof url === 'object' ? url.isMainFrame && !url.isSameDocument : mainFrame && !inPlace) release();
        }
        contents.once('destroyed', release);
        contents.once('render-process-gone', release);
        contents.on('did-start-navigation', navigate);
      }
      event.returnValue = { result };
    } catch (error) { event.returnValue = { error: error.message }; }
  });
  app.once('will-quit', () => { if (binding) native.stopAll(); });
};
