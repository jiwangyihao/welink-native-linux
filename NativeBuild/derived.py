"""Rebuild renderer assets from the installed image, in dependency order."""
import hashlib
from pathlib import Path

DERIVED = (
    'resources/app/native/desktop_languages.js',
    'resources/app/native/desktop_runtime.js',
    'resources/app/plugin/conference/dist/js/serviceBootstrap.js',
)


def _desktop_runtime(source):
    # Offsets in the locked viewruntime.js. Move the existing file loader to
    # its call site and defer the two socket imports until first use.
    if hashlib.sha256(source).hexdigest() != 'eea080804e73ebd82e509e33bd2e0d0f93f52ac965fa753659f0c3e912d6d008':
        raise ValueError('Unexpected desktop runtime input')
    return b''.join((
        b'((__dirname)=>{\n', source[:14662], b'window.desktopLog', source[14669:50909],
        source[50919:56856], source[50911:50918], source[56857:90152],
        b'()=>', source[90152:91388], b'()', source[91388:95484],
        b'()=>', source[95484:96125], b'()', source[96125:],
        b'\n})(desktopBootstrap.root+"/pedestal/js");\n',
    ))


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
