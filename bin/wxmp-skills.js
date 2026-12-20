#!/usr/bin/env node
/*
  wxmp-skills: installer/uninstaller for the wxmp-draft skill (OpenCode).

  Design goals:
  - No secrets in repo/package.
  - Idempotent install (replace skill folder).
  - Uninstall removes only what we installed.
*/

const fs = require('fs');
const os = require('os');
const path = require('path');

const SKILL_NAME = 'wxmp-draft';

function usage(exitCode = 0) {
  const msg = `
wxmp-skills

Usage:
  wxmp-skills install --global [--opencode]
  wxmp-skills install --project [--opencode]
  wxmp-skills uninstall --global [--opencode] [--purge-backups]
  wxmp-skills uninstall --project [--opencode] [--purge-backups]
  wxmp-skills where [--opencode] [--global|--project]

Options:
  --global            Install into user directory (~/.config/opencode)
  --project           Install into current repo (.opencode)
  --opencode          Target OpenCode skill dirs (default)
  --purge-backups     Also delete wxmp-draft backups created by installer
  --opencode-dir=PATH Override OpenCode config root (advanced)

Env:
  WXMP_SKILLS_NO_POSTINSTALL=1  Disable npm postinstall auto-install
`;
  process.stderr.write(msg);
  process.exit(exitCode);
}

function parseArgs(argv) {
  const args = { _: [] };
  for (const a of argv) {
    if (a.startsWith('--opencode-dir=')) args.opencodeDir = a.split('=', 2)[1];
    else if (a.startsWith('--')) args[a.slice(2)] = true;
    else args._.push(a);
  }
  return args;
}

function exists(p) {
  try {
    fs.accessSync(p);
    return true;
  } catch {
    return false;
  }
}

function ensureDir(p) {
  fs.mkdirSync(p, { recursive: true });
}

function copyFileSync(src, dst) {
  ensureDir(path.dirname(dst));
  fs.copyFileSync(src, dst);
}

function copyDirRecursive(srcDir, dstDir) {
  ensureDir(dstDir);
  for (const ent of fs.readdirSync(srcDir, { withFileTypes: true })) {
    const src = path.join(srcDir, ent.name);
    const dst = path.join(dstDir, ent.name);
    if (ent.isDirectory()) copyDirRecursive(src, dst);
    else if (ent.isFile()) copyFileSync(src, dst);
  }
}

function rmDirRecursive(p) {
  if (!exists(p)) return;
  fs.rmSync(p, { recursive: true, force: true });
}

function timestamp() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return (
    d.getFullYear() +
    pad(d.getMonth() + 1) +
    pad(d.getDate()) +
    '_' +
    pad(d.getHours()) +
    pad(d.getMinutes()) +
    pad(d.getSeconds())
  );
}

function resolveOpenCodeRoot(args) {
  if (args.opencodeDir) return path.resolve(args.opencodeDir);
  const xdg = process.env.XDG_CONFIG_HOME;
  if (xdg) return path.join(xdg, 'opencode');
  return path.join(os.homedir(), '.config', 'opencode');
}

function targets(args) {
  const scopeGlobal = !!args.global;
  const scopeProject = !!args.project;
  if (scopeGlobal === scopeProject) {
    throw new Error('Choose exactly one: --global OR --project');
  }
  if (args.claude || args.claudeDir) {
    throw new Error('Claude Code target is no longer supported.');
  }
  const root = scopeGlobal ? resolveOpenCodeRoot(args) : path.join(process.cwd(), '.opencode');
  return [{
    system: 'opencode',
    skillDir: path.join(root, 'skills', SKILL_NAME),
  }];
}

function skillSourceDir() {
  return path.resolve(__dirname, '..', 'skills', SKILL_NAME);
}

function writeInstallMarker(dstDir) {
  const pkg = require(path.resolve(__dirname, '..', 'package.json'));
  const marker = {
    package: pkg.name,
    version: pkg.version,
    installedAt: new Date().toISOString(),
  };
  fs.writeFileSync(path.join(dstDir, '.installed-by-npm.json'), JSON.stringify(marker, null, 2));
}

function doInstall(args) {
  const src = skillSourceDir();
  if (!exists(src)) throw new Error(`Skill payload missing: ${src}`);

  for (const t of targets(args)) {
    const dst = t.skillDir;
    const parent = path.dirname(dst);
    ensureDir(parent);

    if (exists(dst)) {
      const bak = dst + `.bak-${timestamp()}`;
      fs.renameSync(dst, bak);
    }

    copyDirRecursive(src, dst);
    writeInstallMarker(dst);

    const exSrc = path.resolve(__dirname, '..', 'config', 'wxmpdev.config.example');
    const exDst = path.join(dst, 'wxmpdev.config.example');
    if (exists(exSrc) && !exists(exDst)) copyFileSync(exSrc, exDst);
  }
}

function doUninstall(args) {
  const purgeBackups = !!args['purge-backups'];
  for (const t of targets(args)) {
    const dst = t.skillDir;
    rmDirRecursive(dst);
    if (!purgeBackups) continue;

    const parent = path.dirname(dst);
    if (!exists(parent)) continue;
    const prefix = path.basename(dst) + '.bak-';
    for (const ent of fs.readdirSync(parent, { withFileTypes: true })) {
      if (ent.isDirectory() && ent.name.startsWith(prefix)) {
        rmDirRecursive(path.join(parent, ent.name));
      }
    }
  }
}

function doWhere(args) {
  const scopeGlobal = !!args.global;
  const scopeProject = !!args.project;
  if (!scopeGlobal && !scopeProject) args.global = true;
  const ts = targets(args);
  process.stdout.write(ts[0].skillDir + '\n');
}

function main() {
  const args = parseArgs(process.argv.slice(2));
  const cmd = args._[0];
  if (!cmd || args.help) usage(0);

  try {
    if (cmd === 'install') return doInstall(args);
    if (cmd === 'uninstall') return doUninstall(args);
    if (cmd === 'where') return doWhere(args);
    usage(1);
  } catch (e) {
    process.stderr.write(`wxmp-skills error: ${e && e.message ? e.message : String(e)}\n`);
    process.exit(1);
  }
}

main();
