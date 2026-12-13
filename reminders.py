#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
reminders.py — the part of a CRM nobody sees until it fails: the thing that
wakes you up when a date has passed.

The site already stores two dates — a deal's `due`, a person's `next` — and a
task's `due` once the task form grows one. Until now they were decoration:
visible only if you happened to open the right page. This module turns them
into one daily email.

Design rules, in the order they matter:

  1. **Pure.** `collect()` takes items and a "today" and returns what to send.
     No network, no clock, no globals. Every rule below is testable by calling
     a function with three arguments.
  2. **Idempotent.** Sending the same day twice sends nothing the second time.
     The last-sent date is per account, so a retry after a crash is safe.
  3. **Quiet.** If the user is not behind, no mail. A reminder service that
     mails you when nothing is due is a reminder service you filter out.
  4. **One message per account.** Not one per item. Ten overdue deals is one
     email with ten lines, never ten emails.

No dependencies.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
from typing import Any

# How far ahead counts as "coming up". A week is long enough to act and short
# enough that the list stays a list.
HORIZON_DAYS = 7

# The digest is a nudge, not a report. Past this many lines we cut and say so.
MAX_LINES = 12

# A global floor so a bug in the loop cannot mail someone every minute.
MIN_GAP_HOURS = 20

STATE_FILE = os.environ.get("THC_REMIND_FILE", "")


# ------------------------------------------------------------------ dates ---
def parse_iso(value: Any) -> _dt.date | None:
    """'2026-12-15' -> date. Anything else -> None. Never raises."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) != 10 or v[4] != "-" or v[7] != "-":
        return None
    try:
        return _dt.date.fromisoformat(v)
    except ValueError:
        return None


def classify(iso: Any, today: _dt.date) -> tuple[str, int] | None:
    """Return (bucket, days) where days is negative when overdue.

    bucket is one of: 'overdue', 'today', 'soon'. Anything past the horizon,
    in the past beyond reason, or unparseable is None — not every date is a
    reminder.
    """
    d = parse_iso(iso)
    if d is None:
        return None
    delta = (d - today).days
    if delta < -365:          # a typo from 2019 is not a reminder
        return None
    if delta < 0:
        return ("overdue", delta)
    if delta == 0:
        return ("today", 0)
    if delta <= HORIZON_DAYS:
        return ("soon", delta)
    return None


# ---------------------------------------------------------------- collect ---
def _who(kind: str, item: dict) -> dict:
    """Normalize the three kinds into one line shape.

    A line is: what, which kind, how many days, and the id needed to open it.
    The email is generated from these lines; nothing else in the module knows
    what a deal or a task looks like.
    """
    title = (item.get("title") or "").strip() or "—"
    sub = ""
    if kind == "deal":
        if item.get("value"):
            sub = "$" + format(int(item["value"]), ",")
        if item.get("stage"):
            sub = (sub + " · " if sub else "") + str(item["stage"])
    elif kind == "person":
        sub = (item.get("company") or item.get("role") or "").strip()
    elif kind == "task":
        p = item.get("priority")
        sub = {"high": "بالا", "medium": "متوسط", "low": "پایین"}.get(p or "", "")
    return {"id": item.get("id") or "", "title": title,
            "kind": kind, "sub": sub}


def collect(items: dict[str, list], today: _dt.date) -> dict:
    """items = {'deals': [...], 'people': [...], 'tasks': [...]}

    Returns {'overdue': [line], 'today': [line], 'soon': [line]}
    where line = {id, title, kind, sub, iso, days}.

    Rules that are easy to get wrong and are therefore explicit here:
      · a won or lost deal is finished — a due date on it is history
      · a done task is done, same reasoning
      · a person with no `next` is not a reminder
      · an item with an unparseable date is skipped, not guessed
    """
    out: dict[str, list] = {"overdue": [], "today": [], "soon": []}

    for key, kind in (("deals", "deal"), ("people", "person"), ("tasks", "task")):
        for it in items.get(key) or []:
            if not isinstance(it, dict):
                continue
            if kind == "deal" and (it.get("stage") or "lead") in ("won", "lost"):
                continue
            if kind == "task" and (it.get("status") or "todo") == "done":
                continue
            iso = it.get("due") if kind != "person" else it.get("next")
            hit = classify(iso, today)
            if hit is None:
                continue
            bucket, days = hit
            line = _who(kind, it)
            line.update({"iso": parse_iso(iso).isoformat(), "days": days})
            out[bucket].append(line)

    # most urgent first inside each bucket
    out["overdue"].sort(key=lambda x: x["days"])          # -9 before -1
    out["soon"].sort(key=lambda x: x["days"])             # 1 before 7
    out["today"].sort(key=lambda x: x["title"])
    return out


def is_empty(bundle: dict) -> bool:
    return not any(bundle.get(k) for k in ("overdue", "today", "soon"))


def total(bundle: dict) -> int:
    return sum(len(bundle.get(k) or []) for k in ("overdue", "today", "soon"))


# ------------------------------------------------------------------ render ---
_MONTHS_FA = ("ژانویه", "فوریه", "مارس", "آپریل", "مه", "ژوئن",
              "ژوئیه", "اوت", "سپتامبر", "اکتبر", "نوامبر", "دسامبر")
KIND_FA = {"deal": "معامله", "person": "شخص", "task": "کار", "meeting": "جلسه"}


def fa_num(n: int) -> str:
    return str(n).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def human_date(iso: str) -> str:
    d = parse_iso(iso)
    if d is None:
        return iso
    return f"{fa_num(d.day)} {_MONTHS_FA[d.month - 1]}"


def when(days: int) -> str:
    if days < 0:
        return f"{fa_num(-days)} روز عقب‌افتاده"
    if days == 0:
        return "امروز"
    if days == 1:
        return "فردا"
    return f"{fa_num(days)} روز دیگر"


def render(bundle: dict, name: str = "") -> tuple[str, str, str]:
    """Build (subject, text, html). The HTML is deliberately plain: one column,
    inline styles, no images — it has to look right in Gmail's mobile client,
    not in a browser."""
    n = total(bundle)
    who = f" {name}" if name else ""
    subject = f"{fa_num(n)} یادآور — THE HUMAN CODE"

    sections = (("overdue", "عقب‌افتاده", "#c2564a"),
                ("today", "امروز", "#c9a227"),
                ("soon", f"تا {fa_num(HORIZON_DAYS)} روز آینده", "#7fb0d8"))

    text_parts = [f"سلام{who}،", ""]
    html_rows = []
    shown = 0
    for key, label, color in sections:
        lines = bundle.get(key) or []
        if not lines:
            continue
        text_parts.append(f"— {label} —")
        html_rows.append(
            f'<tr><td style="padding:18px 0 6px;font:600 13px/1.4 Tahoma,sans-serif;'
            f'color:{color}">{label}</td></tr>')
        for ln in lines:
            if shown >= MAX_LINES:
                break
            shown += 1
            text_parts.append(f"  · {ln['title']}  ({KIND_FA.get(ln['kind'], ln['kind'])}"
                              f" · {when(ln['days'])})")
            sub = f" — {ln['sub']}" if ln["sub"] else ""
            html_rows.append(
                '<tr><td style="padding:7px 0;border-bottom:1px solid #1e2530;'
                'font:400 13px/1.6 Tahoma,sans-serif;color:#e6e9ee">'
                f'<span style="display:inline-block;width:6px;height:6px;border-radius:50%;'
                f'background:{color};margin-inline-end:8px"></span>{_esc(ln["title"])}'
                f'<span style="color:#8b95a3;font-size:11px"> — {KIND_FA.get(ln["kind"], ln["kind"])}'
                f' · {_esc(when(ln["days"]))}{_esc(sub)}</span></td></tr>')
        text_parts.append("")
    if n > shown:
        text_parts.append(f"و {fa_num(n - shown)} مورد دیگر در سایت.")
        html_rows.append(f'<tr><td style="padding:12px 0;color:#8b95a3;'
                         f'font:400 12px Tahoma,sans-serif">و {fa_num(n - shown)} مورد دیگر در سایت.</td></tr>')

    text_parts += ["", "باز کن: https://thehumancode.studio", "", "— THE HUMAN CODE"]
    html = (
        '<!doctype html><html dir="rtl" lang="fa"><body style="margin:0;padding:0;background:#0b0e13">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="background:#0b0e13;padding:28px 16px"><tr><td align="center">'
        '<table role="presentation" width="560" cellpadding="0" cellspacing="0" '
        'style="max-width:560px;width:100%;background:#12161d;border:1px solid #1e2530;'
        'border-radius:10px;padding:26px 28px">'
        '<tr><td style="font:700 12px Tahoma,sans-serif;letter-spacing:.14em;color:#b99a64;'
        'padding-bottom:4px">THE HUMAN CODE</td></tr>'
        f'<tr><td style="font:400 19px/1.4 Tahoma,sans-serif;color:#f2f4f8;padding-bottom:2px">'
        f'{fa_num(n)} یادآور</td></tr>'
        '<tr><td style="font:400 12px Tahoma,sans-serif;color:#8b95a3;padding-bottom:6px">'
        'این‌ها تاریخ دارند و از تاریخ گذشته یا نزدیک است.</td></tr>'
        + "".join(html_rows) +
        '<tr><td style="padding-top:22px"><a href="https://thehumancode.studio" '
        'style="display:inline-block;background:#b99a64;color:#0b0e13;text-decoration:none;'
        'font:700 13px Tahoma,sans-serif;padding:10px 18px;border-radius:6px">باز کردن سایت</a></td></tr>'
        '<tr><td style="padding-top:20px;border-top:1px solid #1e2530;font:400 11px Tahoma,sans-serif;'
        'color:#5d6572">یک ایمیل در روز، فقط وقتی چیزی سررسیده باشد.</td></tr>'
        '</table></td></tr></table></body></html>'
    )
    return subject, "\n".join(text_parts), html


def _esc(s: Any) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


# ------------------------------------------------------------------- state ---
class State:
    """Per-account 'when did we last mail this person'.

    Local mode: one JSON file. Cloud mode: a row in ws_settings, written by
    server.py — this class only handles the local case and the shape.
    """

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()

    def load(self) -> dict:
        if not self.path or not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save(self, data: dict) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)

    def last_sent(self, key: str) -> str:
        return (self.load().get(key) or {}).get("at", "")

    def mark_sent(self, key: str, when_iso: str) -> None:
        with self.lock:
            d = self.load()
            d[key] = {"at": when_iso}
            self.save(d)


def should_send(last_sent_at: str, now: _dt.datetime, gap_hours: int = MIN_GAP_HOURS) -> bool:
    """True when this account has not been mailed within the gap.

    A date-only stamp — which is what the database stores, one row per day —
    means "already mailed on that calendar day", so the rule is simply: a
    different day sends, the same day does not. That is the behaviour a user
    expects ("one email a day") and it cannot be defeated by the clock being
    off by an hour or two between the server and Postgres.

    A full timestamp still gets the hour gap, for the local JSON state file.
    """
    if not last_sent_at:
        return True
    if len(last_sent_at) == 10:
        d = parse_iso(last_sent_at)
        if d is None:
            return True
        return d != now.date()
    try:
        last = _dt.datetime.fromisoformat(last_sent_at.replace("Z", "+00:00"))
        if last.tzinfo is not None:
            last = last.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    except ValueError:
        return True
    return (now - last).total_seconds() >= gap_hours * 3600


def attempt(now: _dt.datetime | None = None) -> dict:
    """Called by the scheduler each tick. Returns a small summary for the log.

    Kept tiny on purpose: the actual gathering of items belongs to server.py,
    which is the only thing that knows how to talk to Supabase.
    """
    return {"ok": True, "at": (now or _dt.datetime.utcnow()).isoformat(timespec="seconds")}
