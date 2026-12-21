"""Adapt HIT 7.47's named pedestal bundles to the desktop sandbox."""
from pathlib import Path


def _replace(source, anchor, replacement, stop=None):
    if source.count(anchor) != 1:
        raise ValueError('Unexpected HIT pedestal code: ' + anchor)
    start = source.index(anchor)
    end = start + len(anchor)
    if stop is not None:
        end = source.index(stop, end)
    return source[:start] + replacement + source[end:]


def _protocol(source):
    # Keep the vendor notification tables and parser. The browser owns the
    # libraries, their log paths, callback registration and shutdown.
    source = _replace(source, ',_0x1578e6=window[', '', ";_0x57f49c['default']=")
    source = _replace(source, 'function _0x3eecbb(_0x44d709){',
                      'function _0x3eecbb(service){var _0xa10d57=a6_0x6019;this.service=service,',
                      'this[_0xa10d57(0xcb)]={}')
    source = _replace(source, ',this[_0xa10d57(0x12f)]=', '', '}var _0xd01330,')
    source = _replace(source, 'function(_0xca8e09){var _0x382795=',
                      'function({data}){return window.desktopCommand(this.service,data);',
                      "}},{'key':_0x166643(0x1f2)")
    # Replace each native descriptor and its immediate set_log_path call,
    # leaving the common-utils registration following the comma intact.
    for service, constructor, methods in (
        ('welink_login', "_0x4d12ad['default']", '_0x5bc3a9'),
        ('common_utils', '_0x23f106[(_0xdf2477(0x1b6))]', '_0x5b12ca'),
        ('websocket', '_0x4091e2[(_0x509c19(0x1b6))]', '_0x44c57c'),
        ('tup_support', '_0x6d350c[(_0x3ece99(0x1b6))]', '_0x329995'),
        ('tup_sqlite', '_0x1cf959[(_0x4db1d1(0x1b6))]', '_0x102491'),
    ):
        begin = 'new ' + constructor + '('
        stop = ',window[_0xdf2477(0xfc)]' if service == 'common_utils' else ';}catch('
        source = _replace(source, begin + "{'libPath':", begin + repr(service + '_send_msg') + ')', stop)
        source = _replace(source, "{'key':" + methods + "(0x1b3),'value':function(){", '', "{'key':")
    # Keep prepareExit, the vendor exit IPC and final application exit, not
    # the in-document library teardown between them.
    source = _replace(source, 'case 0x6:return _0xbede54[_0x2ffdcf(0x145)]=0x8,',
                      'case 0x6:', '_0xbede54[_0x2ffdcf(0x145)]=0x16;break;')
    return _replace(source, 'process.platform==="linux"&&window.require(window.require("path").resolve('
                    'window.__dirname,"../native/ffi.js")).stopAll(),', '')


def assemble(app: Path, integration: Path):
    js = app / 'pedestal/js'
    startup = js / 'bundle.js'
    # Inherit the session proxy; the document cannot change Chromium flags
    # or set proxy bypass rules.
    source = _replace(startup.read_text(), ",Pedestal[_0x2b56e9(0x1c4)]['app']", '', ';case 0xd:')
    source = _replace(source, ",Pedestal['remote'][_0x54d78c(0x241)]()", '', ',window[_0x54d78c(0x1bf)]')
    startup.write_text(_replace(source, "_0x32919f['t0']=_0x32919f['catch'](0x0),null===",
                                "_0x32919f['t0']=_0x32919f['catch'](0x0);"
                                "if(!window.coreLogger)throw _0x32919f['t0'];null==="))
    logger = js / 'HwLogger.js'
    logger.write_text(_replace(logger.read_text(), "_0x3414d6(0x114c9)['hostname']()", 'location.hostname'))
    middle = js / 'HwMiddleGround.js'
    source = _replace(middle.read_text(), '_0x380ab2=_0xb903c2(0xe4f3)', '_0x380ab2=()=>_0xb903c2(0xe4f3)')
    source = _replace(source, '_0x9b8931=_0xad1e3a[', '_0xad1e3a.next=0xa,desktopPlatform.tenant()',
                      ';case 0xa:if(!(_0x46ecd5=')
    middle.write_text(_replace(source, '_0x380ab2[_0x2e3a21(0x3bc)]', '_0x380ab2()[_0x2e3a21(0x3bc)]'))

    # Reuse the signed Linux updater, not the vendor's Windows downloader.
    native = app / 'native'
    updater = (native / 'update_renderer.js').read_text()
    updater = _replace(updater, "const { failure } = require('./platform_settings');", '')
    updater = updater.replace("require('./platform')", 'window.desktopPlatformAdapter')
    updater = _replace(updater, 'module.exports = ', 'window.desktopUpdate = ')
    platform = native / 'desktop_platform.js'
    platform.write_text(_replace(platform.read_text(), '\n})();\n', '\n' + updater + '\n})();\n'))

    # These imports run even when the user never invokes the external tools.
    deny = '()=>{throw new DOMException("Process execution denied","NotAllowedError")}'
    for filename, imports in (
        ('HwCommon.js', (('_0x2f0f69', "_0x2f0f69=_0x3b7b06(0x89f5)['spawn']"),)),
        ('HwUI.js', (('_0x5122a3', '_0x5122a3=_0x3ae38a(0x89f5)[_0x12dbf8(0xc78)]'),)),
        ('HwLazyUi.js', (
            ('_0x48dfeb', "_0x48dfeb=_0x5ecae1(0x89f5)['exec']"),
            ('_0x16e587', "_0x20508f=_0x449286(0x89f5),_0x16e587=(_0x20508f['spawn'],_0x20508f[_0x1ecfd6(0x12bf)])"),
        )),
    ):
        path = js / filename
        source = path.read_text()
        for binding, launcher in imports:
            source = _replace(source, launcher, binding + '=' + deny)
        path.write_text(source)

    core = js / 'HwTup.js'
    core.write_text(_protocol(core.read_text()))
    database = js / 'HwDb.js'
    database.write_text(_replace(database.read_text(), '_0x5f2c8e[_0x5ea4e3(0x202)]=0x5,_0x43f6de()',
                                 '_0x5f2c8e[_0x5ea4e3(0x202)]=0x5,desktopPlatform.storage()'))
    settings = js / 'HwSetting.js'
    provider = '0x5465:(_0x53e8ee,_0x259609,_0x224add)=>{'
    settings.write_text(_replace(settings.read_text(), provider, provider + '_0x53e8ee.exports=window.require("fs")',
                                 '},0x5b50:'))
