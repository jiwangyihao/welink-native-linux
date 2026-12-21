'use strict';
function failure(code, message) { return Object.assign(new Error(message), { code }); }
function connect() { return desktopPlatform; }
function nativePaths() { return desktopPlatform.paths; }
function languageCatalog() { return { getLanguage: code => desktopLanguages[code]?.() }; }
function getExistLangs() { return desktopBootstrap.languages; }
function sync(operation, args) {
  switch (operation) {
    case 'theme': return desktopPlatform.theme();
    case 'autostart-get': return desktopPlatform.autostart();
    case 'capabilities': return desktopPlatform.capabilities();
    case 'language': return desktopPlatform.language(String(args.code));
    case 'window-disable-shortcuts': return desktopPlatform.disableShortcuts();
    default: throw failure('EACCES', 'Denied platform read: ' + operation);
  }
}
async function request(operation, args) {
  switch (operation) {
    case 'update-check': return desktopPlatform.checkUpdate(args.manual);
    case 'window-show': return desktopPlatform.show();
    case 'window-hide': return desktopPlatform.hide();
    case 'window-minimum':
    case 'window-resize':
      if (args.width !== 1060 || args.height !== 704 || args.x !== undefined || args.y !== undefined)
        throw failure('EINVAL', 'Unsupported login geometry');
      return operation === 'window-minimum' ? desktopPlatform.minimum() : desktopPlatform.resize();
    default: throw failure('EACCES', 'Denied desktop action: ' + operation);
  }
}
function prepareExit() { return request('process-prepare-exit'); }
