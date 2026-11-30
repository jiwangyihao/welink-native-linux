"use strict";
const {app, BrowserWindow} = require("electron");
const fs = require("fs");
const path = require("path");
const root = "/run/tier0-media/state";
const evidencePath = path.join(root, "chromium-renderer-evidence.json");
const imagePath = path.join(root, "chromium-renderer-surface.png");
const profile = path.join(root, "chromium-empty-profile");
const binding = JSON.parse(fs.readFileSync(path.join(root, "proof-identity.json"), "utf8"));
console.log("TIER0_RENDERER_FIXTURE_STARTED");
let written = false;
function writeEvidence(value) {
  if (written) return;
  fs.writeFileSync(evidencePath, JSON.stringify({...value, identity:binding.identity}, null, 2) + "\n", {flag:"wx", mode:0o600});
  written = true;
}
const gpuProcessFailures = [];
app.on("child-process-gone", (_event, details) => {
  if (details.type === "GPU" && details.reason !== "clean-exit") {
    gpuProcessFailures.push({reason:details.reason,exitCode:details.exitCode});
    writeEvidence({success:false,error:"GPU process failed",gpuProcessFailures,
      accountProfileUsed:false,mediaRequested:false,meetingJoined:false});
    clearTimeout(timer);
    app.exit(1);
  }
});
function status(pid) {
  const result = {};
  for (const line of fs.readFileSync(`/proc/${pid}/status`, "utf8").split("\n")) {
    const match = /^(NoNewPrivs|Seccomp|NSpid|Uid|CapEff):\s*(.*)$/.exec(line);
    if (match) result[match[1]] = match[2];
  }
  return result;
}
function namespaces(pid) {
  return Object.fromEntries(["user","pid","net","mnt"].map(name => [name, fs.readlinkSync(`/proc/${pid}/ns/${name}`)]));
}
const timer = setTimeout(() => {
  writeEvidence({success:false,error:"Genuine renderer proof timed out",accountProfileUsed:false,mediaRequested:false});
  app.exit(2);
}, 18000);
if (process.getuid() !== binding.uid || binding.uid <= 0 || app.commandLine.hasSwitch("no-sandbox") ||
    app.commandLine.hasSwitch("disable-namespace-sandbox") || app.commandLine.hasSwitch("disable-seccomp-filter-sandbox") ||
    app.commandLine.hasSwitch("disable-gpu-sandbox")) throw new Error("Unexpected identity or sandbox-disabling argument");
fs.mkdirSync(profile, {mode:0o700});
app.setPath("userData", profile);
app.whenReady().then(async () => {
  console.log("TIER0_RENDERER_APP_READY");
  const window = new BrowserWindow({show:false,width:320,height:160,webPreferences:{sandbox:true,nodeIntegration:false,contextIsolation:true,backgroundThrottling:false}});
  console.log("TIER0_RENDERER_WINDOW_CREATED");
  window.webContents.on("dom-ready", () => console.log("TIER0_RENDERER_DOM_READY"));
  window.webContents.on("did-fail-load", (_event, code, description) => console.error(JSON.stringify({event:"renderer-load-failed",code,description})));
  window.webContents.on("render-process-gone", (_event, details) => console.error(JSON.stringify({event:"renderer-gone",reason:details.reason,exitCode:details.exitCode})));
  await window.loadURL("data:text/html;charset=utf-8," + encodeURIComponent("<!doctype html><meta charset=utf-8><title>Owned renderer sandbox proof</title><div id=proof style='font:16px sans-serif;padding:20px'>TIER0 OWNED RENDERER PROOF</div>"));
  console.log("TIER0_RENDERER_DOCUMENT_LOADED");
  const surface = await window.webContents.executeJavaScript("({ready:document.readyState,text:document.getElementById('proof').textContent,rect:document.getElementById('proof').getBoundingClientRect().toJSON(),processType:typeof process,requireType:typeof require})");
  const rendererPid = window.webContents.getOSProcessId();
  if (!Number.isSafeInteger(rendererPid) || rendererPid <= 0 || rendererPid === process.pid) throw new Error("No distinct genuine renderer process");
  const mainStatus = status(process.pid), rendererStatus = status(rendererPid);
  const mainNamespaces = namespaces(process.pid), rendererNamespaces = namespaces(rendererPid);
  const chromium = {NoNewPrivs:Number(rendererStatus.NoNewPrivs),Seccomp:Number(rendererStatus.Seccomp),
    nested_user:rendererNamespaces.user !== mainNamespaces.user,
    nested_pid:rendererNamespaces.pid !== mainNamespaces.pid,
    nested_net:rendererNamespaces.net !== mainNamespaces.net};
  const preferences = window.webContents.getLastWebPreferences();
  const image = await window.webContents.capturePage();
  if (!image.isEmpty()) fs.writeFileSync(imagePath, image.toPNG(), {flag:"wx",mode:0o600});
  const success = gpuProcessFailures.length === 0 && chromium.NoNewPrivs === 1 && chromium.Seccomp === 2 && chromium.nested_user && chromium.nested_pid && chromium.nested_net &&
    mainStatus.NoNewPrivs === "1" && preferences.sandbox === true && preferences.nodeIntegration === false && preferences.contextIsolation === true &&
    surface.ready === "complete" && surface.text === "TIER0 OWNED RENDERER PROOF" && surface.rect.width > 0 && surface.rect.height > 0 &&
    surface.processType === "undefined" && surface.requireType === "undefined" && !image.isEmpty();
  const renderFlags = ["use-gl", "use-angle", "disable-dev-shm-usage", "disable-gpu-memory-buffer-video-frames"].filter(name => app.commandLine.hasSwitch(name)).map(name => "--" + name + (app.commandLine.getSwitchValue(name) ? "=" + app.commandLine.getSwitchValue(name) : ""));
  writeEvidence({success,executable:process.execPath,mainPid:process.pid,rendererPid,mainStatus,rendererStatus,mainNamespaces,rendererNamespaces,chromium,
    versions:{electron:process.versions.electron,chrome:process.versions.chrome},surface,image: image.isEmpty()?null:imagePath,
    gpuProcessFailures,
    accountProfileUsed:false,mediaRequested:false,meetingJoined:false,entryOverlayUsed:true,loadedMain:require.main.filename,renderFlags,gpuFeatureStatus:app.getGPUFeatureStatus()});
  clearTimeout(timer);
  window.destroy();
  app.exit(success?0:1);
}).catch(error => {
  writeEvidence({success:false,error:String(error.stack||error),accountProfileUsed:false,mediaRequested:false,meetingJoined:false});
  clearTimeout(timer);
  app.exit(1);
});
