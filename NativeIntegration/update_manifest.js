'use strict';

const crypto = require('crypto');
const { TextDecoder } = require('util');
const { failure } = require('./platform_settings');
const config = require('./update_config');
const { products, parseVersion, parseBuild } = require('./native_product');
const HASH = /^[a-f0-9]{64}$/;
function invalid(message) { throw failure('EPROTO', message); }
function descriptor(item, asset) {
  if (!item || item.asset !== asset || !Number.isSafeInteger(item.size) || item.size <= 0 ||
      item.size > config.maxInstallerBytes || !HASH.test(item.sha256 || '')) invalid('Invalid signed asset descriptor: ' + asset);
}
function verifyManifest(bytes, signature, publicKey, { version, current, checkerSha256, allowCurrent = false }) {
  const encoded = signature.toString('ascii').trim();
  if (!/^[A-Za-z0-9+/]{86}==$/.test(encoded)) throw failure('ESIGNATURE', 'Invalid Ed25519 signature encoding.');
  const key = crypto.createPublicKey(publicKey);
  if (key.asymmetricKeyType !== 'ed25519' || !crypto.verify(null, bytes, key, Buffer.from(encoded, 'base64')))
    throw failure('ESIGNATURE', 'The native release publisher signature is invalid. Nothing was installed.');
  let manifest;
  try { manifest = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); }
  catch (_) { invalid('The signed update manifest is not UTF-8 JSON.'); }
  const target = parseVersion(version), installed = current && parseBuild(current.build);
  if (!manifest || manifest.format !== 1 || !target || manifest.version !== version ||
      manifest.build !== target.product.buildPrefix + '-' + version || !/^[a-f0-9]{40}$/.test(manifest.sourceCommit || '') ||
      !installed || current.version !== installed.version || target.product !== installed.product ||
      target.revision < installed.revision || !allowCurrent && target.revision === installed.revision)
    invalid('The signed update identity is invalid, from another product, or not newer than this application.');
  if (!Array.isArray(manifest.installers) || manifest.installers.length > 100)
    invalid('The signed installer list is invalid.');
  const bases = new Set(), assets = new Set();
  for (const item of manifest.installers) {
    const baseline = item && parseBuild(item.base);
    if (!baseline || baseline.product !== target.product || baseline.revision >= target.revision || !HASH.test(item.baseCheckerSha256 || ''))
      invalid('Invalid native installer baseline.');
    descriptor(item, 'install-' + version + '-from-' + baseline.version + '.py');
    if (bases.has(item.base) || assets.has(item.asset)) invalid('Ambiguous signed installer entries.');
    bases.add(item.base); assets.add(item.asset);
  }
  descriptor(manifest.integration, 'install_desktop.py');
  if (manifest.name !== undefined && (typeof manifest.name !== 'string' || manifest.name.length > 200) ||
      manifest.notes !== undefined && (typeof manifest.notes !== 'string' || manifest.notes.length > 64000)) invalid('Invalid signed release presentation.');
  if (target.revision === installed.revision) return { manifest, installer: null };
  const installer = manifest.installers.find(item => item.base === current.build && item.baseCheckerSha256 === checkerSha256);
  if (!installer) throw failure('EBASE', 'This signed release has no installer for the exact installed image. Keep this version; no files were changed.');
  return { manifest, installer };
}
function assetUrl(version, asset) {
  if (!parseVersion(version) || !/^[A-Za-z0-9_.-]+$/.test(asset) || asset === '.' || asset === '..') invalid('Unsafe release asset name.');
  return 'https://github.com/' + config.repository + '/releases/download/' + version + '/' + asset;
}
function redirectUrl(value, initial) {
  const channel = Object.values(products).find(product => initial === product.channelManifest);
  const release = /^https:\/\/github\.com\/jiwangyihao\/welink-native-linux\/releases\/download\/(r(?:45|46)\.(?:0|[1-9][0-9]*))\/([A-Za-z0-9_.-]+)$/.exec(initial);
  if (!channel && (!release || initial !== assetUrl(release[1], release[2]))) invalid('Invalid native release asset source.');
  let url;
  try { url = new URL(value); } catch (_) { invalid('Invalid release asset redirect.'); }
  const redirected = /^\/jiwangyihao\/welink-native-linux\/releases\/download\/(r(?:45|46)\.(?:0|[1-9][0-9]*))\/native-update\.json$/.exec(url.pathname);
  const target = redirected && parseVersion(redirected[1]);
  const latestRedirect = channel && target && target.product === channel &&
    value === assetUrl(target.version, 'native-update.json');
  if (url.protocol !== 'https:' || url.username || url.password || url.port || url.hash ||
      !['github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'].includes(url.hostname) ||
      url.hostname === 'github.com' && value !== initial && !latestRedirect) invalid('The release asset redirected outside the allowed GitHub HTTPS hosts.');
  return url.href;
}
module.exports = { verifyManifest, assetUrl, redirectUrl };
