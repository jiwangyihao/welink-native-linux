'use strict';

const records = require('./native_products.json');
const products = Object.freeze(Object.fromEntries(Object.entries(records).map(([id, value]) => [id,
  Object.freeze({ ...value, desktopIds: Object.freeze(value.desktopIds) })])));

function parseVersion(version) {
  if (typeof version !== 'string') return null;
  const match = /^r(45|46)\.(0|[1-9][0-9]*)$/.exec(version);
  if (!match) return null;
  const revision = Number(match[2]);
  if (!Number.isSafeInteger(revision)) return null;
  const product = Object.values(products).find(value => value.versionMajor === Number(match[1]));
  return { product, version, revision };
}

function parseBuild(build) {
  if (typeof build !== 'string') return null;
  for (const product of Object.values(products)) {
    const prefix = product.buildPrefix + '-';
    if (!build.startsWith(prefix)) continue;
    const parsed = parseVersion(build.slice(prefix.length));
    return parsed && parsed.product === product ? parsed : null;
  }
  return null;
}

function forVendor(value) {
  const product = Object.values(products).find(item => value &&
    item.vendorProduct === value.productName && item.vendorVersion === value.version);
  if (!product) throw new Error('Unsupported upstream product/version');
  return product;
}

function parseMetadata(metadata, vendorPackage) {
  const parsed = metadata && parseBuild(metadata.build);
  if (!parsed || metadata.platform !== 'linux' || metadata.arch !== 'ia32' || forVendor(vendorPackage) !== parsed.product)
    throw new Error('Native build platform/product does not match its pinned upstream package');
  const product = parsed.product;
  if ((product.id !== 'hit' || Object.prototype.hasOwnProperty.call(metadata, 'product')) && metadata.product !== product.id ||
      (product.id !== 'hit' || Object.prototype.hasOwnProperty.call(metadata, 'upstream')) && (!metadata.upstream ||
        metadata.upstream.product !== product.vendorProduct || metadata.upstream.version !== product.vendorVersion))
    throw new Error('Native build product/upstream metadata is missing or inconsistent');
  return parsed;
}

module.exports = { products, parseVersion, parseBuild, forVendor, parseMetadata };
