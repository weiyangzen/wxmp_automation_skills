#!/usr/bin/env python3
"""Fetch a WeChat Official Account access_token.

This is useful when your main machine is blocked by WeChat IP whitelist.
Run this script from a whitelisted egress environment, then copy the returned
token into your local config as:

  ACCESS_TOKEN=...  (in ~/Downloads/wxmpdev.config)

This token is sensitive. Avoid pasting it into chat logs.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Dict

import requests


WECHAT_API = "https://api.weixin.qq.com"


def _expand_path(p: str) -> Path:
    return Path(os.path.expanduser(p)).resolve()


def load_config(path: str) -> Dict[str, str]:
    p = _expand_path(path)
    raw = p.read_text("utf-8").strip()
    if not raw:
        raise ValueError(f"config is empty: {p}")

    if p.suffix.lower() == ".json" or raw.lstrip().startswith("{"):
        obj = json.loads(raw)
        return {
            "appid": str(obj.get("appid") or obj.get("APPID") or "").strip(),
            "appsecret": str(obj.get("appsecret") or obj.get("APPSECRET") or "").strip(),
        }

    out: Dict[str, str] = {"appid": "", "appsecret": ""}
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip().upper()
        v = v.strip().strip('"').strip("'")
        if k == "APPID":
            out["appid"] = v
        elif k == "APPSECRET":
            out["appsecret"] = v
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="~/Downloads/wxmpdev.config")
    args = ap.parse_args()

    cfg = load_config(args.config)
    if not cfg.get("appid") or not cfg.get("appsecret"):
        raise SystemExit("Missing APPID/APPSECRET in config")

    r = requests.get(
        f"{WECHAT_API}/cgi-bin/token",
        params={
            "grant_type": "client_credential",
            "appid": cfg["appid"],
            "secret": cfg["appsecret"],
        },
        timeout=30,
    )
    data = r.json()
    if "access_token" not in data:
        raise SystemExit(json.dumps(data, ensure_ascii=False))

    # Print token only (so the operator can copy it into ACCESS_TOKEN=...).
    print(data["access_token"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
