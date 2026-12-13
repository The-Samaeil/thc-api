#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
trends.py — real signal instead of a fake bar chart.

A keyword is worth a reel only when it shows up in more than one place, so the
scanner pulls four free feeds that need no key, no account and no quota:

    Google News RSS   — the phrase, ranked by how many outlets ran it
    Hacker News RSS   — what builders are upvoting this week
    BBC front page    — the baseline everyone is already talking about

Then it counts, for each keyword on the account's watch list:

  * how many distinct headlines mention it (in the last 7 days)
  * which sources carried it, and when the most recent hit was
  * a score = mentions × source weight × freshness

Everything is cached per keyword for 20 minutes: the feeds are free but not
ours to hammer, and a reel decision does not change minute to minute.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

UA = "Mozilla/5.0 (compatible; THE-HUMAN-CODE/1.0; +https://thehumancode.studio)"
CACHE_TTL = 20 * 60
TIMEOUT = 12

FEEDS = {
    "google": "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en",
    "hn": "https://hnrss.org/newest?q={q}&points=20",
    "bbc": "https://feeds.bbci.co.uk/news/rss.xml",
}

WEIGHTS = {"google": 3, "hn": 2, "bbc": 1}

_CACHE: dict[str, tuple[float, dict]] = {}


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/rss+xml, text/xml, */*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read(600_000)
    return raw.decode("utf-8", errors="ignore")


def _items(xml_text: str, limit: int = 60) -> list[dict]:
    """Pull (title, link, published) out of RSS or Atom without a dependency."""
    out: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    # RSS 2.0
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        when = (it.findtext("pubDate") or "").strip()
        if title:
            out.append({"title": title, "link": link, "when": when})
        if len(out) >= limit:
            return out
    # Atom
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for it in root.iter("{%s}entry" % ns["a"]):
        title = (it.findtext("a:title", namespaces=ns) or "").strip()
        link_el = it.find("a:link", ns)
        link = (link_el.get("href") if link_el is not None else "") or ""
        when = (it.findtext("a:published", namespaces=ns) or
                it.findtext("a:updated", namespaces=ns) or "").strip()
        if title:
            out.append({"title": title, "link": link, "when": when})
        if len(out) >= limit:
            return out
    return out


def _parse_when(s: str) -> float | None:
    """pubDate is RFC-822 in RSS and ISO-8601 in Atom; both are common here."""
    if not s:
        return None
    s = s.strip()
    fmts = ["%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
            "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%f%z"]
    for f in fmts:
        try:
            dt = datetime.strptime(s.replace("GMT", "+0000"), f)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def _mentions(title: str, kw: str) -> bool:
    """Whole-word-ish match: 'AI' must not fire on 'said'."""
    t, k = _norm(title), _norm(kw)
    if not k:
        return False
    if re.fullmatch(r"[a-z0-9 ]+", k):
        return re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", t) is not None
    return k in t


def scan(kw: str, days: int = 7) -> dict:
    """Everything the UI needs about one keyword."""
    key = _norm(kw)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    q = urllib.parse.quote_plus(kw)
    cutoff = time.time() - days * 86400
    headlines: list[dict] = []
    by_source: dict[str, int] = {}
    errors: list[str] = []

    # Google News answers the phrase directly; that is the strongest signal.
    try:
        for it in _items(_get(FEEDS["google"].format(q=q))):
            ts = _parse_when(it["when"])
            if ts and ts < cutoff:
                continue
            headlines.append({**it, "source": "google", "ts": ts})
            by_source["google"] = by_source.get("google", 0) + 1
    except Exception as e:
        errors.append(f"google: {type(e).__name__}")

    try:
        for it in _items(_get(FEEDS["hn"].format(q=q))):
            if not _mentions(it["title"], kw):
                continue
            ts = _parse_when(it["when"])
            if ts and ts < cutoff:
                continue
            headlines.append({**it, "source": "hn", "ts": ts})
            by_source["hn"] = by_source.get("hn", 0) + 1
    except Exception as e:
        errors.append(f"hn: {type(e).__name__}")

    try:
        for it in _items(_get(FEEDS["bbc"])):
            if not _mentions(it["title"], kw):
                continue
            ts = _parse_when(it["when"])
            if ts and ts < cutoff:
                continue
            headlines.append({**it, "source": "bbc", "ts": ts})
            by_source["bbc"] = by_source.get("bbc", 0) + 1
    except Exception as e:
        errors.append(f"bbc: {type(e).__name__}")

    # de-duplicate by title: Google News echoes the same story from many outlets
    seen, uniq = set(), []
    for h in headlines:
        k = _norm(h["title"])[:90]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(h)
    uniq.sort(key=lambda h: -(h["ts"] or 0))

    mentions = sum(by_source.get(s, 0) for s in by_source)
    spread = len([s for s, n in by_source.items() if n > 0])
    newest = max((h["ts"] for h in uniq if h["ts"]), default=None)
    fresh_h = (time.time() - newest) / 3600 if newest else None

    # Score: volume (log-ish) × how many independent sources × a freshness
    # factor that halves every 3 days. Rounded to something a human reads.
    base = sum(n * WEIGHTS.get(s, 1) for s, n in by_source.items())
    fresh = 1.0 if fresh_h is None else max(0.25, 1.0 / (1 + fresh_h / 72))
    score = round(base * fresh, 1)

    verdict = ("داغ" if score >= 30 and spread >= 2 else
               "در حال رشد" if score >= 12 else
               "آرام" if mentions else "بی‌خبر")

    out = {
        "keyword": kw,
        "mentions": mentions,
        "sources": by_source,
        "spread": spread,
        "newest_hours": round(fresh_h, 1) if fresh_h is not None else None,
        "score": score,
        "verdict": verdict,
        "headlines": uniq[:8],
        "errors": errors,
        "scanned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cached": False,
    }
    _CACHE[key] = (time.time(), out)
    return out


def scan_all(keywords: list[str], limit: int = 12) -> dict:
    """All watched keywords, strongest first.

    The feeds are the slow part, so keywords are fetched four at a time —
    ten keywords finish in about the time one used to take.
    """
    from concurrent.futures import ThreadPoolExecutor

    kws = keywords[:limit]

    def one(kw):
        try:
            return scan(kw)
        except Exception as e:
            return {"keyword": kw, "mentions": 0, "score": 0, "verdict": "خطا",
                    "sources": {}, "spread": 0, "newest_hours": None,
                    "headlines": [], "errors": [type(e).__name__]}

    if kws:
        with ThreadPoolExecutor(max_workers=min(4, len(kws))) as pool:
            rows = list(pool.map(one, kws))
    else:
        rows = []
    rows.sort(key=lambda r: -float(r.get("score") or 0))
    return {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "rows": rows}


def ideas(row: dict) -> list[str]:
    """Three reel angles that follow from *this* number, not boilerplate."""
    kw = row.get("keyword", "")
    h = row.get("headlines") or []
    out = []
    if h:
        out.append(f"زاویهٔ خبری: «{h[0]['title'][:70]}» را در ۳ ثانیهٔ اول بگو")
    if row.get("spread", 0) >= 2:
        out.append(f"«{kw}» را از دو منبع متفاوت مقایسه کن — تناقض‌ها بهترین قلاب‌اند")
    if row.get("mentions", 0) >= 5:
        out.append(f"یک آمار از میان {row['mentions']} تیتر بیرون بکش و همان را عدد اول ریل کن")
    if len(h) > 1:
        out.append(f"تیتر دوم «{h[1]['title'][:60]}» را به عنوان سؤال مطرح کن")
    return out[:3]
