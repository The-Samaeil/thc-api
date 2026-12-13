#!/usr/bin/env python3
"""
Change the workspace password.

    python3 change_password.py old-password new-password

Uses Supabase Auth with the anon key, so it needs nothing but supabase.json.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONF = json.loads((ROOT / "supabase.json").read_text(encoding="utf-8"))
URL, ANON = CONF["url"].rstrip("/"), CONF["anon_key"]
EMAIL = "samaeil@thehumancode.studio"


def call(path, method="POST", body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"apikey": ANON, "Content-Type": "application/json",
         "Authorization": f"Bearer {token or ANON}"}
    req = urllib.request.Request(URL + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: change_password.py <old> <new>")
    old, new = sys.argv[1], sys.argv[2]
    if len(new) < 6:
        raise SystemExit("new password must be at least 6 characters")

    st, res = call("/auth/v1/token?grant_type=password",
                   body={"email": EMAIL, "password": old})
    if st != 200:
        raise SystemExit(f"old password rejected ({st}): {res}")
    token = res["access_token"]

    st, res = call("/auth/v1/user", "PUT", {"password": new}, token=token)
    if st != 200:
        raise SystemExit(f"update failed ({st}): {res}")
    print("password changed. update LOGIN.md so you don't lock yourself out.")


if __name__ == "__main__":
    main()
