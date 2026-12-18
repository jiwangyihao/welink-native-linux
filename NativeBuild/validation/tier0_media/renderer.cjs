"use strict";
// Imported by the guest-local inspector only for the persistent account flow.
// This branch observes existing windows; it never creates a window/profile,
// changes a route, presses a control, requests media or edits application state.
if (require.main !== module) {
  const {app, BrowserWindow, webContents} = require("electron");
  const fs = require("fs"), path = require("path"), {fileURLToPath} = require("url");
  let binding = null;
  const failures = [];
  const listeners = [];
  function listen(owner, event, callback) {
    owner.on(event, callback);
    listeners.push([owner, event, callback]);
  }
  function role(contents, address = contents.getURL()) {
    if (!address || address === "about:blank") return {role:"uncommitted", document:null};
    try {
      const url = new URL(address);
      if (url.protocol === "file:" && !url.host) {
        const filename = fileURLToPath(url);
        if (filename.startsWith(binding.appRoot + path.sep) && fs.realpathSync(filename) === filename && fs.statSync(filename).isFile())
          return {role:"trusted-vendor", document:filename};
      }
    } catch (_) {}
    return {role:"untrusted", document:null};
  }
  function preferences(contents) {
    const value = contents.getLastWebPreferences();
    return Object.fromEntries(["sandbox", "nodeIntegration", "contextIsolation", "webSecurity"].map(name => [name, value[name]]));
  }
  function checkPreferences(contents, address) {
    if (contents.isDestroyed()) return;
    const security = preferences(contents), kind = role(contents, address);
    if (kind.role === "untrusted" && (security.sandbox !== true || security.nodeIntegration !== false ||
        security.contextIsolation !== true || security.webSecurity !== true))
      failures.push({kind:"untrusted-renderer-preferences", id:contents.id, preferences:security});
  }
  function watch(contents) {
    listen(contents, "will-navigate", (_event, address) => checkPreferences(contents, address));
    listen(contents, "did-navigate", (_event, address) => checkPreferences(contents, address));
    checkPreferences(contents);
  }
  function snapshot() {
    if (!binding) throw new Error("Actual application observer not initialized");
    const renderFlags = binding.renderFlags.filter(flag => {
      const [name, value = ""] = flag.slice(2).split("=");
      return app.commandLine.hasSwitch(name) && app.commandLine.getSwitchValue(name) === value;
    });
    const disabledSandboxFlags = ["no-sandbox", "disable-namespace-sandbox", "disable-seccomp-filter-sandbox", "disable-gpu-sandbox"]
      .filter(name => app.commandLine.hasSwitch(name));
    const renderers = webContents.getAllWebContents().filter(contents => !contents.isDestroyed()).map(contents => {
      checkPreferences(contents);
      return {id:contents.id, pid:contents.getOSProcessId(), ...role(contents), preferences:preferences(contents)};
    });
    return {schema:"tier0-persistent-application/v1", identity:binding.identity, mainPid:process.pid,
      executable:process.execPath, loadedMain:process.mainModule.filename, appRoot:app.getAppPath(),
      home:app.getPath("home"), profile:app.getPath("appData"), userData:app.getPath("userData"),
      product:JSON.parse(fs.readFileSync(path.join(binding.appRoot, "native/build.json"), "utf8")),
      graphicsEnvironment:Object.fromEntries(Object.keys(binding.graphicsEnvironment).map(name => [name, process.env[name] ?? null])),
      gpuFeatureStatus:app.getGPUFeatureStatus(), renderFlags, disabledSandboxFlags, renderers, failures:[...failures],
      accountProfileUsed:true, entryOverlayUsed:false, observerRequestedMedia:false};
  }
  async function observe(value) {
    if (binding) throw new Error("Actual application observer already initialized");
    binding = value;
    if (process.getuid() !== binding.uid || process.env.HOME !== binding.home ||
        fs.realpathSync(app.getAppPath()) !== binding.appRoot || process.mainModule.filename !== path.join(binding.appRoot, "main.js") ||
        app.getPath("home") !== binding.home || app.getPath("appData") !== binding.profile ||
        app.getPath("userData") !== path.join(binding.profile, "runtime"))
      throw new Error("Actual application did not use the original persistent HOME/profile/entry");
    listen(app, "child-process-gone", (_event, details) => {
      if (details.type === "GPU" && details.reason !== "clean-exit")
        failures.push({kind:"gpu-process", reason:details.reason, exitCode:details.exitCode});
    });
    listen(app, "web-contents-created", (_event, contents) => watch(contents));
    for (const contents of webContents.getAllWebContents()) watch(contents);
    const {inspectPedestal, inspectLogin} = require(path.join(binding.appRoot, "native/update_readiness.js"));
    let previous = "", stableSince = 0, lastPhase = "no-visible-pedestal";
    const end = Date.now() + binding.waitMilliseconds;
    while (Date.now() < end) {
      const state = snapshot();
      if (state.failures.length || state.disabledSandboxFlags.length) throw new Error("Actual renderer security/GPU failure: " + JSON.stringify(state.failures));
      const window = BrowserWindow.getAllWindows().find(win => !win.isDestroyed() && win.isVisible() &&
        role(win.webContents).document === path.join(binding.appRoot, "pedestal/index.html"));
      if (window && !window.webContents.isLoading()) {
        const surface = await window.webContents.executeJavaScript("(" + inspectPedestal.toString() + ")()", false);
        surface.visibility = await window.webContents.executeJavaScript("document.visibilityState", false);
        if (surface.route.toLowerCase().includes("loadingfailed")) throw new Error("Actual WeLink entered LoadingFailed");
        let mounted = surface.privacy || ["/main/im", "/login/LoginPage", "/login/WPFirstTimeAuthentication/empty"].includes(surface.route);
        if (surface.route === "/login/Auth2Login/Webview") {
          for (const view of window.getBrowserViews()) {
            if (!view.webContents.isDestroyed() && !view.webContents.isLoading() && /^https:\/\//.test(view.webContents.getURL()) &&
                await view.webContents.executeJavaScript("(" + inspectLogin.toString() + ")()", false)) mounted = true;
          }
        }
        const ready = mounted && surface.mounted && surface.exitProvider && surface.visibility === "visible" &&
          surface.httpExports.join(",") === "middleGroundAjax,middleGroundPost,downloadUpgradeFile,cancelDownloadUpgradeFile";
        lastPhase = ready ? "stabilizing" : "actual-controls-not-ready";
        const signature = JSON.stringify(surface);
        if (!ready || signature !== previous) { previous = signature; stableSince = ready ? Date.now() : 0; }
        if (ready && stableSince && Date.now() - stableSince >= 3000) {
          const image = await window.webContents.capturePage();
          if (image.isEmpty()) throw new Error("Actual application surface capture is empty");
          fs.writeFileSync(binding.imagePath, image.toPNG(), {flag:"wx", mode:0o600});
          return {...snapshot(), success:true, surface, windowVisible:window.isVisible(),
            visibleRendererPid:window.webContents.getOSProcessId(), image:binding.imagePath};
        }
      } else { stableSince = 0; previous = ""; }
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    throw new Error("Actual persistent application surface deadline: " + lastPhase);
  }
  function close() {
    for (const [owner, event, callback] of listeners) owner.removeListener(event, callback);
    listeners.length = 0;
  }
  module.exports = {observe, snapshot, close};
} else {
const {app, BrowserWindow} = require("electron");
const fs = require("fs");
const path = require("path");
const root = "/run/tier0-media/state";
const evidencePath = path.join(root, "chromium-renderer-evidence.json");
const imagePath = path.join(root, "chromium-renderer-surface.png");
const profile = path.join(root, "chromium-empty-profile");
const binding = JSON.parse(fs.readFileSync(path.join(root, "proof-identity.json"), "utf8"));
const graphicsEnvironment = Object.fromEntries(["LIBGL_ALWAYS_SOFTWARE", "GBM_ALWAYS_SOFTWARE", "GALLIUM_DRIVER"].map(name => [name, process.env[name] ?? null]));
let phase;
let gpuFeatureStatus = null;
let windowVisible = false;
function stage(value) {
  phase = value;
  console.log("TIER0_RENDERER_" + value);
}
stage("FIXTURE_STARTED");
let written = false;
function writeEvidence(value) {
  if (written) return;
  fs.writeFileSync(evidencePath, JSON.stringify({...value, identity:binding.identity, phase, graphicsEnvironment, gpuFeatureStatus, windowVisible}, null, 2) + "\n", {flag:"wx", mode:0o600});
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
if (Object.keys(binding.graphicsEnvironment ?? {}).length !== Object.keys(graphicsEnvironment).length ||
    Object.entries(graphicsEnvironment).some(([name, value]) => value === null || binding.graphicsEnvironment?.[name] !== value))
  throw new Error("Renderer graphics environment differs from the contained launch policy");
fs.mkdirSync(profile, {mode:0o700});
app.setPath("userData", profile);
app.whenReady().then(async () => {
  stage("APP_READY");
  gpuFeatureStatus = app.getGPUFeatureStatus();
  if (gpuFeatureStatus.gpu_compositing !== "disabled_software") throw new Error("CPU compositor policy was not applied");
  const window = new BrowserWindow({show:false,width:320,height:160,webPreferences:{sandbox:true,nodeIntegration:false,contextIsolation:true,backgroundThrottling:false}});
  stage("WINDOW_CREATED");
  window.webContents.on("dom-ready", () => stage("DOM_READY"));
  window.webContents.on("did-fail-load", (_event, code, description) => console.error(JSON.stringify({event:"renderer-load-failed",code,description})));
  window.webContents.on("render-process-gone", (_event, details) => console.error(JSON.stringify({event:"renderer-gone",reason:details.reason,exitCode:details.exitCode})));
  await window.loadURL("data:text/html;charset=utf-8," + encodeURIComponent("<!doctype html><meta charset=utf-8><title>Owned renderer sandbox proof</title><div id=proof style='font:16px sans-serif;padding:20px'>TIER0 OWNED RENDERER PROOF</div>"));
  stage("DOCUMENT_LOADED");
  // CopyFromSurface needs a real presented surface, not just a loaded DOM.
  // Match the visible application path without taking keyboard focus.
  window.showInactive();
  windowVisible = window.isVisible();
  if (!windowVisible) throw new Error("Genuine renderer window was not shown");
  stage("WINDOW_SHOWN_INACTIVE");
  stage("EXECUTE_JAVASCRIPT_PENDING");
  const surface = await window.webContents.executeJavaScript("({ready:document.readyState,visibility:document.visibilityState,text:document.getElementById('proof').textContent,rect:document.getElementById('proof').getBoundingClientRect().toJSON(),processType:typeof process,requireType:typeof require})");
  stage("SURFACE_INSPECTED");
  const rendererPid = window.webContents.getOSProcessId();
  if (!Number.isSafeInteger(rendererPid) || rendererPid <= 0 || rendererPid === process.pid) throw new Error("No distinct genuine renderer process");
  const mainStatus = status(process.pid), rendererStatus = status(rendererPid);
  const mainNamespaces = namespaces(process.pid), rendererNamespaces = namespaces(rendererPid);
  const chromium = {NoNewPrivs:Number(rendererStatus.NoNewPrivs),Seccomp:Number(rendererStatus.Seccomp),
    nested_user:rendererNamespaces.user !== mainNamespaces.user,
    nested_pid:rendererNamespaces.pid !== mainNamespaces.pid,
    nested_net:rendererNamespaces.net !== mainNamespaces.net};
  const preferences = window.webContents.getLastWebPreferences();
  stage("CAPTURE_PENDING");
  const image = await window.webContents.capturePage();
  stage("CAPTURE_COMPLETE");
  windowVisible = window.isVisible();
  if (!image.isEmpty()) fs.writeFileSync(imagePath, image.toPNG(), {flag:"wx",mode:0o600});
  const success = gpuProcessFailures.length === 0 && chromium.NoNewPrivs === 1 && chromium.Seccomp === 2 && chromium.nested_user && chromium.nested_pid && chromium.nested_net &&
    mainStatus.NoNewPrivs === "1" && preferences.sandbox === true && preferences.nodeIntegration === false && preferences.contextIsolation === true &&
    windowVisible && gpuFeatureStatus.gpu_compositing === "disabled_software" && surface.visibility === "visible" &&
    surface.ready === "complete" && surface.text === "TIER0 OWNED RENDERER PROOF" && surface.rect.width > 0 && surface.rect.height > 0 &&
    surface.processType === "undefined" && surface.requireType === "undefined" && !image.isEmpty();
  const renderFlags = ["use-gl", "use-angle", "disable-dev-shm-usage", "disable-gpu-memory-buffer-video-frames", "disable-gpu-compositing"].filter(name => app.commandLine.hasSwitch(name)).map(name => "--" + name + (app.commandLine.getSwitchValue(name) ? "=" + app.commandLine.getSwitchValue(name) : ""));
  writeEvidence({success,executable:process.execPath,mainPid:process.pid,rendererPid,mainStatus,rendererStatus,mainNamespaces,rendererNamespaces,chromium,
    versions:{electron:process.versions.electron,chrome:process.versions.chrome},surface,image: image.isEmpty()?null:imagePath,
    gpuProcessFailures,
    accountProfileUsed:false,mediaRequested:false,meetingJoined:false,entryOverlayUsed:true,loadedMain:require.main.filename,renderFlags});
  clearTimeout(timer);
  window.destroy();
  app.exit(success?0:1);
}).catch(error => {
  writeEvidence({success:false,error:String(error.stack||error),accountProfileUsed:false,mediaRequested:false,meetingJoined:false});
  clearTimeout(timer);
  app.exit(1);
});
}
