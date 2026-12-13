#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gmail_relay.py — a zero-cost mail provider that needs no DNS and no domain.

Why this exists
---------------
Resend, without a verified domain, will only deliver to the account owner's own
address. Every other recipient is refused with 403. A new domain costs money,
and free subdomain registries (dpdns.org, eu.org) need a KYC-signup that only
the human can complete. So for a public signup that must cost exactly nothing,
the sender itself has to be a real mailbox — and the account already has one.

How it works
------------
    someone signs up  →  code is generated here
                      →  we put the code in an email to *the owner's* Gmail
                      →  the Gmail API (not SMTP) sends it to the signup address

The Gmail API is used instead of smtp.gmail.com on purpose: app passwords are a
single credential with full SMTP power over the whole mailbox, and Google
revokes them whenever the account password changes. A refresh token scoped to
`gmail.send` can only send, and does not break on a password change.

Getting the refresh token (one time, ~3 minutes)
-----------------------------------------------
  1. console.cloud.google.com → new project → APIs & Services → Library →
     enable "Gmail API"
  2. OAuth consent screen → External → add your address as a test user
  3. Credentials → Create credentials → OAuth client ID → Desktop app
     → copy the client ID and secret
  4. python3 gmail_relay.py authorize      (prints a URL, you paste back a code)
     The script asks only for https://www.googleapis.com/auth/gmail.send

Then set:
    THC_GMAIL_CLIENT_ID=...
    THC_GMAIL_CLIENT_SECRET=...
    THC_GMAIL_REFRESH_TOKEN=...
    THC_GMAIL_SENDER=gymnft0@gmail.com
"""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

UA = "the-human-code/1.0 (+https://thehumancode.studio)"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SCOPE = "https://www.googleapis.com/auth/gmail.send"


# ------------------------------------------------------------- credentials ---
def _cfg() -> tuple[str, str, str, str]:
    return (os.environ.get("THC_GMAIL_CLIENT_ID", ""),
            os.environ.get("THC_GMAIL_CLIENT_SECRET", ""),
            os.environ.get("THC_GMAIL_REFRESH_TOKEN", ""),
            os.environ.get("THC_GMAIL_SENDER", ""))


def configured() -> bool:
    cid, sec, ref, snd = _cfg()
    return bool(cid and sec and ref and snd)


def _access_token() -> str:
    cid, sec, ref, _ = _cfg()
    body = urllib.parse.urlencode({
        "client_id": cid, "client_secret": sec,
        "refresh_token": ref, "grant_type": "refresh_token"}).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())["access_token"]
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:200]
        raise MailError(f"gmail_auth {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise MailError("gmail_auth unreachable") from e


class MailError(Exception):
    pass


# ------------------------------------------------------------------- send ---
def send(to_email: str, subject: str, text: str, html: str,
         sender_name: str = "THE HUMAN CODE") -> str:
    """Send one message through Gmail. Returns a provider tag."""
    if not configured():
        raise MailError("gmail_not_configured")
    _, _, _, sender = _cfg()

    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    body = json.dumps({"raw": raw}).encode()
    req = urllib.request.Request(
        SEND_URL, data=body, method="POST",
        headers={"Authorization": "Bearer " + _access_token(),
                 "Content-Type": "application/json",
                 "User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read() or b"{}")
            return "gmail:" + str(d.get("id", ""))[:16]
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:200]
        if e.code == 401:
            raise MailError("gmail_token_invalid") from e
        if e.code == 403:
            raise MailError("gmail_quota") from e
        raise MailError(f"gmail {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise MailError("gmail unreachable") from e


# -------------------------------------------------------------- authorize ---
#
# Google killed the "oob" (out-of-band) flow in 2022, so a script cannot just
# print a code box any more. The flow that still works for a desktop client:
#
#   1. open the consent URL
#   2. approve; the browser is sent to http://127.0.0.1:8765/?code=... and shows
#      "site can't be reached" — that is expected, the code is in the address bar
#   3. paste that whole address back here; the exchange happens server-side
#
# Step 2 is why this must be a copy-paste flow: the browser is on your machine,
# this script runs in the sandbox, and only the pasted string crosses over.
REDIRECT = "http://127.0.0.1:8765"


def auth_url(client_id: str) -> str:
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",     # forces a refresh_token even on re-approval
    })


def _extract_code(pasted: str) -> str:
    pasted = pasted.strip()
    if not pasted:
        return ""
    if "code=" in pasted:
        q = urllib.parse.urlparse(pasted).query or pasted.split("?", 1)[-1]
        return (urllib.parse.parse_qs(q).get("code") or [""])[0]
    return pasted                       # already a bare code


def authorize() -> None:
    """One-time: turn client id/secret into a refresh token."""
    cid = os.environ.get("THC_GMAIL_CLIENT_ID", "").strip()
    sec = os.environ.get("THC_GMAIL_CLIENT_SECRET", "").strip()
    if not cid:
        cid = input("client id: ").strip()
    if not sec:
        sec = input("client secret: ").strip()

    print("\n" + "=" * 74)
    print("STEP 1 — open this in the browser that is signed in to the Gmail")
    print("         account you want to send from:\n")
    print(auth_url(cid))
    print("\n" + "=" * 74)
    print("STEP 2 — approve. Google sends you to http://127.0.0.1:8765/?code=...")
    print("         The page will say it cannot be reached. That is fine.")
    print("         Copy the WHOLE address bar and paste it below.")
    print("=" * 74 + "\n")

    pasted = input("paste the redirect URL (or just the code): ").strip()
    code = _extract_code(pasted)
    if not code:
        print("\nNo code found in what was pasted. Nothing was changed.")
        return

    body = urllib.parse.urlencode({
        "code": code, "client_id": cid, "client_secret": sec,
        "redirect_uri": REDIRECT,
        "grant_type": "authorization_code"}).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "User-Agent": UA})
    try:
        d = json.loads(urllib.request.urlopen(req, timeout=25).read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        print(f"\n✗ exchange failed ({e.code}): {detail[:300]}")
        if "invalid_grant" in detail:
            print("\n  The code was already used, or took too long. Run authorize again.")
        elif "redirect_uri_mismatch" in detail:
            print(f"\n  Add exactly {REDIRECT} to the OAuth client's authorised")
            print("  redirect URIs in the Google Cloud console, then try again.")
        return

    ref = d.get("refresh_token")
    if not ref:
        print("\n✗ No refresh_token came back. Google only sends it on first consent.")
        print("  Revoke the app at myaccount.google.com/permissions, then run again.")
        return

    print("\n" + "=" * 74)
    print("✓ DONE — paste these three lines to me, or keep them as secrets:\n")
    print("THC_GMAIL_CLIENT_ID=" + cid)
    print("THC_GMAIL_CLIENT_SECRET=" + sec)
    print("THC_GMAIL_REFRESH_TOKEN=" + ref)
    print("THC_GMAIL_SENDER=<the gmail address you approved with>")
    print("=" * 74)
    print("\nVerify with:  python3 gmail_relay.py your@email.com")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "authorize":
        authorize()
    elif len(sys.argv) > 1 and sys.argv[1] == "url":
        cid = (sys.argv[2] if len(sys.argv) > 2
               else os.environ.get("THC_GMAIL_CLIENT_ID", ""))
        if not cid:
            print("usage: python3 gmail_relay.py url <client-id>")
        else:
            print(auth_url(cid))
    elif len(sys.argv) > 1:
        to = sys.argv[1]
        try:
            print("sent:", send(to, "THE HUMAN CODE — تست",
                                "اگر این را می‌بینی، ارسال با جیمیل کار می‌کند.",
                                "<p dir='rtl'>اگر این را می‌بینی، ارسال با جیمیل کار می‌کند.</p>"))
        except MailError as e:
            print("failed:", e)
    else:
        print(__doc__)
        print("configured:", "yes" if configured() else "NO")
