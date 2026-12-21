"""Bind HIT 7.47's conference SDK and HTTP transport to the isolated preload."""
import shutil

from sandbox_conference import _module, _region, _renderer


def _replace(source, marker, replacement):
    if source.count(marker) != 1:
        raise ValueError('Unexpected HIT SDK source: ' + marker)
    return source.replace(marker, replacement)


def _http(filename):
    source = _replace(filename.read_text(), ',x.setLogPath(t)', '')
    # Retain the SDK's response table. Only the owner can construct the native
    # configuration; never forward the page's request parameters to it.
    end = 'o(x,"msgHttpWithRsCallback",void 0)'
    source = _region(source, ',b=null,_=window.require("path"),x=function()', end)
    source = _replace(source, end, '''
    ,x={async sendTupHttpMsg({cmd,sno,description}) {
      let result = -1;
      try {
        if (cmd === 102) result = await window.desktopHttp.configure();
        else console.warn('Denied desktop HTTP operation', cmd);
      } catch (error) { console.error('Desktop HTTP configuration failed', error.message); }
      w.handleTupCallback({rsp:cmd,sno,description,result,param:null});
    }}''')
    # The browser module map uses exact filenames, not Node's extension lookup.
    filename.write_text(source.replace('"app/native/update_renderer"', '"app/native/update_renderer.js"'))


def _preload(app, integration):
    native = app / 'native'
    shutil.copyfile(integration / 'sandbox_conference.js', native / 'sandbox_conference.js')
    service = _region((native / 'meeting_service.js').read_text(), "const path = require('path');", 'let instance;')
    # HIT module h.a is the live store. Keep its synchronous reads and the SDK
    # receiver on the page, including the service's tenant-evidence checks.
    start = service.index('    this.uiBuilder = Object.create(options.sdk);')
    stop = service.index('    this.bridge = createBridge(options);', start)
    builder = service[start:stop].replace('this.uiBuilder = Object.create(options.sdk)',
                                          'const uiBuilder = Object.create(s.a)')
    builder = builder.replace('this.uiBuilder', 'uiBuilder').replace('this.store.', 'h.a.').replace('this.sdk.', 's.a.')
    service = _replace(service[:start] + service[stop:], 'this.sdk[method].apply(this.uiBuilder, args)',
                       'this.sdk[method](...args)')
    modules = ''.join([
        _module('requireOnlineLinkVariant', (app / 'shared/meeting_link_admission.js').read_text()),
        _module('nativeCapabilities', (native / 'meeting_native_capabilities.js').read_text()),
        _module('{ nativeDirectoryReply }', (native / 'meeting_directory.js').read_text()),
        _module('{ createBridge }', _renderer((native / 'meeting_renderer.js').read_text())),
        _module('meeting', service),
    ])
    branch = _replace((integration / 'sandbox_conference_preload.js').read_text(), '/* conference modules */', modules)
    preload = native / 'sandbox_preload.js'
    gate = 'if (data.plugin) return;'
    preload.write_text(_replace(preload.read_text(), gate, branch + gate))
    return builder


def _bundle(filename, builder):
    source = _region(filename.read_text(), 'let i=null,r=window.require("path"),d=r.join(window.__dirname,"../meeting_adapter.dll")',
                     'var l=/[^')
    source = _replace(source, 'value:function(e){_.sendTupMsg(e)}',
                      'value:function(){throw new Error("Unsupported legacy conference command")}')
    source = _region(source, '!function(){if(!Object(a.a)())return;let e=n(92).join(window.__dirname,"../../../pedestal/crashMonitor/crashMonitorSdk.node")',
                     'let J=function(e)')
    source = _region(source, 'ae=window.require("os").platform()==="linux"?window.require(window.require("path").resolve(window.__dirname,"../../../native/meeting_service.js"))',
                     '{invite:()=>Object(L.a)()', builder + '''
    ae=window.desktopConference.connect({
      read:key=>h.a.getStore(key),write:(key,value)=>{h.a.setStore(key,value)},
      notify:message=>window.notifyJsTupCallback(message),
      dispatch:(name,detail)=>window.dispatchEvent(new CustomEvent(name,{detail})),
      minutes:state=>s.a.getCustomMinutesData(state),
      build:(method,args)=>s.a[method].apply(uiBuilder,args),
      pedestal:{logRootPath:Pedestal.logRootPath,appdataRootPath:Pedestal.appdataRootPath,
        callMethod:(...args)=>Pedestal.callMethod(...args),
        sendBroadcast:(...args)=>Pedestal.sendBroadcast(...args)}},''')
    source = _region(source, ':(2===window.envInfo.versionType?J.getInstance():Object(a.b)()?E.getInstance():U.getInstance())',
                     ',window.confService=ae;')
    filename.write_text(source)


def assemble(app, integration):
    _http(app / 'libraries/js/httpWithRsSdk.js')
    dist = app / 'plugin/conference/dist'
    _bundle(dist / 'js/hwmService.js', _preload(app, integration))

    # Keep the bootstrap order identical to the installed-image derivation.
    page = dist / 'hwmService.html'
    html = page.read_text()
    scripts = ('../../../native/desktop_events.js', '../../../native/sandbox_browser.js',
               '../../../native/desktop_languages.js', '../../../native/desktop_runtime.js',
               '../../../libraries/js/httpWithRsSdk.js', './libs/util.js', './js/vendor.js',
               '../../../libraries/js/osApiSdk.js', './js/serviceIndex.js')
    start = html.index('<script ')
    end = html.rindex('</script>') + len('</script>')
    expected = ''.join(f'<script src="{src}"></script>' for src in scripts)
    if ''.join(html[start:end].split()) != expected.replace(' ', ''):
        raise ValueError('Unexpected HIT conference service scripts')
    (dist / 'js/serviceBootstrap.js').write_text('\n;\n'.join((dist / src).read_text() for src in scripts))
    page.write_text(html[:start] + '<script src="./js/serviceBootstrap.js"></script>' + html[end:])
