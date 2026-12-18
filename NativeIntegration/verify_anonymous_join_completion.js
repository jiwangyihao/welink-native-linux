#!/usr/bin/env node
'use strict';

// Execute the ordinary frontend's original completion consumer against the real
// Linux service. Only the external meeting operation and desktop loading surface
// are fixtures; no account, network, native SDK or real meeting is used.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');
const acorn = require('acorn');

if (!process.argv[2]) throw new Error('Pass the prepared ordinary application directory');
const app = path.resolve(process.argv[2]);
const serviceModulePath = require.resolve(path.join(app, 'native/meeting_service.js'));
assert.equal(JSON.parse(fs.readFileSync(path.join(app, 'package.json'), 'utf8')).productName, 'WeLink');
const source = fs.readFileSync(path.join(app, 'plugin/conference/dist/js/bundle.js'), 'utf8');
const consumers = [];
function visit(node) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'VariableDeclarator' &&
      ['ArrowFunctionExpression', 'FunctionExpression'].includes(node.init?.type)) {
    const body = source.slice(node.init.start, node.init.end);
    if (body.includes('enterAnonymousConfWithConfIdResponse callback returned from backend')) consumers.push(body);
  }
  for (const value of Object.values(node)) {
    if (Array.isArray(value)) value.forEach(visit);
    else if (value && typeof value === 'object') visit(value);
  }
}
visit(acorn.parse(source, { ecmaVersion: 'latest' }));
consumers.sort((a, b) => a.length - b.length);
assert(consumers.length && (consumers.length === 1 || consumers[0].length < consumers[1].length),
  'The original anonymous completion consumer was not uniquely identified');
const consumerSource = consumers[0];
const eventName = 'broadcast://private_conference/hwm/notifyCheckAnonymouseJoinConf';
const request = Object.freeze({ conf_id: 'fixture-room', conf_pwd: 'FIXTURE_PRIVATE_VALUE',
  nick_name: 'Regression participant', isopen_mic: false, isopen_cam: false });

function harness(execute) {
  // The production factory is a singleton; each independent UI needs its own module instance.
  delete require.cache[serviceModulePath];
  const { createService } = require(serviceModulePath);
  const ui = { isUserLogined: false, anonymousURLEnterConf: false, sipLoginOnly: true,
    tempsipPasswordErr: true, confState: 0 };
  const serviceState = { isUserLogined: false, confState: 0 };
  let loading = true;
  const notices = [];
  const consume = vm.runInNewContext('(' + consumerSource + ')', {
    Bu: { info() {} },
    Ur: { getStore: key => ui[key], setStore: (key, value) => { ui[key] = value; } },
    constant: { ANONYMOUS_CONF_LOGIN_LOGIC_ERROR_CODE: { SUCCESS: 0 } },
    Pedestal: { callMethod(method) {
      assert.equal(method, 'method://pedestal/closeLoading');
      loading = false;
      return Promise.resolve();
    } },
    np() { throw new Error('This fixture must not enter an authenticated or invitation flow'); },
    Ju() { throw new Error('This fixture must not submit or fabricate a guest password'); }
  });
  const ipc = new EventEmitter();
  const ownerWindow = Object.assign(new EventTarget(), {
    require: () => ({ ipcRenderer: ipc }),
    CustomEvent: class extends Event {
      constructor(type, options) { super(type); this.detail = options.detail; }
    },
    btoa: value => Buffer.from(value).toString('base64')
  });
  const service = createService({ window: ownerWindow, sdk: {},
    getStore: () => ({ getStore: key => key === undefined ? serviceState : serviceState[key],
      setStore: (key, value) => { serviceState[key] = value; } }),
    Pedestal: { async sendBroadcast(event, payload) {
      assert.equal(event, eventName);
      notices.push({ event, payload });
      await consume(payload);
    } }
  });
  service.disconnectAudio = true;
  service.bridge.execute = async (operation, params) => {
    assert.equal(operation, 'conference.joinAnonymous');
    assert.deepEqual(params, { ...request, disconnectAudio: true });
    return execute();
  };
  return { service, ui, serviceState, notices, loading: () => loading };
}

function noInventedMembership(h) {
  assert.equal(h.ui.confState, 0);
  assert.equal(h.serviceState.confState, 0);
  assert.equal(h.serviceState.isUserLogined, false);
  assert.equal(h.service.membership, null);
}

async function rejectedOperation(code, reason) {
  const error = Object.assign(new Error(reason), code === undefined ? {} : { code });
  const h = harness(async () => { throw error; });
  const reply = await h.service.enterAnonymousConfWithConfId(request);
  const expectedCode = code === undefined ? 'MEETING_OPERATION_FAILED' : code;
  assert.equal(reply.result, typeof code === 'number' ? code : 1);
  assert.equal(reply.param.reason_code, expectedCode);
  assert.equal(reply.param.reason, reason);
  assert.equal(h.loading(), false, 'The original renderer remained indefinitely loading');
  assert.equal(h.ui.sipLoginOnly, false);
  assert.equal(h.ui.anonymousConfResponse.returnCode, expectedCode);
  assert.equal(h.notices.length, 1);
  assert.deepEqual(h.notices[0].payload, reply.param);
  assert(!JSON.stringify(h.notices).includes(request.conf_id));
  assert(!JSON.stringify(h.notices).includes(request.conf_pwd));
  noInventedMembership(h);
}

(async () => {
  await rejectedOperation(undefined,
    "Error invoking remote method 'welink-native-meeting-v1': Error: SDK_LOG_UNSAFE_DIRECTORY: The initial meeting SDK log destination was not accepted");
  await rejectedOperation('MEETING_POLICY_NOT_CONFIGURED',
    'Authoritative watermark and UI policies must be applied before meeting content is exposed');
  await rejectedOperation(414100020, 'The external operation rejected the request');

  const accepted = { accepted: true, awaitingLifecycle: true };
  const success = harness(async () => accepted);
  const reply = await success.service.enterAnonymousConfWithConfId(request);
  assert.deepEqual(reply, { result: 0, param: accepted }, 'The public service return contract changed');
  assert.equal(success.loading(), false);
  assert.equal(success.ui.anonymousConfResponse, undefined);
  assert.equal(success.notices.length, 1);
  assert.deepEqual(success.notices[0].payload, { reason_code: 0, reason: '', state: accepted });
  noInventedMembership(success);

  let reject;
  const gate = new Promise((resolve, fail) => { reject = fail; });
  const delayed = harness(() => gate);
  const pending = delayed.service.enterAnonymousConfWithConfId(request);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(delayed.loading(), true, 'A pending operation was incorrectly reported complete');
  assert.equal(delayed.notices.length, 0);
  reject(Object.assign(new Error('The original native session was retired'), { code: 'SESSION_CHANGED' }));
  const retired = await pending;
  assert.equal(retired.param.reason_code, 'SESSION_CHANGED');
  assert.equal(delayed.ui.anonymousConfResponse.returnCode, 'SESSION_CHANGED');
  assert.equal(delayed.loading(), false);
  assert.equal(delayed.notices.length, 1);
  noInventedMembership(delayed);

  console.log('PASS ordinary anonymous completion: real renderer exits loading for original IPC failure, policy failure, numeric rejection, accepted operation and deferred session rejection; no invented authentication or membership.');
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
