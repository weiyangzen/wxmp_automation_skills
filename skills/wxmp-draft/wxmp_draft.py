#!/usr/bin/env python3
"""WeChat Official Account draft pipeline.

- Reads AppID/AppSecret from a local config file (env-style or JSON).
- Converts Markdown to WeChat-friendly HTML (fallback mode) or accepts LLM-produced structure.
- Generates cover and table images locally (optional) via Pillow.
- Uploads cover (permanent material) and in-article images (uploadimg), then creates a draft.

Hard rule: draft-only. This script intentionally does not implement publish endpoints.
"""

from __future__ import annotations

import argparse
import subprocess
import base64
import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import sys
import textwrap
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont
import markdown as mdlib


class WeChatTokenError(RuntimeError):
    def __init__(self, data: Dict[str, Any]):
        super().__init__(f"wechat token error: {data}")
        self.data = data


def _is_token_errcode(errcode: int) -> bool:
    # Common token invalid/expired errors.
    return errcode in (40001, 40014, 42001)


WECHAT_API = "https://api.weixin.qq.com"

# Practical field byte limits for WeChat draft APIs.
# Empirically, titles can exceed 32 bytes (CJK) without error; keep a conservative
# cap while still allowing a ~10-token concise title.
TITLE_MAX_BYTES = 64
AUTHOR_MAX_BYTES = 32
DIGEST_MAX_BYTES = 60
LICENSE_MODE_DEFAULT = "relaxed"  # any|relaxed|strict


H1_STYLE = "margin:12px 0 8px;font-size:26px;font-weight:900;line-height:1.22;color:#0f172a;"
SUBTITLE_STYLE = "margin:0 0 18px;font-size:16px;line-height:1.65;color:#475569;"

# WeChat-safe table styling (inline only; no selectors).
TABLE_STYLE = (
    "width:100%;border-collapse:collapse;table-layout:fixed;"
    "font-size:14px;line-height:1.6;color:#111827;margin:12px 0;"
)
TH_STYLE = (
    "border:1px solid #e5e7eb;padding:8px 10px;text-align:left;vertical-align:top;"
    "background:#f8fafc;font-weight:700;white-space:normal;word-break:break-word;"
)
TD_STYLE = (
    "border:1px solid #e5e7eb;padding:8px 10px;text-align:left;vertical-align:top;"
    "background:#ffffff;white-space:normal;word-break:break-word;"
)

# Tech styles (WeChat-safe inline CSS only)
# - Chapter (章): dark panel with neon accent
# - Section (节 like 2.1): light blueprint card with cyan accent
CHAPTER_STYLE = "margin:26px 0 14px;padding:12px 14px;background:#0b1220;border-left:6px solid #22c55e;border:1px solid #1f2937;border-radius:10px;font-size:20px;font-weight:900;line-height:1.3;color:#e5e7eb;"
SECTION_STYLE = "margin:18px 0 10px;padding:10px 12px;background:#eef9ff;border-left:4px solid #0ea5e9;border:1px solid #bae6fd;border-radius:8px;font-size:17px;font-weight:900;line-height:1.35;color:#0b3b5c;"

# Tertiary heading styles
H3_STYLE = "margin:18px 0 8px;font-size:18px;font-weight:900;line-height:1.35;color:#111827;"
H4_STYLE = "margin:14px 0 6px;padding-left:10px;border-left:3px solid #e5e7eb;font-size:16px;font-weight:800;line-height:1.35;color:#111827;"

# Compatibility alias: H2 is Chapter.
H2_STYLE = CHAPTER_STYLE
P_STYLE = "margin:10px 0;font-size:16px;line-height:1.8;color:#111827;"
LI_STYLE = "margin:6px 0;"
CALLOUT_STYLE = "margin:14px 0;padding:12px 12px;border-left:4px solid #111;background:#f6f7f8;"
CAPTION_STYLE = "font-size:13px;color:#666;margin:6px 0 16px;"
BLOCKQUOTE_STYLE = "margin:14px 0;padding:10px 12px;border-left:3px solid #cbd5e1;background:#f8fafc;color:#475569;font-size:12px;line-height:1.65;"
BLOCKQUOTE_P_STYLE = "margin:0;font-size:12px;line-height:1.65;color:#475569;"
REF_P_STYLE = "font-size:13px;color:#666;line-height:1.6;margin:4px 0;"
REF_LI_STYLE = "font-size:13px;color:#666;line-height:1.6;margin:4px 0;"


def _strip_html_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _sanitize_inline_html_keep_strong(s: str) -> str:
    """Sanitize a small inline HTML fragment, keeping <strong> only.

    This is used for the body H1 so the markdown title emphasis can survive.
    """

    s = str(s or "")
    s = s.replace("\r", " ").replace("\n", " ")

    # Drop all tags except <strong> and </strong>.
    s = re.sub(r"<(?!/?strong\b)[^>]+>", "", s)

    # Normalize any strong tags to the bare form (strip attributes if any).
    s = re.sub(r"<strong\b[^>]*>", "<strong>", s)
    s = re.sub(r"</strong\b[^>]*>", "</strong>", s)

    # Collapse whitespace.
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _promote_pseudo_chapter_to_h2(html: str) -> str:
    # Convert patterns like <p><strong>第一章：...</strong></p> into H2-styled blocks.
    def repl(m: re.Match[str]) -> str:
        txt = _sanitize_single_line(m.group(1))
        return f'<p data-wxmp="h2" style="{H2_STYLE}">{txt}</p>'

    return re.sub(
        r"<p>\s*(?:<strong>)\s*((?:第[一二三四五六七八九十]+章|第一阶段|第二阶段|第三阶段|第四章|第五章)[^<]{0,120})\s*(?:</strong>)\s*</p>",
        repl,
        html,
        flags=re.I,
    )


def wechat_typography_transform(html: str, subtitle: str) -> str:
    """Transform generic HTML into WeChat-stable typography.

    Avoid relying on <h1>/<h2>/<h3> rendering; convert to <p style=...>.
    """

    s = html or ""

    # Drop separator headings like <h2>---</h2>.
    s = re.sub(r"<h2>\s*-{2,}\s*</h2>", "", s)

    # Convert semantic headings to styled paragraphs with data markers.
    s = re.sub(
        r"<h1>(.*?)</h1>",
        lambda m: f'<p data-wxmp="h1" style="{H1_STYLE}">{_sanitize_inline_html_keep_strong(m.group(1))}</p>',
        s,
        flags=re.S,
    )
    s = re.sub(
        r"<h2>(.*?)</h2>",
        lambda m: f'<p data-wxmp="h2" style="{CHAPTER_STYLE}">{_strip_html_tags(m.group(1))}</p>',
        s,
        flags=re.S,
    )

    # Apply WeChat-safe inline styles to HTML tables.
    def _append_style(tag: str, style: str) -> str:
        # If a style attribute already exists, append; otherwise inject one.
        if re.search(r"\sstyle=\"", tag, flags=re.I):
            return re.sub(
                r"\sstyle=\"([^\"]*)\"",
                lambda m: f' style="{m.group(1).rstrip(";")};{style}"',
                tag,
                count=1,
                flags=re.I,
            )
        return tag[:-1] + f' style="{style}">'  # safe: tag ends with '>'

    s = re.sub(r"<table\b[^>]*>", lambda m: _append_style(m.group(0), TABLE_STYLE), s, flags=re.I)
    s = re.sub(r"<th\b[^>]*>", lambda m: _append_style(m.group(0), TH_STYLE), s, flags=re.I)
    s = re.sub(r"<td\b[^>]*>", lambda m: _append_style(m.group(0), TD_STYLE), s, flags=re.I)
    s = re.sub(
        r"<h3>(.*?)</h3>",
        lambda m: (
            (lambda txt: (
                f'<p data-wxmp="h3" style="{SECTION_STYLE}">{txt}</p>'
                if re.match(r"^\d+(?:\.\d+)+\s+", txt)
                else f'<p data-wxmp="h3" style="{H3_STYLE}">{txt}</p>'
            ))(_strip_html_tags(m.group(1)).strip())
        ),
        s,
        flags=re.S,
    )

    # h4 -> tertiary heading
    s = re.sub(
        r"<h4>(.*?)</h4>",
        lambda m: f'<p data-wxmp="h4" style="{H4_STYLE}">{_strip_html_tags(m.group(1))}</p>',
        s,
        flags=re.S,
    )

    # Promote pseudo-chapters.
    s = _promote_pseudo_chapter_to_h2(s)

    # Style plain paragraphs (preserve any existing attributes).
    s = re.sub(
        r"<p(?![^>]*style=)([^>]*)>",
        lambda m: f'<p{m.group(1)} style="{P_STYLE}">',
        s,
    )

    # Style list items lightly.
    s = re.sub(r"<li>", f'<li style="{LI_STYLE}">', s)

    # Strong emphasis: make it visibly darker.
    s = re.sub(r"<strong>(.*?)</strong>", r'<strong style="font-weight:800;color:#111;">\1</strong>', s, flags=re.S)

    # Blockquotes ("引用") should be clearly smaller.
    s = re.sub(r"<blockquote>", f'<blockquote style="{BLOCKQUOTE_STYLE}">', s)
    s = re.sub(
        r"(<blockquote[^>]*>\s*)<p([^>]*)>",
        lambda m: m.group(1) + f'<p{m.group(2)} style="{BLOCKQUOTE_P_STYLE}">',
        s,
        flags=re.S,
    )

    # References section: shrink font once we see a references heading.
    # We keep it simple: detect keywords and apply small style to subsequent paragraphs.
    ref_head_re = re.compile(
        r"<p[^>]*data-wxmp=\"h[234]\"[^>]*>\s*(参考资料|参考文献|works cited|references)\s*</p>",
        re.I,
    )
    mref = ref_head_re.search(s)
    if mref:
        head_end = mref.end()
        head = s[:head_end]
        tail = s[head_end:]
        # User preference: Works Cited should look like old image-caption text.
        # Normalize p/li tags in the tail to avoid duplicate style attributes.
        tail = re.sub(r"<p[^>]*>", r'<p style="' + REF_P_STYLE + '\">', tail)
        tail = re.sub(r"<li[^>]*>", r'<li style="' + REF_LI_STYLE + '\">', tail)
        s = head + tail

    # Add a subtitle block under the first H1 block if present.
    subtitle = _sanitize_single_line(subtitle)
    if subtitle:
        s = re.sub(
            r"(<p data-wxmp=\"h1\"[^>]*>.*?</p>)",
            lambda m: m.group(1)
            + f'<p data-wxmp="subtitle" style="{SUBTITLE_STYLE}">{subtitle}</p>',
            s,
            count=1,
            flags=re.S,
        )

    # Wrap to keep a consistent base.
    s = (
        '<section style="font-size:16px;line-height:1.75;color:#222;">'
        + s
        + "</section>"
    )
    return s


def _get_public_ip_best_effort(timeout_s: int = 10) -> str:
    """Best-effort public IP discovery.

    This is only for operator convenience when WeChat IP whitelist blocks API calls.
    """

    try:
        r = requests.get("https://api.ipify.org", timeout=timeout_s)
        if r.status_code == 200:
            ip = r.text.strip()
            if ip:
                return ip
    except Exception:
        pass
    return ""


def _wikimedia_api_get(session: requests.Session, params: Dict[str, Any], timeout_s: int = 30) -> Dict[str, Any]:
    r = session.get("https://commons.wikimedia.org/w/api.php", params=params, timeout=timeout_s)
    return r.json()


def _extract_extmeta(extmeta: Any, key: str) -> str:
    if not isinstance(extmeta, dict):
        return ""
    v = extmeta.get(key)
    if isinstance(v, dict):
        val = v.get("value")
        if isinstance(val, str):
            return _sanitize_single_line(_strip_html_tags(val))
    return ""


def _license_allowed(license_short: str, mode: str = LICENSE_MODE_DEFAULT) -> bool:
    # Default is "relaxed" to make image picking reliable:
    # - allow CC BY and CC BY-SA
    # - disallow NC and unknown
    #
    # If you need a stricter policy, use mode="strict".
    s = (license_short or "").lower()
    if not s:
        return False
    if mode == "any":
        return True
    if "nc" in s or "noncommercial" in s:
        return False
    if "cc0" in s or "public domain" in s or s.startswith("pd"):
        return True
    if "cc by" in s:
        if mode == "strict" and ("by-sa" in s or "share" in s):
            return False
        return True
    return False


def wikimedia_pick_image(
    session: requests.Session,
    query: str,
    limit: int = 8,
    license_mode: str = LICENSE_MODE_DEFAULT,
) -> Optional[Dict[str, str]]:
    """Pick one compliant image from Wikimedia Commons by keyword.

    Returns dict with keys: file_title, file_page_url, download_url, license, license_url, author, credit.
    """

    q = _sanitize_single_line(query)
    if not q:
        return None

    data = _wikimedia_api_get(
        session,
        {
            "action": "query",
            "generator": "search",
            "gsrsearch": q,
            "gsrnamespace": 6,  # File:
            "gsrlimit": limit,
            "prop": "imageinfo",
            "iiprop": "url|mime|mediatype|size|extmetadata",
            "iiurlwidth": 1400,
            "format": "json",
        },
    )

    pages = ((data.get("query") or {}).get("pages") or {})
    if not isinstance(pages, dict):
        return None

    # Iterate candidates; pick first that passes license gate and is a bitmap we can convert.
    for _pid, page in pages.items():
        if not isinstance(page, dict):
            continue
        title = page.get("title")
        if not isinstance(title, str) or not title.startswith("File:"):
            continue
        infos = page.get("imageinfo")
        if not (isinstance(infos, list) and infos and isinstance(infos[0], dict)):
            continue
        info = infos[0]
        mime = str(info.get("mime") or "")
        mediatype = str(info.get("mediatype") or "")
        if mediatype.upper() != "BITMAP":
            continue
        if not (mime.startswith("image/jpeg") or mime.startswith("image/png")):
            continue

        ext = info.get("extmetadata")
        lic = _extract_extmeta(ext, "LicenseShortName") or _extract_extmeta(ext, "UsageTerms")
        if not _license_allowed(lic, mode=license_mode):
            continue

        license_url = _extract_extmeta(ext, "LicenseUrl")
        author = _extract_extmeta(ext, "Artist")
        credit = _extract_extmeta(ext, "Credit")

        download_url = info.get("thumburl") or info.get("url")
        if not isinstance(download_url, str) or not download_url.startswith("http"):
            continue

        file_page_url = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
        return {
            "file_title": title,
            "file_page_url": file_page_url,
            "download_url": download_url,
            "license": lic,
            "license_url": license_url,
            "author": author,
            "credit": credit,
        }

    return None


def _pick_wikimedia_with_fallbacks(
    session: requests.Session,
    queries: List[str],
    license_mode: str,
    limit: int = 10,
) -> Optional[Dict[str, str]]:
    # Try user-requested license mode first, then relaxed, then any.
    modes = [license_mode]
    if license_mode != "relaxed":
        modes.append("relaxed")
    if license_mode != "any":
        modes.append("any")

    for m in modes:
        for q in queries:
            picked = wikimedia_pick_image(session, q, limit=limit, license_mode=m)
            if picked:
                picked["license_mode"] = m
                return picked
    return None


def _pick_cover_from_providers(
    session: requests.Session,
    queries: List[str],
    web_source: str,
    license_mode: str,
    cache_root: Path,
) -> Optional[Dict[str, str]]:
    """Pick a cover image using the configured provider mode."""

    qs = [q for q in queries if q]
    if not qs:
        qs = ["data center server room"]

    if web_source == "auto":
        chain = ["duckduckgo", "wikimedia"]
    else:
        chain = [web_source]

    for prov in chain:
        if prov == "duckduckgo":
            try:
                ddg = duckduckgo_image_search(session, qs[0], max_results=60)
            except Exception:
                ddg = []
            ranked = ddg_rank_candidates(ddg, prefer="photo")
            for cand in ranked[:20]:
                urls = _ddg_urls(cand)
                if not urls:
                    continue
                dl_key = _sha256_bytes(("|".join(urls)).encode("utf-8"))
                dl_path = cache_root / "web" / f"ddg-cover-{dl_key}.bin"
                try:
                    if not dl_path.exists():
                        _download_with_fallbacks(session, urls, dl_path)
                    return {
                        "downloaded_path": str(dl_path),
                        "download_url": urls[0],
                        "file_page_url": str(cand.get("url") or ""),
                        "file_title": str(cand.get("title") or ""),
                        "license": "(check license)",
                        "license_url": "",
                        "author": "",
                        "source": "duckduckgo",
                    }
                except Exception:
                    continue
        if prov == "wikimedia":
            picked = _pick_wikimedia_with_fallbacks(session, qs, license_mode=license_mode, limit=25)
            if picked:
                return picked

    return None


def _download_to_path(session: requests.Session, url: str, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    r = session.get(url, timeout=60, headers={"User-Agent": "wxmp-draft/1.0"})
    r.raise_for_status()
    out_path.write_bytes(r.content)
    return out_path


def _download_with_fallbacks(session: requests.Session, urls: List[str], out_path: Path) -> Path:
    """Try multiple URLs/headers to bypass hotlink blocks."""

    last_err: Optional[Exception] = None
    headers_list = [
        {"User-Agent": "wxmp-draft/1.0"},
        {"User-Agent": "wxmp-draft/1.0", "Referer": "https://duckduckgo.com/"},
    ]
    for u in urls:
        if not (isinstance(u, str) and u.startswith("http")):
            continue
        for hdr in headers_list:
            try:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                r = session.get(u, timeout=60, headers=hdr)
                if r.status_code >= 400:
                    raise requests.HTTPError(f"{r.status_code} for {u}")
                out_path.write_bytes(r.content)
                return out_path
            except Exception as e:
                last_err = e
                continue
    if last_err:
        raise last_err
    raise RuntimeError("download failed")


def _ddg_extract_vqd(html: str) -> str:
    # Based on patterns used by duckduckgo_search: vqd="..." or vqd='...' or vqd=...&
    m = re.search(r'vqd="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r"vqd='([^']+)'", html)
    if m:
        return m.group(1)
    m = re.search(r"vqd=([^&]+)&", html)
    if m:
        return m.group(1)
    return ""


def duckduckgo_image_search(session: requests.Session, query: str, max_results: int = 40) -> List[Dict[str, Any]]:
    """DuckDuckGo image search without API key.

    Two-step flow:
    1) GET https://duckduckgo.com/?q=... to extract vqd token
    2) GET https://duckduckgo.com/i.js?q=...&vqd=... to fetch JSON results
    """

    q = _sanitize_single_line(query)
    if not q:
        return []

    headers = {"User-Agent": "wxmp-draft/1.0", "Referer": "https://duckduckgo.com/"}
    # Step 1: vqd
    r = session.get("https://duckduckgo.com/", params={"q": q}, headers=headers, timeout=30)
    vqd = _ddg_extract_vqd(r.text)
    if not vqd:
        return []

    results: List[Dict[str, Any]] = []
    s_off = 0
    while len(results) < max_results and s_off <= 300:
        r2 = session.get(
            "https://duckduckgo.com/i.js",
            params={
                "l": "wt-wt",
                "o": "json",
                "q": q,
                "vqd": vqd,
                "p": "1",  # safe-ish
                "s": str(s_off),
            },
            headers=headers,
            timeout=30,
        )
        if r2.status_code != 200:
            break
        obj = r2.json()
        batch = obj.get("results")
        if not isinstance(batch, list) or not batch:
            break
        for it in batch:
            if not isinstance(it, dict):
                continue
            img_url = it.get("image")
            page_url = it.get("url")
            if not (isinstance(img_url, str) and img_url.startswith("http")):
                continue
            # Filter out SVG (WeChat uploadimg expects bitmap).
            if img_url.lower().endswith(".svg"):
                continue
            results.append(it)
            if len(results) >= max_results:
                break
        s_off += 100
    return results


def ddg_pick_best(results: List[Dict[str, Any]], prefer: str) -> Optional[Dict[str, Any]]:
    """Pick a candidate image from DDG results.

    prefer: 'screenshot'|'logo'|'photo'
    """

    best = None
    best_score = -1
    for it in results:
        img = str(it.get("image") or "")
        title = str(it.get("title") or "")
        src = str(it.get("source") or "")
        w = int(it.get("width") or 0)
        h = int(it.get("height") or 0)
        area = w * h
        score = area
        low = (img + " " + title + " " + src).lower()
        if prefer == "screenshot":
            if "screenshot" in low or "dashboard" in low or "ui" in low or "interface" in low:
                score += 2_000_000
        if prefer == "logo":
            if "logo" in low or "brand" in low:
                score += 1_500_000
        if prefer == "photo":
            if "photo" in low:
                score += 300_000
        if score > best_score:
            best = it
            best_score = score
    return best


def ddg_rank_candidates(results: List[Dict[str, Any]], prefer: str) -> List[Dict[str, Any]]:
    ranked: List[Tuple[int, Dict[str, Any]]] = []
    for it in results:
        img = str(it.get("image") or "")
        title = str(it.get("title") or "")
        src = str(it.get("source") or "")
        w = int(it.get("width") or 0)
        h = int(it.get("height") or 0)
        area = w * h
        score = area
        low = (img + " " + title + " " + src).lower()
        if prefer == "screenshot" and ("screenshot" in low or "dashboard" in low or "ui" in low or "interface" in low):
            score += 2_000_000
        if prefer == "logo" and ("logo" in low or "brand" in low):
            score += 1_500_000
        ranked.append((score, it))
    ranked.sort(key=lambda t: t[0], reverse=True)
    return [it for _, it in ranked]


def _ddg_urls(it: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    img = it.get("image")
    thumb = it.get("thumbnail")
    if isinstance(img, str):
        urls.append(img)
    if isinstance(thumb, str) and thumb not in urls:
        urls.append(thumb)
    return urls


def wikidata_logo_thumburl(session: requests.Session, brand: str, width: int = 512) -> Optional[Dict[str, str]]:
    """Get a rasterized logo URL via Wikidata P154 -> Commons thumburl.

    This avoids local SVG conversion: Commons will return thumburl for SVG.
    """

    b = _sanitize_single_line(brand)
    if not b:
        return None

    headers = {"User-Agent": "wxmp-draft/1.0"}

    # Step 1: wbsearchentities -> QID
    r = session.get(
        "https://www.wikidata.org/w/api.php",
        params={
            "action": "wbsearchentities",
            "search": b,
            "language": "en",
            "limit": 1,
            "format": "json",
        },
        headers=headers,
        timeout=30,
    )
    obj = r.json()
    arr = obj.get("search")
    if not (isinstance(arr, list) and arr):
        return None
    qid = arr[0].get("id")
    if not isinstance(qid, str) or not qid.startswith("Q"):
        return None

    # Step 2: wbgetclaims P154 -> Commons filename
    r2 = session.get(
        "https://www.wikidata.org/w/api.php",
        params={
            "action": "wbgetclaims",
            "entity": qid,
            "property": "P154",
            "format": "json",
        },
        headers=headers,
        timeout=30,
    )
    obj2 = r2.json()
    claims = obj2.get("claims")
    if not isinstance(claims, dict):
        return None
    p154 = claims.get("P154")
    if not (isinstance(p154, list) and p154):
        return None
    mainsnak = (p154[0].get("mainsnak") or {})
    datavalue = (mainsnak.get("datavalue") or {})
    val = datavalue.get("value")
    if not isinstance(val, str):
        return None
    commons_filename = val

    # Step 3: Commons imageinfo with iiurlwidth -> thumburl
    title = "File:" + commons_filename
    r3 = session.get(
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "prop": "imageinfo",
            "titles": title,
            "iiprop": "url|mime|extmetadata",
            "iiurlwidth": str(width),
            "format": "json",
        },
        headers=headers,
        timeout=30,
    )
    obj3 = r3.json()
    pages = ((obj3.get("query") or {}).get("pages") or {})
    if not isinstance(pages, dict) or not pages:
        return None
    page = next(iter(pages.values()))
    if not isinstance(page, dict):
        return None
    info = (page.get("imageinfo") or [{}])[0]
    if not isinstance(info, dict):
        return None
    thumburl = info.get("thumburl")
    url = info.get("url")
    if isinstance(thumburl, str) and thumburl.startswith("http"):
        dl = thumburl
    elif isinstance(url, str) and url.startswith("http"):
        dl = url
    else:
        return None

    ext = info.get("extmetadata")
    lic = _extract_extmeta(ext, "LicenseShortName") or _extract_extmeta(ext, "UsageTerms")
    license_url = _extract_extmeta(ext, "LicenseUrl")
    author = _extract_extmeta(ext, "Artist")
    file_page_url = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))

    return {
        "file_title": title,
        "file_page_url": file_page_url,
        "download_url": dl,
        "license": lic,
        "license_url": license_url,
        "author": author,
        "source": "wikidata:P154",
    }


def _make_cover_from_image(src_path: Path, out_dir: Path) -> Tuple[Path, Path]:
    """Create a 1200x630 cover and a <=64KB JPG thumb from a downloaded image."""

    out_dir.mkdir(parents=True, exist_ok=True)
    cover_png = out_dir / "cover_web.png"
    thumb_jpg = out_dir / "cover_thumb.jpg"

    img = Image.open(src_path).convert("RGB")
    # Center-crop to 1.91:1
    target_w, target_h = 1200, 630
    w, h = img.size
    target_ratio = target_w / target_h
    cur_ratio = w / h if h else target_ratio
    if cur_ratio > target_ratio:
        # too wide
        new_w = int(h * target_ratio)
        x0 = max(0, (w - new_w) // 2)
        img = img.crop((x0, 0, x0 + new_w, h))
    else:
        # too tall
        new_h = int(w / target_ratio)
        y0 = max(0, (h - new_h) // 2)
        img = img.crop((0, y0, w, y0 + new_h))
    img = img.resize((target_w, target_h))
    img.save(cover_png)

    thumb = img.resize((640, 336))
    quality = 70
    for _ in range(10):
        thumb.save(thumb_jpg, format="JPEG", quality=quality, optimize=True, progressive=True)
        if thumb_jpg.stat().st_size <= 64 * 1024:
            break
        quality = max(30, quality - 7)
    return cover_png, thumb_jpg


def _normalize_heading_for_query(h: str) -> str:
    h = _sanitize_single_line(h)
    # Strip leading numbering like "2." or "2.1".
    h = re.sub(r"^\d+(?:\.\d+)*\s*", "", h).strip()
    return h


def _query_for_h2(heading: str) -> str:
    h = _normalize_heading_for_query(heading)
    # Heuristic keyword mapping for this domain.
    # Prefer photo-friendly keywords that yield BITMAP results on Commons.
    if "支付" in h or "充值" in h or "风控" in h:
        return "payment terminal credit card"
    if "日志" in h:
        return "server room racks"
    if "追踪" in h or "APM" in h or "分布式" in h:
        return "computer network cables"
    if "全球" in h or "拨测" in h or "网络" in h:
        return "world map network"
    if "安全" in h or "SIEM" in h:
        return "security operations center"
    if "路线图" in h or "行动" in h or "清单" in h:
        return "project management kanban board"
    if "结语" in h or "复盘" in h:
        return "team meeting whiteboard"
    if "阶段" in h or "初创" in h or "成长期" in h or "爆发" in h:
        return "data center server room"
    return "data center server room"


def insert_h2_image_placeholders(html: str) -> Tuple[str, List[Dict[str, str]]]:
    """Insert one placeholder after each H2 block.

    Returns (html, sections) where sections include id/title/query.
    """

    sections: List[Dict[str, str]] = []
    out = html

    # Find H2 blocks in order.
    matches = list(re.finditer(r"<p[^>]*data-wxmp=\"h2\"[^>]*>(.*?)</p>", html, flags=re.S))
    if not matches:
        return html, sections

    # Build insertion offsets from end to start.
    inserts: List[Tuple[int, str]] = []
    for idx, m in enumerate(matches, start=1):
        inner = m.group(1)
        title = _sanitize_single_line(_strip_html_tags(inner))
        sec_id = f"h2-{idx}"
        query = _query_for_h2(title)
        sections.append({"id": sec_id, "title": title, "query": query})

        placeholder = (
            f'<p data-wxmp="h2img" style="margin:12px 0 10px;">{{{{IMG:{sec_id}}}}}</p>'
        )
        inserts.append((m.end(), placeholder))

    # Apply inserts from end to preserve indices.
    buf = html
    for pos, snippet in sorted(inserts, key=lambda t: t[0], reverse=True):
        buf = buf[:pos] + snippet + buf[pos:]

    return buf, sections


def extract_h2_contexts(html: str, sections: List[Dict[str, str]], max_chars: int = 800) -> List[Dict[str, str]]:
    """Attach plain-text context excerpt for each H2 section.

    Context is the text between this H2 and the next H2.
    """

    matches = list(re.finditer(r"<p[^>]*data-wxmp=\"h2\"[^>]*>(.*?)</p>", html, flags=re.S))
    if not matches or not sections:
        return sections

    out: List[Dict[str, str]] = []
    for i, sec in enumerate(sections):
        m = matches[i] if i < len(matches) else None
        if not m:
            out.append(sec)
            continue
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(html)
        chunk = html[start:end]
        text = _sanitize_single_line(_strip_html_tags(chunk))
        text = text[:max_chars]
        d = dict(sec)
        d["context"] = text
        out.append(d)
    return out


def _run_opencode_image_query_plan(sections: List[Dict[str, str]]) -> Dict[str, Any]:
    """Ask the model to produce better Wikimedia-oriented search queries.

    Returns dict: {"sections": [{"id":..., "intent":..., "brand_targets":[...], "queries":[...]}]}
    """

    # Keep payload small: only title + truncated context.
    inp = []
    for s in sections:
        inp.append(
            {
                "id": s.get("id"),
                "title": s.get("title"),
                "context": (s.get("context") or "")[:500],
            }
        )

    prompt = (
        "Return STRICT JSON only (no markdown/backticks). "
        "You are selecting one Wikimedia Commons image per section for a WeChat Official Account article. "
        "Goal: accuracy over aesthetics. Preserve meaning. "
        "For sections mentioning products/brands (Prometheus, Grafana, Loki, OpenTelemetry, Datadog, New Relic, k6, etc.), "
        "prefer official-looking screenshots or logos, but AVOID SVG-only results by using queries likely to yield PNG/JPG (use words like screenshot, interface, dashboard). "
        "For generic sections, pick relevant photos (data center server room, network, team meeting, etc.). "
        "Output schema: {sections:[{id:string,intent:'brand'|'screenshot'|'photo',brand_targets:[string],queries:[string,string,string]}]}. "
        "brand_targets should include canonical product names when mentioned (e.g., Grafana, Prometheus, Datadog, New Relic, OpenTelemetry, Loki, k6). "
        "Each queries[] item must be a short search phrase optimized for web image search (include 'logo png' or 'dashboard screenshot' when relevant)."
    )

    cmd = [
        "opencode",
        "run",
        "--format",
        "json",
        "--title",
        "wxmp-image-queries",
        "--",
        prompt + "\nINPUT_SECTIONS_JSON:\n" + json.dumps({"sections": inp}, ensure_ascii=False),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"opencode run failed: rc={p.returncode} stderr={p.stderr[-800:]}")

    chunks: List[str] = []
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        if evt.get("type") == "text":
            part = evt.get("part") or {}
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                chunks.append(txt)
    text_out = "".join(chunks).strip()
    obj = json.loads(text_out)
    return obj


def _run_opencode_simplify_title(original_title: str, max_tokens: int = 10) -> str:
    """Use opencode to produce a concise (~N-token) WeChat title.

    IMPORTANT: This only rewrites the *draft title field*. The body title remains
    the full original markdown heading.
    """

    title_in = _sanitize_single_line(original_title)
    if not title_in:
        return ""

    prompt = (
        "Return STRICT JSON only (no markdown/backticks). "
        "Task: rewrite the given Chinese article title into a shorter WeChat draft title. "
        f"Requirements: keep meaning, preserve key technical nouns, <= {max_tokens} tokens, no quotes. "
        "Prefer a compact noun-phrase; remove boilerplate like '面向/全面/报告/策略' when appropriate. "
        "Output schema: {title:string}."
        "\nORIGINAL_TITLE:\n"
        + title_in
    )

    cmd = [
        "opencode",
        "run",
        "--format",
        "json",
        "--title",
        "wxmp-title-simplify",
        "--",
        prompt,
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"opencode run failed: rc={p.returncode} stderr={p.stderr[-800:]}")

    chunks: List[str] = []
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        if evt.get("type") == "text":
            part = evt.get("part") or {}
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                chunks.append(txt)
    text_out = "".join(chunks).strip()
    obj = json.loads(text_out)
    t = obj.get("title")
    if not isinstance(t, str) or not t.strip():
        raise RuntimeError(f"opencode title output invalid: {obj}")
    return _sanitize_single_line(t)


def _eprint(msg: str) -> None:
    sys.stderr.write(msg + "\n")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_bytes(p: Path) -> bytes:
    return p.read_bytes()


def _redact_secret(_: str) -> str:
    return "***REDACTED***"


def _redact_id(s: str, keep: int = 6) -> str:
    if not s:
        return s
    if len(s) <= keep:
        return "***" + s
    return "***" + s[-keep:]


def _sanitize_single_line(s: str) -> str:
    # WeChat fields should not contain newlines; also strip Markdown bold markers.
    s = str(s or "")
    s = s.replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\*\*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _truncate_utf8_bytes(s: str, max_bytes: int) -> str:
    """Truncate a string to a UTF-8 byte length boundary."""

    s = _sanitize_single_line(s)
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s
    # Walk down until decodable.
    b2 = b[:max_bytes]
    while b2:
        try:
            return b2.decode("utf-8")
        except UnicodeDecodeError:
            b2 = b2[:-1]
    return ""


def _expand_path(p: str) -> Path:
    return Path(os.path.expanduser(p)).resolve()


def load_config(path: str) -> Dict[str, str]:
    p = _expand_path(path)
    if not p.exists():
        raise FileNotFoundError(f"config not found: {p}")
    raw = p.read_text("utf-8").strip()
    if not raw:
        raise ValueError(f"config is empty: {p}")

    if p.suffix.lower() == ".json" or raw.lstrip().startswith("{"):
        obj = json.loads(raw)
        out: Dict[str, str] = {}
        for k in (
            "appid",
            "appsecret",
            "author",
            "access_token",
            "proxy",
            "http_proxy",
            "https_proxy",
        ):
            v = obj.get(k)
            if isinstance(v, str) and v:
                out[k] = v
        # also accept upper-case keys
        for k in (
            "APPID",
            "APPSECRET",
            "AUTHOR",
            "ACCESS_TOKEN",
            "PROXY",
            "HTTP_PROXY",
            "HTTPS_PROXY",
        ):
            v = obj.get(k)
            if isinstance(v, str) and v:
                out[k.lower()] = v
        return out

    out2: Dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().lower()
        v = v.strip().strip('"').strip("'")
        if k in (
            "appid",
            "appsecret",
            "author",
            "access_token",
            "proxy",
            "http_proxy",
            "https_proxy",
        ) and v:
            out2[k] = v
        elif k in (
            "appid",
            "appsecret",
            "author",
            "access_token",
            "proxy",
            "http_proxy",
            "https_proxy",
        ):
            out2[k] = v
    return out2


def _ensure_private_file(path: Path) -> None:
    # Best-effort: chmod 600 for cache files.
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text("utf-8"))


def _save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), "utf-8")
    _ensure_private_file(path)


def _requests_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "wxmp-draft/1.0"})
    return s


def _apply_proxy_config(session: requests.Session, cfg: Dict[str, str]) -> None:
    """Apply optional HTTP(S) proxy settings.

    If WeChat IP whitelist is enabled, routing outbound requests via a whitelisted
    egress (proxy/VPN gateway) can be a practical workaround.

    Supported keys in config (env/JSON): PROXY / HTTPS_PROXY / HTTP_PROXY.
    """

    proxy = (cfg.get("proxy") or cfg.get("https_proxy") or cfg.get("http_proxy") or "").strip()
    if not proxy:
        return
    # Intentionally do not print proxy URLs (may contain credentials).
    session.proxies.update({"http": proxy, "https": proxy})


def _run_opencode_generate_article(input_path: Path, table_mode: str) -> Dict[str, Any]:
    """Use `opencode run` to generate a structured article spec.

    We parse the JSON event stream and extract the concatenated text output,
    which we require to be strict JSON.
    """

    # Keep prompt short to avoid CLI/path issues.
    table_mode = (table_mode or "html").strip().lower()
    if table_mode not in ("html", "image"):
        table_mode = "html"

    table_instr = (
        "If the content contains tables, output real HTML <table> with <thead>/<tbody>/<tr>/<th>/<td>. "
        "Do NOT output placeholders like {{IMG:table-1}}. "
        if table_mode == "html"
        else "Do NOT output HTML tables; use placeholders like {{IMG:table-1}}, {{IMG:table-2}}. "
    )

    prompt = (
        "Return STRICT JSON only (no markdown/backticks). "
        "Do NOT ask questions. Make reasonable defaults. "
        "Rewrite the attached Markdown into a WeChat Official Account article. "
        "Style: 70% hardcore tech, 30% witty cross-industry metaphors; precise and entrepreneurial. "
        "No scripts. No external image URLs. "
        + table_instr
        + "Avoid introducing other placeholder ids unless absolutely necessary. "
        + "JSON schema: {title<=32, author<=16, digest<=128, content_html, images:[{id,kind,alt,caption,concept?}]}."
    )

    cmd = [
        "opencode",
        "run",
        "--format",
        "json",
        "--title",
        "wxmp-draft-llm",
        "--file",
        str(input_path),
        "--",
        prompt,
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"opencode run failed: rc={p.returncode} stderr={p.stderr[-800:]}")

    chunks: List[str] = []
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        if evt.get("type") == "text":
            part = evt.get("part") or {}
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                chunks.append(txt)

    text_out = "".join(chunks).strip()
    try:
        obj = json.loads(text_out)
    except Exception as e:
        raise RuntimeError(f"Model output is not valid JSON: {e}. Raw (tail)={text_out[-800:]}")
    if not isinstance(obj, dict):
        raise RuntimeError("Model output JSON must be an object")
    return obj


def get_access_token(
    session: requests.Session,
    appid: str,
    appsecret: str,
    cache_path: Path,
    force_refresh: bool = False,
) -> str:
    now = int(time.time())
    if not force_refresh:
        cached = _load_json(cache_path)
        if isinstance(cached, dict):
            token = cached.get("access_token")
            expires_at = int(cached.get("expires_at", 0) or 0)
            # Safety margin 5 minutes.
            if isinstance(token, str) and token and now + 300 < expires_at:
                return token

    # Prefer stable token endpoint to avoid "invalid credential, not latest" issues.
    r = session.post(
        f"{WECHAT_API}/cgi-bin/stable_token",
        data=json.dumps(
            {
                "grant_type": "client_credential",
                "appid": appid,
                "secret": appsecret,
                "force_refresh": bool(force_refresh),
            },
            ensure_ascii=False,
        ).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        timeout=30,
    )
    data = r.json()
    # Fallback to legacy token if stable_token not supported.
    if "access_token" not in data and int(data.get("errcode", 0) or 0) in (40003, 40013):
        r = session.get(
            f"{WECHAT_API}/cgi-bin/token",
            params={
                "grant_type": "client_credential",
                "appid": appid,
                "secret": appsecret,
            },
            timeout=30,
        )
        data = r.json()
    if "access_token" not in data:
        # Common WeChat errors are actionable; surface them clearly.
        errcode = data.get("errcode")
        errmsg = str(data.get("errmsg") or "")
        if str(errcode) == "40164" and "whitelist" in errmsg.lower():
            ip = _get_public_ip_best_effort()
            ip_hint = f" Public IP (best-effort): {ip}." if ip else ""
            raise RuntimeError(
                "get_access_token failed: invalid IP not in WeChat whitelist (errcode=40164). "
                f"WeChat says: {errmsg}.{ip_hint}"
            )
        raise RuntimeError(f"get_access_token failed: {data}")
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 7200))
    _save_json(cache_path, {"access_token": token, "expires_at": now + expires_in})
    return token


def _get_access_token_from_config_or_cache(
    session: requests.Session,
    cfg: Dict[str, str],
    token_cache: Path,
) -> str:
    """Return an access token with strict precedence.

    Precedence:
    1) cfg.access_token (explicit)
    2) cached access_token (still-valid)
    3) fetch via appid+appsecret

    This allows a user to provide a temporary token without storing AppSecret.
    """

    explicit = (cfg.get("access_token") or "").strip()
    if explicit:
        return explicit

    appid = (cfg.get("appid") or "").strip()
    appsecret = (cfg.get("appsecret") or "").strip()
    if not appid or not appsecret:
        # Try cache only; if missing, fail with actionable message.
        cached = _load_json(token_cache)
        if isinstance(cached, dict) and isinstance(cached.get("access_token"), str):
            return str(cached["access_token"])
        raise RuntimeError(
            "Missing credentials. Provide either (APPID + APPSECRET) or ACCESS_TOKEN in config."
        )

    return get_access_token(session, appid=appid, appsecret=appsecret, cache_path=token_cache)


def _wechat_post_json(session: requests.Session, url: str, token: str, payload: Any) -> Dict[str, Any]:
    # IMPORTANT: WeChat docs warn that fields like title/author should not be
    # submitted as unicode-escaped strings ("\\uXXXX"); send real UTF-8.
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    r = session.post(
        url,
        params={"access_token": token},
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        timeout=60,
    )
    # WeChat responses can be large; decode explicitly as UTF-8 to avoid mojibake
    # from auto charset guessing.
    data = json.loads(r.content.decode("utf-8", errors="replace"))
    errcode = int(data.get("errcode", 0) or 0)
    if errcode != 0:
        if _is_token_errcode(errcode):
            raise WeChatTokenError(data)
        raise RuntimeError(f"wechat api error: {data}")
    return data


def _validate_access_token(session: requests.Session, token: str) -> None:
    """Validate token with a cheap, non-destructive API call.

    WeChat returns errcode != 0 for invalid tokens; this avoids later failures.
    """

    url = f"{WECHAT_API}/cgi-bin/get_api_domain_ip"
    r = session.get(url, params={"access_token": token}, timeout=30)
    data = r.json()
    errcode = int(data.get("errcode", 0) or 0)
    if errcode != 0:
        raise RuntimeError(f"access_token validation failed: {data}")


def _wechat_post_file(session: requests.Session, url: str, token: str, file_path: Path) -> Dict[str, Any]:
    with file_path.open("rb") as f:
        r = session.post(url, params={"access_token": token}, files={"media": f}, timeout=120)
    data = json.loads(r.content.decode("utf-8", errors="replace"))
    errcode = int(data.get("errcode", 0) or 0)
    if errcode != 0:
        if _is_token_errcode(errcode):
            raise WeChatTokenError(data)
        raise RuntimeError(f"wechat api error: {data}")
    return data


def upload_cover_thumb_media_id(session: requests.Session, token: str, thumb_path: Path) -> str:
    # Permanent material upload. For thumb: JPG <= 64KB.
    url = f"{WECHAT_API}/cgi-bin/material/add_material"
    with thumb_path.open("rb") as f:
        r = session.post(url, params={"access_token": token, "type": "thumb"}, files={"media": f}, timeout=120)
    data = r.json()
    if "media_id" not in data:
        errcode = int(data.get("errcode", 0) or 0)
        if _is_token_errcode(errcode):
            raise WeChatTokenError(data)
        raise RuntimeError(f"upload_cover failed: {data}")
    return str(data["media_id"])


def upload_inarticle_image_url(session: requests.Session, token: str, image_path: Path) -> str:
    # For article content images: jpg/png < 1MB. Returns URL.
    url = f"{WECHAT_API}/cgi-bin/media/uploadimg"
    data = _wechat_post_file(session, url, token, image_path)
    if "url" not in data:
        raise RuntimeError(f"uploadimg failed: {data}")
    return str(data["url"])


def create_draft(session: requests.Session, token: str, article: Dict[str, Any]) -> str:
    url = f"{WECHAT_API}/cgi-bin/draft/add"
    data = _wechat_post_json(session, url, token, {"articles": [article]})
    if "media_id" not in data:
        raise RuntimeError(f"draft/add failed: {data}")
    return str(data["media_id"])


def draft_get(session: requests.Session, token: str, media_id: str) -> Dict[str, Any]:
    url = f"{WECHAT_API}/cgi-bin/draft/get"
    return _wechat_post_json(session, url, token, {"media_id": media_id})


def _verify_draft_encoding(draft: Dict[str, Any]) -> None:
    # WeChat warns not to submit Unicode-escaped strings like "\\uXXXX".
    # This checks the stored draft payload for obvious escape artifacts.
    text = json.dumps(draft, ensure_ascii=False)
    if "\\u" in text:
        raise RuntimeError("draft/get contains literal \\u escapes; encoding pipeline is wrong")


def _pick_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
    ]
    for p in candidates:
        fp = Path(p)
        if fp.exists():
            return ImageFont.truetype(str(fp), size=size)
    return ImageFont.load_default()


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> List[str]:
    lines: List[str] = []
    current = ""
    for ch in text:
        trial = current + ch
        w = draw.textlength(trial, font=font)
        if w <= max_width:
            current = trial
            continue
        if current:
            lines.append(current)
        current = ch
    if current:
        lines.append(current)
    return lines


def generate_cover(title: str, out_dir: Path) -> Tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cover_png = out_dir / "cover.png"
    thumb_jpg = out_dir / "cover_thumb.jpg"

    w, h = 1200, 630  # 1.91:1
    img = Image.new("RGB", (w, h), (14, 18, 28))
    draw = ImageDraw.Draw(img)

    # Simple gradient + shapes (keeps size manageable; WeChat editor friendly).
    for y in range(h):
        t = y / max(h - 1, 1)
        r = int(14 + 10 * t)
        g = int(18 + 30 * t)
        b = int(28 + 40 * t)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Accent bar
    draw.rectangle([60, 80, 68, h - 80], fill=(255, 196, 0))

    title_clean = re.sub(r"\*\*", "", title).strip()
    font_title = _pick_cjk_font(56)
    font_sub = _pick_cjk_font(26)

    max_text_w = w - 160
    lines = _wrap_text(draw, title_clean, font_title, max_text_w)
    lines = lines[:5]
    y0 = 110
    for line in lines:
        draw.text((90, y0), line, font=font_title, fill=(245, 245, 245))
        y0 += 72

    tagline = "把监控当作游戏的数字神经系统：别等玩家骂街才知道你在流血"
    draw.text((90, h - 110), tagline, font=font_sub, fill=(200, 210, 220))

    img.save(cover_png)

    # Thumb: must be JPG <= 64KB for type=thumb. Use small size + iterative quality.
    thumb = img.resize((640, 336))
    thumb = thumb.convert("RGB")
    quality = 70
    for _ in range(10):
        thumb.save(thumb_jpg, format="JPEG", quality=quality, optimize=True, progressive=True)
        if thumb_jpg.stat().st_size <= 64 * 1024:
            break
        quality = max(30, quality - 7)
    return cover_png, thumb_jpg


def render_text_card(title: str, body: str, out_path: Path) -> None:
    """Generate a simple mobile-friendly card image.

    Used for non-table placeholders (e.g. diagram/checklist) when we need an
    actual asset to upload.
    """

    w, h = 1080, 1350
    img = Image.new("RGB", (w, h), (250, 250, 252))
    draw = ImageDraw.Draw(img)
    font_h = _pick_cjk_font(46)
    font_b = _pick_cjk_font(30)

    # Header bar
    draw.rectangle([0, 0, w, 110], fill=(18, 24, 36))
    draw.text((44, 28), title[:26], font=font_h, fill=(245, 245, 245))

    # Body
    x0, y0 = 60, 160
    max_w = w - 120
    line_h = 46
    text = re.sub(r"\s+", " ", body.strip())
    if not text:
        text = "（内容略）"
    # Wrap by measuring.
    lines = _wrap_text(draw, text, font_b, max_w)
    lines = lines[:22]
    for line in lines:
        draw.text((x0, y0), line, font=font_b, fill=(30, 35, 45))
        y0 += line_h

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)


def _extract_img_placeholders(html: str) -> List[str]:
    return sorted(set(re.findall(r"\{\{IMG:([a-zA-Z0-9_-]+)\}\}", html)))


def render_table_image(table: List[List[str]], out_path: Path) -> None:
    # Basic table -> PNG; later compressed to <1MB when uploading.
    font = _pick_cjk_font(22)
    pad_x, pad_y = 14, 10
    cell_h = 40
    cols = max(len(r) for r in table)

    # measure column widths
    tmp = Image.new("RGB", (10, 10), (255, 255, 255))
    d = ImageDraw.Draw(tmp)
    col_w = [0] * cols
    for row in table:
        for i in range(cols):
            txt = row[i] if i < len(row) else ""
            w = int(d.textlength(txt, font=font)) + pad_x * 2
            col_w[i] = max(col_w[i], min(w, 520))

    width = sum(col_w) + 2
    height = len(table) * cell_h + 2
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    y = 1
    for r_i, row in enumerate(table):
        x = 1
        for c_i in range(cols):
            txt = row[c_i] if c_i < len(row) else ""
            rect = [x, y, x + col_w[c_i], y + cell_h]
            bg = (245, 247, 250) if r_i == 0 else (255, 255, 255)
            draw.rectangle(rect, fill=bg, outline=(220, 225, 230))

            # single-line draw (truncate if needed)
            max_w = col_w[c_i] - pad_x * 2
            while d.textlength(txt, font=font) > max_w and len(txt) > 1:
                txt = txt[:-1]
            draw.text((x + pad_x, y + pad_y), txt, font=font, fill=(20, 20, 20))

            x += col_w[c_i]
        y += cell_h

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)


def _detect_markdown_tables(lines: List[str]) -> Tuple[str, List[List[List[str]]]]:
    """Replace tables with tokens [[TABLE:n]] and return parsed tables."""
    out_lines: List[str] = []
    tables: List[List[List[str]]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("|") and "|" in line:
            # Potential table: header row + alignment row
            if i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$", lines[i + 1].strip()):
                block = [line, lines[i + 1]]
                j = i + 2
                while j < len(lines) and lines[j].strip().startswith("|"):
                    block.append(lines[j])
                    j += 1
                # parse
                rows: List[List[str]] = []
                for bline in block:
                    if re.match(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$", bline.strip()):
                        continue
                    parts = [p.strip() for p in bline.strip().strip("|").split("|")]
                    rows.append(parts)
                tables.append(rows)
                token = f"[[TABLE:{len(tables)}]]"
                out_lines.append(token)
                i = j
                continue
        out_lines.append(line)
        i += 1
    return "\n".join(out_lines), tables


def _links_to_plaintext(html: str) -> str:
    # Replace <a href="url">text</a> -> text（url）
    def repl(m: re.Match[str]) -> str:
        href = m.group(1)
        text = re.sub(r"<.*?>", "", m.group(2) or "").strip()
        if not text:
            text = href
        return f"{text}（{href}）"

    return re.sub(r"<a\s+[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", repl, html, flags=re.I | re.S)


def markdown_to_wechat_html(
    markdown_text: str,
    table_mode: str = "html",
) -> Tuple[str, List[Tuple[str, List[List[str]]]]]:
    table_mode = (table_mode or "html").strip().lower()
    if table_mode not in ("html", "image"):
        table_mode = "html"

    normalized = markdown_text
    tables: List[List[List[str]]] = []
    if table_mode == "image":
        lines = markdown_text.splitlines()
        normalized, tables = _detect_markdown_tables(lines)

    html = mdlib.markdown(
        normalized,
        extensions=["extra", "tables", "fenced_code"],
        output_format="html",
    )
    html = _links_to_plaintext(html)

    # Replace table tokens with image placeholders (image mode only).
    table_assets: List[Tuple[str, List[List[str]]]] = []
    if table_mode == "image":
        for idx, table in enumerate(tables, start=1):
            asset_id = f"table-{idx}"
            table_assets.append((asset_id, table))
            html = html.replace(f"<p>[[TABLE:{idx}]]</p>", f"<p>{{{{IMG:{asset_id}}}}}</p>")
            html = html.replace(f"[[TABLE:{idx}]]", f"{{{{IMG:{asset_id}}}}}")

    # Minimal WeChat-friendly styling wrappers.
    html = (
        "<section style=\"font-size:16px;line-height:1.7;color:#1f2328;\">"
        + html
        + "</section>"
    )
    return html, table_assets


def _build_article_from_markdown(
    input_path: Path,
    author: str,
    table_mode: str,
) -> Tuple[Dict[str, Any], Dict[str, Path]]:
    md_text = input_path.read_text("utf-8")

    # Title from first heading line if present.
    # Keep the full original heading for the body H1.
    title_full = "公众号图文稿"
    for line in md_text.splitlines():
        if line.strip().startswith("#"):
            title_full = _sanitize_single_line(re.sub(r"^#+\s*", "", line))
            break

    # Draft list title: concise ~10-token version via LLM.
    # Falls back to conservative truncation if opencode is unavailable.
    title_draft = title_full
    try:
        title_draft = _run_opencode_simplify_title(title_full, max_tokens=10) or title_full
    except Exception as e:
        _eprint(f"Title simplify failed; using truncation fallback: {e}")

    html, table_assets = markdown_to_wechat_html(md_text, table_mode=table_mode)

    # Digest: take first non-empty paragraph-ish line.
    digest = ""
    for line in md_text.splitlines():
        s = re.sub(r"\*\*", "", line).strip()
        if not s:
            continue
        if s.startswith("#"):
            continue
        digest = s
        break
    digest = _sanitize_single_line(digest)[:240]

    # Do NOT inject digest as a subtitle under H1.
    # Reason: in markdown-first articles, this duplicates the opening paragraph
    # (digest is usually derived from the first paragraph, which then appears
    # again under the first H2 like "执行摘要").
    html = wechat_typography_transform(html, subtitle="")

    images: List[Dict[str, Any]] = []
    # cover is generated later
    images.append(
        {
            "id": "cover",
            "kind": "cover",
            "path": "",
            "alt": title_full,
            "caption": "封面：把可观测性当作增长的刹车与油门（先刹得住，才敢踩得深）",
        }
    )

    table_map: Dict[str, Path] = {}
    if (table_mode or "html").strip().lower() == "image":
        for asset_id, table in table_assets:
            images.append(
                {
                    "id": asset_id,
                    "kind": "inline",
                    "path": "",
                    "alt": asset_id,
                    "caption": f"图：关键对比表（{asset_id}）",
                }
            )
            table_map[asset_id] = Path("")

    article = {
        # WeChat imposes size limits that behave like byte limits in practice.
        # Use conservative UTF-8 byte caps to avoid errcode 45003.
        "title": _truncate_utf8_bytes(title_draft, TITLE_MAX_BYTES),
        "author": _truncate_utf8_bytes(author or "", AUTHOR_MAX_BYTES),
        "digest": _truncate_utf8_bytes(digest, DIGEST_MAX_BYTES),
        "content_html": html,
        "images": images,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
    }
    return article, {k: v for k, v in table_map.items()}


def _ensure_inline_image_constraints(in_path: Path, out_path: Path) -> Path:
    # WeChat uploadimg: jpg/png < 1MB. We'll output JPEG for reliability.
    img = Image.open(in_path)
    img = img.convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Start with no resize; then reduce quality; then shrink.
    quality = 85
    scale = 1.0
    for _ in range(12):
        w, h = img.size
        img2 = img
        if scale < 1.0:
            img2 = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
        img2.save(out_path, format="JPEG", quality=quality, optimize=True, progressive=True)
        if out_path.stat().st_size < 1_000_000:
            return out_path
        quality = max(45, quality - 8)
        if quality == 45:
            scale = max(0.6, scale - 0.1)
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=False, help="Path to input markdown")
    ap.add_argument("--config", default="~/Downloads/wxmpdev.config", help="Path to config (env or json)")
    ap.add_argument("--mode", choices=["from-markdown", "llm"], default="from-markdown")
    ap.add_argument("--gen-images", action="store_true", help="Generate cover + table images locally")
    ap.add_argument(
        "--table-mode",
        choices=["html", "image"],
        default="html",
        help="How to render tables: html (restyled <table>) or image ({{IMG:table-*}} placeholders)",
    )
    ap.add_argument(
        "--auto-web-images",
        action="store_true",
        help="Fetch one web image per H2 section (download + uploadimg + insert)",
    )
    ap.add_argument(
        "--web-image-source",
        choices=["auto", "wikimedia", "duckduckgo", "wikidata"],
        default="auto",
        help="Web image source provider (auto tries wikidata->ddg->wikimedia)",
    )
    ap.add_argument(
        "--image-query-mode",
        choices=["llm", "heuristic"],
        default="llm",
        help="How to derive per-H2 image search queries",
    )
    ap.add_argument(
        "--license-mode",
        choices=["any", "relaxed", "strict"],
        default=LICENSE_MODE_DEFAULT,
        help="License gate for web images (any/relaxed/strict)",
    )
    ap.add_argument(
        "--cover-source",
        choices=["web", "generated", "none"],
        default="web",
        help="Cover image source: web (recommended), generated, or none",
    )
    ap.add_argument(
        "--inline-cover",
        action="store_true",
        help="Insert cover image at top of the article body (default: off)",
    )
    ap.add_argument(
        "--draft-get-verify",
        action="store_true",
        help="After draft/add, call draft/get and validate stored content encoding",
    )
    ap.add_argument("--draft-only", action="store_true", help="Required safety flag")
    ap.add_argument("--dry-run", action="store_true", help="Do not call WeChat APIs")
    ap.add_argument("--force-new-draft", action="store_true", help="Ignore existing manifest and create a new draft")
    ap.add_argument(
        "--preflight",
        action="store_true",
        help="Validate config + try token fetch only (no uploads, no draft)",
    )
    ap.add_argument(
        "--print-egress-ip",
        action="store_true",
        help="Print best-effort public egress IP and exit",
    )
    args = ap.parse_args()

    if not args.draft_only:
        _eprint("Refusing to run: --draft-only is required")
        return 2

    if args.print_egress_ip:
        ip = _get_public_ip_best_effort()
        if ip:
            print(ip)
            return 0
        _eprint("Failed to detect public IP")
        return 2

    if not args.input:
        _eprint("Missing --input")
        return 2

    input_path = _expand_path(args.input)
    if not input_path.exists():
        _eprint(f"Input not found: {input_path}")
        return 2

    # Load config (needed for live runs).
    cfg: Dict[str, str] = {}
    if not args.dry_run:
        cfg = load_config(args.config)
    else:
        cfg = {}

    author = cfg.get("author", "") if cfg else ""

    cache_root = Path(__file__).resolve().parent / ".cache"
    token_cache = cache_root / "access_token.json"
    manifest_path = cache_root / "manifest.json"
    uploads_cache_path = cache_root / "uploads.json"
    web_cache_path = cache_root / "web_images.json"
    out_dir = Path(__file__).resolve().parent / "out"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Deterministic content hash.
    md_bytes = _read_bytes(input_path)
    content_hash = _sha256_bytes(md_bytes)

    manifest = _load_json(manifest_path) or {}
    if not isinstance(manifest, dict):
        manifest = {}

    if not args.dry_run and (not args.force_new_draft) and content_hash in manifest and isinstance(manifest[content_hash], dict):
        prev = manifest[content_hash]
        draft_id = prev.get("draft_media_id")
        if isinstance(draft_id, str) and draft_id:
            print(f"Draft exists: media_id={draft_id}")
            return 0

    # Build article.
    if args.mode == "llm":
        article = _run_opencode_generate_article(input_path, table_mode=args.table_mode)
        if not isinstance(article, dict):
            _eprint("LLM mode did not return an object")
            return 2
        # Normalize required fields.
        article.setdefault("images", [])
        article.setdefault("need_open_comment", 0)
        article.setdefault("only_fans_can_comment", 0)
        raw_title = article.get("title") or "公众号图文稿"
        raw_digest = article.get("digest") or ""
        raw_subtitle = article.get("subtitle") or article.get("sub_title") or raw_digest

        article["title"] = _truncate_utf8_bytes(raw_title, TITLE_MAX_BYTES)
        # Always prefer configured author to avoid model hallucinations.
        article["author"] = _truncate_utf8_bytes(author or "", AUTHOR_MAX_BYTES)
        article["digest"] = _truncate_utf8_bytes(raw_digest, DIGEST_MAX_BYTES)

        html0 = str(article.get("content_html") or "")
        article["content_html"] = wechat_typography_transform(html0, subtitle=str(raw_subtitle))
    else:
        article, _ = _build_article_from_markdown(input_path, author=author, table_mode=args.table_mode)

    # Optional image generation (tables etc.).
    asset_paths: Dict[str, Path] = {}
    if args.gen_images:
        cover_png, cover_thumb = generate_cover(article["title"], out_dir)
        asset_paths["cover_png"] = cover_png
        asset_paths["cover_thumb"] = cover_thumb
        # Fill cover path into any declared cover entry (best-effort).
        for img in article.get("images", []):
            if img.get("kind") == "cover" or img.get("id") in ("cover", "cover-1"):
                img["kind"] = "cover"
                img["path"] = str(cover_png)

        # Table images: only applicable for table-mode=image.
        if (args.table_mode or "html") == "image":
            md_text = input_path.read_text("utf-8")
            _, table_assets = markdown_to_wechat_html(md_text, table_mode="image")
            for asset_id, table in table_assets:
                p = out_dir / f"{asset_id}.png"
                render_table_image(table, p)
                asset_paths[asset_id] = p
                for img in article.get("images", []):
                    if img.get("id") == asset_id:
                        img["kind"] = "inline"
                        img["path"] = str(p)

        # Any remaining placeholders: generate generic text cards so we don't
        # leave raw {{IMG:*}} tokens in the final HTML.
        placeholders = _extract_img_placeholders(article.get("content_html", ""))
        declared = {str(i.get("id")) for i in article.get("images", []) if isinstance(i, dict)}
        for pid in placeholders:
            if pid.startswith("table-"):
                # Ensure table placeholders are backed by a generated table image.
                if pid not in declared:
                    article.setdefault("images", []).append(
                        {
                            "id": pid,
                            "kind": "inline",
                            "alt": pid,
                            "caption": f"图：关键对比表（{pid}）",
                            "path": str(asset_paths.get(pid, "")) if pid in asset_paths else "",
                        }
                    )
                    declared.add(pid)
                else:
                    entry = next(
                        (
                            i
                            for i in article.get("images", [])
                            if isinstance(i, dict) and i.get("id") == pid
                        ),
                        None,
                    )
                    if isinstance(entry, dict) and (not entry.get("path")) and pid in asset_paths:
                        entry["kind"] = "inline"
                        entry["path"] = str(asset_paths[pid])
                continue
            # Ensure there is an image entry.
            if pid not in declared:
                article.setdefault("images", []).append(
                    {
                        "id": pid,
                        "kind": "inline",
                        "alt": pid,
                        "caption": f"图：{pid}",
                    }
                )
                declared.add(pid)

            # Create a card for this placeholder.
            entry = next((i for i in article.get("images", []) if isinstance(i, dict) and i.get("id") == pid), None)
            cap = str((entry or {}).get("caption") or "").strip()
            concept = str((entry or {}).get("concept") or "").strip()
            body = concept or cap or pid
            card_png = out_dir / f"{pid}.png"
            render_text_card(title=str(pid), body=body, out_path=card_png)
            asset_paths[pid] = card_png
            if isinstance(entry, dict):
                entry["kind"] = "inline"
                entry["path"] = str(card_png)

    # Save artifacts for debugging (no secrets).
    _save_json(out_dir / "last_article.json", article)
    (out_dir / "last_render.html").write_text(article.get("content_html", ""), "utf-8")

    if args.dry_run:
        print("Dry-run OK")
        print(f"content_hash={content_hash}")
        print(f"title={article.get('title')}")
        print(f"images={len(article.get('images', []))}")
        if args.auto_web_images:
            html2, sections = insert_h2_image_placeholders(article.get("content_html", ""))
            (out_dir / "last_render.html").write_text(html2, "utf-8")
            _save_json(out_dir / "last_h2_sections.json", sections)
            print(f"h2_sections={len(sections)}")
        return 0

    session = _requests_session()
    _apply_proxy_config(session, cfg)
    try:
        access_token = _get_access_token_from_config_or_cache(session, cfg, token_cache)
    except Exception as e:
        _eprint(str(e))
        _eprint(f"Config path: {os.path.expanduser(args.config)}")
        _eprint("Expected env keys: APPID=..., APPSECRET=..., AUTHOR=..., ACCESS_TOKEN=...")
        return 2

    def _refresh_token() -> str:
        appid2 = (cfg.get("appid") or "").strip()
        secret2 = (cfg.get("appsecret") or "").strip()
        if not appid2 or not secret2:
            raise RuntimeError(
                "Cannot refresh access_token without APPID/APPSECRET. "
                "Remove ACCESS_TOKEN override or provide APPID/APPSECRET."
            )
        return get_access_token(session, appid=appid2, appsecret=secret2, cache_path=token_cache, force_refresh=True)

    def _with_token_retry(fn):
        nonlocal access_token
        try:
            return fn(access_token)
        except WeChatTokenError:
            access_token = _refresh_token()
            return fn(access_token)

    if args.preflight:
        # Validate token quickly so operator knows if it will work.
        try:
            _validate_access_token(session, access_token)
        except Exception as e:
            _eprint(str(e))
            return 2
        print("Preflight OK: access_token valid")
        return 0

    uploads_cache = _load_json(uploads_cache_path) or {}
    if not isinstance(uploads_cache, dict):
        uploads_cache = {}

    web_cache = _load_json(web_cache_path) or {}
    if not isinstance(web_cache, dict):
        web_cache = {}

    # Cover handling.
    cover_thumb_path: Optional[Path] = None
    cover_body_path: Optional[Path] = None
    cover_credit: Optional[Dict[str, str]] = None

    if args.cover_source == "none":
        cover_thumb_path = None
    elif args.cover_source == "generated":
        cover_thumb_path = asset_paths.get("cover_thumb")
        cover_body_path = asset_paths.get("cover_png")
        if not cover_thumb_path or not cover_thumb_path.exists():
            _eprint("Cover thumb missing. Run with --gen-images or use --cover-source web.")
            return 2
    else:
        # web
        title_for_q = _sanitize_single_line(str(article.get("title") or ""))
        queries = [
            title_for_q,
            "data center server room",
            "server rack",
            "network operations center",
            "computer network",
            "监控 仪表盘",
            "数据中心 机房",
        ]
        queries = [q for q in queries if q]
        picked = None
        picked = _pick_cover_from_providers(
            session,
            queries=queries,
            web_source=args.web_image_source,
            license_mode=args.license_mode,
            cache_root=cache_root,
        )
        if not picked:
            _eprint(f"Failed to find a cover image from {args.web_image_source}. Tried queries: {queries}")
            return 2
        cover_credit = picked
        # cache download by url hash
        dl_path_str = picked.get("downloaded_path")
        if isinstance(dl_path_str, str) and dl_path_str:
            dl_path = Path(dl_path_str)
        else:
            dl_url = picked["download_url"]
            key = "cover:" + _sha256_bytes(dl_url.encode("utf-8"))
            dl_path = cache_root / "web" / f"{key}.bin"
            if not dl_path.exists():
                _download_to_path(session, dl_url, dl_path)
        cover_body_path, cover_thumb_path = _make_cover_from_image(dl_path, out_dir)

    if not cover_thumb_path:
        _eprint("Cover is required by WeChat (thumb_media_id). Choose --cover-source web or generated.")
        return 2

    cover_thumb_hash = _sha256_bytes(_read_bytes(cover_thumb_path))
    thumb_media_id = uploads_cache.get(f"thumb:{cover_thumb_hash}")
    if not isinstance(thumb_media_id, str) or not thumb_media_id:
        thumb_media_id = _with_token_retry(lambda tok: upload_cover_thumb_media_id(session, tok, cover_thumb_path))
        uploads_cache[f"thumb:{cover_thumb_hash}"] = thumb_media_id
        _save_json(uploads_cache_path, uploads_cache)

    # Upload in-article images and replace placeholders.
    html = article.get("content_html", "")

    # Kept for backward compatibility in case you want to re-enable a credits section.
    credits: List[Dict[str, str]] = []

    # Insert cover image at top of body (optional). Keep default off so we can
    # enforce the user's strict "one image per H2" rule without an extra lead image.
    if args.inline_cover and cover_body_path and cover_body_path.exists():
        processed = cache_root / "uploads" / "cover_body.jpg"
        processed = _ensure_inline_image_constraints(cover_body_path, processed)
        img_hash = _sha256_bytes(_read_bytes(processed))
        url = uploads_cache.get(f"img:{img_hash}")
        if not isinstance(url, str) or not url:
            url = _with_token_retry(lambda tok: upload_inarticle_image_url(session, tok, processed))
            uploads_cache[f"img:{img_hash}"] = url
            _save_json(uploads_cache_path, uploads_cache)
        cover_block = f'<p style="margin:14px 0;"><img src="{url}" alt="cover" /></p>'
        # User requirement: no captions under images.
        # Place after subtitle if present, else after H1.
        html = re.sub(
            r"(<p data-wxmp=\"subtitle\"[^>]*>.*?</p>)",
            lambda m: m.group(1) + cover_block,
            html,
            count=1,
            flags=re.S,
        )
    for img in article.get("images", []):
        if img.get("kind") != "inline":
            continue
        img_id = str(img.get("id"))
        img_path_str = str(img.get("path") or "")
        if not img_path_str:
            continue
        img_path = _expand_path(img_path_str)
        if not img_path.exists():
            continue

        processed = cache_root / "uploads" / f"{img_id}.jpg"
        processed = _ensure_inline_image_constraints(img_path, processed)
        img_hash = _sha256_bytes(_read_bytes(processed))
        url = uploads_cache.get(f"img:{img_hash}")
        if not isinstance(url, str) or not url:
            url = _with_token_retry(lambda tok: upload_inarticle_image_url(session, tok, processed))
            uploads_cache[f"img:{img_hash}"] = url
            _save_json(uploads_cache_path, uploads_cache)

        html = html.replace(f"{{{{IMG:{img_id}}}}}", f"<img src=\"{url}\" alt=\"{img.get('alt','')}\" />")
        # User requirement: no captions under images.

    # Auto web images per H2.
    if args.auto_web_images:
        html2, sections = insert_h2_image_placeholders(html)
        sections = extract_h2_contexts(html2, sections)
        query_plan: Dict[str, Any] = {}
        if args.image_query_mode == "llm":
            try:
                query_plan = _run_opencode_image_query_plan(sections)
                _save_json(out_dir / "last_image_query_plan.json", query_plan)
            except Exception as e:
                _eprint(f"Image query LLM failed, falling back to heuristic: {e}")
                query_plan = {}
        plan_by_id: Dict[str, List[str]] = {}
        if isinstance(query_plan, dict):
            for it in (query_plan.get("sections") or []):
                if not isinstance(it, dict):
                    continue
                sid = it.get("id")
                qs = it.get("queries")
                if isinstance(sid, str) and isinstance(qs, list):
                    plan_by_id[sid] = [str(q) for q in qs if isinstance(q, str) and q.strip()]
        for sec in sections:
            sec_id = sec["id"]
            sec_title = sec["title"]
            query = sec.get("query") or ""

            qs_from_plan = plan_by_id.get(sec_id) or []
            qs_base = [q for q in [query, _normalize_heading_for_query(sec_title)] if q]
            queries_all = qs_from_plan + qs_base
            if not queries_all:
                queries_all = ["data center server room"]

            cache_key = f"h2:{sec_id}:{_sha256_bytes(('|'.join(queries_all)).encode('utf-8'))}:{args.license_mode}"
            cached = web_cache.get(cache_key) if isinstance(web_cache, dict) else None
            if isinstance(cached, dict) and isinstance(cached.get("wechat_url"), str):
                wechat_url = cached["wechat_url"]
                cap = cached.get("caption") or ""
                html2 = html2.replace(
                    f"{{{{IMG:{sec_id}}}}}",
                    f'<p><img src="{wechat_url}" alt="{_sanitize_single_line(sec_title)}" /></p>',
                )
                continue

            picked = None
            brand_targets: List[str] = []
            if args.image_query_mode == "llm" and isinstance(query_plan, dict):
                for it in (query_plan.get("sections") or []):
                    if not isinstance(it, dict):
                        continue
                    if it.get("id") == sec_id and isinstance(it.get("brand_targets"), list):
                        bt_list = it.get("brand_targets") or []
                        brand_targets = [str(x) for x in bt_list if isinstance(x, str) and x.strip()]
                        break

            provider = args.web_image_source
            if provider == "auto":
                # Brand-first: if the model indicated brand intent, try wikidata logo first.
                if brand_targets:
                    provider_chain = ["wikidata", "duckduckgo", "wikimedia"]
                else:
                    provider_chain = ["duckduckgo", "wikimedia"]
            else:
                provider_chain = [provider]

            for prov in provider_chain:
                if prov == "wikidata":
                    bt = brand_targets[0] if brand_targets else ""
                    if bt:
                        picked = wikidata_logo_thumburl(session, bt, width=512)
                        if picked:
                            break
                if prov == "duckduckgo":
                    # Decide preference from intent.
                    prefer = "photo"
                    if brand_targets:
                        prefer = "logo"
                    # If query suggests screenshot, prefer screenshot.
                    if "screenshot" in " ".join(queries_all).lower() or "dashboard" in " ".join(queries_all).lower():
                        prefer = "screenshot"
                    try:
                        ddg = duckduckgo_image_search(session, queries_all[0], max_results=80)
                    except Exception:
                        ddg = []
                    ranked = ddg_rank_candidates(ddg, prefer=prefer)
                    for cand in ranked[:30]:
                        urls = _ddg_urls(cand)
                        if not urls:
                            continue
                        dl_key = _sha256_bytes(("|".join(urls)).encode("utf-8"))
                        dl_path = cache_root / "web" / f"ddg-{sec_id}-{dl_key}.bin"
                        try:
                            if not dl_path.exists():
                                _download_with_fallbacks(session, urls, dl_path)
                        except Exception:
                            continue
                        picked = {
                            "downloaded_path": str(dl_path),
                            "download_url": urls[0],
                            "file_page_url": str(cand.get("url") or ""),
                            "file_title": str(cand.get("title") or ""),
                            "license": "(check license)",
                            "license_url": "",
                            "author": "",
                            "source": "duckduckgo",
                        }
                        break
                    if picked:
                        break
                if prov == "wikimedia":
                    picked = _pick_wikimedia_with_fallbacks(
                        session,
                        queries=[q for q in queries_all if q],
                        license_mode=args.license_mode,
                        limit=25,
                    )
                    if picked:
                        break
            if not picked:
                # Leave an explicit marker so it can be fixed manually.
                html2 = html2.replace(
                    f"{{{{IMG:{sec_id}}}}}",
                    f"[[IMAGE NEEDED: {sec_title}]]",
                )
                continue

            dl_path_str = picked.get("downloaded_path")
            if isinstance(dl_path_str, str) and dl_path_str:
                dl_path = Path(dl_path_str)
            else:
                dl_url = picked["download_url"]
                dl_key = _sha256_bytes(dl_url.encode("utf-8"))
                dl_path = cache_root / "web" / f"{dl_key}.bin"
                if not dl_path.exists():
                    _download_to_path(session, dl_url, dl_path)

            processed = cache_root / "uploads" / f"{sec_id}.jpg"
            processed = _ensure_inline_image_constraints(dl_path, processed)
            img_hash = _sha256_bytes(_read_bytes(processed))
            wechat_url = uploads_cache.get(f"img:{img_hash}")
            if not isinstance(wechat_url, str) or not wechat_url:
                wechat_url = _with_token_retry(lambda tok: upload_inarticle_image_url(session, tok, processed))
                uploads_cache[f"img:{img_hash}"] = wechat_url
                _save_json(uploads_cache_path, uploads_cache)

            src = picked.get("file_page_url") or ""
            cap = ""

            html2 = html2.replace(
                f"{{{{IMG:{sec_id}}}}}",
                f'<p><img src="{wechat_url}" alt="{_sanitize_single_line(sec_title)}" /></p>',
            )

            web_cache[cache_key] = {"wechat_url": wechat_url, "caption": cap, **picked}
            _save_json(web_cache_path, web_cache)

        html = html2

        if "[[IMAGE NEEDED:" in html:
            # User requirement: one image per H2. Fail fast rather than creating a half-illustrated draft.
            raise RuntimeError("Auto web images failed for at least one H2 section (see [[IMAGE NEEDED: ...]] markers)")

    # NOTE: user requested removing the redundant end-of-article license block.
    # Keep source attribution in image captions only.

    # Build article payload for draft/add.
    # Avoid HTML entities that sometimes show up as literal text in WeChat.
    html = html.replace("&lt;", "＜").replace("&gt;", "＞")

    payload = {
        "article_type": "news",
        "title": _truncate_utf8_bytes(article.get("title", ""), TITLE_MAX_BYTES),
        "author": _truncate_utf8_bytes(article.get("author", ""), AUTHOR_MAX_BYTES),
        "digest": _truncate_utf8_bytes(article.get("digest", ""), DIGEST_MAX_BYTES),
        "content": html,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": int(article.get("need_open_comment", 0) or 0),
        "only_fans_can_comment": int(article.get("only_fans_can_comment", 0) or 0),
    }
    _save_json(out_dir / "last_payload.json", payload)

    draft_media_id = _with_token_retry(lambda tok: create_draft(session, tok, payload))

    if args.draft_get_verify:
        dg = _with_token_retry(lambda tok: draft_get(session, tok, draft_media_id))
        _verify_draft_encoding(dg)

    manifest[content_hash] = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "draft_media_id": draft_media_id,
        "title": payload["title"],
    }
    _save_json(manifest_path, manifest)

    print(f"Draft created: media_id={draft_media_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
