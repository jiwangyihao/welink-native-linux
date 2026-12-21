from pathlib import Path
import shutil
import sys


def assemble(app, integration):
    events_path = Path('/usr/share/nodejs/events/events.js')
    if not events_path.is_file():
        raise RuntimeError('Install node-events to build ordinary WeLink (see docs/BUILD.md)')
    native = app / 'native'
    for name in ('sandbox_main', 'sandbox_browser', 'sandbox_preload', 'sandbox_platform',
                 'sandbox_services', 'sandbox_common'):
        shutil.copyfile(integration / (name + '.js'), native / (name + '.js'))
    index = app / 'pedestal/index.html'
    html = index.read_text()
    anchor = '<script src="libs/CLBuildInfo.js">'
    if html.count(anchor) != 1:
        raise ValueError('Unexpected ordinary entry')
    startup = app / 'pedestal/js/6302.chunk.js'
    source = startup.read_text()
    failure = "_0x512b98=_0x27b4bb['v'],null==="
    if source.count(failure) != 1:
        raise ValueError('Unexpected ordinary startup error handler')
    # Linux inherits the configured session proxy. Do not grant the document
    # control of Chromium command-line switches or proxy bypass rules.
    pos = source.index(',Pedestal[_0x621b9f(0x123)]', source.index('_0x31d313=_0x2f2e5c'))
    source = source[:pos] + source[source.index(';case 0x2:return _0x4679f1', pos):]
    startup.write_text(source.replace(failure,
        "_0x512b98=_0x27b4bb['v'];if(!window.coreLogger)throw _0x512b98;null==="))
    logger = app / 'pedestal/js/5111.chunk.js'
    source = logger.read_text()
    host = '_0x384ec3(0x114c9)[_0x318312(0x120)]()'
    if source.count(host) != 1:
        raise ValueError('Unexpected ordinary logger')
    logger.write_text(source.replace(host, 'location.hostname'))
    common = app / 'pedestal/js/6146.chunk.js'
    source = common.read_text()
    process_api = '_0x1c08fa=_0x3565c5(0x89f5)[_0x1f7fe4(0x483)]'
    if source.count(process_api) != 1:
        raise ValueError('Unexpected process launcher import')
    common.write_text(source.replace(process_api,
        '_0x1c08fa=()=>{throw new DOMException("Process execution denied", "NotAllowedError")}'))
    share = app / 'pedestal/js/908.chunk.js'
    source = share.read_text()
    launcher = '_0x178f98=_0x8687da(0x89f5)[_0x405550(0x1ec)]'
    if source.count(launcher) != 1:
        raise ValueError('Unexpected external sharing launcher')
    share.write_text(source.replace(launcher,
        '_0x178f98=()=>{throw new DOMException("Process execution denied", "NotAllowedError")}'))
    core = app / 'pedestal/js/4359.chunk.js'
    source = core.read_text()
    # The protocol keeps the vendor event registration and response parser.
    # Native lifetime, ABI, logging and paths belong to the browser process.
    for start, stop, replacement in [
        (',_0x4a3184=window[', ';_0x330ed8[', ''),
        ('this[_0x1c0b61(0xf3)]=', 'this[_0x1c0b61(0x10d)]=', 'this.service=_0x23757e,'),
        ("this['_isInit']||(_0x1241ec[", "}},{'key':_0x1b49f4(0x1bc)",
         'return window.desktopCommand(this.service,_0x35b662);'),
    ]:
        if source.count(start) != 1:
            raise ValueError('Unexpected ordinary protocol: ' + start)
        pos = source.index(start)
        source = source[:pos] + replacement + source[source.index(stop, pos):]
    for name in ('welink_login', 'common_utils', 'tup_sqlite', 'tup_support', 'websocket'):
        marker = "['" + name + "_set_log_path']("
        pos = source.index(marker)
        start = source.rindex(',this[', 0, pos)
        end = source.index(');', pos) if name != 'common_utils' else source.index('),window[', pos)
        source = source[:start] + source[end + 1:]
    core.write_text(source)
    database = app / 'pedestal/js/5611.chunk.js'
    source = database.read_text()
    salt = "_0x49b13b['n']=0x2,_0x476c3d()"
    if source.count(salt) != 1:
        raise ValueError('Unexpected database bootstrap')
    database.write_text(source.replace(salt, "_0x49b13b['n']=0x2,desktopPlatform.storage()"))
    languages = ['const desktopLanguages = {}, wifiLanguages = {};']
    for name, base in [('desktopLanguages', 'pedestal'), ('wifiLanguages', 'plugin/OneWIFI/dist')]:
        for code in ('1033', '2052'):
            languages.append(f'{name}[{code}] = () => Object.assign({{}},')
            for file in sorted((app / base / 'resources/language' / code).glob('*.js')):
                languages.append('((module)=>{\n' + file.read_text() + '\nreturn module.exports;})({exports:{}}),')
            languages.append(');')
    (native / 'desktop_languages.js').write_text('\n'.join(languages))
    runtime = (app / 'pedestal/js/viewruntime.js').read_text()
    # The browser runtime keeps the original local event routing. Resolve optional
    # native dependencies at the operation, never during page initialization.
    for old, new, count in [
        ('a(n(1779)),o=n(5349)', 'a(window.desktopLog),o=n(5349)', 1),
        ('var _=n(9896),E=', 'var E=', 1), ('_.readFile(e,', 'n(9896).readFile(e,', 1),
        ('=window.require("net"),', '=()=>window.require("net"),', 2),
        ('f.connect({port:o})', 'f().connect({port:o})', 1),
        ('d.createServer()', 'd().createServer()', 1),
    ]:
        if runtime.count(old) != count:
            raise ValueError('Unexpected ordinary runtime: ' + old)
        runtime = runtime.replace(old, new)
    (native / 'desktop_runtime.js').write_text('((__dirname)=>{\n' + runtime + '\n})(desktopBootstrap.root+"/pedestal/js");\n')
    platform = (native / 'platform.js').read_text()
    adapter = (native / 'sandbox_platform.js').read_text()
    platform = (platform[:platform.index("const { failure }")] + adapter +
                platform[platform.index('let installed'):platform.index('function unpack(')] +
                platform[platform.index('function report('):platform.index('function onMessage(')] +
                platform[platform.index('function isLanguage('):])
    platform = platform.replace("fs, fsPromise: fs.promises, path,\n      spawn: require('child_process').spawn", 'fs, path')
    platform = platform.replace('module.exports = Object.freeze(platform);',
                                'window.desktopPlatformAdapter = Object.freeze(platform);')
    for relative, begin, end, export in [
        ('pedestal/js/1605.chunk.js', '0x5465:(_0x32ccc6,_0x2c4232,_0x25d93e)=>{', '},0x5b50:', '_0x32ccc6'),
        ('plugin/im/dist/static/js/common.js', '621605:(e,t,n)=>{', '},823376:', 'e'),
    ]:
        target = app / relative
        text = target.read_text()
        if text.count(begin) != 1 or text.count(end) != 1:
            raise ValueError('Unexpected file provider: ' + relative)
        if relative.startswith('plugin/im/'):
            for old, new in [
                ('Re=Et(n(958611))', 'Re=()=>Et(n(958611))'),
                ('r=Re.request(n,e=>', 'r=Re().request(n,e=>'),
                ('const r=window.require("zlib");t.gzip=e=>r.gzipSync', 't.gzip=e=>window.require("zlib").gzipSync'),
                (',o=window.require("zlib");t.unZip', ',o=()=>window.require("zlib");t.unZip'),
                ('o.unzipSync(t)', 'o().unzipSync(t)'), ('o.gzipSync(t)', 'o().gzipSync(t)'),
                ('const o=window.require("child_process"),s=', 'const o=()=>window.require("child_process"),s='),
                ('o.exec(u.join(" ")', 'o().exec(u.join(" ")'),
            ]:
                if text.count(old) != 1:
                    raise ValueError('Unexpected optional IM dependency: ' + old)
                text = text.replace(old, new)
        pos = text.index(begin)
        target.write_text(text[:text.index('{', pos) + 1] + export + '.exports=window.require("fs")' + text[text.index(end, pos):])
    (native / 'desktop_platform.js').write_text('(() => {\n' + platform + '\n})();\n')
    events = events_path.read_text()
    (native / 'desktop_events.js').write_text('window.desktopEvents = ((module)=>{\n' + events +
        '\nreturn module.exports;})({exports:{}});\n')
    scripts = ''.join(f'<script src="../native/{name}.js"></script>' for name in
                      ('desktop_events', 'sandbox_browser', 'desktop_languages', 'desktop_platform', 'desktop_runtime'))
    index.write_text(html.replace(anchor, scripts + anchor))
    plugin_scripts = ''.join(f'<script src="../../../native/{name}.js"></script>' for name in
                             ('desktop_events', 'sandbox_browser', 'desktop_languages', 'desktop_runtime'))
    for page in ('hwaUt/dist/index.html', 'OneWIFI/dist/index.html',
                 'conference/dist/index.html', 'conference/dist/hwmService.html'):
        filename = app / 'plugin' / page
        text = filename.read_text()
        filename.write_text(text.replace('<script ', plugin_scripts + '<script ', 1))
    # Preserve the SDK's response table; no library handles or native request
    # payloads cross the document boundary.
    http = app / 'libraries/js/httpWithRsSdk.js'
    source = http.read_text()
    begin = ',x=null,k=window.require("path"),O=function()'
    end = 'i(O,"msgHttpWithRsCallback",void 0)'
    log_path = ',O.setLogPath(r)'
    if any(source.count(marker) != 1 for marker in (begin, end, log_path)):
        raise ValueError('Unexpected ordinary HTTP transport')
    source = source.replace(log_path, '')
    http.write_text(source[:source.index(begin)] + '''
    ,O={async sendTupHttpMsg({cmd,sno,description}) {
      let result = -1;
      try {
        if (cmd === 102) result = await window.desktopHttp.configure();
        else console.warn('Denied desktop HTTP operation', cmd);
      } catch (error) { console.error('Desktop HTTP configuration failed', error.message); }
      w.handleTupCallback({rsp:cmd,sno,description,result,param:null});
    }}''' + source[source.index(end) + len(end):])
    from sandbox_im import assemble as assemble_im
    from sandbox_conference import assemble as assemble_conference
    assemble_im(app, integration)
    assemble_conference(app, integration)


if __name__ == '__main__':
    source = Path(__file__).resolve().parent.parent / 'NativeIntegration'
    app = Path(sys.argv[1])
    shutil.copyfile(source / 'main.js', app / 'native/main.js')
    assemble(app, source)
