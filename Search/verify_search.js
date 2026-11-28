#!/usr/bin/env node
'use strict';

// Run with the assembled ia32 Electron, not a mock FFI.
// Set ELECTRON_RUN_AS_NODE=1 and LD_LIBRARY_PATH="$IMAGE:$IMAGE/resources/app/native/lib/runtime".
// Usage: "$IMAGE/electron" Search/verify_search.js --app "$IMAGE/resources/app"
const assert = require('assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');
const arguments_ = process.argv.slice(2);
const appIndex = arguments_.indexOf('--app');
if (appIndex < 0 || !arguments_[appIndex + 1]) throw new Error('--app is required');
const appRoot = path.resolve(arguments_[appIndex + 1]);
const sdk = require(path.join(appRoot, 'native/search_adapter.js'));
const owner = require(path.join(appRoot, 'native/ffi.js'));
const fixture = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/search_contract.json'), 'utf8'));
const normalized = row => ({ ...fixture.defaults, ...row });
const build = rows => sdk.BuildFtsIndex(JSON.stringify(rows));
const query = async (key, page = 1, size = 100) => JSON.parse(await sdk.QueryFtsIndex(key, page, size));
const ids = rows => rows.map(row => row.welinkId);

async function main() {
  const reopenIndex = arguments_.indexOf('--reopen');
  if (reopenIndex >= 0) {
    const configuration = JSON.parse(arguments_[reopenIndex + 1]);
    try {
      assert.equal(sdk.InitFts(JSON.stringify(configuration)), 0);
      const found = await query('ScopeSensitive');
      assert.deepEqual(ids(found), ['scope-a']);
      assert.equal(found[0].marker.retained, 'complete input');
    } finally { owner.stopAll(); }
    return;
  }

  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'welink-search-contract-'));
  const failures = [];
  let queryCount = 0;
  const configuration = (name, userId = 'synthetic-user', tenantId = 'synthetic-tenant') => {
    const directory = path.join(root, name);
    fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
    return { userId, tenantId, versionType: '1', appPath: directory,
      logPath: directory, dllPath: 'frontend-directory-is-rebound-by-linux' };
  };
  try {
    await assert.rejects(() => query('BeforeInit'), /not initialized/);
    assert.throws(() => build([]), /not initialized/);
    for (const test of fixture.cases) {
      assert.equal(sdk.InitFts(JSON.stringify(configuration(test.name))), 0);
      const latest = new Map();
      for (const [index, step] of test.steps.entries()) {
        try {
          if (step.build) {
            const rows = step.build.map(normalized);
            assert.equal(build(rows), 0);
            for (const row of rows) latest.set(row.welinkId, row);
          } else {
            const found = await query(...step.query);
            ++queryCount;
            assert.deepEqual(ids(found), step.ids);
            // Preserve all broadcast fields, including fields not searched and
            // extension values. Never substitute IDs or fabricated contacts.
            for (const row of found) assert.deepEqual(row, latest.get(row.welinkId));
          }
        } catch (error) {
          failures.push({ test: test.name, step: index, query: step.query, message: error.message });
        }
      }
    }

    const scopeA = configuration('isolation', 'account-a', 'tenant-a');
    const scopeB = { ...scopeA, tenantId: 'tenant-b' };
    assert.equal(sdk.InitFts(JSON.stringify(scopeA)), 0);
    const saved = normalized({ welinkId: 'scope-a', userName: 'ScopeSensitive',
      marker: { retained: 'complete input' }, personMobileCode: ['18812345678'] });
    assert.equal(build([saved]), 0);
    assert.equal(sdk.InitFts(JSON.stringify(scopeB)), 0);
    assert.deepEqual(await query('ScopeSensitive'), []);
    assert.equal(build([normalized({ welinkId: 'scope-b', userName: 'OtherTenant' })]), 0);
    assert.equal(sdk.InitFts(JSON.stringify({ ...scopeA, userId: 'account-b' })), 0);
    assert.deepEqual(await query('ScopeSensitive'), []);
    assert.equal(sdk.InitFts(JSON.stringify(scopeA)), 0);
    assert.deepEqual(await query('ScopeSensitive'), [saved]);
    assert.deepEqual(await query('OtherTenant'), []);

    assert.throws(() => sdk.InitFts('{'), SyntaxError);
    await assert.rejects(() => query('ScopeSensitive'), /not initialized/);
    assert.equal(sdk.InitFts(JSON.stringify(scopeA)), 0);
    assert.throws(() => sdk.InitFts(JSON.stringify({ ...scopeA, tenantId: '' })), /initialization requires/);
    await assert.rejects(() => query('ScopeSensitive'), /not initialized/);
    assert.equal(sdk.InitFts(JSON.stringify(scopeA)), 0);
    assert.throws(() => sdk.BuildFtsIndex('{}'), /JSON contact array/);
    assert.throws(() => build([normalized({ welinkId: 'rolled-back', userName: 'AtomicProbe' }), {}]),
      /Search contact requires/);
    assert.deepEqual(await query('AtomicProbe'), []);
    assert.deepEqual(await query('ScopeSensitive'), [saved]);
    assert.throws(() => sdk.QueryFtsIndex('ScopeSensitive', 1.5, 100), /signed 32-bit/);
    assert.throws(() => sdk.QueryFtsIndex('Scope\0Sensitive', 1, 100), /without NUL/);

    const link = path.join(root, 'profile-link');
    fs.symlinkSync(scopeA.appPath, link);
    assert.throws(() => sdk.InitFts(JSON.stringify({ ...scopeA, appPath: link })), /directory/);
    await assert.rejects(() => query('ScopeSensitive'), /not initialized/);
    assert.equal(sdk.InitFts(JSON.stringify(scopeA)), 0);
    owner.stopAll();
    const reopened = spawnSync(process.execPath,
      [__filename, '--app', appRoot, '--reopen', JSON.stringify(scopeA)],
      { encoding: 'utf8', timeout: 30000, env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' } });
    assert.equal(reopened.error, undefined, reopened.error && reopened.error.message);
    assert.equal(reopened.status, 0, reopened.stderr || reopened.stdout);

    // Index PII uses the existing encrypted-storage/KMC format, not plaintext
    // SQLite. Check only files created by this synthetic test.
    const nativeRoot = path.join(scopeA.appPath, 'globalSearch/native-v1');
    for (const account of fs.readdirSync(nativeRoot)) {
      const filename = path.join(nativeRoot, account, 'contacts.db');
      const stat = fs.lstatSync(filename);
      assert.equal(stat.isFile(), true);
      assert.equal(stat.mode & 0o777, 0o600);
      assert.equal(stat.uid, process.getuid());
      const fd = fs.openSync(filename, 'r');
      const header = Buffer.alloc(16);
      try { assert.equal(fs.readSync(fd, header, 0, header.length, 0), header.length); }
      finally { fs.closeSync(fd); }
      assert.notEqual(header.toString('binary'), 'SQLite format 3\0');
    }
    if (failures.length) {
      process.stderr.write(JSON.stringify(failures, null, 2) + '\n');
      throw new Error(`${failures.length} reference search contract assertions failed`);
    }
    process.stdout.write(JSON.stringify({ cases: fixture.cases.length, queries: queryCount,
      isolation: true, persistence: true, atomicity: true, encryptedStorage: true }) + '\n');
  } finally {
    owner.stopAll();
    fs.rmSync(root, { recursive: true, force: true });
  }
}

main().catch(error => { process.stderr.write(error.stack + '\n'); process.exitCode = 1; });
