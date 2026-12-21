"""Bind both HIT 7.47 IM bundles to the sandboxed desktop services."""
from shutil import copyfile

from general_data import Patch


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _common(directory):
    patch = Patch(directory, 'common.js', _require)
    # Use the browser's restricted file provider instead of initializing fs-extra.
    patch.between('21605:(e,t,a)=>{"use strict";e.exports=Object.assign({},a(98737)',
                  '},23376:(e,t,a)=>', '21605:e=>{e.exports=window.require("fs")')
    # Optional operations must not load their Node dependencies during startup.
    for before, after in (
        ('Me=_t(a(58611))', 'Me=()=>_t(a(58611))'),
        ('r=Me.request(n,(e=>', 'r=Me().request(n,(e=>'),
        ('const n=window.require("zlib");t.gzip=e=>n.gzipSync', 't.gzip=e=>window.require("zlib").gzipSync'),
        (',o=window.require("zlib");t.unZip', ',o=()=>window.require("zlib");t.unZip'),
        ('o.unzipSync(t)', 'o().unzipSync(t)'),
        ('o.gzipSync(t)', 'o().gzipSync(t)'),
        ('const o=window.require("child_process"),s=', 'const o=()=>window.require("child_process"),s='),
        ('o.exec(u.join(" ")', 'o().exec(u.join(" ")'),
    ):
        patch.change(before, after)
    patch.save()


def _im(directory, gate):
    patch = Patch(directory, 'im.js', _require)
    patch.between('static NativeReadiness(){if(!p.nativeReadiness){', '{window,makePromise:i(45488)',
                  'static NativeReadiness(){if(!p.nativeReadiness){' + gate +
                  'p.nativeReadiness=createImReadiness(')
    # Retain HIT's SQLite dispatch table and notification handlers in this realm.
    patch.between('async LoadLibrary(e,t,i,a,r){const s=window.require(i);',
                  'e=>((0,n.default)((()=>{const t=JSON.parse(e);if(t.notify>0',
                  'bindDesktopCallback(){this.dllCallback_=')
    patch.between('))),l=this.sqliteLib_.InitSqliteService(', 'SendMsg(e){this.sqliteLib_', ')}')
    patch.between('async LoadLibrary(e){let{dbPath:t,appName:i,ffiPath:a,imDllPath:r,logPath:o}=e;',
                  'return this.setNotifyFunc(3,(e=>',
                  'bindDesktopNotifications(n){this.api_.bindDesktopCallback();')
    patch.between('static async LoadLibrary(e,t,i){if (window.require("os").platform() === "linux")',
                  'async LoadLibrary(e,t,i){return this.moduleType',
                  'static async LoadLibrary(config){'
                  'const receive={im:p.LibCallback,offline:config.tupOfflineFile.offline.jsImCallback,'
                  'tools:config.tupNativetools.tools.jsImCallback,archive:config.tupImAndexport.imAndexport.jsImCallback,'
                  'sqlite:text=>config.tupSqlite.api_.dllCallback_(text)};'
                  'return window.desktopPlatform.startIm((service,text,type)=>receive[service](text,type))}')
    patch.between('Shutdown(){if(window.require("os").platform()==="linux")p.NativeReadiness().stop();',
                  'SendMsg(e){return p.imLib?',
                  'Shutdown(){p.NativeReadiness().stop();return window.desktopPlatform.stopIm()}')
    patch.between(',(0,C.default)(this,"imDllPath","");const e=(0,R.getAppPath)();',
                  'this.tupImNotify.register(),this.tupAdapterNotify.register()',
                  '}init(){const start=async check=>{check();'
                  'const receipt=await this.tupIm.imManager.LoadLibrary(this);'
                  'if(receipt.result!==0)throw receipt;check();this.tupSqlite.bindDesktopNotifications(receipt.result);')
    patch.save()


def assemble(app, integration):
    native = app / 'native'
    copyfile(integration / 'sandbox_im.js', native / 'sandbox_im.js')
    gate = (native / 'im_readiness.js').read_text(encoding='utf-8')
    gate = gate[gate.index('function createImReadiness('):gate.index('module.exports =')]
    for directory in (app / 'pedestal/im/static/js', app / 'plugin/im/dist/im/static/js'):
        _common(directory)
        _im(directory, gate)
