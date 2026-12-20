'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { isAllowedRedirect } = require('../lib/oauth');

test('allows ChatGPT and Claude OAuth callbacks', () => {
  assert.ok(isAllowedRedirect('https://chatgpt.com/connector_platform_oauth_redirect'));
  assert.ok(isAllowedRedirect('https://claude.ai/api/mcp/auth_callback'));
  assert.ok(isAllowedRedirect('https://claude.com/api/mcp/auth_callback'));
});

test('rejects look-alikes, http and fragments', () => {
  assert.ok(!isAllowedRedirect('https://claude.ai.evil.com/cb'));
  assert.ok(!isAllowedRedirect('https://evilclaude.ai/cb'));
  assert.ok(!isAllowedRedirect('http://claude.ai/api/mcp/auth_callback'));
  assert.ok(!isAllowedRedirect('https://claude.ai/cb#x'));
});
