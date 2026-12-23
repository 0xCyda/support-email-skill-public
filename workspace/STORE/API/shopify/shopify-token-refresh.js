#!/usr/bin/env node
// Compatibility entrypoint. Credentials are read privately by the Python client.
const path = require('path');
const {spawnSync} = require('child_process');
const repo = path.resolve(__dirname, '../../../..');
const python = process.env.SUPPORT_PYTHON || path.join(repo, '.venv/bin/python');
const result = spawnSync(python, [path.join(repo, 'scripts/shopify-token-refresh.py')], {
  stdio: 'inherit', env: process.env,
});
process.exit(result.status === null ? 1 : result.status);
