#!/usr/bin/env node
// Convenience wrapper for the wxmp_get_token.py script shipped with this package.

const { spawnSync } = require('child_process');
const path = require('path');

const scriptPath = path.resolve(__dirname, '..', 'skills', 'wxmp-draft', 'wxmp_get_token.py');
const args = process.argv.slice(2);

const res = spawnSync('python3', [scriptPath, ...args], { stdio: 'inherit' });
process.exit(res.status ?? 1);
