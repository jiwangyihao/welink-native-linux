'use strict';
const path = require('path');
const ffi = require('../libraries/node_extends/node-ffi/ffi-napi');
const lib = ffi.Library('common_utils', {
  common_utils_init: ['void', ['pointer']], common_utils_send_msg: ['void', ['string']],
  common_utils_shutdown: ['void', []]
});
const port = process.parentPort;
const callback = ffi.Callback('void', ['string'], text => port.postMessage(JSON.parse(text)));
lib.common_utils_init(callback);
port.on('message', ({ data }) => {
  const { cmd, sno, plainText } = data;
  if (!Number.isSafeInteger(sno) || ![2, 7, 106].includes(cmd)) throw new Error('Invalid utility operation');
  const param = {};
  if (cmd === 106) {
    if (typeof plainText !== 'string' || plainText.length !== 88) throw new Error('Invalid storage input');
    param.plainText = plainText;
    param.kmcdir = path.join(process.env.WELINK_NATIVE_PROFILE_DIR, 'kmc');
  }
  lib.common_utils_send_msg(JSON.stringify({ cmd, sno, param }));
});
port.once('close', () => { lib.common_utils_shutdown(); process.exit(0); });
