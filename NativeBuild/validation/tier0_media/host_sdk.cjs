'use strict';
// Genuine packaged HRTC local-media integration, never an account/room fixture.
// The outer runner supplies the only V4L2 node and the only Pulse server.
const fs = require('fs'), path = require('path'), crypto = require('crypto');
const {app, BrowserWindow} = require('electron');
const out = '/evidence', native = '/payload/native';
const report = {schema:'tier0-host-sdk/v1', success:false, scope:'Unchanged r46.2 HRTC local capture/playback; no account, admission or peer claim',
  permissionOverride:false, fakeMediaFlags:false, accountProfileUsed:false, enterpriseAcceptance:false};
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
function save(name, value) { const target=path.join(out,name),temporary=target+'.writing';fs.writeFileSync(temporary,JSON.stringify(value,null,2)+'\n',{mode:0o600,flag:'wx'});fs.linkSync(temporary,target);fs.unlinkSync(temporary); }
let win;
const deadline = setTimeout(()=>{report.error='SDK workload deadline exceeded';save('sdk-timeout.json',report);app.exit(3);},65000);
if (process.getuid() === 0) throw Error('Unprivileged runtime required');
for (const key of ['no-sandbox','disable-namespace-sandbox','disable-seccomp-filter-sandbox','disable-gpu-sandbox','use-fake-ui-for-media-stream','use-fake-device-for-media-stream'])
  if (app.commandLine.hasSwitch(key)) throw Error('Forbidden switch '+key);
app.setPath('userData','/evidence/home/sdk-profile');
app.on('window-all-closed',()=>{});
(async()=>{
  await app.whenReady();
  // The ordinary Electron permission behavior is deliberately untouched. No
  // account-owned permission prompt is answered, overridden or automated here.
  win = new BrowserWindow({show:true,width:1000,height:720,webPreferences:{sandbox:true,nodeIntegration:false,contextIsolation:true,backgroundThrottling:false}});
  win.webContents.on('console-message',(_e,level,text)=>console.log(JSON.stringify({event:'renderer-console',level,text})));
  win.webContents.on('render-process-gone',(_e,detail)=>console.error(JSON.stringify({event:'renderer-gone',detail})));
  await win.loadFile('/code/host_sdk.html');
  const evaluate = code => win.webContents.executeJavaScript(code,true);
  const pid=win.webContents.getOSProcessId();
  function identity(pid){const text=fs.readFileSync(`/proc/${pid}/stat`,'utf8');return {pid,start_ticks:Number(text.slice(text.lastIndexOf(')')+2).split(' ')[19])};}
  save('sandbox-request.json',{main:identity(process.pid),renderer:identity(pid)});
  for(let tries=0;!fs.existsSync(path.join(out,'sandbox-proof.json'))&&tries<250;tries++)await pause(20);
  const proof=JSON.parse(fs.readFileSync(path.join(out,'sandbox-proof.json'),'utf8'));
  if(proof.error)throw Error(proof.error);
  report.nativeSandboxObserver=proof;
  report.runtime={executable:process.execPath,electron:process.versions.electron,chromium:process.versions.chrome,arch:process.arch,
    mainPid:process.pid,rendererPid:pid,mainStatus:proof.processes.main.status,rendererStatus:proof.processes.renderer.status,
    mainNamespaces:proof.processes.main.namespaces,rendererNamespaces:proof.processes.renderer.namespaces,
    webPreferences:win.webContents.getLastWebPreferences()};
  const s=report.runtime.rendererStatus, n=report.runtime;
  report.runtime.sandboxKind=n.mainNamespaces.user!==n.rendererNamespaces.user?'user-namespace+seccomp':'packaged-setuid+seccomp';
  if(s.NoNewPrivs!=='1'||s.Seccomp!=='2'||s.CapEff!=='0000000000000000'||n.mainNamespaces.pid===n.rendererNamespaces.pid||n.mainNamespaces.net===n.rendererNamespaces.net)
    throw Error('Native Chromium sandbox proof incomplete');
  report.inventory = await evaluate(`navigator.mediaDevices.enumerateDevices().then(ds=>ds.map(d=>({kind:d.kind,deviceId:d.deviceId,label:d.label})))`);
  save('sdk-enumeration.json',report.inventory);
  await evaluate(`(async()=>{
    window.liveSDK=WelinkOfflineMedia.loadPackagedSdk();
    if(liveSDK.VERSION!=='1.10.96')throw Error('SDK identity mismatch');
    window.liveStream=liveSDK.createStream({userId:'tier0-local-'+crypto.randomUUID(),audio:true,video:true});
    window.initialized=await liveStream.initialize();
    if(initialized&&initialized.getCode&&initialized.getCode()!==0)throw initialized;
    const a=liveStream.getAudioTrack(),v=liveStream.getVideoTrack();
    if(!a||!v||a.readyState!=='live'||v.readyState!=='live')throw Error('Genuine SDK did not capture both tracks');
    window.liveTracks=[a,v];
    await liveStream.play('sdk-player',{muted:false,objectFit:'contain'});
    liveStream.setAudioOutput('');
    window.audioElements=Array.from(document.querySelectorAll('audio,video')).filter(e=>e.srcObject&&e.srcObject.getAudioTracks().length);
    window.outputReceipt=await WelinkAudioOutput.apply({elements:audioElements,deviceId:'',ensureCurrent(){if(a.readyState!=='live')throw Error('Capture ended')}});
    window.ctx=new AudioContext({sampleRate:48000});await ctx.resume();
    window.observer=ctx.createMediaStreamSource(new MediaStream([a]));
    window.processor=ctx.createScriptProcessor(4096,1,1);window.silence=ctx.createGain();silence.gain.value=0;
    window.pcm=[];window.sampleCount=0;
    processor.onaudioprocess=e=>{if(sampleCount<48000*12){const x=new Float32Array(e.inputBuffer.getChannelData(0));pcm.push(x);sampleCount+=x.length;}};
    observer.connect(processor);processor.connect(silence);silence.connect(ctx.destination);
    window.videoElement=Array.from(document.querySelectorAll('video')).find(e=>e.srcObject&&e.srcObject.getVideoTracks().length);
    if(!videoElement)throw Error('SDK video playback element absent');
    window.videoFrames=[];window.canvas=document.createElement('canvas');canvas.width=160;canvas.height=90;
    const c=canvas.getContext('2d',{willReadFrequently:true});
    window.frameTimer=setInterval(()=>{if(videoElement.readyState>=2){c.drawImage(videoElement,0,0,160,90);let h=2166136261;for(const x of c.getImageData(0,0,160,90).data)h=Math.imul(h^x,16777619)>>>0;videoFrames.push({time:videoElement.currentTime,hash:h,width:videoElement.videoWidth,height:videoElement.videoHeight});}},200);
    document.getElementById('stage').textContent='Actual SDK tracks live; observing native audio and V4L2 frames';
    return true;
  })()`);
  fs.writeFileSync(path.join(out,'sdk-capturing.json'),JSON.stringify({pid:process.pid,rendererPid:pid})+'\n',{mode:0o600,flag:'wx'});
  await pause(11500);
  report.media = await evaluate(`(async()=>({sdk:liveSDK.VERSION,tracks:liveTracks.map(t=>({kind:t.kind,label:t.label,readyState:t.readyState,settings:t.getSettings(),constraints:t.getConstraints()})),
    devices:await navigator.mediaDevices.enumerateDevices().then(ds=>ds.map(d=>({kind:d.kind,deviceId:d.deviceId,label:d.label}))),
    output:outputReceipt,elements:audioElements.map(e=>({tag:e.tagName,muted:e.muted,paused:e.paused,sinkId:e.sinkId,volume:e.volume,currentTime:e.currentTime})),
    frames:videoFrames,sampleCount,sampleRate:ctx.sampleRate}))()`);
  const audio = await evaluate(`(()=>{const samples=new Int16Array(sampleCount);let p=0;for(const b of pcm)for(const x of b)samples[p++]=Math.max(-32768,Math.min(32767,Math.round(x*32768)));const bytes=new Uint8Array(samples.buffer);let s='';for(let i=0;i<bytes.length;i+=16384)s+=String.fromCharCode(...bytes.subarray(i,i+16384));return btoa(s)})()`);
  fs.writeFileSync(path.join(out,'sdk-microphone.s16le'),Buffer.from(audio,'base64'),{mode:0o600,flag:'wx'});
  const image=await win.webContents.capturePage();
  if(image.isEmpty())throw Error('SDK surface screenshot empty');
  fs.writeFileSync(path.join(out,'sdk-live.png'),image.toPNG(),{mode:0o600,flag:'wx'});
  report.frameHashesDistinct=new Set(report.media.frames.map(f=>f.hash)).size;
  report.media.samplesSha256=crypto.createHash('sha256').update(Buffer.from(audio,'base64')).digest('hex');
  report.cleanup=await evaluate(`(async()=>{clearInterval(frameTimer);processor.disconnect();observer.disconnect();silence.disconnect();await ctx.close();liveStream.close();return {tracks:liveTracks.map(t=>({kind:t.kind,readyState:t.readyState})),remainingPlayers:document.querySelectorAll('audio,video').length}})()`);
  report.success=report.frameHashesDistinct>=8&&report.media.sampleCount>=48000*8&&report.media.output.verified===true&&report.media.elements.some(e=>!e.muted&&!e.paused&&e.sinkId==='')&&report.cleanup.tracks.every(t=>t.readyState==='ended');
  if(!report.success)report.error='One or more real SDK media observations were incomplete';
})().catch(error=>{report.error=String(error.stack||error);}).finally(async()=>{
  if(win&&!win.isDestroyed()){
    try{await win.webContents.executeJavaScript('if(window.liveStream)liveStream.close();true');}catch(_){}
    win.destroy();
  }
  save('sdk-result.json',report);
  // Keep the admitted process alive until the finite graph controller retires.
  fs.writeFileSync(path.join(out,'sdk-workload-done'),String(report.success),{mode:0o600,flag:'wx'});
  while(!fs.existsSync(path.join(out,'sdk-exit')))await pause(100);
  clearTimeout(deadline);app.exit(report.success?0:1);
});
