'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { passphraseOk } = require('../lib/oauth');

test('accepts either passphrase, rejects others', () => {
  process.env.CHECKIN_PASSPHRASE = 'original-passphrase-1234';
  process.env.CHECKIN_PASSPHRASE_CLAUDE = 'claude-passphrase-56789';
  assert.ok(passphraseOk('original-passphrase-1234'));
  assert.ok(passphraseOk('claude-passphrase-56789'));
  assert.ok(!passphraseOk('wrong'));
  assert.ok(!passphraseOk(''));
});

test('second passphrase is optional and must be 16+ chars', () => {
  process.env.CHECKIN_PASSPHRASE = 'original-passphrase-1234';
  delete process.env.CHECKIN_PASSPHRASE_CLAUDE;
  assert.ok(passphraseOk('original-passphrase-1234'));
  process.env.CHECKIN_PASSPHRASE_CLAUDE = 'short';
  assert.ok(!passphraseOk('short'));
});
