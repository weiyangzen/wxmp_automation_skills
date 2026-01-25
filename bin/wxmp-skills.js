#!/usr/bin/env node
/*
  wxmp-skills: installer/uninstaller for the wxmp-draft skill.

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
  wxmp-skills install --global [--opencode] [--claude]
  wxmp-skills install --project [--opencode] [--claude]
  wxmp-skills uninstall --global [--opencode] [--claude] [--purge-backups]
  wxmp-skills uninstall --project [--opencode] [--claude] [--purge-backups]
  wxmp-skills where [--opencode|--claude] [--global|--project]

Options:
  --global            Install into user directories (~/.config/opencode, ~/.claude)
  --project           Install into current repo (.opencode, .claude)
  --opencode          Target OpenCode skill dirs
  --claude            Target Claude Code skill dirs
  --purge-backups     Also delete wxmp-draft backups created by installer
  --opencode-dir=PATH Override OpenCode config root (advanced)
  --claude-dir=PATH   Override Claude config root (advanced)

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
    else if (a.startsWith('--claude-dir=')) args.claudeDir = a.split('=', 2)[1];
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
    if (ent.isDirectory()) {
      copyDirRecursive(src, dst);
    } else if (ent.isFile()) {
      copyFileSync(src, dst);
    }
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
  // Best-effort fallback; matches docs for macOS/Linux.
  return path.join(os.homedir(), '.config', 'opencode');
}

function resolveClaudeRoot(args) {
  if (args.claudeDir) return path.resolve(args.claudeDir);
  return path.join(os.homedir(), '.claude');
}

function targets(args) {
  const scopeGlobal = !!args.global;
  const scopeProject = !!args.project;
  if (scopeGlobal === scopeProject) {
    throw new Error('Choose exactly one: --global OR --project');
  }

  const doOpenCode = !!args.opencode;
  const doClaude = !!args.claude;
  if (!doOpenCode && !doClaude) {
    // Default to both.
    args.opencode = true;
    args.claude = true;
  }

  const out = [];

  if (args.opencode) {
    const root = scopeGlobal ? resolveOpenCodeRoot(args) : path.join(process.cwd(), '.opencode');
    out.push({
      system: 'opencode',
      skillDir: path.join(root, 'skills', SKILL_NAME),
    });
  }
  if (args.claude) {
    const root = scopeGlobal ? resolveClaudeRoot(args) : path.join(process.cwd(), '.claude');
    out.push({
      system: 'claude',
      skillDir: path.join(root, 'skills', SKILL_NAME),
    });
  }
  return out;
}

function skillSourceDir() {
  // When installed from npm, __dirname points to <pkg>/bin.
  // Skill payload ships at <pkg>/skills/wxmp-draft.
  return path.resolve(__dirname, '..', 'skills', SKILL_NAME);
}

function writeInstallMarker(dstDir) {
  const marker = {
    package: require(path.resolve(__dirname, '..', 'package.json')).name,
    version: require(path.resolve(__dirname, '..', 'package.json')).version,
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

    // Never create a real config file; only provide an example.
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
  // Default to global if neither specified.
  if (!scopeGlobal && !scopeProject) args.global = true;

  const ts = targets(args);
  if (ts.length !== 1) {
    throw new Error('where requires exactly one target: --opencode OR --claude');
  }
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
