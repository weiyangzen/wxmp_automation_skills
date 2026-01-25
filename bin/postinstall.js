#!/usr/bin/env node
// npm postinstall hook. User requested auto-install to Claude + OpenCode.
// Allow opt-out via WXMP_SKILLS_NO_POSTINSTALL=1.

if (process.env.WXMP_SKILLS_NO_POSTINSTALL === '1') process.exit(0);

const { spawnSync } = require('child_process');
const path = require('path');

const cli = path.resolve(__dirname, 'wxmp-skills.js');
const res = spawnSync(process.execPath, [cli, 'install', '--global'], { stdio: 'inherit' });

// Never fail install hard just because we couldn't copy into ~/.config or ~/.claude.
if ((res.status ?? 1) !== 0) {
  process.stderr.write('wxmp-skills postinstall warning: auto-install failed.\n');
  process.stderr.write('Retry manually: wxmp-skills install --global\n');
  process.exit(0);
}
