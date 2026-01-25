# wxmp-automation-skills

WeChat Official Account (公众号) automation skill + scripts.

What you get:
- OpenCode skill: `wxmp-draft` (draft-only; never publishes)
- Claude Code-compatible skill install (copied into `~/.claude/skills`)
- CLI wrappers:
  - `wxmp-draft` -> runs `skills/wxmp-draft/wxmp_draft.py`
  - `wxmp-get-token` -> runs `skills/wxmp-draft/wxmp_get_token.py`
  - `wxmp-skills` -> install/uninstall/where

## Install

Global install (auto-copies skill into OpenCode + Claude dirs):

```bash
npm i -g wxmp-automation-skills
```

Local install from this repo (same behavior):

```bash
npm i -g .
```

Opt-out of auto-install (then run manual install):

```bash
WXMP_SKILLS_NO_POSTINSTALL=1 npm i -g wxmp-automation-skills
wxmp-skills install --global
```

Uninstall:

```bash
wxmp-skills uninstall --global --purge-backups
npm rm -g wxmp-automation-skills
```

## Configure (no secrets shipped)

The installer places an example config in the installed skill folder:

- `wxmpdev.config.example`

Copy it to your own location and fill values locally (do not commit it).

## Python deps

The scripts need:

```bash
python3 -m pip install -r "$(wxmp-skills where --opencode --global)/requirements.txt"
```

If you installed only to Claude, use `--claude` instead.

## Run

Draft-only upload (example):

```bash
wxmp-draft \
  --input "/path/to/report.md" \
  --config "/path/to/wxmpdev.config" \
  --mode from-markdown \
  --table-mode html \
  --gen-images \
  --auto-web-images \
  --draft-only
```

Get access token from a whitelisted machine (prints token):

```bash
wxmp-get-token --config "/path/to/wxmpdev.config"
```
