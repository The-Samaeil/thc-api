#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
resend_domain.py — set up the sending domain in Resend, end to end.

Needs a key with FULL ACCESS. The sending-only key gets 401 on /domains by
design, so every step below would fail with a confusing error.

    python3 resend_domain.py list
    python3 resend_domain.py add thehumancode.studio --region eu-west-1
    python3 resend_domain.py records thehumancode.studio
    python3 resend_domain.py watch thehumancode.studio
    python3 resend_domain.py test you@example.com

Reads the key from THC_RESEND_KEY (never from argv — it would land in history).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://api.resend.com"
UA = "the-human-code/1.0 (+https://thehumancode.studio)"


def _key() -> str:
    k = os.environ.get("THC_RESEND_KEY", "")
    if not k:
        sys.exit("THC_RESEND_KEY is not set")
    return k


def call(path: str, method: str = "GET", body: dict | None = None) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Authorization": "Bearer " + _key(),
                 "Content-Type": "application/json",
                 "User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def _explain(code: int, payload) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    if code == 401 and "restricted" in text.lower():
        print("\n  ✗ This key only has SEND permission.")
        print("    Dashboard → API Keys → Create → permission: Full access")
        print("    A sending key cannot touch /domains, by design.")
    elif code == 401:
        print("\n  ✗ The key was rejected. Check it was copied whole and not revoked.")
    elif code == 403:
        print("\n  ✗", text[:200])
    elif code == 422:
        print("\n  ✗ Resend refused the value:", text[:200])
    else:
        print(f"\n  ✗ HTTP {code}: {text[:300]}")


# ------------------------------------------------------------------ list ---
def cmd_list() -> int:
    code, d = call("/domains")
    if code != 200:
        _explain(code, d)
        return 1
    rows = d.get("data", d if isinstance(d, list) else [])
    if not rows:
        print("No domains yet.  →  python3 resend_domain.py add thehumancode.studio")
        return 0
    print(f"{'name':34} {'status':12} {'region':12} id")
    for x in rows:
        print(f"{x.get('name',''):34} {x.get('status',''):12} "
              f"{x.get('region',''):12} {x.get('id','')}")
    return 0


# -------------------------------------------------------------------- add ---
def cmd_add(name: str, region: str) -> int:
    code, d = call("/domains", "POST", {"name": name, "region": region})
    if code not in (200, 201):
        # already there? then just show it
        c2, d2 = call("/domains")
        if c2 == 200:
            for x in (d2.get("data") or []):
                if x.get("name") == name:
                    print(f"Domain {name} already exists (status: {x.get('status')}).")
                    return cmd_records(name)
        _explain(code, d)
        return 1
    print(f"Added {name} in {region}. Status: {d.get('status','pending')}")
    print(f"id: {d.get('id','')}\n")
    return cmd_records(name, d)


# ---------------------------------------------------------------- records ---
def _print_records(rows: list) -> None:
    if not rows:
        print("  (Resend returned no records — open the dashboard, the values are there.)")
        return
    print("  Add these at your DNS provider. Copy the VALUE from this output —\n"
          "  every account gets different values, so a value from a blog post\n"
          "  or from another project will not verify.\n")
    for r in rows:
        print(f"  type   {r.get('type','')}")
        print(f"  name   {r.get('name','')}")
        print(f"  value  {r.get('value','')}")
        if r.get("priority") is not None:
            print(f"  prio   {r.get('priority')}")
        print(f"  ttl    {r.get('ttl','Auto')}")
        print(f"  status {r.get('status','')}")
        print()
    print("  Cloudflare users: set the proxy to DNS-only (grey cloud), not orange.")


def cmd_records(name: str, preloaded: dict | None = None) -> int:
    if preloaded and preloaded.get("records"):
        _print_records(preloaded["records"])
        return 0
    code, d = call(f"/domains/{name}")
    if code != 200:
        _explain(code, d)
        return 1
    print(f"{name}: status {d.get('status','unknown')}  region {d.get('region','')}\n")
    _print_records(d.get("records") or [])
    return 0


# ------------------------------------------------------------------ watch ---
def cmd_watch(name: str, every: int = 20, limit: int = 30) -> int:
    print(f"Watching {name} — DNS usually lands in 15 minutes, worst case 72 hours.\n")
    for i in range(limit):
        code, d = call(f"/domains/{name}/verify", "POST")
        if code not in (200, 201, 204):
            # some plans verify via GET only; fall back
            code, d = call(f"/domains/{name}")
            if code != 200:
                _explain(code, d)
                return 1
        c2, d2 = call(f"/domains/{name}")
        status = (d2 or {}).get("status", "?")
        stamp = time.strftime("%H:%M:%S")
        print(f"  [{stamp}] {status}")
        if status == "verified":
            print(f"\n  ✓ {name} is verified. Now set:")
            print(f'    THC_MAIL_FROM="THE HUMAN CODE <login@{name}>"')
            return 0
        if i < limit - 1:
            time.sleep(every)
    print("\n  Still pending. DNS can take up to 72h; run this again later.")
    return 1


# ------------------------------------------------------------------- test ---
def cmd_test(to: str, frm: str | None = None) -> int:
    sender = frm or os.environ.get("THC_MAIL_FROM", "THE HUMAN CODE <login@thehumancode.studio>")
    body = {"from": sender, "to": [to],
            "subject": "THE HUMAN CODE — تست ارسال",
            "text": "اگر این را می‌بینی، دامنه تأیید شده و هر کسی می‌تواند ثبت‌نام کند.",
            "html": "<div style='font-family:Tahoma' dir='rtl'><h2>دامنه وصل شد ✓</h2>"
                    "<p>حالا ثبت‌نام با کد برای هر ایمیلی کار می‌کند.</p></div>"}
    code, d = call("/emails", "POST", body)
    if code == 200:
        left = "?"
        print(f"✓ sent from {sender} to {to}  id={d.get('id','')}")
        return 0
    if code == 403:
        txt = d if isinstance(d, str) else json.dumps(d)
        if "not verified" in txt:
            print("✗ Domain not verified yet. Run: python3 resend_domain.py watch thehumancode.studio")
        elif "own email address" in txt:
            print("✗ Still on the resend.dev test sender — verify the domain first.")
        else:
            _explain(code, d)
        return 1
    _explain(code, d)
    return 1


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd, *rest = argv[1:]
    if cmd == "list":
        return cmd_list()
    if cmd == "add":
        if not rest:
            sys.exit("usage: add <domain> [--region eu-west-1]")
        region = "eu-west-1"
        if "--region" in rest:
            region = rest[rest.index("--region") + 1]
        return cmd_add(rest[0], region)
    if cmd == "records":
        return cmd_records(rest[0])
    if cmd == "watch":
        return cmd_watch(rest[0])
    if cmd == "test":
        return cmd_test(rest[0], rest[1] if len(rest) > 1 else None)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
