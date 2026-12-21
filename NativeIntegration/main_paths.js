'use strict';

const path = require('path');

// Only main.jsc sees this namespace. Translate stock modulePath components
// before POSIX resolution, not arbitrary backslashes in Linux filenames.
function adaptModulePaths(parts) {
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (typeof part === 'string' && part.startsWith('plugin\\') &&
        /^plugin\\[A-Za-z0-9_-]+(?:\/|$)/.test(part)) {
      parts[i] = part.replace('\\', '/');
    }
  }
  return parts;
}

module.exports = function createMainPaths(appRoot) {
  const iconDirectory = path.join(appRoot, 'pedestal/resources/icon');
  const windowsIcon = path.join(iconDirectory, 'app.ico');
  const linuxIcon = path.join(iconDirectory, 'app.png');
  return Object.freeze({
    ...path,
    join(...parts) {
      const result = path.join(...adaptModulePaths(parts));
      return result === windowsIcon ? linuxIcon : result;
    },
    resolve(...parts) {
      return path.resolve(...adaptModulePaths(parts));
    }
  });
};
