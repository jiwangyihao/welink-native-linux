"""Rebuild renderer assets from the installed image, in dependency order."""
import hashlib
from pathlib import Path

DERIVED = (
    'resources/app/native/desktop_languages.js',
    'resources/app/native/desktop_runtime.js',
    'resources/app/plugin/conference/dist/js/serviceBootstrap.js',
)


def _desktop_runtime(source):
    # Each locked runtime uses a different local for the optional file loader.
    loader = {
        'eea080804e73ebd82e509e33bd2e0d0f93f52ac965fa753659f0c3e912d6d008': b'_',
        '2c47f4803ae1c46fa8ded6ceb9863d23615098b207b1b8f182281bf9a032656a': b'S',
    }.get(hashlib.sha256(source).hexdigest())
    if loader is None:
        raise ValueError('Unexpected desktop runtime input')
    if loader == b'S':
        # HIT also imports a second log4js build for its plugin logger.
        source = source.replace(b'(r=n(4166))', b'(r=window.desktopLog)')
    for old, new, count in (
        (b'a(n(1779)),o=n(5349)', b'a(window.desktopLog),o=n(5349)', 1),
        (b'var ' + loader + b'=n(9896),', b'var ', 1),
        (loader + b'.readFile(e,', b'n(9896).readFile(e,', 1),
        (b'=window.require("net"),', b'=()=>window.require("net"),', 2),
        (b'f.connect({port:o})', b'f().connect({port:o})', 1),
        (b'd.createServer()', b'd().createServer()', 1),
    ):
        if source.count(old) != count:
            raise ValueError('Unexpected runtime dependency: ' + repr(old))
        source = source.replace(old, new)
    return b'((__dirname)=>{\n' + source + b'\n})(desktopBootstrap.root+"/pedestal/js");\n'


def derive(image, name):
    app = Path(image).resolve() / 'resources/app'

    def regular(path):
        if path.resolve() != path or not path.is_file():
            raise ValueError('Missing regular renderer input: ' + str(path))
        return path

    if name == DERIVED[0]:
        lines = ['const desktopLanguages = {}, wifiLanguages = {};']
        for variable, base in [('desktopLanguages', 'pedestal'), ('wifiLanguages', 'plugin/OneWIFI/dist')]:
            for code in ('1033', '2052'):
                lines.append(f'{variable}[{code}] = () => Object.assign({{}},')
                files = sorted((app / base / 'resources/language' / code).glob('*.js'))
                if not files:
                    raise ValueError('Missing language sources: ' + base + '/' + code)
                for path in files:
                    lines.append('((module)=>{\n' + regular(path).read_text(encoding='utf-8') +
                                 '\nreturn module.exports;})({exports:{}}),')
                lines.append(');')
        return '\n'.join(lines).encode()
    if name == DERIVED[1]:
        return _desktop_runtime(regular(app / 'pedestal/js/viewruntime.js').read_bytes())
    if name == DERIVED[2]:
        scripts = ('native/desktop_events.js', 'native/sandbox_browser.js',
                   'native/desktop_languages.js', 'native/desktop_runtime.js',
                   'libraries/js/httpWithRsSdk.js', 'plugin/conference/dist/libs/util.js',
                   'plugin/conference/dist/js/vendor.js', 'libraries/js/osApiSdk.js',
                   'plugin/conference/dist/js/serviceIndex.js')
        return b'\n;\n'.join(regular(app / script).read_text(encoding='utf-8').encode() for script in scripts)
    raise ValueError('Unknown renderer asset: ' + name)
