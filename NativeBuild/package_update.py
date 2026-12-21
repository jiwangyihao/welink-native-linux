#!/usr/bin/env python3
"""Package a sealed native image as a validated side-by-side update."""
import argparse
import base64
import hashlib
import json
import inspect
import importlib.util
from pathlib import Path
import stat
import zlib
from delta import apply_patch, literal_size, make_patch
import derived

_spec = importlib.util.spec_from_file_location('package_native_product', Path(__file__).resolve().parent.parent / 'NativeIntegration/native_product.py')
_product = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_product)
parse_build, parse_metadata = _product.parse_build, _product.parse_metadata


def inventory(root):
    result = {}
    for file in sorted(root.rglob('*')):
        name = file.relative_to(root).as_posix()
        if file.is_symlink():
            result[name] = {'link': file.readlink().as_posix()}
        elif file.is_file():
            result[name] = {'sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                            'mode': stat.S_IMODE(file.stat().st_mode)}
    return result


INSTALLER = r'''#!/usr/bin/env python3
# Generated from verified image bytes. Never edits the running release/profile.
# Source: https://github.com/jiwangyihao/welink-native-linux
# This Source Code Form is subject to MPL-2.0: https://mozilla.org/MPL/2.0/
# Patch context retains its upstream rights; the commercial base is not bundled.
# native-update: __IDENTITY__
import argparse,base64,errno,fcntl,hashlib,json,os,re,shutil,signal,stat,subprocess,tempfile,zlib
from pathlib import Path
DATA = __DATA__
metadata=json.loads(zlib.decompress(base64.b85decode(DATA)))
sha=lambda data:hashlib.sha256(data).hexdigest()
PRODUCTS = __PRODUCTS__

__PRODUCT_HELPERS__

identity=parse_build(metadata['build'])
baseline=parse_build(metadata['baseBuild'])
if (not identity or not baseline or identity['product']!=baseline['product'] or
        identity['revision']<=baseline['revision'] or metadata['product']!=identity['product']['id']):
    raise RuntimeError('Generated installer contains a cross-product identity or downgrade')
product=identity['product']

__APPLY_PATCH__
__DERIVED_RESOURCES__

# Authorization is ONLY a hardlink of an already root-owned immutable SUID
# sandbox. Both source and destination are held open by the unprivileged
# installer. No user-selected pathname is opened for a privileged write.
SANDBOX_HELPER = r"""
import hashlib,os,stat,sys
pid,source,destination=map(int,sys.argv[1:4])
uid=int(os.environ.get('PKEXEC_UID',os.environ.get('SUDO_UID','-1')))
if os.geteuid()!=0 or uid<=0 or os.stat('/proc/'+str(pid)).st_uid!=uid:
    raise RuntimeError('Invalid sandbox authorization owner')
s=os.open('/proc/%d/fd/%d'%(pid,source),os.O_RDONLY)
d=os.open('/proc/%d/fd/%d'%(pid,destination),os.O_RDONLY|os.O_DIRECTORY)
info=os.fstat(s); target=os.fstat(d)
if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or stat.S_IMODE(info.st_mode)!=0o4755:
    raise RuntimeError('Source is not an existing protected sandbox')
if target.st_uid!=uid or stat.S_IMODE(target.st_mode)&0o077:
    raise RuntimeError('Destination is not a private user staging directory')
h=hashlib.sha256()
while True:
    b=os.read(s,1024*1024)
    if not b: break
    h.update(b)
if h.hexdigest()!=sys.argv[4]: raise RuntimeError('Sandbox bytes changed')
os.link('/proc/self/fd/'+str(s),'chrome-sandbox',dst_dir_fd=d,follow_symlinks=True)
os.fsync(d)
"""

def emit(args,phase,completed,total,**extra):
    if args.progress_json:
        print(json.dumps(dict(phase=phase,completed=completed,total=total,**extra)),flush=True)

def sandbox_copy(source,destination,expected):
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o755:
            raise RuntimeError('Namespace sandbox payload must be a regular user-owned 0755 file')
        with os.fdopen(os.dup(fd),'rb') as stream: data=stream.read()
        if sha(data)!=expected: raise RuntimeError('Namespace sandbox payload bytes changed')
        target=destination/'chrome-sandbox'
        with target.open('xb') as stream:
            stream.write(data)
            os.fchmod(stream.fileno(),0o755)
            os.fsync(stream.fileno())
    finally:
        os.close(fd)

def sandbox_link(source,destination,expected,args):
    s=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
    d=os.open(destination,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        info=os.fstat(s)
        with os.fdopen(os.dup(s),'rb') as stream: digest=sha(stream.read())
        if info.st_uid!=0 or stat.S_IMODE(info.st_mode)!=0o4755 or digest!=expected:
            raise RuntimeError('Baseline sandbox is not trusted')
        try:
            os.link('/proc/self/fd/'+str(s),'chrome-sandbox',dst_dir_fd=d,follow_symlinks=True)
            return
        except PermissionError:
            pass
        command=['/usr/bin/python3','-I','-c',SANDBOX_HELPER,str(os.getpid()),str(s),str(d),expected]
        # sudo -n cannot prompt or block; pkexec invokes the desktop's normal
        # authorization agent. Never run this installer, cp or chmod as root.
        if shutil.which('sudo'):
            result=subprocess.run(['sudo','-n','--',*command],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            if result.returncode==0: return
        if not shutil.which('pkexec'):
            raise RuntimeError('A graphical polkit authorization agent and pkexec are required to reuse the protected sandbox')
        emit(args,'authorization',0,1)
        subprocess.run(['pkexec',*command],check=True)
    finally:
        os.close(s); os.close(d)

def verify(root,args):
    actual={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() or p.is_symlink()}
    if actual != set(metadata['inventory']): raise RuntimeError('Image file set differs from sealed inventory')
    total=len(metadata['inventory'])
    for index,(name,item) in enumerate(metadata['inventory'].items(),1):
        p=root/name
        if 'link' in item:
            if not p.is_symlink() or p.readlink().as_posix()!=item['link']: raise RuntimeError('Wrong symlink: '+name)
        else:
            if p.is_symlink() or not p.is_file() or sha(p.read_bytes())!=item['sha256']: raise RuntimeError('Wrong image bytes: '+name)
            mode=stat.S_IMODE(p.stat().st_mode)
            if name=='chrome-sandbox':
                owner=os.getuid() if args.namespace_sandbox else 0
                required_mode=0o755 if args.namespace_sandbox else 0o4755
                if p.stat().st_uid!=owner or mode!=required_mode: raise RuntimeError('Sandbox owner/mode differs from the selected backend')
            elif mode!=item['mode']: raise RuntimeError('Wrong file mode: '+name)
        emit(args,'verifying',index,total)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--activate',action='store_true',help='Activate verified image without starting WeLink; exit the old app first')
    parser.add_argument('--base-image',type=Path,help='Explicit exact installed baseline')
    parser.add_argument('--install-root',type=Path,help='Private side-by-side release root')
    parser.add_argument('--profile',type=Path,help='Explicit existing native profile')
    parser.add_argument('--preserve-defaults',action='store_true',help='Do not change any desktop/MIME defaults')
    parser.add_argument('--desktop-id',choices=product['desktopIds']+[product['packageName']+'.apm.desktop'])
    parser.add_argument('--namespace-sandbox',action='store_true',help='APM only: retain verified non-setuid payload and require Chromium namespace sandbox')
    parser.add_argument('--progress-json',action='store_true',help='Emit real per-file JSON progress')
    args=parser.parse_args()
    apm_package=os.environ.get('WELINK_NATIVE_APM_PACKAGE') or None
    if args.namespace_sandbox:
        if (apm_package!=product['packageName']+'.apm' or os.environ.get('IS_ACE_ENV')!='1' or
                os.environ.get('APM_PKG_NAME')!=apm_package):
            raise RuntimeError('--namespace-sandbox requires the matching Amber PM application context')
    elif apm_package or os.environ.get('IS_ACE_ENV')=='1' or os.environ.get('APM_PKG_NAME'):
        raise RuntimeError('APM installation requires the matching explicit --namespace-sandbox backend')
    if args.desktop_id and args.desktop_id not in ([apm_package+'.desktop'] if apm_package else product['desktopIds']):
        raise RuntimeError('Desktop identity belongs to another product or package')
    os.umask(0o077)
    def interrupted(_signal,_frame): raise InterruptedError('Installation canceled')
    signal.signal(signal.SIGTERM,interrupted)
    home=Path.home().resolve()
    if args.profile:
        assert_profile_product(args.profile.absolute(),product,apm_package,home=home)
    root=(args.install_root or home/('.local/opt/'+product['stateName']+'-apm' if args.namespace_sandbox else '.local/opt')).absolute()
    old=(args.base_image or root/metadata['base']/'image').absolute(); dest=root/metadata['release']
    if not root.is_dir() or root.resolve()!=root or root.stat().st_uid!=os.getuid():
        raise RuntimeError('Installation root must be a user-owned real directory')
    if old.resolve()!=old or not old.is_dir(): raise RuntimeError('Required baseline is unavailable: '+str(old))
    if json.loads((old/'resources/app/native/build.json').read_text())['build']!=metadata['baseBuild']:
        raise RuntimeError('Baseline build differs from generated installer')
    if parse_metadata(json.loads((old/'resources/app/native/build.json').read_bytes()),json.loads((old/'resources/app/package.json').read_bytes()))['product']!=product:
        raise RuntimeError('Baseline vendor product differs from generated installer')
    if sha((old/'resources/app/native/lib/sqlite_plugin.dll.so').read_bytes())!=metadata['baseCheckerSha256']:
        raise RuntimeError('Baseline checker differs from generated installer')
    lock=os.open(root/'.native-image-install.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if dest.is_symlink(): raise RuntimeError('Refusing linked destination')
    if not dest.exists():
        stage=Path(tempfile.mkdtemp(prefix='.'+metadata['release']+'-',dir=root)); image=stage/'image'; image.mkdir(mode=0o700)
        try:
            total=len(metadata['inventory'])
            for index,(name,item) in enumerate(metadata['inventory'].items(),1):
                target=image/name
                target.parent.mkdir(parents=True,exist_ok=True)
                if target.parent.resolve()!=target.parent: raise RuntimeError('Output traverses a symlink: '+name)
                if name in DERIVED:
                    data=derive(image,name)
                    if sha(data)!=item['sha256']: raise RuntimeError('Invalid derived resource: '+name)
                    target.write_bytes(data)
                    target.chmod(item['mode'])
                elif name=='chrome-sandbox':
                    if args.namespace_sandbox:
                        sandbox_copy(old/name,image,item['sha256'])
                    else:
                        sandbox_link(old/name,image,item['sha256'],args)
                elif 'link' in item:
                    target.symlink_to(item['link'])
                else:
                    source=old/name
                    if source.resolve()!=source or source.is_symlink(): raise RuntimeError('Baseline traverses a symlink: '+name)
                    patch=metadata['patches'].get(name)
                    if patch:
                        before=source.read_bytes() if source.is_file() else b''
                        if (sha(before) if source.exists() else None)!=patch['base']: raise RuntimeError('Baseline file changed: '+name)
                        data=apply_patch(before,patch['operations'],patch['size'])
                        if sha(data)!=item['sha256']: raise RuntimeError('Invalid reconstructed file: '+name)
                        target.write_bytes(data)
                    else:
                        shutil.copyfile(source,target)
                    os.chmod(target,item['mode'],follow_symlinks=False)
                emit(args,'staging',index,total)
            verify(image,args)
            subprocess.run(['mv','-T','--no-clobber','--',str(stage),str(dest)],check=True)
            if stage.exists(): raise RuntimeError('Destination appeared concurrently')
        finally:
            if stage.is_dir(): shutil.rmtree(stage)
    verify(dest/'image',args)
    emit(args,'staged',len(metadata['inventory']),len(metadata['inventory']),image=str(dest/'image'),build=metadata['build'])
    if not args.progress_json: print('VERIFIED_IMAGE',metadata['release'],len(metadata['inventory']))
    if args.activate:
        if not args.profile: raise RuntimeError('--activate requires an explicit --profile')
        integration=Path(__file__).with_name('install_desktop.py')
        if not integration.is_file() or sha(integration.read_bytes())!=metadata['desktopInstallerSha256']:
            raise RuntimeError('Desktop installer missing or changed')
        command=[os.sys.executable,str(integration),'--image',str(dest/'image'),'--profile',str(args.profile)]
        if args.namespace_sandbox: command.extend(['--apm-package',apm_package])
        if args.preserve_defaults: command.append('--preserve-defaults')
        if args.desktop_id: command.extend(['--desktop-id',args.desktop_id])
        subprocess.run(command,check=True)
        if not args.progress_json: print('DESKTOP_ACTIVATED',metadata['release'])

if __name__=='__main__': main()
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-image', type=Path, required=True)
    parser.add_argument('--image', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--desktop-installer', type=Path, required=True)
    args = parser.parse_args()
    old, new = inventory(args.base_image), inventory(args.image)
    for name in ('native_product.js','native_product.py','native_products.json'):
        if 'resources/app/native/'+name not in new or 'link' in new['resources/app/native/'+name]:
            raise ValueError('Target image lacks its regular product runtime dependency: '+name)
    baseline = json.loads((args.base_image/'resources/app/native/build.json').read_text())['build']
    build = json.loads((args.image/'resources/app/native/build.json').read_text())['build']
    base_identity, identity = parse_build(baseline), parse_build(build)
    if (not base_identity or not identity or base_identity['product'] != identity['product'] or
            identity['revision'] <= base_identity['revision']):
        raise ValueError('Updates require a newer build of the same native product')
    product = identity['product']
    for image in (args.base_image, args.image):
        metadata = json.loads((image / 'resources/app/native/build.json').read_bytes())
        if parse_metadata(metadata, json.loads((image / 'resources/app/package.json').read_bytes()))['product'] != product:
            raise ValueError('Image platform or vendor product differs from the native build identity')
    def release_name(value):
        return product['stateName'] + '-' + parse_build(value)['version']
    patches = {}
    # Ordered JSON inventory: source files precede resources built from them.
    for name in derived.DERIVED:
        if name in new:
            item = new.pop(name)
            if 'link' in item or hashlib.sha256(derived.derive(args.image, name)).hexdigest() != item['sha256']:
                raise ValueError('Derived resource differs from sealed image: ' + name)
            new[name] = item
    for name, item in new.items():
        if name in derived.DERIVED or 'link' in item or old.get(name) == item: continue
        data = (args.image/name).read_bytes()
        previous = (args.base_image/name).read_bytes() if name in old else b''
        first_party = (name.startswith('resources/app/native/') and
                       not name.startswith(('resources/app/native/vendor/', 'resources/app/native/lib/runtime/',
                                            'resources/app/native/lib/pixbuf-loaders/')))
        first_party = first_party or name.startswith('resources/app/shared/')
        if name not in old and not first_party:
            raise ValueError('Public updates cannot introduce vendor files: ' + name)
        if not first_party and Path(name).suffix.lower() in ('.jsc', '.exe', '.dll', '.node'):
            raise ValueError('Supply changed commercial executables locally, never in a public update: ' + name)
        operations = make_patch(previous, data)
        if apply_patch(previous, operations, len(data)) != data:
            raise ValueError('Delta failed reconstruction: ' + name)
        if not first_party and literal_size(operations) > max(4096, len(data) // 10):
            raise ValueError('Public update contains too much upstream literal data: ' + name)
        patches[name] = {'base': old.get(name, {}).get('sha256'), 'size': len(data), 'operations': operations}
    metadata = {'base': release_name(baseline), 'release': release_name(build), 'inventory': new,
                'patches': patches, 'removed': sorted(set(old) - set(new)),
                'baseBuild': baseline, 'build': build, 'product': product['id'],
                'baseCheckerSha256': old['resources/app/native/lib/sqlite_plugin.dll.so']['sha256'],
                'desktopInstallerSha256': hashlib.sha256(args.desktop_installer.read_bytes()).hexdigest()}
    encoded = base64.b85encode(zlib.compress(json.dumps(metadata, separators=(',', ':')).encode(), 9)).decode()
    with args.output.open('x') as output:
        identity = {key: metadata[key] for key in ('baseBuild', 'build', 'baseCheckerSha256', 'desktopInstallerSha256')}
        helpers = '\n\n'.join(inspect.getsource(function) for function in (_product.parse_version, parse_build, _product.for_vendor,
                                                                         parse_metadata, _product.assert_profile_product))
        output.write(INSTALLER.replace('__APPLY_PATCH__', inspect.getsource(apply_patch))
                     .replace('__DERIVED_RESOURCES__', inspect.getsource(derived))
                     .replace('__PRODUCTS__', repr(_product.PRODUCTS)).replace('__PRODUCT_HELPERS__', helpers)
                     .replace('__IDENTITY__', json.dumps(identity, separators=(',', ':'))).replace('__DATA__', repr(encoded)))
    args.output.chmod(0o755)
    print(json.dumps({'installer': str(args.output), 'patches': len(patches), 'imageEntries': len(new),
                      'bytes': args.output.stat().st_size, 'release': metadata['release']}))


if __name__ == '__main__':
    main()
