#!/usr/bin/env python3
"""
THE HUMAN CODE — Workspace server (Supabase edition)
====================================================
Backend for the workspace UI. Talks to Supabase over REST with the signed-in
user's JWT, so Row-Level Security — not application code — decides who sees
what.

    python3 server.py            # http://0.0.0.0:8080

Config comes from supabase.json (written by setup_supabase.py) or from the
SUPABASE_URL / SUPABASE_ANON_KEY environment variables.

Two modes, chosen automatically:
  * cloud   — credentials present; every request needs a bearer token.
  * local   — no credentials; falls back to workspace.json so the UI still runs.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import security as sec
import mailer
import reminders as rem
import files as fstore

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
LOCAL_DATA = ROOT / "workspace.json"
CONF = ROOT / "supabase.json"
LOCK = threading.Lock()

# kind -> table. Notes/docs/tasks/… all live in ws_items; databases and trends
# need their own shape and are stored in ws_settings / data jsonb.
KINDS = {"notes": "note", "docs": "doc", "tasks": "task",
         "databases": "database", "people": "person", "deals": "deal",
         "meetings": "meeting", "media": "media", "skills": "skill"}
# The DB stores the singular in ws_items.kind; the API and the frontend
# address collections by their plural name. KINDS already maps plural->singular,
# so its inverse is simply the swapped view:
KINDS_BY_SINGULAR = {v: k for k, v in KINDS.items()}     # 'task' -> 'tasks'


def load_conf() -> dict:
    conf = {}
    if CONF.exists():
        try:
            conf = json.loads(CONF.read_text(encoding="utf-8"))
        except Exception:
            conf = {}
    url = os.environ.get("SUPABASE_URL") or conf.get("url", "")
    key = os.environ.get("SUPABASE_ANON_KEY") or conf.get("anon_key", "")
    # THC_LOCAL=1 forces the disk-backed mode even when credentials are present.
    # The unit tests need it: they exercise the local attachment store, and
    # without this a developer with a supabase.json gets a storage call they
    # have no token for — a failure that says nothing about their change.
    forced_local = os.environ.get("THC_LOCAL") == "1"
    return {"url": url.rstrip("/"), "anon_key": key,
            "enabled": bool(url and key) and not forced_local}


CONFIG = load_conf()
try:
    import trends as tr
except Exception:
    tr = None
try:
    import video as vid
except Exception as _e:                      # ffmpeg missing must not stop boot
    vid = None
    print("video engine unavailable:", _e)
# The connector-style functions (begin/end code login, reset, delete) are not
# callable with the public anon key on purpose. The server holds the secret.
SERVICE_KEY = os.environ.get("THC_SERVICE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY", "")
CONFIG["service_key"] = SERVICE_KEY

DEV = os.environ.get("THC_DEV") == "1"          # relaxes HSTS locally
VERSION = "2.2"
STARTED = datetime.now(timezone.utc)
# Public origins allowed to call the API from a browser. The app is same-origin,
# so an empty list is normal; set THC_ORIGINS="https://a.com,https://b.com"
# when the UI is served from a different host than the API.
ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in
                   os.environ.get("THC_ORIGINS", "").split(",") if o.strip()}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------ supabase io ---
class SBError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def sb(path: str, method: str = "GET", body=None, token: str = "",
       prefer: str | None = None, timeout: int = 25, key: str = ""):
    """Call the Supabase REST/Auth API. `token` is the *user's* access token,
    which is what makes RLS apply."""
    if not CONFIG["enabled"]:
        raise SBError(503, "supabase not configured")
    url = CONFIG["url"] + path
    data = json.dumps(body).encode() if body is not None else None
    use_key = key or CONFIG["anon_key"]
    h = {"apikey": use_key, "Content-Type": "application/json",
         "User-Agent": "the-human-code/1.0"}
    h["Authorization"] = f"Bearer {token or use_key}"
    if prefer:
        h["Prefer"] = prefer
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="ignore")
        try:
            msg = json.loads(msg).get("message") or json.loads(msg).get("error_description") or msg
        except Exception:
            pass
        raise SBError(e.code, str(msg)[:300])
    except Exception as e:
        raise SBError(502, f"network: {e}")


def sbrpc(name: str, body: dict, token: str = "") -> dict:
    """Privileged RPC: service_role key when we have one, else the anon key
    (local dev without a secret). The SQL side checks the gate either way."""
    return sb("/rest/v1/rpc/" + name, "POST", body,
              token=token or SERVICE_KEY,
              key=SERVICE_KEY or CONFIG["anon_key"])


# --------------------------------------------------------------- local io ---
def local_load() -> dict:
    if LOCAL_DATA.exists():
        try:
            return json.loads(LOCAL_DATA.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"notes": [], "docs": [], "tasks": [], "databases": [],
            "people": [], "deals": [], "meetings": [], "trends": {"keywords": []}}


def local_save(db: dict) -> None:
    tmp = LOCAL_DATA.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LOCAL_DATA)


# ------------------------------------------------------- normalise records ---
def row_to_item(row: dict) -> dict:
    """DB row -> the shape the frontend already understands."""
    kind = KINDS_BY_SINGULAR.get(row["kind"], row["kind"])
    item = {
        "id": row["id"],
        "title": row.get("title", ""),
        "body": row.get("body", ""),
        "status": row.get("status", "todo"),
        "priority": row.get("priority", "low"),
        "tags": row.get("tags") or [],
        "pinned": bool(row.get("pinned")),
        "created": row.get("created_at", ""),
        "updated": row.get("updated_at", ""),
        "kind": kind,
    }
    data = row.get("data") or {}
    # collection-specific extras (fields/rows for a database, actions for a
    # meeting, role/note for a person, …) ride along in `data`
    item.update({k: v for k, v in data.items() if k not in item})
    item["kind"] = kind          # authoritative — re-assert after the merge
    return item


def item_to_row(kind_key: str, item: dict) -> dict:
    row = {
        "kind": KINDS[kind_key],
        "title": str(item.get("title") or "")[:500],
        "body": item.get("body") or "",
        "status": item.get("status") or "todo",
        "priority": item.get("priority") or "low",
        "tags": [t for t in (item.get("tags") or []) if isinstance(t, str)][:20],
        "pinned": bool(item.get("pinned")),
    }
    reserved = {"id", "kind", "title", "body", "status", "priority",
                "tags", "pinned", "created", "updated", "created_at", "updated_at", "owner"}
    extra = {k: v for k, v in item.items() if k not in reserved}
    row["data"] = extra
    return row


# ------------------------------------------------------------------- API ---
COLLECTIONS = set(KINDS)


def collection_list(kind_key: str, token: str) -> list[dict]:
    if CONFIG["enabled"]:
        rows = sb(f"/rest/v1/ws_items?kind=eq.{KINDS[kind_key]}&select=*&order=updated_at.desc",
                  token=token)
        items = _expire_soft_deletes([row_to_item(r) for r in rows], token)
        return [i for i in items if not _is_deleted(i)]
    return [i for i in _expire_soft_deletes(local_load().get(kind_key, []), token)
            if not _is_deleted(i)]


def collection_add(kind_key: str, item: dict, token: str) -> dict:
    item, err = sec.clean_item(item)
    if err:
        raise SBError(400, err)
    if CONFIG["enabled"]:
        # quota: without it, one account fills the free tier and everyone stops
        existing = sb(f"/rest/v1/ws_items?kind=eq.{KINDS[kind_key]}&select=id",
                      token=token)
        if len(existing) >= sec.MAX_ITEMS_PER_USER:
            raise SBError(403, f"quota reached ({sec.MAX_ITEMS_PER_USER} per collection)")
        rows = sb("/rest/v1/ws_items", "POST", item_to_row(kind_key, item), token=token,
                  prefer="return=representation")
        return row_to_item(rows[0])
    db = local_load()
    it = dict(item)
    it.setdefault("id", uuid.uuid4().hex[:12])
    it.setdefault("created", now())
    it["updated"] = now()
    db[kind_key].append(it)
    local_save(db)
    return it


def collection_patch(kind_key: str, item_id: str, patch: dict, token: str) -> dict:
    patch, err = sec.clean_item(patch, partial=True)
    if err:
        raise SBError(400, err)
    if CONFIG["enabled"]:
        # merge into existing row so partial updates don't wipe `data`
        rows = sb(f"/rest/v1/ws_items?id=eq.{item_id}&select=*", token=token)
        if not rows:
            raise SBError(404, "not found")
        merged = row_to_item(rows[0])
        merged.update(patch)
        body = item_to_row(kind_key, merged)
        out = sb(f"/rest/v1/ws_items?id=eq.{item_id}", "PATCH", body, token=token,
                 prefer="return=representation")
        return row_to_item(out[0])
    db = local_load()
    for it in db[kind_key]:
        if it.get("id") == item_id:
            it.update(patch)
            it["updated"] = now()
            local_save(db)
            return it
    raise SBError(404, "not found")


def database_cell_patch(item_id: str, row_id: str, field_id: str,
                        value, token: str) -> dict:
    """Change exactly one cell.

    The old client sent the whole `rows` array on every keystroke, which means
    two open tabs silently overwrite each other: tab A saves its copy of row 3
    and it wins, whatever tab B typed a second earlier. Touching one cell by
    (row, field) makes concurrent edits land on different keys instead of
    racing over one blob.

    Everything else about the database is still validated by clean_item — this
    only narrows what gets written.
    """
    value = str(value if value is not None else "")[:sec.MAX_CELL]
    rows_now = collection_list("databases", token)
    db = next((d for d in rows_now if d.get("id") == item_id), None)
    if db is None:
        raise SBError(404, "database not found")

    fields = db.get("fields") or []
    ids = {f.get("id") for f in fields} | {str(f) for f in fields if isinstance(f, str)}
    if field_id not in ids:
        raise SBError(400, "unknown field")

    rows = db.get("rows") or []
    row = next((r for r in rows if r.get("id") == row_id), None)
    if row is None:
        raise SBError(404, "row not found")

    cells = row.get("cells") or {}
    if isinstance(cells, list):
        # legacy positional row: convert on write so the next read is keyed
        cells = {f["id"]: str(cells[i]) for i, f in enumerate(fields)
                 if isinstance(f, dict) and i < len(cells)}
    cells[field_id] = value
    row["cells"] = cells

    collection_patch("databases", item_id, {"rows": rows}, token)
    # return what the client needs to stay in sync without a second GET
    return {"ok": True, "row": row, "rows": rows}


def database_row_add(item_id: str, token: str) -> dict:
    """Append one empty row, keyed against the current schema.

    Read-modify-write on the server rather than the client: the client does not
    know whether a column was added in another tab five seconds ago.
    """
    rows_now = collection_list("databases", token)
    db = next((d for d in rows_now if d.get("id") == item_id), None)
    if db is None:
        raise SBError(404, "database not found")
    fields = db.get("fields") or []
    if len(fields) > sec.MAX_FIELDS:
        raise SBError(400, "too many fields")
    rows = db.get("rows") or []
    if len(rows) >= sec.MAX_ROWS:
        raise SBError(400, f"row limit reached ({sec.MAX_ROWS})")
    import secrets
    row = {"id": "r" + secrets.token_hex(6),
           "cells": {f["id"]: "" for f in fields if isinstance(f, dict)}}
    rows.append(row)
    collection_patch("databases", item_id, {"rows": rows}, token)
    return {"ok": True, "row": row, "rows": rows}


def _release_attachments(uid: str, item: dict, token: str = "") -> int:
    """When a record dies, the files it alone pointed at die with it.

    Leaving them would be the quiet kind of leak: the bytes sit in storage,
    count against the 500 MB quota, and nothing in the UI can ever find them
    again. A file still referenced by another record is kept.

    In cloud mode this needs the caller's token: the row-level policy is what
    proves the row is theirs to delete.
    """
    if not uid:
        return 0
    cloud = fstore.is_cloud()
    n = 0
    for a in (item.get("attachments") or []):
        aid = str(a.get("id") or "")
        if not aid:
            continue
        row = (FILES_INDEX.remove_c(uid, aid, token) if cloud
               else FILES_INDEX.remove(uid, aid))
        if not row:
            continue
        left = (FILES_INDEX.count_hash_c(uid, row.get("hash", ""), token) if cloud
                else FILES_INDEX.count_hash(uid, row.get("hash", "")))
        if left == 0:
            try:
                fstore.delete(uid, row["hash"], token=token)
            except Exception:
                pass          # a missing file is already the goal
            n += 1
    return n


def _uid_of(token: str) -> str:
    """The caller's user id, for the rare path that has to touch the file store
    itself rather than a row in Postgres. In local mode there is no Postgres to
    ask, so this returns "" and the attachments are left alone — better a kept
    file than a deleted one under the wrong account."""
    try:
        me = sb("/auth/v1/user", token=token) if CONFIG["enabled"] else {}
        return (me or {}).get("id") or ""
    except Exception:
        return ""


SOFT_DELETE_MS = 8000   # how long the undo offer stands


def _is_deleted(item: dict) -> bool:
    return bool((item or {}).get("deleted_at"))


def _expire_soft_deletes(rows: list, token: str = "") -> list:
    """Rows marked deleted and untouched for longer than the undo window are
    really gone. Pruning on read keeps the promise without a cron job.

    This is also the moment a record's attachments stop being reachable: the
    undo offer has lapsed, so the record's files become orphans. Collecting
    them here — rather than at the delete call — is what makes the undo honest.
    Before this, `_release_attachments` was unreachable code and every deleted
    record left its files behind against the quota, findable by nothing.
    """
    now_ms = int(time.time() * 1000)
    keep = []
    expired = []
    for r in rows:
        if _is_deleted(r) and now_ms - int(r.get("deleted_at_ms") or 0) > SOFT_DELETE_MS:
            expired.append(r)             # past the window: it never existed
            continue
        keep.append(r)
    if expired and token:
        uid = _uid_of(token)
        for r in expired:
            try:
                _release_attachments(uid, r, token)
            except Exception:
                pass                      # a failed cleanup must not 500 a read
    return keep


def collection_delete(kind_key: str, item_id: str, token: str) -> dict:
    """Mark, do not remove. The caller gets a token it can hand back within
    SOFT_DELETE_MS to restore the record exactly as it was."""
    stamp = now()
    if CONFIG["enabled"]:
        rows = sb(f"/rest/v1/ws_items?id=eq.{item_id}&select=*", token=token)
        if not rows:
            return {"deleted": 0}
        gone = row_to_item(rows[0])
        data = dict(rows[0].get("data") or {})
        data["deleted_at"] = stamp
        data["deleted_at_ms"] = int(time.time() * 1000)
        sb(f"/rest/v1/ws_items?id=eq.{item_id}", "PATCH",
           body={"data": data}, token=token)
        return {"deleted": 1, "soft": True, "undo_at": stamp,
                "window_ms": SOFT_DELETE_MS, "item": gone}
    db = local_load()
    hit = next((i for i in db[kind_key] if i.get("id") == item_id), None)
    if not hit:
        return {"deleted": 0}
    hit["deleted_at"] = stamp
    hit["deleted_at_ms"] = int(time.time() * 1000)
    local_save(db)
    return {"deleted": 1, "soft": True, "undo_at": stamp,
            "window_ms": SOFT_DELETE_MS, "item": hit}


def _window_open(data: dict) -> bool:
    """Was this record deleted recently enough to take back?"""
    if not data.get("deleted_at_ms"):
        return False
    return int(time.time() * 1000) - int(data["deleted_at_ms"]) <= SOFT_DELETE_MS


def collection_restore(kind_key: str, item_id: str, token: str) -> dict:
    """Take the marker off. A record deleted longer ago than the window is
    already gone by the pruner's reckoning, so restoring it would resurrect
    something the reader was told was deleted."""
    if CONFIG["enabled"]:
        rows = sb(f"/rest/v1/ws_items?id=eq.{item_id}&select=*", token=token)
        if not rows:
            return {"restored": 0}
        data = dict(rows[0].get("data") or {})
        if not data.get("deleted_at"):
            return {"restored": 0, "why": "not_deleted"}
        if not _window_open(data):
            # past the offer: finish the deletion the marker was standing in for
            sb(f"/rest/v1/ws_items?id=eq.{item_id}", "DELETE", token=token)
            return {"restored": 0, "why": "window_closed"}
        data.pop("deleted_at", None)
        data.pop("deleted_at_ms", None)
        sb(f"/rest/v1/ws_items?id=eq.{item_id}", "PATCH",
           body={"data": data}, token=token)
        return {"restored": 1}
    db = local_load()
    hit = next((i for i in db[kind_key] if i.get("id") == item_id), None)
    if not hit or not hit.get("deleted_at"):
        return {"restored": 0, "why": "not_deleted"}
    if not _window_open(hit):
        db[kind_key] = [i for i in db[kind_key] if i.get("id") != item_id]
        local_save(db)
        return {"restored": 0, "why": "window_closed"}
    hit.pop("deleted_at", None)
    hit.pop("deleted_at_ms", None)
    local_save(db)
    return {"restored": 1}


def all_items(token: str) -> list[dict]:
    """Every item, for the dashboard and search."""
    if CONFIG["enabled"]:
        rows = sb("/rest/v1/ws_items?select=*&order=updated_at.desc", token=token)
        items = _expire_soft_deletes([row_to_item(r) for r in rows], token)
        return [i for i in items if not _is_deleted(i)]
    db = local_load()
    out = []
    for k in COLLECTIONS:
        out.extend(db.get(k, []))
    return [i for i in _expire_soft_deletes(out, token) if not _is_deleted(i)]


def summary(token: str) -> dict:
    items = all_items(token)
    by_kind: dict[str, int] = {}
    for it in items:
        by_kind[it["kind"]] = by_kind.get(it["kind"], 0) + 1
    tasks = [i for i in items if i["kind"] == "tasks"]
    skills = [i for i in items if i["kind"] == "skills"]
    return {
        "mode": "cloud" if CONFIG["enabled"] else "local",
        "counts": by_kind,
        "tasks_open": len([t for t in tasks if t.get("status") != "done"]),
        "tasks_done": len([t for t in tasks if t.get("status") == "done"]),
        "skills_total": len(skills),
        "recent": sorted(
            [i for i in items if i["kind"] in ("notes", "docs")],
            key=lambda x: x.get("updated") or "", reverse=True)[:6],
    }


def search(query: str, token: str) -> list[dict]:
    q = query.lower().strip()
    if not q:
        return []
    hits = []
    for it in all_items(token):
        blob = " ".join([it.get("title", ""), it.get("body", ""),
                         " ".join(it.get("tags") or []), json.dumps(it, ensure_ascii=False)]).lower()
        if q in blob:
            hits.append({"kind": it["kind"], "id": it["id"], "title": it.get("title", ""),
                         "snippet": snippet(it.get("body") or it.get("title") or "", q)})
    return hits[:20]


def snippet(text: str, q: str, span: int = 70) -> str:
    i = text.lower().find(q)
    if i < 0:
        return text[:120]
    return text[max(0, i - span // 2): i + span]


def get_trends(token: str) -> dict:
    if CONFIG["enabled"]:
        rows = sb("/rest/v1/ws_settings?select=trends", token=token)
        return (rows[0].get("trends") if rows else None) or {"keywords": []}
    db = local_load()
    return db.get("trends") or {"keywords": []}


def put_trends(payload: dict, token: str) -> dict:
    if CONFIG["enabled"]:
        # upsert: ws_settings is keyed by owner
        sb("/rest/v1/ws_settings", "POST",
           {"trends": payload}, token=token,
           prefer="resolution=merge-duplicates,return=minimal")
        return payload
    db = local_load()
    db["trends"] = payload
    local_save(db)
    return payload


THEME_MODES = {"dark", "light", "auto"}
THEME_ACCENTS = {"gold", "teal", "blue", "rose", "violet", "green"}


def _clean_theme(raw) -> dict:
    """A theme is three small facts, and only those.

    Anything else the caller sends is dropped rather than stored: this value is
    painted into every page, so the whitelist is the cheap way to keep it from
    ever becoming a place to hide a payload.
    """
    if not isinstance(raw, dict):
        return {}
    out = {}
    mode = str(raw.get("mode") or "").strip().lower()
    if mode in THEME_MODES:
        out["mode"] = mode
    accent = str(raw.get("accent") or "").strip().lower()
    if accent in THEME_ACCENTS:
        out["accent"] = accent
    return out


def get_theme(token: str) -> dict:
    if CONFIG["enabled"]:
        rows = sb("/rest/v1/ws_settings?select=theme", token=token)
        return _clean_theme((rows[0].get("theme") if rows else None) or {})
    db = local_load()
    return _clean_theme(db.get("theme") or {})


def put_theme(payload: dict, token: str) -> dict:
    clean = _clean_theme(payload)
    if not clean:
        raise SBError(400, "theme needs a mode or an accent")
    if CONFIG["enabled"]:
        # merge, not overwrite: the client may only be changing the accent,
        # and a POST with resolution=merge-duplicates replaces the column
        current = get_theme(token)
        current.update(clean)
        sb("/rest/v1/ws_settings", "POST", {"theme": current}, token=token,
           prefer="resolution=merge-duplicates,return=minimal")
        return current
    db = local_load()
    cur = _clean_theme(db.get("theme") or {})
    cur.update(clean)
    db["theme"] = cur
    local_save(db)
    return cur


def export_payload(token: str, email: str) -> dict:
    """Everything this account owns, in one portable JSON.

    Deliberately excludes the password hash, the gate and any session token —
    an export is data, not credentials. Shape follows the schema file so a
    future importer has a fixed target to write against.
    """
    items = all_items(token)
    by_kind: dict[str, list] = {}
    for it in items:
        by_kind.setdefault(it["kind"], []).append(it)
    return {
        "format": "the-human-code/export",
        "version": 1,
        "exported_at": now(),
        "account": {"email": email},
        "counts": {k: len(v) for k, v in sorted(by_kind.items())},
        "collections": by_kind,
        "settings": {"trends": get_trends(token), "theme": get_theme(token)},
        "notes": "رمز، توکن نشست و کلیدها در این فایل نیستند — خروجی داده است، نه اعتبارنامه.",
    }


def purge_my_data(token: str) -> bool:
    """Delete every row the account owns but keep the account itself."""
    if CONFIG["enabled"]:
        for kind_key in sorted(COLLECTIONS):
            sb(f"/rest/v1/ws_items?kind=eq.{KINDS[kind_key]}", "DELETE", token=token,
               prefer="return=minimal")
        # delete only my own settings row. RLS already limits this, but naming
        # the owner explicitly means a future RLS mistake cannot widen it.
        me = sb("/auth/v1/user", token=token)
        uid = (me or {}).get("id")
        if uid:
            sb(f"/rest/v1/ws_settings?owner=eq.{uid}", "DELETE", token=token,
               prefer="return=minimal")
        return True
    db = local_load()
    for kind_key in COLLECTIONS:
        db[kind_key] = []
    db["trends"] = {"keywords": []}
    local_save(db)
    return True


def handle_api(method: str, path: str, body, token: str,
               email: str = "") -> tuple[int, object]:
    parts = [p for p in path.strip("/").split("/") if p]

    if parts == ["api", "trends"]:
        if method == "POST":
            return 200, put_trends(body or {"keywords": []}, token)
        return 200, get_trends(token)

    if parts == ["api", "trends", "scan"]:
        # The watch list is stored per account; the scanning is done here so
        # the browser never talks to a third party and the server can cache.
        if tr is None:
            return 503, {"error": "ماژول ترند روی این سرور نیست"}
        saved = get_trends(token)
        kws = [str(k).strip() for k in (saved.get("keywords") or []) if str(k).strip()]
        if body and isinstance(body, dict) and body.get("keyword"):
            one = str(body["keyword"]).strip()[:120]
            if not one:
                return 400, {"error": "موضوع خالی است"}
            row = tr.scan(one)
            row["ideas"] = tr.ideas(row)
            return 200, {"one": row}
        if not kws:
            return 200, {"at": now(), "rows": [], "empty": True}
        data = tr.scan_all(kws)
        for r in data["rows"]:
            r["ideas"] = tr.ideas(r)
        return 200, data

    if parts == ["api", "reminders"]:
        if method == "GET":
            return 200, reminder_settings_get(token)
        if method == "POST":
            return 200, reminder_settings_put(body or {}, token, email)
        return 405, {"error": "method"}

    # --- appearance: one small preference, read at every shell paint --------
    if parts == ["api", "settings", "theme"]:
        if method == "PUT":
            return 200, {"theme": put_theme(body or {}, token)}
        if method in ("GET", "HEAD"):
            return 200, {"theme": get_theme(token)}
        return 405, {"error": "method"}

    if parts == ["api", "reminders", "test"] and method == "POST":
        # Send now, ignoring the once-a-day gate — this is the "does it work?"
        # button. It still refuses to mail a quiet account: an empty digest is
        # not a test, it is noise.
        res = reminder_try_one(token, email, body.get("name") if body else "")
        if res.get("sent"):
            return 200, {"ok": True, "items": res["sent"]}
        if res.get("error"):
            return 502, {"error": "ارسال نشد: " + res["error"][:80]}
        why = {"quiet": "چیزی سررسید نشده — ایمیلی نفرستادیم",
               "disabled": "یادآور خاموش است",
               "no_email": "ایمیلی برای این حساب ثبت نشده",
               "too_soon": "امروز قبلاً فرستاده شده"}.get(res.get("skipped", ""), "ارسال نشد")
        return 200, {"ok": False, "why": why}

    if parts == ["api", "config"]:
        return 200, {"mode": "cloud" if CONFIG["enabled"] else "local",
                     "url": CONFIG["url"], "anon_key": CONFIG["anon_key"]}

    if parts == ["api", "state"]:
        return 200, summary(token)

    if parts == ["api", "export"]:
        # who am I? the export must not be downloadable with somebody else's
        # token — sb() applies RLS, so the rows are already the caller's, but
        # the account block needs the address too
        me = sb("/auth/v1/user", token=token) if CONFIG["enabled"] else {}
        email = ((me or {}).get("email") or "local@device")
        return 200, export_payload(token, email)

    if parts == ["api", "purge"]:
        if method != "POST":
            return 405, {"error": "method"}
        purge_my_data(token)
        sec.log("info", "data_purged")
        return 200, {"ok": True, "purged": True}

    if parts == ["api", "search"]:
        return 200, search("", token)

    if parts and parts[0] == "api" and len(parts) >= 2 and parts[1] == "collections":
        kind_key = parts[2] if len(parts) > 2 else ""
        if kind_key not in COLLECTIONS:
            return 404, {"error": f"unknown collection {kind_key}"}
        item_id = parts[3] if len(parts) > 3 else None
        if method == "GET":
            return 200, collection_list(kind_key, token)

        # Sub-resources come before the plain POST, or a POST to .../<id>/cell
        # would fall into collection_add and create a stray item instead.
        if method == "POST" and item_id and len(parts) > 4:
            # /api/collections/<kind>/<id>/restore  — the way back from a delete.
            # This is checked first: the databases guard below rejects every
            # other kind, so a restore route under it is unreachable.
            if parts[4] == "restore":
                return 200, collection_restore(kind_key, item_id, token)
            # /api/collections/databases/<id>/cell   {row, field, value}
            # /api/collections/databases/<id>/row    (append)
            action = parts[4]
            if kind_key != "databases":
                return 404, {"error": "no route"}
            if action == "cell":
                b = body or {}
                return 200, database_cell_patch(item_id, str(b.get("row") or ""),
                                                str(b.get("field") or ""),
                                                b.get("value"), token)
            if action == "row":
                return 201, database_row_add(item_id, token)
            return 404, {"error": "no route"}

        if method == "POST":
            return 201, collection_add(kind_key, body or {}, token)
        if method == "PATCH" and item_id:
            return 200, collection_patch(kind_key, item_id, body or {}, token)
        if method == "DELETE" and item_id:
            return 200, collection_delete(kind_key, item_id, token)
        return 405, {"error": "method"}

    return 404, {"error": "no route"}


AUTH_ROUTES = {"/api/auth/signup", "/api/auth/login", "/api/auth/refresh",
               "/api/auth/me", "/api/auth/request-code", "/api/auth/verify-code",
               "/api/auth/set-password", "/api/auth/forgot", "/api/auth/reset",
               "/api/auth/delete"}


EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s.]{1,190}\.[A-Za-z]{2,24}$")

# ---------------------------------------------------------------------------
# Signup + login with an 8-digit code.
#
# The chain, end to end, and why it is shaped this way:
#
#   1. we generate the code            — no dependency on Supabase's mailer
#   2. we mail it with our own SMTP     — Resend free tier, 100/day
#   3. we check it here, in memory      — 10 min, 5 tries, single use
#   4. we mint a real Supabase session  — thc_upsert_user() hashes the password
#                                         with bcrypt inside Postgres, so GoTrue
#                                         accepts it immediately; no email of
#                                         its own is triggered
#   5. the user can set a password      — thc_set_password() will only act when
#                                         the caller's JWT email matches, so a
#                                         leaked anon key gains nothing
#
# Step 4 is the one that took the longest to get right. Supabase will not let an
# unconfirmed user in (mailer_allow_unverified_email_sign_ins=false) and the
# connector cannot flip that flag. Writing email_confirmed_at straight into
# auth.users is reverted by a trigger. Creating the row ourselves is not.
OTP_TTL = 600            # 10 minutes
OTP_MAX_TRIES = 5
OTP_LOCK = threading.Lock()
PENDING: dict[str, dict] = {}      # email -> {hash, salt, exp, tries, purpose}


def _otp_hash(code: str, email: str, salt: str) -> str:
    import hashlib
    return hashlib.sha256(f"{salt}:{code}:{email}".encode()).hexdigest()


def _start_own_code(email: str, purpose: str = "login") -> tuple[int, dict]:
    """Mint an 8-digit code and mail it. `purpose` is only a label that goes
    back to the client and rides along in the email's first line — the code
    itself works the same either way."""
    import secrets, time as _t
    code = "".join(secrets.choice("0123456789") for _ in range(8))
    salt = secrets.token_hex(8)
    with OTP_LOCK:
        PENDING[email] = {"hash": _otp_hash(code, email, salt), "salt": salt,
                          "exp": _t.time() + OTP_TTL, "tries": 0,
                          "purpose": purpose}
    try:
        provider = mailer.send_code(email, code, minutes=OTP_TTL // 60)
    except mailer.MailError as e:
        with OTP_LOCK:
            PENDING.pop(email, None)
        sec.log("error", "mail_send_failed", email_domain=email.split("@")[-1],
                err=str(e))
        if str(e) == "resend_domain_unverified":
            return 503, {"error": "سرویس ایمیل هنوز دامنه را تأیید نکرده — فعلاً فقط "
                                  "به ایمیل صاحب حساب می‌شود فرستاد. راهنما: SETUP_FREE.md"}
        if str(e) == "resend_quota":
            return 503, {"error": "سهمیهٔ روزانهٔ ایمیل تمام شد — فردا دوباره امتحان کن"}
        if str(e) in ("gmail_quota", "gmail_token_invalid"):
            return 503, {"error": "ارسال ایمیل موقتاً متوقف شد — کمی بعد دوباره امتحان کن"}
        if str(e) == "gmail_not_configured":
            return 503, {"error": "سرویس ایمیل تنظیم نشده"}
        if str(e).startswith("smtp_auth"):
            return 503, {"error": "ورود به سرویس ایمیل رد شد — رمز برنامه را دوباره بساز"}
        return 502, {"error": "فرستادن ایمیل ممکن نشد — کمی بعد دوباره امتحان کن"}
    sec.log("info", "code_sent", email_domain=email.split("@")[-1], via=provider,
            purpose=purpose)
    return 200, {"sent": True, "email": email, "expires_in": OTP_TTL,
                 "digits": 8, "via": provider.split(":")[0], "purpose": purpose}


def _finish_own_code(email: str, code: str) -> tuple[int, object]:
    """Check the code, then open a session *without* touching any password the
    user already has.

    The trick: thc_begin_code_login() parks the user's real hash in a stash and
    swaps in a random one-shot password, which is what GoTrue checks. The hash
    is put back by thc_end_code_login() after the token has been minted — the
    session lives in auth.sessions, so restoring the hash does not log
    anybody out. Accounts that never set a password stay code-only.
    """
    import time as _t
    with OTP_LOCK:
        row = PENDING.get(email)
        if not row:
            return 400, {"error": "کدی برای این ایمیل نیست — دوباره درخواست کن"}
        if _t.time() > row["exp"]:
            PENDING.pop(email, None)
            return 400, {"error": "کد منقضی شد — دوباره بفرست"}
        if row["tries"] >= OTP_MAX_TRIES:
            PENDING.pop(email, None)
            return 429, {"error": "تلاش‌های زیاد — کد تازه بگیر"}
        row["tries"] += 1
        ok = sec.safe_equal(_otp_hash(code, email, row["salt"]), row["hash"])
        if ok:
            PENDING.pop(email, None)

    if not ok:
        return 400, {"error": "کد درست نیست"}

    gate = os.environ.get("THC_CODE_GATE", "")

    # 1) stash the real hash, install a temp password
    try:
        begun = sbrpc("thc_begin_code_login", {"p_email": email, "p_gate": gate})
    except SBError as e:
        sec.log("error", "begin_code_login_failed", err=e.message[:120])
        return 502, {"error": "ساخت حساب ممکن نشد — کمی بعد دوباره امتحان کن"}
    if not isinstance(begun, dict) or not begun.get("ok"):
        sec.log("error", "begin_code_login_refused", why=(begun or {}).get("why"))
        return 502, {"error": "ساخت حساب ممکن نشد"}
    temp = begun.get("temp_password") or ""

    # 2) mint the session with the temp password
    try:
        res = sb("/auth/v1/token?grant_type=password", "POST",
                 {"email": email, "password": temp})
    except SBError as e:
        # put the stash back even if this fails
        try:
            sbrpc("thc_end_code_login", {"p_email": email, "p_gate": gate})
        except SBError:
            pass
        return 502, {"error": f"ورود به Supabase ممکن نشد ({e.status})"}

    # 3) restore the user's own password
    restored = False
    try:
        back = sbrpc("thc_end_code_login", {"p_email": email, "p_gate": gate})
        restored = bool(isinstance(back, dict) and back.get("restored"))
    except SBError as e:
        sec.log("error", "end_code_login_failed", err=e.message[:120])

    sec.log("info", "code_verified", email_domain=email.split("@")[-1],
            created=bool(begun.get("created")), password_kept=restored)
    return 200, res


MIN_PASSWORD = 10
# Supabase's own check is 6 chars and no HIBP on the free plan; this is the
# floor we enforce before the request ever leaves the process.
COMMON_PASSWORDS = {"password1", "12345678", "qwertyui", "iloveyou1",
                    "admin1234", "welcome123", "password123"}


def _valid_credentials(body: dict) -> str | None:
    """Returns an error message, or None if the credentials look usable."""
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    if not isinstance(email, str) or not EMAIL_RE.match(email):
        return "ایمیل معتبر نیست"
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        return f"رمز باید حداقل {MIN_PASSWORD} کاراکتر باشد"
    if len(password) > 200:
        return "رمز بیش از حد بلند است"
    if password.lower() in COMMON_PASSWORDS:
        return "این رمز در فهرست رمزهای رایج است — دیگری انتخاب کن"
    local = email.split("@")[0]
    if local and (password.lower() == local or
                  set(password.lower()) <= set(local) and len(local) >= 3):
        # "alice" or "alicealice" or "aaallliiice" — built only from the name
        return "رمز نمی‌تواند از بخش اول ایمیل ساخته شود"
    return None


def handle_auth(route: str, body) -> tuple[int, object]:
    if not CONFIG["enabled"]:
        return 503, {"error": "supabase not configured"}
    body = body or {}
    if not isinstance(body, dict):
        return 400, {"error": "body must be an object"}
    try:
        # ---- email + code (the primary flow) ----
        if route == "/api/auth/request-code":
            email = (body.get("email") or "").strip().lower()
            if not isinstance(email, str) or not EMAIL_RE.match(email):
                return 400, {"error": "ایمیل معتبر نیست"}
            if mailer.configured():
                return _start_own_code(email)
            # fallback: let Supabase send it (capped ~2/hour on the free plan)
            sb("/auth/v1/otp", "POST", {"email": email, "create_user": True})
            return 200, {"sent": True, "email": email,
                         "expires_in": 3600, "digits": 8, "via": "supabase"}

        if route == "/api/auth/verify-code":
            email = (body.get("email") or "").strip().lower()
            code = str(body.get("code") or "").strip().replace(" ", "")
            if not isinstance(email, str) or not EMAIL_RE.match(email):
                return 400, {"error": "ایمیل معتبر نیست"}
            if not code.isdigit() or len(code) != 8:
                return 400, {"error": "کد باید ۸ رقم باشد"}
            if mailer.configured():
                return _finish_own_code(email, code)
            res = sb("/auth/v1/verify", "POST",
                     {"email": email, "token": code, "type": "email"})
            return 200, res

        if route == "/api/auth/set-password":
            # Only a signed-in user can change their own password. The token
            # comes in the body like every other auth call here; the SQL
            # function then compares request.jwt.claims->>'email' to the address
            # it is asked to change, so possessing the anon key is not enough.
            token = str(body.get("token") or "").strip()
            if not token:
                return 401, {"error": "اول وارد شو"}
            pw = body.get("password") or ""
            if len(pw) < MIN_PASSWORD:
                return 400, {"error": f"رمز باید دست‌کم {MIN_PASSWORD} نویسه باشد"}
            if pw.strip().lower() in COMMON_PASSWORDS:
                return 400, {"error": "این رمز را نگذار — خیلی رایج است"}
            me = sb("/auth/v1/user", token=token)          # 401 if the token is bad
            email = ((me or {}).get("email") or "").strip().lower()
            if not email:
                return 401, {"error": "اول وارد شو"}
            res = sb("/rest/v1/rpc/thc_set_password", "POST",
                     {"p_email": email, "p_password": pw}, token=token)
            if not isinstance(res, dict) or not res.get("ok"):
                return 400, {"error": "تغییر رمز ممکن نشد"}
            sec.log("info", "password_changed", email_domain=email.split("@")[-1])
            return 200, {"ok": True}

        # ---- forgot / reset a password (code in the mail, same as login) ----
        if route == "/api/auth/forgot":
            # Always answer the same way: whether an address is registered is
            # not something an anonymous visitor gets to learn from us.
            email = (body.get("email") or "").strip().lower()
            if not isinstance(email, str) or not EMAIL_RE.match(email):
                return 400, {"error": "ایمیل معتبر نیست"}
            ok, _left, retry = sec.LIMITER.check("verify_code", "forgot:" + email)
            if not ok:
                return 429, {"error": "برای این ایمیل همین الان کد فرستادم — "
                                      f"{retry} ثانیه دیگر دوباره امتحان کن"}
            try:
                exists = sbrpc("thc_brief", {"p_email": email})
            except SBError:
                exists = {"exists": False}
            if (exists or {}).get("exists") and mailer.configured():
                code, extra = _start_own_code(email, purpose="recovery")
                if code != 200:
                    return code, extra           # mail failure is worth surfacing
            sec.log("info", "forgot_requested", email_domain=email.split("@")[-1],
                    found=bool((exists or {}).get("exists")))
            return 200, {"sent": True, "exists": bool((exists or {}).get("exists")),
                         "expires_in": OTP_TTL, "digits": 8}

        if route == "/api/auth/reset":
            email = (body.get("email") or "").strip().lower()
            code = str(body.get("code") or "").strip().replace(" ", "")
            pw = body.get("password") or ""
            if not isinstance(email, str) or not EMAIL_RE.match(email):
                return 400, {"error": "ایمیل معتبر نیست"}
            if not code.isdigit() or len(code) != 8:
                return 400, {"error": "کد باید ۸ رقم باشد"}
            if len(pw) < MIN_PASSWORD:
                return 400, {"error": f"رمز باید دست‌کم {MIN_PASSWORD} نویسه باشد"}
            if pw.strip().lower() in COMMON_PASSWORDS:
                return 400, {"error": "این رمز را نگذار — خیلی رایج است"}
            import time as _t
            with OTP_LOCK:
                row = PENDING.get(email)
                if not row:
                    return 400, {"error": "کدی برای این ایمیل نیست — دوباره درخواست کن"}
                if _t.time() > row["exp"]:
                    PENDING.pop(email, None)
                    return 400, {"error": "کد منقضی شد — دوباره بفرست"}
                if row["tries"] >= OTP_MAX_TRIES:
                    PENDING.pop(email, None)
                    return 429, {"error": "تلاش‌های زیاد — کد تازه بگیر"}
                row["tries"] += 1
                ok = sec.safe_equal(_otp_hash(code, email, row["salt"]), row["hash"])
                if ok:
                    PENDING.pop(email, None)
            if not ok:
                return 400, {"error": "کد درست نیست"}
            res = sbrpc("thc_reset_password",
                        {"p_email": email, "p_new_password": pw,
                         "p_gate": os.environ.get("THC_CODE_GATE", "")})
            if not isinstance(res, dict) or not res.get("ok"):
                return 400, {"error": "تغییر رمز ممکن نشد"}
            sec.log("info", "password_reset_by_code", email_domain=email.split("@")[-1])
            # hand back a session so the user lands signed in, not on a login box
            login_res = sb("/auth/v1/token?grant_type=password", "POST",
                           {"email": email, "password": pw})
            return 200, login_res

        # ---- delete the account, for real ----
        if route == "/api/auth/delete":
            token = str(body.get("token") or "").strip()
            if not token:
                return 401, {"error": "اول وارد شو"}
            confirm = str(body.get("confirm") or "").strip().lower()
            me = sb("/auth/v1/user", token=token)
            email = ((me or {}).get("email") or "").strip().lower()
            if not email:
                return 401, {"error": "اول وارد شو"}
            if confirm != email:
                return 400, {"error": "برای تأیید، ایمیلت را دقیقاً بنویس"}
            res = sbrpc("thc_delete_user",
                        {"p_email": email, "p_gate": os.environ.get("THC_CODE_GATE", "")},
                        token=token)
            if not isinstance(res, dict) or not res.get("ok"):
                sec.log("error", "delete_failed", why=(res or {}).get("why"))
                return 400, {"error": "حذف حساب ممکن نشد"}
            sec.log("info", "account_deleted", email_domain=email.split("@")[-1])
            return 200, {"ok": True, "deleted": True}

        if route == "/api/auth/signup":
            err = _valid_credentials(body)
            if err:
                return 400, {"error": err}
            res = sb("/auth/v1/signup", "POST", {"email": body["email"].strip().lower(),
                                                 "password": body["password"]})
            return 200, res
        if route == "/api/auth/login":
            # On login, only shape-check: telling a wrong-password user their
            # new password "must be 10 chars" leaks that the password was wrong
            # for a different reason. Keep the error generic.
            if not isinstance(body.get("email"), str) or not body.get("password"):
                return 400, {"error": "ایمیل و رمز لازم است"}
            res = sb("/auth/v1/token?grant_type=password", "POST",
                     {"email": body["email"].strip().lower(),
                      "password": body["password"]})
            return 200, res
        if route == "/api/auth/refresh":
            res = sb("/auth/v1/token?grant_type=refresh_token", "POST",
                     {"refresh_token": body.get("refresh_token")})
            return 200, res
        if route == "/api/auth/me":
            res = sb("/auth/v1/user", token=body.get("token", ""))
            return 200, res
    except SBError as e:
        # GoTrue answers 403 for a token that no longer maps to a user (e.g. the
        # account was just deleted); the browser should treat that as "sign in
        # again", so 401 is the honest code to hand it.
        if e.status == 403 and route in ("/api/auth/me", "/api/auth/set-password",
                                         "/api/auth/delete"):
            return 401, {"error": "نشست منقضی شده — دوباره وارد شو"}
        return e.status, {"error": e.message}
    return 404, {"error": "no route"}


# --------------------------------------------------------------- server ---
def _index_rest(path: str, method: str, body, token: str):
    """The REST hop the attachment Index uses in cloud mode. Thin on purpose:
    `sb()` already applies the user's token, which is what makes the policy
    apply, and already raises SBError with a useful message."""
    try:
        if method == "GET":
            return sb(path, token=token) or []
        if method == "POST":
            return sb(path, method="POST", body=body, token=token,
                      prefer="return=minimal")
        if method == "DELETE":
            return sb(path, method="DELETE", token=token, prefer="return=minimal")
    except SBError as e:
        raise fstore.FileError(e.status, e.message)
    return None


if CONFIG["enabled"]:
    fstore.enable_cloud(CONFIG["url"], CONFIG["anon_key"])

FILES_INDEX = fstore.Index(ROOT / "data" / "files.json",
                           rest=_index_rest if CONFIG["enabled"] else None)

MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8", ".json": "application/json",
        ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
        ".mp4": "video/mp4", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    server_version = "THCWorkspace/2.0"

    def log_message(self, fmt, *a):
        pass

    def _send(self, code: int, payload, ctype="application/json; charset=utf-8",
              extra: dict | None = None):
        raw = json.dumps(payload, ensure_ascii=False).encode() if isinstance(payload, (dict, list)) else payload
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        origin = self.headers.get("Origin") or ""
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PATCH,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Cache-Control", "no-store")
        for k, v in sec.security_headers(DEV).items():
            self.send_header(k, v)
        if getattr(self, "rid", None):
            self.send_header("X-Request-Id", self.rid)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.sent_status = code            # let the request log see the truth
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError:
            pass          # client vanished; not worth a traceback

    def _body(self):
        """Read the JSON body, refusing anything over the limit.

        Without the cap, `Content-Length: 999999999` makes the process read
        gigabytes into RAM. One request would take the service down.
        """
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise sec.BodyTooLarge("bad Content-Length")
        if n <= 0:
            return None
        if n > sec.MAX_BODY:
            raise sec.BodyTooLarge(f"body over {sec.MAX_BODY} bytes")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def _save_upload(self, dest) -> int:
        """Copy the request body to `dest` in 1 MB bites.

        Reading a 300 MB video with self._body() would hold all of it in RAM.
        Streaming keeps memory flat, and the cap is enforced as we go, so a
        lying Content-Length cannot fill the disk either.
        """
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise sec.BodyTooLarge("bad Content-Length")
        cap = vid.MAX_UPLOAD if vid else sec.MAX_BODY
        if n <= 0:
            raise sec.BodyTooLarge("empty upload")
        if n > cap:
            raise sec.BodyTooLarge(f"فایل بیش از {cap // (1024*1024)} مگابایت است")
        left = n
        written = 0
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1024 * 1024, left))
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                left -= len(chunk)
        if written != n:
            dest.unlink(missing_ok=True)
            raise sec.BodyTooLarge("upload was cut short")
        return written

    def _user_id(self) -> str:
        """The subject of the caller's token, or raise 401.

        The studio folder name comes from here, never from the request body —
        that is what stops one account from reading another's uploads.
        """
        tok = self._token()
        if not tok:
            raise vid.VideoError(401, "برای ویرایش ویدیو باید وارد شوی")
        me = sb("/auth/v1/user", token=tok)
        uid = (me or {}).get("id") or ""
        if not uid:
            raise vid.VideoError(401, "نشست معتبر نیست")
        return uid

    def _uid_or_key(self, u, name: str) -> str:
        """Who is asking for this file.

        A browser <img>/<video> cannot attach a bearer header, so a signed
        `?k=` link is accepted too. Only one of the two has to hold: a valid
        session, or a signature that names this exact file.
        """
        q = parse_qs(u.query)
        k = (q.get("k") or [""])[0]
        if k:
            uid = vid.verify(name, k)
            if uid:
                return uid
            raise vid.VideoError(403, "لینک فایل منقضی شده — صفحه را تازه کن")
        return self._user_id()

    # ---------------- attachments ----------------
    def _files_post(self, u) -> None:
        """Stream one upload to disk. The name is a query param because the
        body is the file; it is a display name only — the stored name is a
        hash of the bytes, so the same file twice costs one copy."""
        try:
            uid = self._user_id()
        except vid.VideoError as e:
            return self._send(e.status, {"error": e.message})
        if not self._limit("upload", uid):
            return
        raw_name = (parse_qs(u.query).get("name") or [""])[0]
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._send(400, {"error": "Content-Length بد است"})
        tok = self._token()
        try:
            row = fstore.save_stream(uid, raw_name, self.rfile, n, token=tok)
            if fstore.is_cloud():
                FILES_INDEX.add_c(row, tok)
            else:
                FILES_INDEX.add(row)
        except fstore.FileError as e:
            return self._send(e.status, {"error": e.message})
        sec.log("info", "file_saved", kb=row["size"] // 1024, ext=row["ext"])
        return self._send(201, {**row, "url": fstore.url(uid, row["hash"], token=tok)})

    def _files_delete(self, path: str) -> None:
        try:
            uid = self._user_id()
        except vid.VideoError as e:
            return self._send(e.status, {"error": e.message})
        aid = path.rsplit("/", 1)[-1]
        tok = self._token()
        cloud = fstore.is_cloud()
        row = (FILES_INDEX.remove_c(uid, aid, tok) if cloud
               else FILES_INDEX.remove(uid, aid))
        if not row:
            return self._send(404, {"error": "پیوست پیدا نشد"})
        # the bytes go only when nothing else points at them: the same contract
        # attached to two deals is one file, in Storage as on disk
        left = (FILES_INDEX.count_hash_c(uid, row["hash"], tok) if cloud
                else FILES_INDEX.count_hash(uid, row["hash"]))
        if left == 0:
            fstore.delete(uid, row["hash"], token=tok)
        return self._send(200, {"ok": True})

    def _files_get(self, path: str, u) -> None:
        """The listing (no id) or one file (an id).

        Reads accept either a session or a `?k=` signature, because <a download>
        and <img> cannot send an Authorization header — the same reason the
        video studio signs its URLs.
        """
        q = parse_qs(u.query)
        rest = path[len("/api/files"):].strip("/")

        if not rest:
            try:
                uid = self._user_id()
            except vid.VideoError as e:
                return self._send(e.status, {"error": e.message})
            tok = self._token()
            rows = (FILES_INDEX.list_c(uid, tok) if fstore.is_cloud()
                    else FILES_INDEX.list(uid))
            return self._send(200, {
                "files": [{**r, "url": fstore.url(uid, r["hash"], token=tok)} for r in rows],
                "used": fstore.owner_usage(uid, token=tok),
                "max": fstore.MAX_FILE,
                "quota": fstore.MAX_PER_OWNER,
            })

        digest = rest
        k = (q.get("k") or [""])[0]
        uid = fstore.verify(digest, k) if k else ""
        if not uid:
            try:
                uid = self._user_id()
            except vid.VideoError:
                uid = ""
        if not uid:
            return self._send(403, {"error": "لینک فایل معتبر نیست یا منقضی شده"})

        # Two storage backends, one code path. `fp` is a Path locally and None
        # in cloud mode; the transport differs, the headers do not.
        cloud = fstore.is_cloud()
        tok = self._token()
        fp = None
        if cloud:
            if not fstore.SAFE_HASH.match(digest or ""):
                return self._send(400, {"error": "شناسهٔ پیوست معتبر نیست"})
            # A `?k=` link carries no session, so there is no bearer to hand
            # Storage. The listing and upload paths already answer with
            # Storage-signed URLs instead of `/api/files/...?k=`, which means
            # the browser never asks this process for the bytes in the first
            # place. Reaching here without a token means the link is stale.
            if not tok:
                return self._send(403, {"error": "این لینک قدیمی است — صفحه را دوباره باز کن"})
            size = fstore.CLOUD.head(uid, digest, tok)
            if size is None:
                return self._send(404, {"error": "فایل پیدا نشد"})
        else:
            try:
                fp = fstore.stored_path(uid, digest)
            except fstore.FileError as e:
                return self._send(e.status, {"error": e.message})
            if not fp.is_file():
                return self._send(404, {"error": "فایل پیدا نشد"})
            size = fp.stat().st_size

        rows = (FILES_INDEX.list_c(uid, tok) if cloud
                else FILES_INDEX.list(uid))
        row = next((r for r in rows if r.get("hash") == digest), None)
        name = (row or {}).get("name") or "file"
        ctype = (row or {}).get("mime") or "application/octet-stream"
        want_dl = (q.get("dl") or [""])[0] == "1"

        start, end, partial = 0, size - 1, False
        rng = self.headers.get("Range") or ""
        if rng.startswith("bytes="):
            try:
                a, _, b = rng[6:].partition("-")
                start = int(a) if a else 0
                end = int(b) if b else size - 1
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                partial = True
            except ValueError:
                partial = False

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        from urllib.parse import quote as _q
        # HTTP headers are latin-1. A Persian filename cannot go in the plain
        # `filename=` slot — that raises UnicodeEncodeError and turns a working
        # download into a 500. The ASCII fallback goes there; the real name goes
        # in the RFC 5987 slot, which every modern browser prefers.
        disp = "attachment" if want_dl else "inline"
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "file"
        self.send_header(
            "Content-Disposition",
            f"{disp}; filename=\"{ascii_name}\"; "
            f"filename*=UTF-8''{_q(name, safe='')}")
        self.send_header("Cache-Control", "private, max-age=3600")
        for kk, vv in sec.security_headers(DEV).items():
            self.send_header(kk, vv)
        self.end_headers()

        remaining = end - start + 1

        if cloud:
            # Ranged reads, 512 KB at a time: the same ceiling the local path
            # uses, so a 25 MB attachment never becomes a 25 MB spike in RAM.
            window = 512 * 1024
            at = start
            while remaining > 0:
                want = min(window, remaining)
                try:
                    chunk = fstore.CLOUD.stream(uid, digest, tok, at, want)
                except fstore.FileError:
                    return          # headers are already out; close the socket
                if not chunk:
                    return
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                at += len(chunk)
                remaining -= len(chunk)
            return

        with open(fp, "rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(1024 * 512, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    def _token(self) -> str:
        a = self.headers.get("Authorization") or ""
        return a[7:] if a.lower().startswith("bearer ") else ""

    def _email(self) -> str:
        """The caller's address, read from their own token. Used by the digest
        and never trusted from the request body."""
        tok = self._token()
        if not tok:
            return ""
        try:
            import base64
            p = tok.split(".")[1]
            p += "=" * (-len(p) % 4)
            claims = json.loads(base64.urlsafe_b64decode(p))
            return str(claims.get("email") or "")[:254]
        except Exception:
            return ""

    def _limit(self, bucket: str, key: str) -> bool:
        """Apply one rate-limit bucket; writes a 429 and returns False if hit."""
        ok, remaining, retry = sec.LIMITER.check(bucket, key)
        if ok:
            self._rl_remaining = remaining
            return True
        sec.log("warn", "rate_limited", bucket=bucket, key=key[:24],
                ip=sec.client_ip(self), rid=self.rid)
        self._send(429, {"error": "too many requests", "retry_after": retry},
                   extra={"Retry-After": str(retry)})
        return False

    def _user_key(self) -> str:
        """Rate-limit key for signed-in traffic: the JWT's subject, else the IP.

        Using the token's `sub` means one noisy account cannot spend another
        account's budget, and an anonymous flood still gets capped by IP.
        """
        tok = self._token()
        if tok:
            parts = tok.split(".")
            if len(parts) == 3:
                import base64
                try:
                    pad = "=" * (-len(parts[1]) % 4)
                    payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
                    sub = payload.get("sub")
                    if sub:
                        return "u:" + sub
                except Exception:
                    pass
        return "ip:" + sec.client_ip(self)

    def _guard(self) -> bool:
        """Cloud mode refuses unauthenticated API calls; local mode allows them."""
        if CONFIG["enabled"] and not self._token():
            self._send(401, {"error": "sign in required"})
            return False
        return True

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PATCH,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def _dispatch(self, method: str):
        """Route one request. Every path out of here logs exactly one line."""
        t0 = time.time()
        self.rid = sec.new_request_id()
        status = 500
        self.sent_status = 0
        u = urlparse(self.path)
        path = u.path
        try:
            # --- public, no auth, no token parsing ---
            if path == "/health":
                status = 200
                return self._send(200, {
                    "status": "ok", "version": VERSION,
                    "mode": "cloud" if CONFIG["enabled"] else "local",
                    "uptime_s": int((datetime.now(timezone.utc) - STARTED).total_seconds()),
                })

            # --- auth routes: rate-limited by IP, the most attacked surface ---
            if path in AUTH_ROUTES:
                bucket = {"signup": "signup", "login": "login",
                          "request-code": "request_code",
                          "verify-code": "verify_code",
                          "set-password": "refresh",
                          "forgot": "request_code",
                          "reset": "verify_code",
                          "delete": "login"}.get(
                    path.rsplit("/", 1)[-1], "refresh")
                if not self._limit(bucket, sec.client_ip(self)):
                    status = 429
                    return
                try:
                    body = self._body()
                except sec.BodyTooLarge as e:
                    status = 413
                    return self._send(413, {"error": str(e)})
                code, payload = handle_auth(path, body)
                status = code
                return self._send(code, payload)

            if path == "/api/config":            # needed before anyone signs in
                status = 200
                return self._send(200, {
                    "mode": "cloud" if CONFIG["enabled"] else "local",
                    "url": CONFIG["url"], "anon_key": CONFIG["anon_key"],
                    "mail": mailer.configured() or "supabase"})

            # --- everything else under /api needs a token in cloud mode ---
            # --- video studio: raw uploads, long renders, file downloads ---
            if path.startswith("/api/video/") and vid is not None:
                try:
                    return self._video(method, path, u)
                except vid.VideoError as e:
                    status = e.status
                    return self._send(e.status, {"error": e.message})
                except sec.BodyTooLarge as e:
                    status = 413
                    return self._send(413, {"error": str(e)})

            # --- attachments: raw bytes in, signed bytes out ---
            # Before the generic /api/ guard on purpose: this branch reads the
            # body as a stream, and the guard would call _body() and buffer a
            # 25 MB PDF in memory (or reject it as malformed JSON).
            if path.startswith("/api/files") and method == "GET":
                return self._files_get(path, u)

            if path == "/api/files" and method == "POST":
                return self._files_post(u)

            if path.startswith("/api/files/") and method == "DELETE":
                return self._files_delete(path)

            if path.startswith("/api/"):
                if not self._guard():
                    status = 401
                    return
                bucket = "search" if path.startswith("/api/search") else (
                    "write" if method in ("POST", "PATCH", "DELETE") else "read")
                if not self._limit(bucket, self._user_key()):
                    status = 429
                    return
                try:
                    body = self._body()
                except sec.BodyTooLarge as e:
                    status = 413
                    return self._send(413, {"error": str(e)})

                if path.startswith("/api/search"):
                    q = parse_qs(u.query).get("q", [""])[0][:200]
                    try:
                        code, payload = 200, search(q, self._token())
                    except SBError as e:
                        code, payload = e.status, {"error": e.message}
                    status = code
                    return self._send(code, payload)

                try:
                    code, payload = handle_api(method, path, body, self._token(),
                                           self._email())
                except SBError as e:
                    code, payload = e.status, {"error": e.message}
                status = code
                return self._send(code, payload)

            # --- static files ---
            status = self._static(path)

        except sec.BodyTooLarge as e:
            status = 413
            self._send(413, {"error": str(e)})
        except Exception as e:                       # never leak a traceback
            status = 500
            sec.log("error", "unhandled", rid=self.rid, path=path,
                    method=method, err=type(e).__name__, msg=str(e)[:200])
            self._send(500, {"error": "internal error", "request_id": self.rid})
        finally:
            # A helper that already answered has the authoritative code; the
            # local variable only tracks the paths that fall through to here.
            status = self.sent_status or status
            sec.log("info", "request", rid=self.rid, method=method,
                    path=path[:120], status=status,
                    ms=int((time.time() - t0) * 1000),
                    ip=sec.client_ip(self))

    def _video(self, method: str, path: str, u):
        """The video studio's endpoints. Returns after writing the response."""
        if path == "/api/video/status":
            return self._send(200, vid.stats())

        if path == "/api/video/clips":
            uid = self._user_id()
            d = vid.user_dir(uid)
            out = []
            for f in sorted(d.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
                name = f.name
                if "-cut-" in name:
                    continue                       # rendered files are not sources
                base = name[:-4]
                poster = d / f"{base}.jpg"
                meta = {}
                meta_file = d / f"{base}.json"
                if meta_file.is_file():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    except Exception:
                        meta = {}
                urls = vid.clip_urls(uid, base)
                out.append({
                    "id": base, "name": meta.get("name") or "ویدیو.mp4",
                    "bytes": f.stat().st_size,
                    "poster": urls["poster"] if poster.is_file() else "",
                    "src": urls["src"],
                    **{k: meta.get(k) for k in ("duration", "width", "height") if meta.get(k) is not None},
                })
            return self._send(200, {"clips": out, "engine": vid.stats()})

        if path == "/api/video/upload" and method == "POST":
            uid = self._user_id()
            if not self._limit("upload", uid):
                return
            cid = vid.new_clip_id()
            dest = vid.user_dir(uid) / f"{cid}.mp4"
            n = self._save_upload(dest)
            try:
                meta = vid.probe(dest)
            except vid.VideoError:
                dest.unlink(missing_ok=True)
                raise
            if meta["duration"] > vid.MAX_SECONDS:
                dest.unlink(missing_ok=True)
                raise vid.VideoError(400, f"ویدیو بیش از {vid.MAX_SECONDS // 60} دقیقه است")
            name = (self.headers.get("X-Filename") or "video.mp4").strip()[:120]
            (vid.user_dir(uid) / f"{cid}.json").write_text(
                json.dumps({"name": name, **meta}), encoding="utf-8")
            vid.poster(dest, vid.user_dir(uid) / f"{cid}.jpg")
            sec.log("info", "video_uploaded", bytes=n, seconds=meta["duration"])
            urls = vid.clip_urls(uid, cid)
            return self._send(200, {"id": cid, "bytes": n, **meta, "name": name,
                                    "poster": urls["poster"], "src": urls["src"]})

        if path == "/api/video/poster/" or path.startswith("/api/video/poster/"):
            cid = path.rsplit("/", 1)[-1]
            uid = self._uid_or_key(u, cid + ".jpg")
            p = vid.user_dir(uid) / f"{cid}.jpg"
            if not p.is_file():
                raise vid.VideoError(404, "پیش‌نمایش نیست")
            raw = p.read_bytes()
            return self._send(200, raw, "image/jpeg")

        if path.startswith("/api/video/file/"):
            name = path.rsplit("/", 1)[-1]
            uid = self._uid_or_key(u, name)
            f = vid.file_for(uid, name)
            size = f.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition", f'inline; filename="{name}"')
            for k, v in sec.security_headers(DEV).items():
                self.send_header(k, v)
            self.end_headers()
            with open(f, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 512)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except BrokenPipeError:
                        return
            return

        if path == "/api/video/render" and method == "POST":
            uid = self._user_id()
            if not self._limit("render", uid):
                return
            body = self._body() or {}
            cid = str(body.get("id") or "")
            vid.clip_path(uid, cid)                       # 404s if not theirs
            meta = json.loads((vid.user_dir(uid) / f"{cid}.json").read_text(encoding="utf-8"))
            total = meta.get("duration") or 0
            try:
                start = float(body.get("start") or 0)
                end = float(body.get("end") or total)
            except (TypeError, ValueError):
                raise vid.VideoError(400, "محدودهٔ برش معتبر نیست")
            if end - start < 0.3:
                raise vid.VideoError(400, "برش باید دست‌کم نیم ثانیه باشد")
            job = vid.start_job(uid, cid, {"start": start, "end": end,
                                           "cues": body.get("cues"),
                                           "font_size": body.get("font_size"),
                                           "margin_v": body.get("margin_v"),
                                           "style": body.get("style")})
            sec.log("info", "render_started", job=job, seconds=round(end - start, 1))
            return self._send(202, {"job": job, "state": "queued"})

        if path.startswith("/api/video/job/"):
            uid = self._user_id()
            return self._send(200, vid.job_status(path.rsplit("/", 1)[-1], uid))

        if path.startswith("/api/video/clip/") and method == "DELETE":
            uid = self._user_id()
            cid = path.rsplit("/", 1)[-1]
            d = vid.user_dir(uid)
            removed = 0
            for suffix in (".mp4", ".json", ".jpg"):
                f = d / f"{cid}{suffix}"
                if f.is_file():
                    f.unlink(); removed += 1
            for f in d.glob(f"{cid}-cut-*.mp4"):      # its renders go too
                f.unlink(); removed += 1
            if not removed:
                raise vid.VideoError(404, "ویدیو پیدا نشد")
            return self._send(200, {"ok": True, "removed": removed})

        raise vid.VideoError(404, "no route")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        """PUT exists only where the semantics are really PUT. Today that is
        the theme: the client sends the whole small object and gets it back."""
        self._dispatch("PUT")

    def do_HEAD(self):
        """Health probes and some uptime monitors use HEAD."""
        self._dispatch("HEAD")

    def _static(self, path: str) -> int:
        """Serve a file from static/, refusing anything that escapes it."""
        if path in ("", "/"):
            path = "/index.html"
        try:
            f = (STATIC / path.lstrip("/")).resolve()
        except (OSError, ValueError):
            self._send(400, b"bad path", "text/plain; charset=utf-8")
            return 400
        # `startswith` on the resolved path stops ../../etc/passwd
        if not str(f).startswith(str(STATIC.resolve())) or not f.is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return 404
        mime = MIME.get(f.suffix, "application/octet-stream")
        try:
            raw = f.read_bytes()
        except OSError:
            self._send(500, b"read error", "text/plain; charset=utf-8")
            return 500
        self._send(200, raw, mime)
        return 200


# ------------------------------------------------------------- reminders ---
# The daily digest: gather every account that has data, decide per account
# whether anything is actually due, and mail at most once a day. All of the
# judgement lives in reminders.py; this file only does I/O.
REMINDER_TICK_SECONDS = int(os.environ.get("THC_REMIND_TICK", "1800"))  # 30 min
REMINDER_STATE = rem.State(os.environ.get(
    "THC_REMIND_FILE", str(ROOT / "data" / "reminders.json")))


def reminder_settings_get(token: str) -> dict:
    """This account's row, creating the shape the UI expects if it is absent."""
    if CONFIG["enabled"]:
        rows = sb("/rest/v1/thc_reminders?select=*&limit=1", token=token)
        row = rows[0] if rows else {}
    else:
        row = (local_load().get("reminders") or {}).get("me", {})
    return {
        "enabled": bool(row.get("enabled", True)),
        "email": row.get("email") or "",
        "last_sent": row.get("last_sent") or "",
        "send_count": int(row.get("send_count") or 0),
    }


def _uid_from(token: str) -> str:
    """The subject of a bearer token. Only used to stamp `owner` on a row the
    user is allowed to write anyway — RLS still refuses anyone else's."""
    if not token:
        return ""
    try:
        import base64
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return str(json.loads(base64.urlsafe_b64decode(p)).get("sub") or "")
    except Exception:
        return ""


def reminder_settings_put(payload: dict, token: str, email: str) -> dict:
    enabled = bool(payload.get("enabled"))
    addr = str(payload.get("email") or email or "").strip()[:254]
    if addr and not EMAIL_RE.match(addr):
        raise SBError(400, "ایمیل معتبر نیست")
    body = {"email": addr, "enabled": enabled, "owner": _uid_from(token)}
    if CONFIG["enabled"]:
        sb("/rest/v1/thc_reminders", "POST", body, token=token,
           prefer="resolution=merge-duplicates,return=minimal")
    else:
        db = local_load()
        db.setdefault("reminders", {}).setdefault("me", {}).update(body)
        local_save(db)
    return reminder_settings_get(token)


def reminder_items_for(token: str, owner: str = "") -> dict[str, list]:
    """Everything the digest looks at, in one shape. Only the three kinds that
    carry a date are read — notes and docs have none.

    In cloud mode, when the scheduler is running on behalf of an account there
    is no user token to borrow. The service key can read the row, and the
    `owner=eq.` filter is what keeps one account's digest from containing
    another's deals. That is the same boundary RLS draws, written once more
    where the token cannot be used.
    """
    out: dict[str, list] = {}
    if CONFIG["enabled"] and owner and not token:
        for key in ("deals", "people", "tasks"):
            try:
                rows = sb(f"/rest/v1/ws_items?kind=eq.{KINDS[key]}&owner=eq.{owner}"
                          f"&select=*&order=updated_at.desc", key=SERVICE_KEY)
                out[key] = [row_to_item(r) for r in rows]
            except SBError:
                out[key] = []
        return out
    for key in ("deals", "people", "tasks"):
        try:
            out[key] = collection_list(key, token)
        except SBError:
            out[key] = []
    return out


def _reminder_settings_service(owner: str) -> dict:
    """The scheduler's view of an account's settings, read with the service key.
    Same shape as reminder_settings_get(), which needs the user's own token."""
    if not owner:
        return {"enabled": False, "email": "", "last_sent": "", "send_count": 0}
    try:
        rows = sb(f"/rest/v1/thc_reminders?owner=eq.{owner}&select=*&limit=1",
                  key=SERVICE_KEY)
    except SBError:
        return {"enabled": False, "email": "", "last_sent": "", "send_count": 0}
    row = rows[0] if rows else {}
    return {"enabled": bool(row.get("enabled", True)),
            "email": row.get("email") or "",
            "last_sent": row.get("last_sent") or "",
            "send_count": int(row.get("send_count") or 0)}


def reminder_try_one(token: str, email: str, owner: str = "",
                     display_name: str | None = None) -> dict:
    """Send one account's digest if it is due. Returns a status dict; never raises."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if token:
        settings = reminder_settings_get(token)
    else:
        settings = _reminder_settings_service(owner)
    if not settings["enabled"]:
        return {"skipped": "disabled"}
    target = settings["email"] or email
    if not target or not EMAIL_RE.match(target):
        return {"skipped": "no_email"}

    bundle = rem.collect(reminder_items_for(token, owner), now.date())
    if rem.is_empty(bundle):
        return {"skipped": "quiet"}
    if not rem.should_send(settings["last_sent"], now):
        return {"skipped": "too_soon"}

    subject, text, html = rem.render(bundle, display_name or "")
    try:
        mailer.send_plain(target, subject, text, html)
    except mailer.MailError as e:
        sec.log("error", "reminder_mail_failed", err=str(e)[:80])
        return {"error": str(e)}

    today = now.date().isoformat()
    if CONFIG["enabled"]:
        sb("/rest/v1/thc_reminders", "POST",
           {"owner": _uid_from(token) or owner, "email": target, "enabled": True,
            "last_sent": today, "send_count": settings["send_count"] + 1},
           token=token, key=(SERVICE_KEY if not token else ""),
           prefer="resolution=merge-duplicates,return=minimal")
    else:
        REMINDER_STATE.mark_sent("me", today)
    sec.log("info", "reminder_sent", items=rem.total(bundle),
            domain=str(target).split("@")[-1])
    return {"sent": rem.total(bundle)}


def reminder_try_all() -> dict:
    """The scheduler's job. Enumerates subscribable accounts from the service
    role and tries each one. In local mode there is exactly one account: you."""
    if not CONFIG["enabled"]:
        # one local workspace, one owner
        try:
            return {"attempted": 1, **reminder_try_one("", CONFIG.get("owner_email", ""))}
        except Exception as e:                      # noqa: BLE001
            return {"error": type(e).__name__}
    if not SERVICE_KEY:
        return {"skipped": "no_service_key"}
    try:
        rows = sb("/rest/v1/thc_reminders?select=owner,email,enabled", key=SERVICE_KEY)
    except SBError as e:
        return {"error": "list:" + str(e.status)}
    sent = 0
    skipped = 0
    reasons: dict[str, int] = {}
    for row in rows or []:
        owner, email = row.get("owner"), row.get("email") or ""
        if not row.get("enabled"):
            skipped += 1
            reasons["disabled"] = reasons.get("disabled", 0) + 1
            continue
        res = reminder_try_one("", email, owner=owner)
        if res.get("sent"):
            sent += 1
        else:
            skipped += 1
            why = res.get("skipped") or res.get("error") or "?"
            reasons[why] = reasons.get(why, 0) + 1
    return {"attempted": len(rows or []), "sent": sent, "skipped": skipped,
            "reasons": reasons or None}


def reminder_loop(stop: threading.Event) -> None:
    """A daemon thread. Sleeps first: a server that mails on boot in a restart
    loop is worse than one that never mails.

    Every pass is logged, including the quiet ones. A scheduler whose only
    evidence is an email is impossible to tell apart from a scheduler that
    died — and "is the cron alive?" is the first question anyone asks.
    """
    sec.log("info", "reminder_loop", tick=REMINDER_TICK_SECONDS)
    while not stop.wait(REMINDER_TICK_SECONDS):
        try:
            res = reminder_try_all()
            sec.log("info", "reminder_pass", **res)
        except Exception as e:                      # noqa: BLE001
            sec.log("error", "reminder_pass_failed", err=type(e).__name__)


def main() -> None:
    mode = "cloud → " + CONFIG["url"] if CONFIG["enabled"] else "local workspace.json"
    port = int(os.environ.get("PORT", 8080))
    sec.log("info", "boot", version=VERSION, mode=mode, port=port,
            max_body=sec.MAX_BODY, dev=DEV)
    print(f"workspace on http://0.0.0.0:{port}  ({mode})", flush=True)
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    httpd.daemon_threads = True

    # The digest runs in its own thread and never blocks a request. Off with
    # THC_REMIND=0 — useful when running the test suite, which must not mail.
    stop = threading.Event()
    if os.environ.get("THC_REMIND", "1") != "0":
        threading.Thread(target=reminder_loop, args=(stop,), daemon=True,
                         name="reminders").start()
    else:
        sec.log("info", "reminder_loop_off")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sec.log("info", "shutdown")
    finally:
        stop.set()
        httpd.server_close()


if __name__ == "__main__":
    main()
