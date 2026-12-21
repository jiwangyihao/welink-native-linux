from shutil import copyfile


def assemble(app, integration):
    native = app / 'native'
    copyfile(integration / 'sandbox_im.js', native / 'sandbox_im.js')
    target = app / 'plugin/im/dist/static/js/im.js'
    source = target.read_text()

    def replace_span(start, end, replacement):
        nonlocal source
        if source.count(start) != 1:
            raise ValueError('Unexpected ordinary IM bundle: ' + start)
        pos = source.index(start)
        source = source[:pos] + replacement + source[source.index(end, pos + len(start)):]

    # The promise and store subscription must stay in the IM webpack realm.
    gate = (native / 'im_readiness.js').read_text()
    gate = gate[gate.index('function createImReadiness('):gate.index('module.exports =')]
    replace_span('static NativeReadiness(){if(!p.nativeReadiness){', '{window,makePromise:i(307436)',
                 'static NativeReadiness(){if(!p.nativeReadiness){' + gate +
                 'p.nativeReadiness=createImReadiness(')

    # Keep the vendor SQLite response dispatcher and notification registrations,
    # but move callback pointer creation and all ABI/path choices out of the page.
    replace_span('async LoadLibrary(e,t,i,a,r){const s=window.require(i);',
                 'e=>((0,n.default)(()=>{const t=JSON.parse(e);if(t.notify>0',
                 'bindDesktopCallback(){this.dllCallback_=')
    replace_span(')),l=this.sqliteLib_.InitSqliteService(', 'SendMsg(e){this.sqliteLib_', ')}')
    replace_span('async LoadLibrary(e){let{dbPath:t,appName:i,ffiPath:a,imDllPath:r,logPath:o}=e;',
                 'return this.setNotifyFunc(3,e=>',
                 'bindDesktopNotifications(n){this.api_.bindDesktopCallback();')
    replace_span('static async LoadLibrary(e,t,logPath){', 'async LoadLibrary(e,t,i){return this.moduleType',
                 'static async LoadLibrary(config){'
                 'const receive={im:p.LibCallback,offline:config.tupOfflineFile.offline.jsImCallback,'
                 'tools:config.tupNativetools.tools.jsImCallback,archive:config.tupImAndexport.imAndexport.jsImCallback,'
                 'sqlite:text=>config.tupSqlite.api_.dllCallback_(text)};'
                 'return window.desktopPlatform.startIm((service,text,type)=>receive[service](text,type))}')
    replace_span('Shutdown(){if(process.platform==="linux")p.NativeReadiness().stop();', 'SendMsg(e){return p.imLib?',
                 'Shutdown(){p.NativeReadiness().stop();return window.desktopPlatform.stopIm()}')
    replace_span('this.tupImAndexport=l.default.getInstance("tupImAndexport");const e=window.Pedestal.getAddonPath();',
                 'this.tupImNotify.register(),this.tupAdapterNotify.register()',
                 'this.tupImAndexport=l.default.getInstance("tupImAndexport")}init(){const start=async check=>{'
                 'check();const receipt=await this.tupIm.imManager.LoadLibrary(this);'
                 'if(receipt.result!==0)throw receipt;check();this.tupSqlite.bindDesktopNotifications(receipt.result);')
    target.write_text(source)
