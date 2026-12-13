#!/usr/bin/env python3
"""
One-time import: workspace.json  ->  Supabase (under one owner account).

    python3 migrate_to_supabase.py you@example.com 'your-password'

Reads supabase.json for the project URL + anon key (written by
setup_supabase.py). Every local note/doc/task/database/… is inserted as a row
in ws_items with kind set, so the UI sees the same shape it saw before.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONF = json.loads((ROOT / "supabase.json").read_text(encoding="utf-8"))
URL = CONF["url"].rstrip("/")
ANON = CONF["anon_key"]

KINDS = {"notes": "note", "docs": "doc", "tasks": "task", "databases": "database",
         "people": "person", "deals": "deal", "meetings": "meeting", "media": "media"}
RESERVED = {"id", "title", "body", "status", "priority", "tags", "pinned",
            "created", "updated", "kind"}


def call(path, method="GET", body=None, token=None, prefer=None):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    h = {"apikey": ANON, "Content-Type": "application/json",
         "Authorization": f"Bearer {token or ANON}"}
    if prefer:
        h["Prefer"] = prefer
    req = urllib.request.Request(URL + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:400]


def login(email: str, password: str) -> str:
    st, res = call("/auth/v1/token?grant_type=password", "POST",
                   {"email": email, "password": password})
    if st != 200:
        st, res = call("/auth/v1/signup", "POST", {"email": email, "password": password})
    if st != 200:
        raise SystemExit(f"auth failed ({st}): {res}")
    return res["access_token"]


def to_row(kind_key: str, item: dict) -> dict:
    data = {k: v for k, v in item.items() if k not in RESERVED}
    return {
        "kind": KINDS[kind_key],
        "title": item.get("title") or item.get("name") or "",
        "body": item.get("body") or item.get("summary") or "",
        "status": item.get("status") or "todo",
        "priority": item.get("priority") or "low",
        "tags": item.get("tags") if isinstance(item.get("tags"), list) else [],
        "pinned": bool(item.get("pinned")),
        "data": data,
    }


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit("usage: migrate_to_supabase.py <email> <password>")
    email, password = sys.argv[1], sys.argv[2]
    token = login(email, password)
    print("signed in")

    db = json.loads((ROOT / "workspace.json").read_text(encoding="utf-8"))

    # idempotent: clear what this account already has
    st, _ = call("/rest/v1/ws_items?id=not.is.null", "DELETE", token=token)
    print("cleared old rows:", st)

    total = 0
    for kind_key, kind in KINDS.items():
        items = db.get(kind_key) or []
        if not items:
            continue
        rows = [to_row(kind_key, it) for it in items]
        st, res = call("/rest/v1/ws_items", "POST", rows, token=token,
                       prefer="return=minimal")
        print(f"  {kind_key:10s} {len(items):3d} -> HTTP {st}")
        total += len(items) if st in (201, 200) else 0

    # trends live in ws_settings
    trends = db.get("trends") or {}
    if trends:
        st, _ = call("/rest/v1/ws_settings", "POST",
                     {"trends": trends}, token=token,
                     prefer="resolution=merge-duplicates,return=minimal")
        print("  trends      ok ->", st)

    print(f"\nmigrated {total} items")
    st, res = call("/rest/v1/ws_items?select=kind", token=token)
    if st == 200:
        counts: dict[str, int] = {}
        for r in res:
            counts[r["kind"]] = counts.get(r["kind"], 0) + 1
        print("server-side counts:", counts)


if __name__ == "__main__":
    main()
