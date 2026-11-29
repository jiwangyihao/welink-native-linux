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
  call(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = ++this.next;
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error('Bounded CDP timeout: ' + method)); }, 8000);
      this.pending.set(id, {resolve, reject, timer});
      this.socket.send(JSON.stringify({id, method, params}));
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
  const args = argsOf(process.argv.slice(2));
  const request = JSON.parse(fs.readFileSync(args['--request'], 'utf8'));
  need(request.schema === 'tier0-meeting-request/v1' && request.collector === 'cdp', 'Wrong collector request');
  need(Number.isFinite(request.seconds) && request.seconds >= 1 && request.seconds <= 30, 'Finite 1..30 second collection required');
  const endpoint = new URL(request.cdp);
  need(endpoint.protocol === 'http:' && ['127.0.0.1','[::1]'].includes(endpoint.hostname),
    'Explicit loopback CDP only; no remote relay/automatic debug-port launch');
  need(endpoint.pathname === '/' && !endpoint.username && !endpoint.password && !endpoint.search && !endpoint.hash,
    'CDP endpoint must be a bare loopback origin');
  observedNamespaces(request); // Before the first network operation, not just after observing a target.
  const response = await fetch(new URL('/json/list', endpoint), {signal:AbortSignal.timeout(5000), redirect:'error'});
  need(response.ok, 'CDP target inventory unavailable');
  const targets = await response.json();
  const target = need(targets.find(item => item.id === request.target_id), 'Exact requested CDP target is absent; no guessed target');
  need(new URL(target.url).origin === request.meeting_origin, 'Target is not the configured actual meeting origin');
  const socketUrl = new URL(need(target.webSocketDebuggerUrl, 'Target cannot expose read-only CDP'));
  need(socketUrl.protocol === 'ws:' && socketUrl.hostname === endpoint.hostname && socketUrl.port === endpoint.port,
    'CDP target redirected away from the explicitly supplied local endpoint');
  observedNamespaces(request); // Recheck before the WebSocket connection as well.
  const cdp = await connect(socketUrl.href), group = 'tier0-observe-' + crypto.randomUUID();
  try {
    const vendor = await vendorObject(cdp, group), samples = [];
    for (let index = 0; index < 2; index++) {
      if (index) await new Promise(resolve => setTimeout(resolve, request.seconds * 1000));
      const reply = await cdp.call('Runtime.callFunctionOn', {objectId:vendor,
        functionDeclaration:sampleVendor.toString(), awaitPromise:true, returnByValue:true, objectGroup:group, silent:true});
      need(!reply.exceptionDetails, 'Actual app observation failed: ' + (reply.exceptionDetails?.exception?.description || 'ABI unavailable'));
      need(reply.result?.value, 'Actual app observation returned no data');
      samples.push(reply.result.value);
    }
    need(samples[0].document === samples[1].document && samples[0].origin === samples[1].origin,
      'Meeting document changed during observation');
    fs.writeFileSync(args['--out'], JSON.stringify({schema:'tier0-hrtc-samples/v1',
      collector:'existing-v8-closure/read-only-hrtc', target_id:request.target_id, samples,
      network_namespaces:observedNamespaces(request),
      peer_acceptance:false, mutations:false}, null, 2) + '\n', {flag:'wx', mode:0o600});
  } finally {
    try { await cdp.call('Runtime.releaseObjectGroup', {objectGroup:group}); } finally { cdp.socket.close(); }
  }
}
if (require.main === module) main().catch(error => { console.error('REFUSED: ' + error.message); process.exitCode = 2; });
