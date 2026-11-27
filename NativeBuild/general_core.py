"""Minimal Linux core rebases for the pinned ordinary WeLink 7.59.1 frontend.

The ordinary cold loader uses HwTup.jsc, but its own federation container also
exports the real HwTup source as chunk 4359/module 44359. Linux selects that
same-version entry, not the old HIT implementation. Both cached files remain
untouched. Only authored changes and small upstream anchors belong here.
"""

import hashlib


CACHED_CORE = {
    "pedestal/js/HwTup.js": "47b708a960dfabc912824313592e5e249340d34391fc48b02c52293f8f58b832",
    "pedestal/js/HwTup.jsc": "968a449b2dd3e0d61604a0f4be83d2136417758ca9cd2a5fbfc4b8e86d7f970d",
}


def install(app, require):
    """Run after ordinary prepared overrides, before data/conference repairs."""
    native = ('window.require(window.require("path").join('
              'window.__dirname,"../native/platform"))')
    ffi = ('window.require(window.require("path").join('
           'window.__dirname,"../native/ffi"))')

    def patch(relative, changes):
        filename = app / relative
        source = filename.read_text(encoding="utf-8")
        for before, after in changes:
            require(source.count(before) == 1,
                    f"Unexpected ordinary core anchor in {relative}: {before[:100]}")
            source = source.replace(before, after)
        filename.write_text(source, encoding="utf-8")

    for relative, expected in CACHED_CORE.items():
        require(hashlib.sha256((app / relative).read_bytes()).hexdigest() == expected,
                f"The ordinary cached core must remain unchanged: {relative}")

    # The official federation export identifies the source entry independently
    # of the cached bundle. Do not guess IDs from the older HIT webpack build.
    remote = (app / "pedestal/js/WelinkPedestalRemoteEntry.js").read_text(encoding="utf-8")
    require(remote.count("'./HwTup':()=>_0x42b271['e'](0x1107)") == 1 and
            remote.count("(()=>()=>_0x42b271(0xad47))") == 1,
            "Unexpected ordinary HwTup federation export")
    host = (app / "pedestal/js/bundle.js").read_text(encoding="utf-8")
    require(host.count("0x1c1a:[0x1c1a]") == 1 and
            host.count("0x1c1a:[_0x481dd2(0xfa),_0x481dd2(0xd6),0x7b54]") == 1,
            "Unexpected ordinary host HwTup remote mapping")
    startup = ("LazyLoad[_0x4f387b(0x14d)]('coreRsHttp',"
               "_0x4f387b(0x109),_0x4f387b(0x166))")
    # The HTTP SDK has already initialized coreRsHttp at this point; upstream
    # reuses that lazy-loader cache key for HwTup. Its result is not a core-ready
    # flag. Use host remote 7194, not container-local module 44359. Preserve the
    # real remote loader/cache and assert SDK side effects before continuing.
    load_core = (
        '_0x2ff1db.e(7194).then(()=>{_0x2ff1db(7194);const sdk=window.coreTup;'
        'if(!sdk||typeof sdk.loginSDK?.loginInit!=="function"||'
        'typeof sdk.loginSDK?.loginLogicAuthorize!=="function"||'
        'typeof sdk.utilSDK?.getRegInfo!=="function"||'
        'typeof sdk.HWTupSupport?.getinstance!=="function"||'
        'typeof sdk.HWTupSqlite?.getinstance!=="function"||'
        'typeof sdk.HWTupSqlite?.prototype?.initdbpath!=="function"||'
        'typeof sdk.exitApp!=="function"||typeof window.sendUtilMessage!=="function")'
        'throw new Error("The ordinary native core SDK did not initialize");'
        + native + '.installSdkMethods();return window.coreRsHttp;})'
    )
    patch("pedestal/js/6302.chunk.js", [
        (startup, '("linux"===process.platform?' + load_core + ':' + startup + ')'),
        ("_0x56c4b5['error'](_0x3ea85b(0xd9),_0x512b98);case 0xd:",
         "_0x56c4b5['error'](_0x3ea85b(0xd9),_0x512b98);"
         'if("linux"===process.platform)throw _0x512b98;case 0xd:'),
    ])

    # Module 66859 initdbpath command 79 supplies the existing native encrypted
    # SQLite provider with its real profile KMC directory. All other arguments,
    # including the ordinary product's NEW_APP_NAME, are retained verbatim.
    kmc = "return this[_0x4ef3c8(0x144)]({'data':_0x4ac00d});"
    will_exit = "appService[_0x5898d0(0x1ae)]()['invoke'](_0x5898d0(0xd9))"
    exit_process = "Pedestal[_0x5898d0(0x19d)][_0x5898d0(0xe0)]['exit']()"
    changes = [
        (kmc, 'if("linux"===process.platform)'
         '_0x4ac00d.param._kmcpath=appService.getKmcPath();' + kmc),
        # 2823/module 22823 owns the original doLogout confirmation. Its early
        # DOM exitApp notification is NOT consent. Only coreTup's final exit
        # reaches this invoke, after that decision (or explicit pre-login quit).
        (will_exit, '("linux"===process.platform?' + native + '.prepareExit()'
         '.then(()=>'+ will_exit + '):' + will_exit + ')'),
        (exit_process, '("linux"===process.platform&&' + ffi + '.stopAll(),'
         + exit_process + ')'),
        # Module 84230 hands the complete authorization input to debug logging.
        # Keep the lifecycle message, not passwords/proxy credentials/tokens.
        # This does not change command 4 or any operational error report.
        ("_0x294e31[_0x54f9d9(0x137)](_0x54f9d9(0x1f6),_0x129701);",
         '"linux"===process.platform?'
         "_0x294e31[_0x54f9d9(0x137)](_0x54f9d9(0x1f6)):"
         "_0x294e31[_0x54f9d9(0x137)](_0x54f9d9(0x1f6),_0x129701);"),
    ]
    # The upstream constructors log a load error and otherwise publish broken
    # SDK instances. Linux must fail startup rather than look initialized without
    # its actual native library. Non-Linux error behavior remains unchanged.
    for before, variable in (
        ("catch(_0x5c1e15){_0x294e31[_0x136305(0x14f)](_0x136305(0xf2),_0x5c1e15);}", "_0x5c1e15"),
        ("catch(_0x4d72ce){_0x557781['error'](_0x3f356c(0x210),_0x4d72ce);}", "_0x4d72ce"),
        ("catch(_0x299eda){_0x974e6f['error'](_0x388733(0x220),_0x299eda);}", "_0x299eda"),
        ("catch(_0x34f85b){_0x1f01b0[_0x1f6de1(0x14f)]('HWTupSqlite',_0x34f85b);}", "_0x34f85b"),
    ):
        changes.append((before, before[:-1] +
                        'if("linux"===process.platform)throw ' + variable + ';}'))
    patch("pedestal/js/4359.chunk.js", changes)

    # Module 16768 initMain: bookmarks are a macOS capability, not evidence of
    # Linux permission. Keep tray setup and the cancellable hide-on-close handler.
    bookmarks = "appService[_0x47e5bb(0x27d)]()"
    patch("pedestal/js/6146.chunk.js", [
        (bookmarks, '("linux"!==process.platform||' + native +
         '.getCapabilities().securityScopedBookmarks)&&' + bookmarks),
    ])

    # The old HIT privacy override repaired a free `entry` identifier. This
    # version already uses the local _dealOk entry. Preserve both consent storage
    # and the ordinary product's first-install routing instead of replaying it.
    privacy = (app / "pedestal/js/5725.chunk.js").read_text(encoding="utf-8")
    require(privacy.count("coreAccount[_0x464b11(0x189)]({'entry':_0x532d16,"
                          "'coolSetup':!0x0,'checkLoginStatus':!0x0,'isDoLoading':!0x0})") == 1,
            "Unexpected ordinary first-privacy continuation")
