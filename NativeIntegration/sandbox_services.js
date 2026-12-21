'use strict';
const path = require('path');

module.exports = function installServices({ app, ipcMain, base }, root, trusted, trustedHttp) {
  const services = new Map();
  let serial = 0;
  function service(library, prefix) {
    if (services.has(library)) return services.get(library);
    const ffi = require(path.join(root, 'libraries/node_extends/node-ffi/ffi-napi'));
    const lib = ffi.Library(library, {
      [prefix + '_init']: ['void', ['pointer']],
      [prefix + '_set_log_path']: ['void', ['string', 'int', 'int', 'int']],
      [prefix + '_send_msg']: ['void', ['string']],
      [prefix + '_shutdown']: ['void', []]
    });
    const pending = new Map();
    const callback = ffi.Callback('void', ['string'], text => {
      const reply = JSON.parse(text);
      const complete = pending.get(reply.sno);
      if (complete) complete(reply);
    });
    lib[prefix + '_set_log_path'](app.getPath('logs'), 2, 5120, 2);
    lib[prefix + '_init'](callback);
    const send = (cmd, param) => new Promise((resolve, reject) => {
      if (pending.size >= 32) throw new Error('Desktop service busy');
      const sno = ++serial;
      const timer = setTimeout(() => { pending.delete(sno); reject(new Error(`Desktop service timeout: ${prefix}/${cmd}`)); }, 5000);
      pending.set(sno, response => { clearTimeout(timer); pending.delete(sno); resolve(response); });
      lib[prefix + '_send_msg'](JSON.stringify({ cmd, sno, param }));
    });
    services.set(library, send);
    return send;
  }
  app.once('will-quit', () => { if (services.size || httpReady) require('./ffi').stopAll(); });
  ipcMain.handle('welink:desktop-registry', (event, ...args) => {
    if (!trusted(event) || args.length) throw new Error('Invalid registry request');
    return common(2, {});
  });
  const sqlite = (cmd, param) => service('sqlite_plugin', 'tup_sqlite')(cmd, param);
  let worker;
  const requests = new Map();
  function common(cmd, { plainText }) {
    if (!worker) {
      worker = require('electron').utilityProcess.fork(path.join(__dirname, 'sandbox_common.js'));
      worker.on('message', reply => requests.get(reply.sno)?.(reply));
      worker.once('exit', () => {
        worker = null;
        for (const complete of requests.values()) complete(null);
      });
    }
    return new Promise((resolve, reject) => {
      if (requests.size >= 32) throw new Error('Utility service busy');
      const sno = ++serial;
      const finish = reply => {
        clearTimeout(timer);
        requests.delete(sno);
        if (reply?.rsp === cmd) resolve(reply);
        else reject(new Error('Utility service unavailable'));
      };
      const timer = setTimeout(() => finish(null), 5000);
      requests.set(sno, finish);
      worker.postMessage({ cmd, sno, plainText });
    });
  }
  app.once('quit', () => worker?.kill());
  let storage;
  async function prepareStorage() {
    const profile = app.getPath('appData');
    const kmcdir = path.join(profile, 'kmc');
    const configured = await sqlite(79, { _dbpath: path.join(base, 'appdata'), _kmcpath: kmcdir });
    if (configured.result !== 0) throw new Error('Database configuration failed');
    const existing = await sqlite(78, {});
    if (existing.result !== 0 || typeof existing.param?.secvalue !== 'string') throw new Error('Invalid storage metadata');
    if (!existing.param.secvalue) {
      const { randomBytes } = require('crypto');
      const plainvalue = randomBytes(32).toString('hex');
      const vecvalue = randomBytes(16).toString('hex');
      const encrypted = await common(106, { kmcdir, plainText: Buffer.from(plainvalue).toString('base64') });
      if (encrypted.result !== 0 || !encrypted.param?.CiperText) throw new Error('Storage protection failed');
      const stored = await sqlite(77, { plainvalue, vecvalue, secvalue: encrypted.param.CiperText + '|' + vecvalue });
      if (stored.result !== 1) throw new Error('Storage initialization failed');
    }
    return configured;
  }
  let httpReady;
  function configureHttp() {
    const ffi = require(path.join(root, 'libraries/node_extends/node-ffi/ffi-napi'));
    const library = ffi.Library('http_with_rs', {
      http_json_init: ['int', ['pointer']],
      http_json_set_log_param: ['int', ['int', 'int', 'string']],
      http_json_call_msg: ['int', ['string']]
    });
    const { RS_ADDRESS } = require(path.join(root, 'pedestal/resources/config/serverConfig.json'));
    return new Promise((resolve, reject) => {
      const callback = ffi.Callback('void', ['string'], text => {
        const reply = JSON.parse(text);
        if (reply.rsp !== 102 || reply.sno !== 1) return;
        clearTimeout(timer);
        resolve(reply.result);
      });
      if (library.http_json_set_log_param(2, 1950, app.getPath('logs')) !== 0 ||
          library.http_json_init(callback) !== 0) throw new Error('HTTP initialization failed');
      const timer = setTimeout(() => reject(new Error('HTTP configuration timeout')), 5000);
      if (library.http_json_call_msg(JSON.stringify({ cmd: 102, sno: 1,
        param: { rs_url: RS_ADDRESS, verify_mode: 1 } })) !== 0) {
        clearTimeout(timer);
        reject(new Error('HTTP configuration rejected'));
      }
    });
  }
  operation('configure-http', () => httpReady ||= configureHttp(), trustedHttp);
  function operation(name, action, authorize = trusted) {
    ipcMain.handle('welink:desktop-' + name, (event, ...args) => {
      if (!authorize(event) || args.length) throw new Error('Invalid desktop request');
      return action();
    });
  }
  const client = require(path.join(root, 'pedestal/resources/config/userConfig.json'));
  if (client.APP_ID === 'cn.edu.hit.welink') {
    // Only the pinned pre-login metadata request. No page-supplied URL,
    // headers, tenant, session cookies or redirects.
    let lookup;
    operation('tenant', () => lookup ||= new Promise((resolve, reject) => {
      const request = require('electron').net.request({ method: 'POST', redirect: 'error',
        url: 'https://api.welink.huaweicloud.com/mcloud/mag/pc/v1/enterprise/auth/info' });
      const timer = setTimeout(() => { request.abort(); reject(new Error('Tenant lookup timed out')); }, 15000);
      request.once('close', () => clearTimeout(timer));
      request.on('error', reject);
      request.on('response', response => {
        const chunks = [];
        let size = 0;
        response.on('error', reject);
        response.on('data', chunk => {
          size += chunk.length;
          if (size > 1048576) {
            request.abort();
            reject(new Error('Oversized tenant response'));
          } else chunks.push(chunk);
        });
        response.once('end', () => {
          if (response.statusCode !== 200) return reject(new Error('Tenant HTTP ' + response.statusCode));
          try { resolve({ recv_body: JSON.parse(Buffer.concat(chunks).toString('utf8')) }); }
          catch (error) { reject(error); }
        });
      });
      request.setHeader('Content-Type', 'application/json');
      request.setHeader('lang', app.getLocale().startsWith('zh') ? 'zh' : 'en');
      request.write(JSON.stringify({ tenantid: client.PRESET_TENANT_ID }));
      request.end();
    }).finally(() => { lookup = null; }));
  }
  operation('device', () => common(7, {}));
  ipcMain.handle('welink:desktop-locale', (event, language, ...rest) => {
    if (!trusted(event) || rest.length || !['zh', 'en'].includes(language)) throw new Error('Invalid locale');
    return service('wk_login', 'welink_login')(12, { language });
  });
  operation('storage', () => storage ||= prepareStorage());
  operation('open-public', async () => {
    await (storage ||= prepareStorage());
    const reply = await sqlite(1, { _dbpath: '0', _useraccount: 'public' });
    if (reply.result !== 0) throw new Error('Public database unavailable');
    return reply;
  });
  operation('integrity', () => sqlite(80, {}));
};
