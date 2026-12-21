"""Bind the ordinary conference service to its isolated preload and native owner."""
import shutil


def _region(source, start, end, replacement=''):
    if source.count(start) != 1:
        raise ValueError('Unexpected conference source: ' + start)
    pos = source.index(start)
    return source[:pos] + replacement + source[source.index(end, pos + len(start)):]


def _module(name, source):
    return 'const ' + name + ' = ((module) => {\n' + source + '\nreturn module.exports;\n})({exports:{}});\n'


def _renderer(source):
    # The adapter is owned by main. Keep the original bridge, including the
    # broker's registration/retirement and verified media readiness checks.
    source = _region(source, "const path = require('path');", 'const PROTOCOL')
    source = _region(source, 'let libraryPromise;', '// auth_reset')
    source = _region(source, "nativeFfi.onLifecycle('stop', id => { if", 'function failure')
    source = _region(source, 'async function loadLibrary(', 'function configuredOrigin')
    source = _region(source, "    this.ipc = window.require('electron')", '    this.generation = 1;',
                     '    this.ipc = ipcRenderer;\n')
    source = _region(source, '    this.nativeStopped = !nativeFfi', '    this.tokenListener =',
                     '    this.nativeStopped = true;\n')
    source = _region(source, '    if (this.removeStopListener)', '    this.retirePending(')
    source = source.replace(" || !nativeFfi.isStarted('meeting_adapter')", '')
    source = _region(source, '    await loadLibrary(', '    const [environment, proxy]', '''    const deviceId = conferenceNative('start');
    this.nativeStopped = false;
''')
    source = _region(source, '    const binding = nativeFfi.meetingBindings();', '    if (typeof deviceId')
    source = source.replace('origin: server.origin, binding', 'origin: server.origin')
    source = source.replace('config, origin, binding', 'config, origin')
    # The same config is already held in managementConfig. Compare the canonical
    # encoding directly in this isolated world, with no asynchronous digest race.
    source = source.replace("crypto.createHash('sha256').update(encoded).digest('hex')", 'encoded')
    source = source.replace('binding.initializeAuth(encoded)', "conferenceNative('configure', encoded)")
    source = source.replace('nativeFfi.meetingBindings().webState(JSON.stringify(message))',
                            "conferenceNative('engine', JSON.stringify(message))")
    source = source.replace(" && nativeFfi.isStarted('meeting_adapter')", '')
    source = source.replace('nativeFfi.meetingBindings().resetAuth()', "conferenceNative('reset')")
    source = source.replace('module.exports = { loadLibrary, createBridge', 'module.exports = { createBridge')
    source = source.replace('const settings = this.store.getStore();',
                            "const settings = { compassUrlEnable: this.store.getStore('compassUrlEnable'), "
                            "compassUrl: this.store.getStore('compassUrl') };")
    return source


def assemble(app, integration):
    native = app / 'native'
    shutil.copyfile(integration / 'sandbox_conference.js', native / 'sandbox_conference.js')
    service = (native / 'meeting_service.js').read_text()
    service = _region(service, "const path = require('path');", 'let instance;')
    # Vendor SDK builders depend on their own `this` and synchronous store.
    # Move that part alone back to the page. Do not clone the webpack store.
    start = service.index('    this.uiBuilder = Object.create(options.sdk);')
    stop = service.index('    this.bridge = createBridge(options);', start)
    builder = service[start:stop].replace('this.uiBuilder = Object.create(options.sdk)',
                                         'const uiBuilder = Object.create(s.a)')
    builder = builder.replace('this.uiBuilder', 'uiBuilder').replace('this.store.', 'S.a.').replace('this.sdk.', 's.a.')
    service = service[:start] + service[stop:]
    service = service.replace('this.sdk[method].apply(this.uiBuilder, args)', 'this.sdk[method](...args)')
    modules = ''.join([
        _module('requireOnlineLinkVariant', (app / 'shared/meeting_link_admission.js').read_text()),
        _module('nativeCapabilities', (native / 'meeting_native_capabilities.js').read_text()),
        _module('{ nativeDirectoryReply }', (native / 'meeting_directory.js').read_text()),
        _module('{ createBridge }', _renderer((native / 'meeting_renderer.js').read_text())),
        _module('meeting', service),
    ])
    preload = native / 'sandbox_preload.js'
    anchor = 'if (data.plugin) return;'
    base = preload.read_text()
    if base.count(anchor) != 1:
        raise ValueError('Missing conference preload gate')
    branch = (integration / 'sandbox_conference_preload.js').read_text()
    preload.write_text(base.replace(anchor, branch.replace('/* conference modules */', modules) + anchor))

    bundle = app / 'plugin/conference/dist/js/hwmService.js'
    source = bundle.read_text()
    # The real SDK auth requests now originate in the isolated bridge. The
    # vendor page retains its notification dispatcher, not a DLL loader.
    source = _region(source, 'let i=null,r=window.require("path"),d="",u=coreLogger.getLogger("hwmService")',
                     'var c=/[^', '')
    source = source.replace('value:function(e){l.sendTupMsg(e)}',
                            'value:function(){throw new Error("Unsupported legacy conference command")}')
    source = _region(source, 'se=window.require(window.require("path").resolve(window.__dirname,"../../../native/meeting_service.js"))',
                     '{invite:()=>Object(D.a)()', builder + '''
    se=window.desktopConference.connect({
      read:key=>S.a.getStore(key),write:(key,value)=>{S.a.setStore(key,value)},
      notify:message=>window.notifyJsTupCallback(message),
      dispatch:(name,detail)=>window.dispatchEvent(new CustomEvent(name,{detail})),
      minutes:state=>s.a.getCustomMinutesData(state),
      build:(method,args)=>s.a[method].apply(uiBuilder,args),
      pedestal:{logRootPath:Pedestal.logRootPath,appdataRootPath:Pedestal.appdataRootPath,
        callMethod:(...args)=>Pedestal.callMethod(...args),
        sendBroadcast:(...args)=>Pedestal.sendBroadcast(...args)}},''')
    source = source.replace('se.bridge.account', 'se.session().account').replace('se.bridge.generation', 'se.session().generation')
    source = source.replace('const {intent,generation}=se.bridge;', 'const {intent,generation}=se.session();')
    bundle.write_text(source)

    # Load the service bootstrap as one local resource. A partial file load
    # otherwise leaves serviceIndex running without its browser or vendor globals.
    page = bundle.parent.parent / 'hwmService.html'
    html = page.read_text()
    scripts = ('../../../native/desktop_events.js', '../../../native/sandbox_browser.js',
               '../../../native/desktop_languages.js', '../../../native/desktop_runtime.js',
               '../../../libraries/js/httpWithRsSdk.js', './libs/util.js', './js/vendor.js',
               '../../../libraries/js/osApiSdk.js', './js/serviceIndex.js')
    start = html.index('<script ')
    end = html.rindex('</script>') + len('</script>')
    expected = ''.join(f'<script src="{src}"></script>' for src in scripts)
    if ''.join(html[start:end].split()) != expected.replace(' ', ''):
        raise ValueError('Unexpected conference service scripts')
    startup = bundle.with_name('serviceBootstrap.js')
    startup.write_text('\n;\n'.join((page.parent / src).read_text() for src in scripts))
    page.write_text(html[:start] + '<script src="./js/serviceBootstrap.js"></script>' + html[end:])
