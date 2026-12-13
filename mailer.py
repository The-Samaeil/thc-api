#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mailer.py — sends the 6-digit login code through YOUR OWN SMTP.

Why this exists
---------------
Supabase's built-in email sender is capped at about 2 messages per hour on the
free plan. A public signup that depends on it stops working after the third
person. Resend's free tier gives 100/day; Brevo gives 300/day. Both are SMTP,
both are free, and both make the email come from your own domain.

    SUPABASE_MAILER_URL  https://api.resend.com/emails   (or smtp fallback)
    SUPABASE_MAILER_KEY  re_...                          (Resend API key)

Design rule: this module never decides whether a code is valid. It only
delivers digits that the caller already generated and stored. The verification
still happens against Supabase, so RLS and sessions are untouched.
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

# ---------------------------------------------------------------- config ---
RESEND_URL = "https://api.resend.com/emails"

SMTP_HOST = os.environ.get("THC_SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("THC_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("THC_SMTP_USER", "")
SMTP_PASS = os.environ.get("THC_SMTP_PASS", "")
MAIL_FROM = os.environ.get("THC_MAIL_FROM", "THE HUMAN CODE <login@thehumancode.studio>")
REPLY_TO = os.environ.get("THC_MAIL_REPLY_TO", "")


def _resend_key() -> str:
    return os.environ.get("THC_RESEND_KEY", "")


def configured() -> str:
    """Which provider will actually deliver.

    Set THC_MAIL_PROVIDER to force one; otherwise the first that is set up wins.

    resend  — best deliverability, but without a *verified* domain it only
              reaches the account owner's own address, which is useless for
              public signup
    gmail   — a real mailbox over the Gmail API; no domain, reaches anyone
    smtp    — any relay, including smtp.gmail.com with an app password
    """
    forced = (os.environ.get("THC_MAIL_PROVIDER") or "").strip().lower()
    if forced in ("resend", "gmail", "smtp"):
        return forced

    if _resend_key():
        return "resend"
    try:
        import gmail_relay
        if gmail_relay.configured():
            return "gmail"
    except Exception:
        pass
    if SMTP_HOST and SMTP_USER and SMTP_PASS:
        return "smtp"
    return ""


def _effective_from() -> str:
    """Gmail rewrites (or refuses) a From: that is not the authenticated user,
    so when the relay is Gmail and MAIL_FROM names another domain, send from the
    mailbox itself and keep the brand in the display name."""
    if "gmail.com" in SMTP_HOST and SMTP_USER and SMTP_USER not in MAIL_FROM:
        return f"THE HUMAN CODE <{SMTP_USER}>"
    return MAIL_FROM


# ------------------------------------------------------------- templates ---
SUBJECT = "کد ورود شما به {brand}"

TEXT = """\
{brand}

کد ورود شما: {code}

این کد تا {minutes} دقیقه معتبر است و فقط یک بار استفاده می‌شود.
اگر تو درخواستش ندادی، این ایمیل را نادیده بگیر — حسابی ساخته نمی‌شود.
"""

HTML = """\
<!doctype html><html dir="rtl" lang="fa"><body style="margin:0;padding:0;background:#f5f2ec">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background:#f5f2ec;padding:40px 16px">
<tr><td align="center">
  <table role="presentation" cellpadding="0" cellspacing="0"
         style="max-width:460px;width:100%;background:#ffffff;border-radius:14px;
                border:1px solid #e7e1d5">
    <tr><td style="padding:34px 32px 28px;font-family:Tahoma,Arial,sans-serif">
      <div style="font-family:Georgia,serif;font-size:15px;letter-spacing:.16em;
                  color:#111;text-align:center">THE HUMAN CODE</div>
      <div style="height:1px;background:#e7e1d5;margin:22px 0 26px"></div>

      <p style="margin:0 0 8px;color:#6b6357;font-size:13px;text-align:center">
        کد ورود شما
      </p>
      <div style="direction:ltr;text-align:center;font-family:Consolas,monospace;
                  font-size:34px;letter-spacing:12px;font-weight:700;color:#0f0f0f;
                  padding:10px 0 6px">{code}</div>
      <p style="margin:18px 0 0;color:#8a8175;font-size:12.5px;line-height:1.9;text-align:center">
        تا {minutes} دقیقه معتبر است · فقط یک بار استفاده می‌شود
      </p>

      <div style="height:1px;background:#e7e1d5;margin:26px 0 18px"></div>
      <p style="margin:0;color:#a39a8c;font-size:11.5px;line-height:1.9;text-align:center">
        اگر این درخواست را ندادی، کاری لازم نیست —
        بدون این کد هیچ حسابی ساخته نمی‌شود.
      </p>
    </td></tr>
  </table>
</td></tr></table></body></html>
"""


def build(code: str, minutes: int = 10) -> tuple[str, str, str]:
    subject = SUBJECT.format(brand="THE HUMAN CODE")
    return (subject,
            TEXT.format(brand="THE HUMAN CODE", code=code, minutes=minutes),
            HTML.format(code=code, minutes=minutes))


# ---------------------------------------------------------------- send ---
class MailError(Exception):
    pass


def logger_note(remaining: str) -> None:
    """Daily quota left, in the app's own JSON log format."""
    import sys
    print(json.dumps({"level": "info", "event": "resend_daily_quota_left",
                      "remaining": remaining}), file=sys.stderr, flush=True)


def send_code(to_email: str, code: str, minutes: int = 10) -> str:
    """Deliver one code. Returns the provider used. Raises MailError on failure."""
    subject, text, html = build(code, minutes)
    provider = configured()
    if provider == "resend":
        return _send_resend(to_email, subject, text, html)
    if provider == "gmail":
        import gmail_relay
        try:
            return gmail_relay.send(to_email, subject, text, html)
        except gmail_relay.MailError as e:
            raise MailError(str(e)) from e
    if provider == "smtp":
        return _send_smtp(to_email, subject, text, html)
    raise MailError("no mail provider configured")


def send_plain(to_email: str, subject: str, text: str, html: str) -> str:
    """Deliver an arbitrary message — used by the reminder digest.

    send_code() is deliberately narrow: it only delivers digits. This one is
    the general door, kept in the same module so there is exactly one place
    that knows how mail leaves the process.
    """
    provider = configured()
    if provider == "resend":
        return _send_resend(to_email, subject, text, html)
    if provider == "gmail":
        import gmail_relay
        try:
            return gmail_relay.send(to_email, subject, text, html)
        except gmail_relay.MailError as e:
            raise MailError(str(e)) from e
    if provider == "smtp":
        return _send_smtp(to_email, subject, text, html)
    raise MailError("no mail provider configured")


def _send_resend(to_email: str, subject: str, text: str, html: str) -> str:
    body = json.dumps({
        "from": _effective_from(),
        "to": [to_email],
        "subject": subject,
        "text": text,
        "html": html,
        **({"reply_to": REPLY_TO} if REPLY_TO else {}),
    }).encode()
    req = urllib.request.Request(
        RESEND_URL, data=body, method="POST",
        headers={"Authorization": "Bearer " + _resend_key(),
                 "Content-Type": "application/json",
                 # Cloudflare in front of api.resend.com drops the default
                 # "Python-urllib" agent with 1010 — before Resend sees the
                 # request. Always identify the client.
                 "User-Agent": "the-human-code/1.0 (+https://thehumancode.studio)",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.loads(r.read() or b"{}")
            # Free plan exposes the remaining daily quota; log it so we can see
            # the wall coming instead of discovering it from a failed signup.
            left = r.headers.get("x-resend-daily-quota")
            if left is not None:
                try:
                    logger_note(left)
                except Exception:
                    pass
            return "resend:" + str(payload.get("id", ""))[:24]
    except urllib.error.HTTPError as e:
        # The one error that silently breaks public signup: without a verified
        # domain, Resend only delivers to the account owner's own address and
        # refuses every other recipient with 403. Surface it as its own case so
        # the operator is told what to fix, not just "mail failed".
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        if e.code == 403 and ("resend.dev" in body or "verify a domain" in body
                              or "testing emails" in body):
            raise MailError("resend_domain_unverified") from e
        if e.code == 429:
            raise MailError("resend_quota") from e
        # Never echo the provider's raw message back to a client — it can carry
        # the API key prefix or internal ids.
        raise MailError(f"resend {e.code}") from e
    except urllib.error.URLError as e:
        raise MailError("resend unreachable") from e


def _send_smtp(to_email: str, subject: str, text: str, html: str) -> str:
    msg = EmailMessage()
    msg["From"] = _effective_from()
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain="thehumancode.studio")
    if REPLY_TO:
        msg["Reply-To"] = REPLY_TO
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    ctx = ssl.create_default_context()
    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=20) as s:
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
                s.starttls(context=ctx)
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
        return "smtp"
    except smtplib.SMTPAuthenticationError as e:
        # 535-5.7.8 = wrong/revoked app password; 534 = 2FA on but no app password
        code = getattr(e, "smtp_code", 0)
        raise MailError(f"smtp_auth_{code}" if code else "smtp_auth") from e
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"smtp: {type(e).__name__}") from e


if __name__ == "__main__":
    # A tiny self-check you can run on the server to prove mail works.
    import sys
    if len(sys.argv) < 2:
        print("usage: python3 mailer.py you@example.com")
        print("provider:", configured() or "NOT CONFIGURED")
        sys.exit(2)
    who = sys.argv[1]
    try:
        print("sent via", send_code(who, "12345678"))
    except MailError as e:
        print("failed:", e)
        sys.exit(1)
