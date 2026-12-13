#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
security.py — the pieces that turn a demo into something you can put on the
internet.

Nothing here is clever. It is the boring list that every public service has and
that a prototype never has:

  * body size limit       — someone sending a 2GB body must not eat the RAM
  * rate limiting         — a loop calling /api/collections must not bill you
  * security headers      — CSP, frame denial, HSTS, no-sniff
  * a health endpoint     — so an uptime monitor can tell "down" from "slow"
  * structured logging    — one JSON line per request, with an id
  * constant-time compare — for any secret comparison

No dependencies.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque

# ------------------------------------------------------------------ limits ---
MAX_BODY = int(os.environ.get("THC_MAX_BODY", 1_000_000))       # 1 MB
MAX_TITLE = 300
MAX_BODY_TEXT = 100_000          # item prose
MAX_TRANSCRIPT = 40_000          # a meeting's spoken text, capped
MAX_TAGS = 20
MAX_TAG_LEN = 40
MAX_ITEMS_PER_USER = int(os.environ.get("THC_MAX_ITEMS", 2000))


class BodyTooLarge(Exception):
    pass


# ------------------------------------------------------------- rate limit ---
class RateLimiter:
    """Sliding-window, in-memory, per (bucket, key).

    In-memory means it resets when the process restarts and does not work
    across several instances. For one small instance behind Render free tier
    that is exactly right; the day you run two, move it to Postgres or Redis.

    A *bucket* is a policy name ("login", "write", "read"). Each has its own
    ceiling so a login flood cannot exhaust the read budget.
    """

    POLICIES = {
        # bucket       requests  window (s)   scope
        "login":      (5,        300,         "ip"),     # 5 per 5 min per IP
        "signup":     (3,        3600,        "ip"),     # 3 per hour per IP
        "refresh":    (30,       300,         "ip"),
        # Code requests burn the project's shared email quota (2/hr on the free
        # plan), and code guesses are the one thing worth brute-forcing.
        "request_code": (3,      3600,        "ip"),
        "verify_code":  (10,     900,         "ip"),
        "write":      (120,      60,          "user"),   # 2/s average
        "read":       (600,      60,          "user"),
        "search":     (60,       60,          "user"),
        # Video work is heavy on disk and CPU: a handful of uploads an hour and
        # one render at a time per account is plenty for a personal studio.
        "upload":     (12,       3600,        "user"),
        "render":     (10,       3600,        "user"),
    }

    # Dev/test knob: multiplies every ceiling so repeated local runs and the
    # test suite do not lock themselves out. Leave at 1 in production — the
    # default is 1, and nothing in render.yaml sets it.
    MULT = max(1, int(os.environ.get("THC_RATE_MULT", 1)))

    def __init__(self):
        self._hits: dict[tuple[str, str], deque] = defaultdict(deque)
        self._lock = threading.Lock()
        self._last_sweep = time.time()

    def check(self, bucket: str, key: str) -> tuple[bool, int, int]:
        """Returns (allowed, remaining, retry_after_seconds)."""
        limit, window, _ = self.POLICIES[bucket]
        limit *= self.MULT
        now = time.time()
        with self._lock:
            q = self._hits[(bucket, key)]
            cutoff = now - window
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= limit:
                retry = int(q[0] + window - now) + 1
                return False, 0, max(retry, 1)
            q.append(now)
            self._sweep(now)
            return True, limit - len(q), 0

    def _sweep(self, now: float) -> None:
        """Drop empty deques occasionally so memory does not grow forever."""
        if now - self._last_sweep < 300:
            return
        self._last_sweep = now
        dead = [k for k, q in self._hits.items() if not q or q[-1] < now - 7200]
        for k in dead:
            self._hits.pop(k, None)


LIMITER = RateLimiter()


# ----------------------------------------------------------------- headers ---
def security_headers(dev: bool = False) -> dict[str, str]:
    """Headers every response carries.

    CSP is the important one: it means an injected <script> cannot run even if
    one ever slips through. The inline script/style allowances are needed
    because the UI is one file — tightening that means moving CSS and JS out,
    which is a later refactor.
    """
    csp = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "connect-src 'self' https://*.supabase.co; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    h = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
        "Content-Security-Policy": csp,
        "Cross-Origin-Opener-Policy": "same-origin",
    }
    if not dev:
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return h


def client_ip(handler) -> str:
    """Real client IP behind a proxy.

    Render/Railway/Vercel all terminate TLS and forward X-Forwarded-For. We take
    the first hop. Trust this only because the app is deployed behind a managed
    proxy — on a bare VPS with a public port, an attacker could spoof it, and
    the fix there is to bind to localhost and let nginx set the header.
    """
    xff = handler.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()[:64]
    return handler.client_address[0][:64]


# ----------------------------------------------------------------- logging ---
_log_lock = threading.Lock()
LOG_PATH = os.environ.get("THC_LOG")          # empty → stdout only


def log(level: str, event: str, **fields) -> None:
    """One JSON object per line. Grep-able, and parseable by any host."""
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "level": level, "event": event}
    rec.update({k: v for k, v in fields.items() if v is not None})
    line = json.dumps(rec, ensure_ascii=False)
    with _log_lock:
        print(line, flush=True)
        if LOG_PATH:
            try:
                with open(LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass


def new_request_id() -> str:
    return uuid.uuid4().hex[:12]


# ------------------------------------------------------------ validation ---
def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# --- CRM constants -----------------------------------------------------------
# Kept here, next to the validation that uses them, so the API and the board
# can never disagree about what a stage is called.
DEAL_STAGES = ("lead", "contact", "meeting", "proposal", "won", "lost")

# --- databases --------------------------------------------------------------
# The only types allowed in a column. Anything else is a typo in the client and
# is coerced to text rather than rejected — a bad type must not lose the row.
FIELD_TYPES = ("text", "number", "date", "select", "checkbox", "url", "email")
MAX_FIELDS = 30
MAX_ROWS = 2000
MAX_CELL = 2000
MAX_OPTIONS = 50
MAX_FILE_REF_SIZE = 1024 * 1024 * 1024   # 1 GB, a size field, not a read
MAX_DEAL_VALUE = 100_000_000_000
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+\.[A-Za-z]{2,24}$")


def _clean_field(f, seen: set) -> dict | None:
    """One column definition. Returns None for an entry that cannot be salvaged.

    Accepts a bare name too: the first version of this feature stored
    `fields: ["نام", "شرکت"]`, and those rows are still in the database.
    """
    if isinstance(f, str):
        f = {"name": f}
    if not isinstance(f, dict):
        return None
    fid = str(f.get("id") or "").strip()[:40]
    name = str(f.get("name") or "").strip()[:60]
    if not name:
        return None
    if not fid or fid in seen:
        # a duplicate id would make two columns share one cell — generate one
        import uuid as _u
        fid = "f" + _u.uuid4().hex[:8]
        while fid in seen:
            fid = "f" + _u.uuid4().hex[:8]
    seen.add(fid)
    ftype = str(f.get("type") or "text")
    if ftype not in FIELD_TYPES:
        ftype = "text"
    out = {"id": fid, "name": name, "type": ftype}
    if ftype == "select":
        opts = f.get("options")
        if isinstance(opts, list):
            out["options"] = [str(o).strip()[:60] for o in opts
                              if isinstance(o, (str, int, float))
                              and str(o).strip()][:MAX_OPTIONS]
        else:
            out["options"] = []
    return out


def clean_database_fields(item: dict) -> tuple[dict, str | None]:
    """Validate a database's shape.

    A database is the one collection whose contents the client edits wholesale,
    so it is also the one where a malformed payload can destroy months of rows.
    Everything here is a boundary: if it survives, the UI can trust it.

    Two rules earn their place:

      · **Cells are keyed by field id, not by position.** Deleting a column
        used to shift every index and silently move data into the wrong
        column. With keys, removing a field cannot touch another one's data.
      · **A row cannot have more cells than the schema has fields**, and a
        value is always a short string. Numbers stay strings here on purpose:
        a spreadsheet cell you cannot type into is not a spreadsheet.
    """
    fields = item.get("fields")
    rows = item.get("rows")

    if fields is not None:
        if not isinstance(fields, list):
            return {}, "fields must be a list"
        if len(fields) > MAX_FIELDS:
            return {}, f"too many fields (max {MAX_FIELDS})"
        seen: set = set()
        cleaned = [f for f in (_clean_field(x, seen) for x in fields) if f]
        item["fields"] = cleaned
        ids = [f["id"] for f in cleaned]
    else:
        ids = None

    if rows is not None:
        if not isinstance(rows, list):
            return {}, "rows must be a list"
        if len(rows) > MAX_ROWS:
            return {}, f"too many rows (max {MAX_ROWS})"
        allowed = set(ids) if ids is not None else None
        out_rows = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or "").strip()[:40] or ("r" + _hex8())
            cells = r.get("cells")
            clean: dict = {}
            if isinstance(cells, dict):
                for k, v in cells.items():
                    k = str(k)[:40]
                    if allowed is not None and k not in allowed:
                        continue        # a cell for a column that no longer exists
                    clean[k] = str(v if v is not None else "")[:MAX_CELL]
            elif isinstance(cells, list):
                # legacy positional shape: map index -> field id
                if ids:
                    for i, v in enumerate(cells[:len(ids)]):
                        clean[ids[i]] = str(v if v is not None else "")[:MAX_CELL]
            out_rows.append({"id": rid, "cells": clean})
        item["rows"] = out_rows

    return item, None


def _hex8() -> str:
    import uuid as _u
    return _u.uuid4().hex[:8]


def clean_item(item: dict, partial: bool = False) -> tuple[dict, str | None]:
    """Validate and clamp a workspace item before it reaches Postgres.

    Returns (cleaned, error). The database also has limits; this is so a bad
    request fails with a clear 400 instead of a 500 from PostgREST.

    `partial` is a PATCH: the body names only the fields it means to change.
    A field that is absent must stay absent, or the merge in collection_patch
    would overwrite it with the empty default.
    """
    if not isinstance(item, dict):
        return {}, "body must be an object"

    title = item.get("title")
    if title is not None and not isinstance(title, str):
        return {}, "title must be a string"
    title = (title or "").strip()
    if len(title) > MAX_TITLE:
        title = title[:MAX_TITLE]

    body = item.get("body")
    if body is not None and not isinstance(body, str):
        return {}, "body must be a string"
    if body and len(body) > MAX_BODY_TEXT:
        return {}, f"body too long (max {MAX_BODY_TEXT})"

    tags = item.get("tags") or []
    if not isinstance(tags, list):
        return {}, "tags must be a list"
    tags = [t.strip()[:MAX_TAG_LEN] for t in tags
            if isinstance(t, str) and t.strip()][:MAX_TAGS]

    out = dict(item)
    # A PATCH carries only the fields it means to change; a POST carries a new
    # record and may legitimately have none. Either way, never write a default
    # over a field the caller did not mention — that is how a one-field update
    # used to blank a title.
    if not partial or "title" in item:
        out["title"] = title
    if body is not None:
        out["body"] = body
    if not partial or "tags" in item:
        out["tags"] = tags

    # A meeting's transcript is the one free-form blob we accept past the body
    # limit. It is still capped, and still plain text — Postgres stores it in
    # the item's jsonb, so nothing here can be interpreted as SQL.
    tr = out.get("transcript")
    if tr is not None:
        if not isinstance(tr, str):
            return {}, "transcript must be a string"
        out["transcript"] = tr[:MAX_TRANSCRIPT]

    # decisions / actions (list of strings) are clamped like tags
    for key in ("decisions", "actions"):
        v = out.get(key)
        if v is None:
            continue
        if not isinstance(v, list):
            return {}, f"{key} must be a list"
        out[key] = [x.strip()[:200] for x in v if isinstance(x, str) and x.strip()][:30]

    # a meeting's minutes: a small non-negative number, or dropped
    if "minutes" in out:
        try:
            out["minutes"] = max(0, min(24 * 60, int(out["minutes"] or 0)))
        except (TypeError, ValueError):
            out.pop("minutes", None)

    # --- attachments ---
    # A record keeps a *reference* to a stored file, not the bytes: an id, a
    # display name, a size and the signed URL it was handed. Capped because a
    # PATCH body is not the place for a thousand of them.
    if "attachments" in out:
        v = out.get("attachments")
        if v is None:
            out.pop("attachments", None)
        elif not isinstance(v, list):
            return {}, "attachments must be a list"
        else:
            clean = []
            for a in v[:50]:
                if not isinstance(a, dict):
                    continue
                aid = str(a.get("id") or "").strip()[:40]
                if not aid:
                    continue
                clean.append({
                    "id": aid,
                    "name": str(a.get("name") or "file")[:180],
                    "size": max(0, min(MAX_FILE_REF_SIZE, int(a.get("size") or 0))),
                    # the URL is regenerated on read; storing it is a cache hint
                    "url": str(a.get("url") or "")[:400],
                })
            out["attachments"] = clean

    # --- databases ---
    # Only runs for a payload that carries the shape, so notes and deals are
    # untouched by the database rules.
    if "fields" in out or "rows" in out:
        out, err = clean_database_fields(out)
        if err:
            return {}, err

    # --- CRM ---
    # A deal's stage is one of a fixed set. Anything else would make the board
    # render a column that does not exist, so it is normalized, not trusted.
    if "stage" in out:
        stage = out.get("stage")
        out["stage"] = stage if stage in DEAL_STAGES else "lead"

    # money: an integer number of cents-ish units, never negative, never 1e18
    if "value" in out:
        try:
            v = float(out["value"] or 0)
            out["value"] = max(0, min(MAX_DEAL_VALUE, int(v)))
        except (TypeError, ValueError):
            out["value"] = 0

    # ISO dates only, and always short. A Chinese date string would silently
    # break the "days until" arithmetic in the UI. `due` is shared by deals
    # and tasks; `next` is a person's follow-up.
    for key in ("due", "next"):
        if key in out:
            d = str(out.get(key) or "").strip()
            out[key] = d if ISO_DATE_RE.match(d) else ""

    # a person's email is optional, but if present it has to be a real address
    if "email" in out:
        e = str(out.get("email") or "").strip()[:254]
        out["email"] = e if EMAIL_RE.match(e) else ""

    # company / role / note are short labels, not blobs
    for key, limit in (("company", 120), ("role", 120), ("note", 2000)):
        if key in out:
            if not isinstance(out[key], str):
                out.pop(key, None)
            else:
                out[key] = out[key].strip()[:limit]

    return out, None
