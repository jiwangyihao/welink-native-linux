'use strict';
/* Read existing HRTC state through CDP, without injecting a module, installing
 * hooks, dispatching actions, changing devices, creating tracks or navigating.
 * V8 exposes the already-existing native adapter's closure via [[Scopes]].
 * A different app/ABI fails explicitly; Windows native uses the PS collector.
 * Requires Node >=22 with its built-in WebSocket. No relay or dependency install.
 */
const fs = require('node:fs');
const crypto = require('node:crypto');

function need(value, message) { if (!value) throw new Error(message); return value; }
function argsOf(argv) {
  const result = {};
  for (let i = 0; i < argv.length; i += 2) {
    need(['--request', '--out'].includes(argv[i]) && argv[i + 1], 'Usage: node tier0_meeting_collect.cjs --request FILE --out FILE');
    need(!result[argv[i]], 'Duplicate option'); result[argv[i]] = argv[i + 1];
  }
  need(result['--request'] && result['--out'], 'Both --request and --out are required');
  return result;
}
class CDP {
  constructor(socket) {
    this.socket = socket; this.next = 0; this.pending = new Map();
    socket.addEventListener('message', event => {
      let packet;
      try { packet = JSON.parse(event.data); } catch { return; }
      const task = this.pending.get(packet.id);
      if (!task) return;
      this.pending.delete(packet.id); clearTimeout(task.timer);
      if (packet.error) task.reject(new Error(packet.error.message)); else task.resolve(packet.result);
    });
    socket.addEventListener('close', () => {
      for (const task of this.pending.values()) { clearTimeout(task.timer); task.reject(new Error('CDP target closed')); }
      this.pending.clear();
    });
  }
  call(method, params = {}, timeout = 8000) {
    return new Promise((resolve, reject) => {
      const id = ++this.next;
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error('Bounded CDP timeout: ' + method)); }, timeout);
      this.pending.set(id, {resolve, reject, timer});
      try { this.socket.send(JSON.stringify({id, method, params})); }
      catch (error) { this.pending.delete(id); clearTimeout(timer); reject(error); }
    });
  }
}
async function connect(url) {
  need(typeof WebSocket === 'function', 'Node >=22 built-in WebSocket required; nothing is installed automatically');
  const socket = new WebSocket(url);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => { socket.close(); reject(new Error('CDP connect deadline')); }, 5000);
    socket.addEventListener('open', () => { clearTimeout(timer); resolve(); }, {once:true});
    socket.addEventListener('error', () => { clearTimeout(timer); reject(new Error('CDP connect failed')); }, {once:true});
  });
  return new CDP(socket);
}
async function vendorObject(cdp, group) {
  const evaluated = await cdp.call('Runtime.evaluate', {
    expression: 'window.__welinkNativeMeeting && window.__welinkNativeMeeting.invoke', objectGroup: group,
    silent: true, returnByValue: false, throwOnSideEffect: true
  });
  need(!evaluated.exceptionDetails && evaluated.result.type === 'function',
    'Pinned native HRTC adapter absent. Use windows-native for a native app; no invented backend.');
  const props = await cdp.call('Runtime.getProperties', {objectId: evaluated.result.objectId, ownProperties: true});
  const scopes = need(props.internalProperties?.find(item => item.name === '[[Scopes]]')?.value?.objectId,
    'V8 does not expose the existing adapter closure; collection cannot infer vendor state');
  const entries = await cdp.call('Runtime.getProperties', {objectId: scopes, ownProperties: true});
  for (const scope of entries.result) {
    if (!/^\d+$/.test(scope.name) || !scope.value?.objectId) continue;
    const values = await cdp.call('Runtime.getProperties', {objectId: scope.value.objectId, ownProperties: true});
    const vendor = values.result.find(item => item.name === 'vendor')?.value;
    if (vendor?.objectId && vendor.subtype !== 'null') return vendor.objectId;
  }
  throw new Error('Initialized vendor store is unavailable in the actual adapter closure');
}

async function sampleVendor() {
  // `this` is the existing initialized vendor binding, not a copied or replaced store.
  const fail = message => { throw new Error(message); };
  if (!Array.from(document.scripts).some(script => {
    try { const u = new URL(script.src); return u.origin === location.origin && u.pathname === '/webrtc/static/js/main.3ee85ed7.js'; }
    catch { return false; }
  })) fail('Pinned vendor main asset is absent');
  if (!this.store || typeof this.store.getState !== 'function' || !this.selectors) fail('Vendor state ABI changed');
  const reply = await window.__welinkNativeMeeting.invoke('state.get');
  if (!reply?.ok) fail('Actual state.get failed: ' + (reply?.error?.code || 'no reply'));
  const snapshot = reply.data, state = this.store.getState(), selectors = this.selectors;
  const media = selectors.selectRtc(state), client = media?.rtcClient;
  const own = selectors.selectOwn(state) || {};
  const roster = Object.values({...selectors.selectParticipants(state), ...selectors.selectAudiences(state)})
    .map(item => String(item.pid)).sort();
  const info = selectors.selectConfInitData(state) || {};
  const base = {
    at: Date.now() / 1000, document: performance.timeOrigin, origin: location.origin,
    joined: snapshot.joined === true, room_joined: snapshot.roomJoined === true,
    connection: snapshot.connection, meeting_id: String(info.conferenceID || ''),
    self_participant_id: String(info.participantID || ''), own_selector_id: String(own.id || ''),
    session_key: snapshot.sessionKey, rtc_user_id: client?.userInfo?.userId == null ? '' : String(client.userInfo.userId),
    roster, selected_devices: snapshot.selectedDevices || {}, inbound: [], outbound: [], limitations: []
  };
  if (!client) { base.limitations.push('No real RTC client; Join request is not membership'); return base; }
  const manager = client.connectionsManager;
  if (!(manager?.peerConnections instanceof Map) || typeof client.remoteUserManager?.getAllUserStreamsByType !== 'function')
    fail('Pinned HRTC receiver/remote-user ABI is unavailable');
  const remoteUsers = client.remoteUserManager.getAllUserStreamsByType(client.roomId, null, null);
  const fields = ['id','timestamp','type','kind','mediaType','ssrc','trackIdentifier','bytesReceived','packetsReceived',
    'packetsLost','totalAudioEnergy','totalSamplesDuration','totalSamplesReceived','framesDecoded','framesReceived',
    'frameWidth','frameHeight','bytesSent','packetsSent','framesEncoded','transportId','selectedCandidatePairId',
    'remoteCandidateId','localCandidateId','dtlsState','state','nominated','address','ip','protocol','candidateType'];
  const sanitize = report => Object.fromEntries(fields.filter(key => report[key] !== undefined).map(key => [key, report[key]]));
  function transport(report, all) {
    const t = all.get(report.transportId), pair = all.get(t?.selectedCandidatePairId), remote = all.get(pair?.remoteCandidateId);
    return {dtls_state:t?.dtlsState, pair_state:pair?.state, nominated:pair?.nominated === true,
      remote_address:remote?.address || remote?.ip || '', remote_candidate_type:remote?.candidateType};
  }
  function surfaces(track) {
    return Array.from(document.querySelectorAll('video')).map((element, index) => {
      if (!element.srcObject?.getVideoTracks?.().some(item => item === track || item.id === track.id)) return null;
      const rect = element.getBoundingClientRect(), style = getComputedStyle(element);
      const visible = style.visibility === 'visible' && style.display !== 'none' && Number(style.opacity) > 0 &&
        rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 && rect.left < innerWidth && rect.top < innerHeight;
      return {element:'video:' + index, visible, paused:element.paused, width:element.videoWidth,
        height:element.videoHeight, frames:element.getVideoPlaybackQuality?.().totalVideoFrames,
        ready_state:element.readyState, current_time:element.currentTime};
    }).filter(Boolean);
  }
  for (const [streamType, entry] of manager.peerConnections) {
    const pc = entry?.connection;
    if (!pc || typeof pc.getStats !== 'function' || typeof pc.getReceivers !== 'function') continue;
    const all = await pc.getStats();
    for (const receiver of pc.getReceivers()) {
      const track = receiver.track;
      if (!track || typeof receiver.getStats !== 'function') continue;
      const reports = await receiver.getStats();
      for (const report of reports.values()) {
        if (report.type !== 'inbound-rtp' || (report.kind || report.mediaType) !== track.kind) continue;
        const bindings = [];
        for (const user of remoteUsers) {
          const source = streamType === 'main' ? user.mainStream : streamType === 'aux' ? user.auxStream : null;
          const stream = source?.remoteStream;
          if (!stream || !source.tracks?.some(item => String(item.ssrc) === String(report.ssrc))) continue;
          const peerTrack = track.kind === 'audio' ? stream.getAudioTrack?.() : stream.getVideoTrack?.();
          const details = stream.getStatInfo?.();
          if (peerTrack?.id !== track.id || details?.isRemote_ !== true || String(stream.getUserId?.()) !== String(user.userId)) continue;
          bindings.push(String(user.userId));
        }
        if (bindings.length !== 1) { base.limitations.push('Unattributable/mixed incoming ' + track.kind + ' SSRC ' + report.ssrc); continue; }
        base.inbound.push({...sanitize(report), stats_type:report.type, kind:track.kind, track_id:track.id,
          rtc_user_id:bindings[0], remote:true, binding:'hrtc-user-ssrc-receiver-track', ready_state:track.readyState,
          transport:transport(report, all), surfaces:track.kind === 'video' ? surfaces(track) : []});
      }
    }
    for (const sender of pc.getSenders()) {
      const track = sender.track;
      if (!track || typeof sender.getStats !== 'function') continue;
      const local = streamType === 'main' ? media.localStream : media.localAuxStream;
      const selectedTrack = track.kind === 'audio' ? local?.getAudioTrack?.() : local?.getVideoTrack?.();
      if (selectedTrack?.id !== track.id || local?.getStatInfo?.()?.isRemote_ !== false) continue;
      const reports = await sender.getStats();
      for (const report of reports.values()) if (report.type === 'outbound-rtp' && (report.kind || report.mediaType) === track.kind) {
        base.outbound.push({...sanitize(report), kind:track.kind, track_id:track.id, rtc_user_id:base.rtc_user_id,
          local:true, ready_state:track.readyState, enabled:track.enabled,
          device_id:track.getSettings?.().deviceId || '', stream_type:streamType});
      }
    }
  }
  base.at = Date.now() / 1000;
  return base;
}

async function collectSamples(cdp, group, seconds) {
  const vendor = await vendorObject(cdp, group), samples = [];
  for (let index = 0; index < 2; index++) {
    if (index) await new Promise(resolve => setTimeout(resolve, seconds * 1000));
    const reply = await cdp.call('Runtime.callFunctionOn', {objectId:vendor,
      functionDeclaration:sampleVendor.toString(), awaitPromise:true, returnByValue:true, objectGroup:group, silent:true});
    need(!reply.exceptionDetails, 'Actual app observation failed: ' + (reply.exceptionDetails?.exception?.description || 'ABI unavailable'));
    need(reply.result?.value, 'Actual app observation returned no data');
    samples.push(reply.result.value);
  }
  need(samples[0].document === samples[1].document && samples[0].origin === samples[1].origin,
    'Meeting document changed during observation');
  return samples;
}

function electronWebContentsId(request) {
  if (!Object.hasOwn(request, 'electron_web_contents_id')) return null;
  return need(Number.isSafeInteger(request.electron_web_contents_id) && request.electron_web_contents_id > 0,
    'electron_web_contents_id must be an explicit positive integer') && request.electron_web_contents_id;
}

function selectTarget(request, endpoint, targets) {
  const electron = electronWebContentsId(request) !== null;
  need(Array.isArray(targets), 'CDP target inventory is not an array');
  const matches = targets.filter(item => item.id === request.target_id);
  const target = need(matches[0], 'Exact requested CDP target is absent; no guessed target');
  if (electron) {
    need(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(request.target_id) && matches.length === 1,
      'Explicit Electron inspector target UUID must identify exactly one target');
    need(target.type === 'node', 'Explicit Electron transport requires the main Node inspector target');
    const origin = new URL(request.meeting_origin);
    need(origin.protocol === 'https:' && origin.origin === request.meeting_origin,
      'Explicit Electron meeting origin must be an exact HTTPS origin');
  } else {
    need(new URL(target.url).origin === request.meeting_origin, 'Target is not the configured actual meeting origin');
  }
  const socketUrl = new URL(need(target.webSocketDebuggerUrl, 'Target cannot expose read-only CDP'));
  need(socketUrl.protocol === 'ws:' && socketUrl.hostname === endpoint.hostname && socketUrl.port === endpoint.port &&
    !socketUrl.username && !socketUrl.password && !socketUrl.search && !socketUrl.hash,
    'CDP target redirected away from the explicitly supplied local endpoint');
  if (electron) need(socketUrl.pathname === '/' + request.target_id, 'Inspector WebSocket path is not the exact target UUID');
  return {target, socketUrl};
}

// Runs only in a temporary inspector evaluation. It loads no collector module,
// stores no application globals, and observes debugger transport events only.
async function observeElectron(request, group) {
  need(process.platform === 'linux', 'Exact Electron inspector process lifetime observation requires Linux /proc');
  need(process.type === 'browser' && process.versions.electron && process.mainModule?.require,
    'Inspector is not the existing Electron main process');
  const {app, webContents} = process.mainModule.require('electron');
  const procfs = process.mainModule.require('node:fs');
  const expected = request.identity.process;
  need(process.pid === expected.pid, 'Inspector main process PID does not match the observed listener');
  const contents = need(webContents.fromId(request.electron_web_contents_id), 'Exact requested webContents is absent');
  const debuggerApi = need(contents.debugger, 'Requested webContents debugger is unavailable');
  need(['attach','detach','isAttached','sendCommand','on','removeListener'].every(name => typeof debuggerApi[name] === 'function'),
    'Requested webContents debugger API is unavailable');
  need(!debuggerApi.isAttached(), 'Requested webContents debugger is already attached; existing debugging is not disturbed');
  let owned = false, invalidated = '', frameId = '', loaderId = '', failure, result;
  const cleanup = {attached_by_collector:false, object_group_released:false, detached:false};
  const deadline = Date.now() + request.seconds * 1000 + 15000;
  function readProcess(pid, metrics, type) {
    need(Number.isSafeInteger(pid) && pid > 0, 'Actual Electron process PID is unavailable');
    const matching = metrics.filter(item => item.pid === pid);
    need(matching.length === 1 && matching[0].type === type && Number.isFinite(matching[0].creationTime) && matching[0].creationTime > 0,
      'Actual Electron process lifetime metrics are unavailable');
    const root = '/proc/' + pid;
    const start = () => {
      const stat = procfs.readFileSync(root + '/stat', 'utf8');
      need(stat.startsWith(pid + ' ('), 'Actual process stat identity changed');
      return need(stat.slice(stat.lastIndexOf(')') + 2).trim().split(/\s+/)[19], 'Actual process start lifetime is unavailable');
    };
    const startId = start();
    need(/^[1-9][0-9]*$/.test(startId), 'Actual process start lifetime is invalid');
    const value = {pid, start_id:startId, executable:procfs.readlinkSync(root + '/exe'),
      uid:procfs.statSync(root).uid, network_namespace:procfs.readlinkSync(root + '/ns/net'),
      creation_time_ms:matching[0].creationTime};
    need(start() === startId, 'Actual process lifetime changed while observing identity');
    return value;
  }
  function identity() {
    need(!invalidated, invalidated);
    need(!contents.isDestroyed() && webContents.fromId(request.electron_web_contents_id) === contents &&
      contents.id === request.electron_web_contents_id, 'Requested webContents was destroyed or replaced');
    need(!contents.isLoadingMainFrame(), 'Meeting navigation is in progress');
    const url = contents.getURL(), origin = new URL(url).origin;
    need(origin === request.meeting_origin, 'webContents is not the configured actual meeting origin');
    const metrics = app.getAppMetrics();
    const main = readProcess(process.pid, metrics, 'Browser');
    need(['pid','start_id','executable','uid','network_namespace'].every(key => main[key] === expected[key]),
      'Inspector main process identity/lifetime does not match the observed listener');
    const renderer = readProcess(contents.getOSProcessId(), metrics, 'Tab');
    need(renderer.pid !== main.pid && renderer.executable === main.executable && renderer.uid === main.uid,
      'Actual renderer is not the bound Electron executable/owner');
    return {web_contents_id:contents.id, url, origin, main_process:main, renderer_process:renderer};
  }
  function onDetach() { owned = false; invalidated ||= 'Collector debugger attachment was detached'; }
  function onMessage(_event, method, params, sessionId) {
    if (sessionId) return;
    if ((method === 'Page.frameNavigated' && !params.frame?.parentId &&
        (!frameId || params.frame.id !== frameId || params.frame.loaderId !== loaderId)) ||
        (['Page.navigatedWithinDocument','Page.frameStartedLoading','Page.frameStartedNavigating','Page.frameDetached'].includes(method) &&
        (!frameId || params.frameId === frameId))) invalidated ||= 'Meeting navigation occurred during observation';
  }
  async function send(method, params = {}, cleaning = false) {
    need(owned && debuggerApi.isAttached(), 'Collector no longer owns the debugger attachment');
    const remaining = cleaning ? 5000 : Math.min(5000, deadline - Date.now());
    need(remaining > 0, 'Bounded Electron observation deadline');
    let timer;
    try {
      return await Promise.race([debuggerApi.sendCommand(method, params), new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('Bounded renderer CDP timeout: ' + method)), remaining);
      })]);
    } finally { clearTimeout(timer); }
  }
  async function binding() {
    const before = identity();
    const tree = await send('Page.getFrameTree');
    need(JSON.stringify(before) === JSON.stringify(identity()), 'Electron process or navigation changed during binding');
    const frame = need(tree.frameTree?.frame, 'Actual main frame is unavailable');
    const url = frame.url + (frame.urlFragment || '');
    need(typeof frame.id === 'string' && frame.id && typeof frame.loaderId === 'string' && frame.loaderId &&
      !frame.parentId && url === before.url && new URL(url).origin === request.meeting_origin,
      'Actual renderer frame/origin does not match the requested webContents');
    return {...before, main_frame:{id:frame.id, loader_id:frame.loaderId, url}};
  }
  // Validate the live target before even attaching; no arbitrary renderer call
  // can pass this transport. The two executable observations are pinned below.
  identity();
  debuggerApi.on('detach', onDetach);
  debuggerApi.on('message', onMessage);
  try {
    debuggerApi.attach('1.3'); owned = true; cleanup.attached_by_collector = true;
    const before = await binding();
    frameId = before.main_frame.id; loaderId = before.main_frame.loader_id;
    await send('Page.enable');
    async function stable() {
      const current = await binding();
      need(JSON.stringify(current) === JSON.stringify(before), 'Electron renderer lifetime or meeting navigation changed during observation');
      return current;
    }
    const cdp = {async call(method, params) {
      const allowed = (method === 'Runtime.evaluate' &&
          params.expression === 'window.__welinkNativeMeeting && window.__welinkNativeMeeting.invoke' &&
          params.objectGroup === group && params.silent === true && params.returnByValue === false && params.throwOnSideEffect === true) ||
        (method === 'Runtime.getProperties' && typeof params.objectId === 'string' && params.ownProperties === true) ||
        (method === 'Runtime.callFunctionOn' && typeof params.objectId === 'string' &&
          params.functionDeclaration === sampleVendor.toString() && params.awaitPromise === true &&
          params.returnByValue === true && params.objectGroup === group && params.silent === true);
      need(allowed, 'Only the pinned read-only HRTC observation commands may cross the debugger transport');
      await stable();
      const reply = await send(method, params);
      await stable();
      return reply;
    }};
    const samples = await collectSamples(cdp, group, request.seconds);
    const after = await stable();
    need(samples.every(sample => sample.origin === request.meeting_origin) && Number.isFinite(samples[0].document) && samples[0].document > 0,
      'Actual RTC samples are not bound to the requested meeting document');
    result = {samples, before, after, debugger_cleanup:cleanup};
  } catch (error) { failure = error; }
  finally {
    try {
      if (owned && debuggerApi.isAttached()) {
        try { await send('Runtime.releaseObjectGroup', {objectGroup:group}, true); cleanup.object_group_released = true; }
        finally {
          // A detach event revokes ownership permanently, even if somebody
          // attaches a new debugger before this finally block runs.
          if (owned && debuggerApi.isAttached()) { debuggerApi.detach(); cleanup.detached = !owned; }
        }
      }
    } catch (error) { failure ||= error; }
    finally {
      debuggerApi.removeListener('detach', onDetach);
      debuggerApi.removeListener('message', onMessage);
    }
  }
  if (failure) throw failure;
  need(cleanup.attached_by_collector && cleanup.object_group_released && cleanup.detached,
    'Owned debugger cleanup was not completed; no successful observation is emitted');
  return result;
}

function electronExpression(request, group) {
  const bound = {identity:{process:request.identity?.process}, meeting_origin:request.meeting_origin,
    electron_web_contents_id:request.electron_web_contents_id, seconds:request.seconds};
  return '(() => { const need = ' + need.toString() + '; const vendorObject = ' + vendorObject.toString() +
    '; const sampleVendor = ' + sampleVendor.toString() + '; const collectSamples = ' + collectSamples.toString() +
    '; return (' + observeElectron.toString() + ')(' + JSON.stringify(bound) + ',' + JSON.stringify(group) + '); })()';
}

async function collectElectron(cdp, request, group, target, socketUrl) {
  const reply = await cdp.call('Runtime.evaluate', {expression:electronExpression(request, group),
    objectGroup:group, awaitPromise:true, returnByValue:true, silent:true}, (request.seconds + 25) * 1000);
  need(!reply.exceptionDetails, 'Actual Electron observation failed: ' +
    (reply.exceptionDetails?.exception?.description || reply.exceptionDetails?.text || 'inspector ABI unavailable'));
  const observed = need(reply.result?.value, 'Actual Electron observation returned no data');
  return {samples:observed.samples, transport:'electron-main-inspector/webContents.debugger',
    electron_web_contents_id:request.electron_web_contents_id,
    target_binding:{inspector_target_id:target.id, inspector_target_type:target.type, inspector_url:target.url,
      inspector_websocket_url:socketUrl.href, before:observed.before, after:observed.after,
      debugger_cleanup:observed.debugger_cleanup}};
}

async function electronRegressions() {
  const assert = require('node:assert/strict'), vm = require('node:vm'), {EventEmitter} = require('node:events');
  const targetId = '11111111-2222-4333-8444-555555555555', group = 'tier0-observe-' + targetId;
  const endpoint = new URL('http://127.0.0.1:9229');
  const request = {target_id:targetId, electron_web_contents_id:7, meeting_origin:'https://meeting.test', seconds:1,
    identity:{process:{pid:100, start_id:'10', executable:'/opt/welink/electron', uid:1000, network_namespace:'net:[100]'}}};
  const target = {id:targetId, type:'node', url:'file:///opt/welink/main.js',
    webSocketDebuggerUrl:'ws://127.0.0.1:9229/' + targetId};
  let cases = 0;
  function fixture(options = {}) {
    const state = {url:'https://meeting.test/webrtc/#meeting', loader:'loader-1', rendererPid:200,
      rendererStart:'20', mainStart:'10', destroyed:false, loading:false, attached:!!options.attached,
      ...options.state};
    const calls = [], api = new EventEmitter();
    const counts = {attached:0, detached:0, releases:0, samples:0};
    const renderer = vm.createContext({URL, Date, performance:{timeOrigin:12345},
      location:{origin:request.meeting_origin}, document:{scripts:[{src:request.meeting_origin + '/webrtc/static/js/main.3ee85ed7.js'}]},
      failStats:!!options.failStats, statsReads:0, stateReads:0});
    vm.runInContext(`
      const client = {userInfo:{userId:'self'}, roomId:'actual-room',
        connectionsManager:{peerConnections:new Map([['main', {connection:{
          getStats:async () => { statsReads++; if (failStats) throw new Error('sample stats failed'); return new Map(); },
          getReceivers:() => [], getSenders:() => []}}]])},
        remoteUserManager:{getAllUserStreamsByType:() => []}};
      const vendor = {store:{getState:() => ({})}, selectors:{selectRtc:() => ({rtcClient:client}), selectOwn:() => ({id:'self'}),
        selectParticipants:() => ({}), selectAudiences:() => ({}), selectConfInitData:() => ({conferenceID:'meeting',participantID:'self'})}};
      const window = {__welinkNativeMeeting:{invoke:async action => {
        if (action !== 'state.get') throw new Error('unexpected app action'); stateReads++;
        return {ok:true,data:{joined:true,roomJoined:true,connection:'connected',sessionKey:'session'}};
      }}};
    `, renderer);
    api.isAttached = () => state.attached;
    api.attach = () => { if (options.attachFailure) throw new Error('attach refused'); state.attached = true; counts.attached++; };
    api.detach = () => { state.attached = false; counts.detached++; api.emit('detach', {}, 'target_closed'); };
    api.sendCommand = async (method, params) => {
      calls.push({method, params});
      let reply;
      if (method === 'Page.getFrameTree') {
        const hash = state.url.indexOf('#');
        reply = {frameTree:{frame:{id:'frame-1', loaderId:state.loader,
          url:hash < 0 ? state.url : state.url.slice(0, hash), urlFragment:hash < 0 ? '' : state.url.slice(hash)}}};
      } else if (method === 'Page.enable') {
        if (options.enableFailure) throw new Error('page observation unavailable');
        reply = {};
      } else if (method === 'Runtime.evaluate') {
        assert.equal(params.throwOnSideEffect, true);
        reply = {result:{type:'function', objectId:'invoke'}};
      } else if (method === 'Runtime.getProperties') {
        if (params.objectId === 'invoke') reply = {internalProperties:[{name:'[[Scopes]]', value:{objectId:'scopes'}}]};
        else if (params.objectId === 'scopes') reply = {result:[{name:'0', value:{objectId:'scope'}}]};
        else if (params.objectId === 'scope') reply = {result:[{name:'vendor', value:{objectId:'vendor'}}]};
        else throw new Error('unexpected object lookup');
      } else if (method === 'Runtime.callFunctionOn') {
        assert.equal(params.objectId, 'vendor'); counts.samples++;
        try { reply = {result:{value:await vm.runInContext('(' + params.functionDeclaration + ').call(vendor)', renderer)}}; }
        catch (error) { reply = {exceptionDetails:{exception:{description:error.message}}}; }
      } else if (method === 'Runtime.releaseObjectGroup') {
        assert.equal(params.objectGroup, group); counts.releases++;
        if (options.releaseFailure) throw new Error('release refused');
        reply = {};
      } else throw new Error('unexpected renderer command: ' + method);
      if (options.onCommand) options.onCommand(method, state, api, counts);
      return reply;
    };
    const contents = {id:options.wrongContents ? 8 : 7, debugger:options.unavailable ? undefined : api,
      isDestroyed:() => state.destroyed, isLoadingMainFrame:() => state.loading,
      getURL:() => state.url, getOSProcessId:() => state.rendererPid};
    const electron = {webContents:{fromId:id => { assert.equal(id, 7); return options.absent ? null : contents; }},
      app:{getAppMetrics:() => [{pid:100, type:'Browser', creationTime:10000},
        {pid:state.rendererPid, type:'Tab', creationTime:20000}]}};
    const procfs = {
      readFileSync(path) {
        const pid = Number(path.split('/')[2]);
        assert.ok(pid === 100 || pid === state.rendererPid);
        const fields = Array(20).fill('0'); fields[0] = 'S'; fields[19] = pid === 100 ? state.mainStart : state.rendererStart;
        return pid + ' (electron) ' + fields.join(' ');
      },
      readlinkSync(path) { return path.endsWith('/exe') ? request.identity.process.executable :
        path.startsWith('/proc/100/') ? 'net:[100]' : 'net:[200]'; },
      statSync() { return {uid:1000}; }
    };
    const sandbox = {URL, Date, setTimeout:(fn, ms) => setTimeout(fn, ms === 1000 ? 0 : ms), clearTimeout,
      process:{platform:'linux', type:'browser', versions:{electron:'fixture'}, pid:options.wrongMain ? 101 : 100,
        mainModule:{require(name) { if (name === 'electron') return electron; if (name === 'node:fs') return procfs;
          throw new Error('unexpected module load: ' + name); }}}};
    const run = () => vm.runInNewContext(electronExpression(request, group), sandbox);
    const clean = () => { assert.equal(api.listenerCount('detach'), 0); assert.equal(api.listenerCount('message'), 0); };
    return {run, clean, state, counts, calls, renderer};
  }
  function rejectsTarget(changedRequest, changedTarget, expected) {
    assert.throws(() => selectTarget({...request, ...changedRequest}, endpoint, [{...target, ...changedTarget}]), expected); cases++;
  }
  const selected = selectTarget(request, endpoint, [target]);
  assert.equal(selected.target.url, target.url); cases++;
  rejectsTarget({target_id:'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'}, {}, /Exact requested/);
  rejectsTarget({}, {type:'page'}, /main Node inspector/);
  rejectsTarget({}, {webSocketDebuggerUrl:'ws://127.0.0.1:9229/wrong'}, /exact target UUID/);
  for (const socket of ['ws://127.0.0.2:9229/' + targetId, 'ws://user@127.0.0.1:9229/' + targetId,
    'ws://127.0.0.1:9229/' + targetId + '?other=1', 'ws://127.0.0.1:9229/' + targetId + '#other']) {
    rejectsTarget({}, {webSocketDebuggerUrl:socket}, /explicitly supplied local endpoint/);
  }
  for (const id of [null, 0, -1, 1.5, '7', true]) rejectsTarget({electron_web_contents_id:id}, {}, /positive integer/);
  const directRequest = {...request}; delete directRequest.electron_web_contents_id;
  assert.equal(selectTarget(directRequest, endpoint, [{...target, type:'page', url:request.meeting_origin + '/webrtc/'}]).target.type, 'page'); cases++;
  assert.throws(() => selectTarget(directRequest, endpoint, [target]), /actual meeting origin/); cases++;
  const success = fixture(), observed = await success.run();
  assert.equal(observed.samples.length, 2); assert.equal(observed.samples[0].rtc_user_id, 'self');
  assert.equal(observed.samples[0].origin, request.meeting_origin); assert.equal(success.renderer.statsReads, 2);
  assert.equal(success.renderer.stateReads, 2); assert.equal(observed.before.renderer_process.pid, 200);
  assert.equal(observed.before.renderer_process.start_id, '20'); assert.equal(observed.before.main_process.start_id, '10');
  assert.equal(JSON.stringify(observed.before), JSON.stringify(observed.after));
  assert.equal(JSON.stringify(observed.debugger_cleanup), JSON.stringify({attached_by_collector:true, object_group_released:true, detached:true}));
  assert.equal(success.counts.attached, 1); assert.equal(success.counts.detached, 1); assert.equal(success.counts.releases, 1);
  success.clean(); cases++;
  const refusalCases = [
    [{absent:true}, /webContents is absent/], [{unavailable:true}, /debugger is unavailable/],
    [{attached:true}, /already attached/], [{wrongContents:true}, /destroyed or replaced/],
    [{state:{destroyed:true}}, /destroyed or replaced/], [{state:{loading:true}}, /navigation is in progress/],
    [{state:{url:'https://unrelated.test/webrtc/'}}, /actual meeting origin/], [{wrongMain:true}, /main process PID/],
    [{state:{mainStart:'11'}}, /main process identity\/lifetime/], [{attachFailure:true}, /attach refused/]
  ];
  for (const [options, message] of refusalCases) {
    const test = fixture(options); await assert.rejects(test.run, message);
    assert.equal(test.counts.attached, 0); assert.equal(test.counts.detached, 0); assert.equal(test.counts.releases, 0);
    test.clean(); cases++;
  }
  const failures = [
    [{failStats:true}, /sample stats failed/], [{enableFailure:true}, /page observation unavailable/],
    [{releaseFailure:true}, /release refused/],
    [{onCommand(method, state) { if (method === 'Runtime.callFunctionOn') state.loader = 'new-loader'; }}, /navigation changed/],
    [{onCommand(method, state) { if (method === 'Runtime.callFunctionOn') state.rendererStart = '21'; }}, /renderer lifetime/],
    [{onCommand(method, state) { if (method === 'Runtime.callFunctionOn') state.rendererPid = 201; }}, /renderer lifetime/],
    [{onCommand(method, state) { if (method === 'Runtime.callFunctionOn') state.mainStart = '11'; }}, /main process identity\/lifetime/],
    [{onCommand(method, state) { if (method === 'Runtime.callFunctionOn') state.destroyed = true; }}, /destroyed or replaced/],
    [{onCommand(method, state, api) { if (method === 'Runtime.callFunctionOn')
      api.emit('message', {}, 'Page.navigatedWithinDocument', {frameId:'frame-1', url:state.url}); }}, /navigation occurred/]
  ];
  for (const [options, message] of failures) {
    const test = fixture(options); await assert.rejects(test.run, message);
    assert.equal(test.counts.attached, 1); assert.equal(test.counts.detached, 1); assert.equal(test.counts.releases, 1);
    assert.equal(test.state.attached, false); test.clean(); cases++;
  }
  const replaced = fixture({onCommand(method, state, api) {
    if (method === 'Runtime.callFunctionOn') { state.attached = false; api.emit('detach', {}, 'replaced'); state.attached = true; }
  }});
  await assert.rejects(replaced.run, /attachment was detached/);
  assert.equal(replaced.counts.detached, 0); assert.equal(replaced.counts.releases, 0);
  assert.equal(replaced.state.attached, true); replaced.clean(); cases++;
  console.log(JSON.stringify({scope:'electron-inspector-transport-regressions', cases, ports_opened:false,
    live_app_observed:false, meetingPassedEndToEnd:false, allFourPassedEndToEnd:false}));
}

function requireNamespaceMatch(collector, listener, expected) {
  need([collector, listener, expected].every(value => typeof value === 'string' && /^net:\[\d+\]$/.test(value)) &&
    collector === listener && listener === expected,
    'CDP_NAMESPACE_MISMATCH: collector=' + collector + ', listener=' + listener + ', expected=' + expected);
  return {collector, listener, expected};
}
function observedNamespaces(request) {
  if (process.platform !== 'linux') return null;
  const identity = request.identity?.process;
  need(Number.isSafeInteger(identity?.pid) && identity.pid > 0, 'Explicit observed listener PID required');
  return requireNamespaceMatch(fs.readlinkSync('/proc/self/ns/net'),
    fs.readlinkSync('/proc/' + identity.pid + '/ns/net'), identity.network_namespace);
}
function namespaceRegressions() {
  const assert = require('node:assert/strict');
  // Both hypothetical listeners have precisely the same loopback address and
  // port. Only namespace identity decides whether that address is the app's.
  const caller = {endpoint:'http://127.0.0.1:9222', namespace:'net:[100]'};
  const app = {endpoint:'http://127.0.0.1:9222', namespace:'net:[200]'};
  assert.equal(caller.endpoint, app.endpoint);
  assert.throws(() => requireNamespaceMatch(caller.namespace, app.namespace, app.namespace), /CDP_NAMESPACE_MISMATCH/);
  assert.throws(() => requireNamespaceMatch(app.namespace, app.namespace, caller.namespace), /CDP_NAMESPACE_MISMATCH/);
  assert.deepEqual(requireNamespaceMatch(app.namespace, app.namespace, app.namespace),
    {collector:app.namespace, listener:app.namespace, expected:app.namespace});
  console.log(JSON.stringify({scope:'namespace-policy-only', cases:3, ports_opened:false,
    meetingPassedEndToEnd:false, allFourPassedEndToEnd:false}));
}

async function main() {
  if (process.argv.length === 3 && process.argv[2] === '--self-test-netns') return namespaceRegressions();
  if (process.argv.length === 3 && process.argv[2] === '--self-test-electron') return electronRegressions();
  const args = argsOf(process.argv.slice(2));
  const request = JSON.parse(fs.readFileSync(args['--request'], 'utf8'));
  need(request.schema === 'tier0-meeting-request/v1' && request.collector === 'cdp', 'Wrong collector request');
  need(Number.isFinite(request.seconds) && request.seconds >= 1 && request.seconds <= 30, 'Finite 1..30 second collection required');
  const electron = electronWebContentsId(request) !== null;
  if (electron) need(process.platform === 'linux', 'Exact Electron inspector process lifetime observation requires Linux /proc');
  const endpoint = new URL(request.cdp);
  need(endpoint.protocol === 'http:' && ['127.0.0.1','[::1]'].includes(endpoint.hostname),
    'Explicit loopback CDP only; no remote relay/automatic debug-port launch');
  need(endpoint.pathname === '/' && !endpoint.username && !endpoint.password && !endpoint.search && !endpoint.hash,
    'CDP endpoint must be a bare loopback origin');
  observedNamespaces(request); // Before the first network operation, not just after observing a target.
  const response = await fetch(new URL('/json/list', endpoint), {signal:AbortSignal.timeout(5000), redirect:'error'});
  need(response.ok, 'CDP target inventory unavailable');
  const {target, socketUrl} = selectTarget(request, endpoint, await response.json());
  observedNamespaces(request); // Recheck before the WebSocket connection as well.
  const cdp = await connect(socketUrl.href), group = 'tier0-observe-' + crypto.randomUUID();
  let observation;
  try {
    const collected = electron ? await collectElectron(cdp, request, group, target, socketUrl) :
      {samples:await collectSamples(cdp, group, request.seconds)};
    observation = {schema:'tier0-hrtc-samples/v1',
      collector:'existing-v8-closure/read-only-hrtc', target_id:request.target_id, ...collected,
      network_namespaces:observedNamespaces(request), peer_acceptance:false, mutations:false};
  } finally {
    try { await cdp.call('Runtime.releaseObjectGroup', {objectGroup:group}); } finally { cdp.socket.close(); }
  }
  fs.writeFileSync(args['--out'], JSON.stringify(observation, null, 2) + '\n', {flag:'wx', mode:0o600});
}
if (require.main === module) main().catch(error => { console.error('REFUSED: ' + error.message); process.exitCode = 2; });
