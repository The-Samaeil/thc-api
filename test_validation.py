#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_validation.py — unit tests for the pure functions.

The security tests in test_security.py go through HTTP, which means in local
mode the auth code short-circuits at "supabase not configured" and never
reaches the validation we actually want to prove. These tests call the
functions directly, so the rules are tested rather than assumed.

    python3 test_validation.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import server
import security as sec
import reminders as rem
import files as fstore

FAILED = []
CHECKS = [0]


def check(name, got, want_starts_with=None, want_none=False):
    CHECKS[0] += 1
    if want_none:
        ok = got is None
        expect = "None (valid)"
    else:
        ok = isinstance(got, str) and got.startswith(want_starts_with)
        expect = f"error starting {want_starts_with!r}"
    if ok:
        print(f"  PASS  {name:44} {expect}")
    else:
        FAILED.append(name)
        print(f"  FAIL  {name:44} got {got!r}, wanted {expect}")


print("password / email policy")


def pw(email, password):
    return server._valid_credentials({"email": email, "password": password})


check("good password accepted",        pw("a@b.co", "correct-horse-battery"), want_none=True)
check("9 chars rejected",              pw("a@b.co", "short1234"), "رمز باید")
check("exactly 10 chars accepted",     pw("a@b.co", "1234567890"), want_none=True)
check("201 chars rejected",            pw("a@b.co", "x" * 201), "رمز بیش")
check("common password rejected",      pw("a@b.co", "password123"), "این رمز")
check("password built from email name",  pw("alice@b.co", "alicealice"), "رمز نمی")
check("password exactly the email name",  pw("alexandrina@b.co", "alexandrina"), "رمز نمی")
check("missing @ rejected",            pw("ab.co", "correct-horse-battery"), "ایمیل")
check("two @ rejected",                pw("a@b@c.co", "correct-horse-battery"), "ایمیل")
check("no TLD rejected",               pw("a@b", "correct-horse-battery"), "ایمیل")
check("space in email rejected",       pw("a b@c.co", "correct-horse-battery"), "ایمیل")
check("non-string password rejected",  pw("a@b.co", None), "رمز باید")

print("\nitem validation (sec.clean_item)")


def item(**kw):
    return sec.clean_item(kw)


out, err = item(title="ok")
check("valid item passes", err, want_none=True)

out, err = item(title=["list"])
check("title as list rejected", err, "title must")

out, err = item(title="ok", tags="notalist")
check("tags as string rejected", err, "tags must")

out, err = item(title="T" * 5000)
if err is None and len(out["title"]) == sec.MAX_TITLE:
    print(f"  PASS  {'long title clamped':44} {len(out['title'])} chars")
else:
    FAILED.append("clamp")
    print(f"  FAIL  {'long title clamped':44} {err or len(out.get('title',''))}")

out, err = item(title="ok", tags=[f"t{i}" for i in range(50)])
CHECKS[0] += 1
if err is None and len(out["tags"]) == sec.MAX_TAGS:
    print(f"  PASS  {'tag count clamped':44} {len(out['tags'])} tags")
else:
    FAILED.append("tag clamp")
    print(f"  FAIL  {'tag count clamped':44} {err or len(out.get('tags', []))}")

out, err = item(title="ok", tags=["a", 5, None, "b"])
CHECKS[0] += 1
if err is None and out["tags"] == ["a", "b"]:
    print(f"  PASS  {'non-string tags dropped':44} {out['tags']}")
else:
    FAILED.append("tag filter")
    print(f"  FAIL  {'non-string tags dropped':44} {err or out.get('tags')}")

out, err = item(title="ok", body="x" * (sec.MAX_BODY_TEXT + 1))
check("oversized body text rejected", err, "body too long")

print("\ncode flow (own mailer)")


def code_flow():
    """The whole point of this feature: a code that is generated here, mailed,
    and checked here — so it never depends on Supabase's 2/hour quota."""
    import os
    os.environ["THC_RESEND_KEY"] = "test"
    import importlib
    import mailer
    importlib.reload(mailer)
    captured = []
    mailer.send_code = lambda to, code, minutes=10: captured.append((to, code)) or "test"
    # never touch the network in a unit test: prove *our* logic, not Supabase's
    def fake_sb(path, method="GET", body=None, **kw):
        if "thc_begin_code_login" in path:
            return {"ok": True, "temp_password": "z-temp", "created": True}
        if "thc_end_code_login" in path:
            return {"ok": True, "restored": False}
        return {"access_token": "test-token", "expires_in": 3600,
                "user": {"email": "a@example.com"}}
    server.sb = fake_sb
    server.sbrpc = fake_sb
    try:
        st, payload = server._start_own_code("a@example.com")
        assert st == 200 and payload["sent"] is True, (st, payload)
        assert len(captured) == 1, captured
        to, code = captured[0]
        assert to == "a@example.com" and len(code) == 8 and code.isdigit(), (to, code)

        st, payload = server._finish_own_code("a@example.com", "00000000")
        assert st == 400, (st, payload)

        # correct code: consumes the pending row, then tries Supabase
        st, payload = server._finish_own_code("a@example.com", code)
        assert st in (200, 202, 409, 429), (st, payload)   # depends on Supabase reach
        st2, _ = server._finish_own_code("a@example.com", code)
        assert st2 == 400, "code was reusable"

        # attempts cap
        server._start_own_code("b@example.com")
        for i in range(5):
            st, _ = server._finish_own_code("b@example.com", "11111111")
            assert st == 400, (i, st)
        st, payload = server._finish_own_code("b@example.com", "11111111")
        assert st == 429, (st, payload)
        print(f"  PASS  {'code mailed, verified, single-use, capped':44} "
              f"code={code} tries=5→429")
    except AssertionError as e:
        CHECKS[0] += 1
        FAILED.append("code flow")
        print(f"  FAIL  {'code flow':44} {e}")
    finally:
        CHECKS[0] += 1


code_flow()

print("\nrate limiter")


def rl():
    lim = sec.RateLimiter()
    lim.MULT = 1
    allowed = sum(1 for _ in range(10) if lim.check("login", "ip:1.2.3.4")[0])
    blocked_key = lim.check("login", "ip:1.2.3.4")[0]
    other_key = lim.check("login", "ip:9.9.9.9")[0]
    buckets_differ = lim.check("write", "ip:1.2.3.4")[0]
    CHECKS[0] += 1
    ok = allowed == 5 and blocked_key is False and other_key is True and buckets_differ is True
    if ok:
        print(f"  PASS  {'5 allowed, 6th blocked, other IP free':44} "
              f"{allowed}/5, blocked={not blocked_key}, other={other_key}")
    else:
        FAILED.append("rate limit")
        print(f"  FAIL  {'rate limit logic':44} allowed={allowed} "
              f"blocked={blocked_key} other={other_key} bucket={buckets_differ}")


rl()

total = sum(1 for line in open(__file__, encoding="utf-8") if line.strip().startswith(("check(", "        FAILED.append")))
# count is derived from results, not the file


# --------------------------------------------------------------- media ----
print("\nvideo engine")

def video_checks():
    import video
    ok = 0
    # the SRT we generate must be exactly the format libass expects
    srt = video.srt_from([{"start": 0, "end": 1.5, "text": "سلام"},
                          {"start": 2.25, "end": 3, "text": "دوم"}])
    want = "1\n00:00:00,000 --> 00:00:01,500\nسلام\n\n2\n00:00:02,250 --> 00:00:03,000\nدوم\n"
    CHECKS[0] += 1
    if srt != want:
        FAILED.append("srt format"); print(f"  FAIL  {'srt format':44} {srt!r}")
    else:
        print(f"  PASS  {'srt format':44} exact millisecond timings"); ok += 1

    # a cue with end <= start must be repaired, not passed through
    cues = video.clean_cues([{"start": 5, "end": 2, "text": "x"}])
    CHECKS[0] += 1
    if not cues or cues[0]["end"] <= cues[0]["start"]:
        FAILED.append("cue repair"); print(f"  FAIL  {'bad cue repaired':44} {cues}")
    else:
        print(f"  PASS  {'bad cue repaired':44} end forced past start"); ok += 1

    # cue text is single-line: newlines would break the SRT blocks
    cues = video.clean_cues([{"start": 0, "end": 1, "text": "a\nb\n\nc"}])
    CHECKS[0] += 1
    if len(cues) == 1 and cues[0]["text"] == "a b c":
        print(f"  PASS  {'cue text flattened':44} 'a b c'"); ok += 1
    else:
        FAILED.append("cue flatten"); print(f"  FAIL  {'cue text flattened':44} {cues}")

    # path guards: a crafted id must never become a path
    for bad in ["../../etc/passwd", "..%2f..", "", "a" * 200, "id with space"]:
        CHECKS[0] += 1
        try:
            video.clip_path("user1", bad); failed = True
        except video.VideoError:
            failed = False
        if failed:
            FAILED.append("path guard"); print(f"  FAIL  {'path guard':44} accepted {bad!r}")
        else:
            ok += 1
    print(f"  PASS  {'path guard':44} 5 bad ids refused")

    # signed urls: valid for one name, dead for another
    tok = video.sign("user-1234", "clip.mp4")
    CHECKS[0] += 1
    if video.verify("clip.mp4", tok) == "user-1234" and video.verify("other.mp4", tok) is None:
        print(f"  PASS  {'url signature':44} names one file only"); ok += 1
    else:
        FAILED.append("url signature"); print(f"  FAIL  {'url signature':44} mismatch")

    return ok

video_checks()

print("\ntrends")
def trend_checks():
    import trends
    ok = 0
    # matching must be word-aware: 'AI' inside 'said' is not a hit
    CHECKS[0] += 1
    if trends._mentions("he said it", "ai") is False:
        print(f"  PASS  {'substring is not a mention':44} 'ai' !∈ 'said'"); ok += 1
    else:
        FAILED.append("mention guard"); print(f"  FAIL  {'substring is not a mention':44}")
    CHECKS[0] += 1
    if trends._mentions("The AI boom", "AI") is True:
        print(f"  PASS  {'real mention found':44} 'AI' ∈ title"); ok += 1
    else:
        FAILED.append("mention find"); print(f"  FAIL  {'real mention found':44}")

    # RSS and Atom both parse
    rss = "<rss><channel><item><title>T1</title><link>u1</link></item></channel></rss>"
    atom = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T2</title><link href="u2"/></entry></feed>'
    CHECKS[0] += 1
    if [i["title"] for i in trends._items(rss)] == ["T1"] and \
       [i["title"] for i in trends._items(atom)] == ["T2"]:
        print(f"  PASS  {'rss and atom parse':44} both formats"); ok += 1
    else:
        FAILED.append("feed parse"); print(f"  FAIL  {'rss and atom parse':44}")

    # broken xml returns [], never an exception
    CHECKS[0] += 1
    if trends._items("<rss><channel") == []:
        print(f"  PASS  {'broken feed is empty':44} no traceback"); ok += 1
    else:
        FAILED.append("broken feed"); print(f"  FAIL  {'broken feed is empty':44}")
    return ok


# ---------------------------------------------------------------- CRM -------
def crm_checks():
    """The board trusts the API, so the API has to distrust the board."""
    ok = 0
    def chk(name, cond, extra=""):
        nonlocal ok
        CHECKS[0] += 1
        if cond:
            print(f"  PASS  {name:44} {extra}"); ok += 1
        else:
            FAILED.append(name); print(f"  FAIL  {name:44} {extra}")

    out, err = sec.clean_item({"title": "x", "stage": "banana"})
    chk("unknown stage falls back to lead", not err and out["stage"] == "lead", out.get("stage", ""))

    for stg in sec.DEAL_STAGES:
        out, _ = sec.clean_item({"title": "x", "stage": stg})
        chk(f"stage {stg} survives", out["stage"] == stg)

    out, _ = sec.clean_item({"title": "x", "value": -5000})
    chk("negative value clamps to 0", out["value"] == 0)
    out, _ = sec.clean_item({"title": "x", "value": 10 ** 15})
    chk("absurd value clamps", out["value"] == sec.MAX_DEAL_VALUE)
    out, _ = sec.clean_item({"title": "x", "value": "abc"})
    chk("non-numeric value becomes 0", out["value"] == 0)
    out, _ = sec.clean_item({"title": "x", "value": 2499.7})
    chk("float value truncates", out["value"] == 2499)

    out, _ = sec.clean_item({"title": "x", "due": "1403/09/20"})
    chk("jalali date is rejected", out["due"] == "")
    out, _ = sec.clean_item({"title": "x", "due": "2026-12-15"})
    chk("iso date survives", out["due"] == "2026-12-15")
    out, _ = sec.clean_item({"title": "x", "next": "tomorrow"})
    chk("free text date is rejected", out["next"] == "")

    out, _ = sec.clean_item({"title": "x", "email": "not-an-email"})
    chk("bad email is dropped", out["email"] == "")
    out, _ = sec.clean_item({"title": "x", "email": "a@b.co"})
    chk("real email survives", out["email"] == "a@b.co")
    out, _ = sec.clean_item({"title": "x", "email": "a@b"})
    chk("email without tld is dropped", out["email"] == "")

    out, _ = sec.clean_item({"title": "x", "company": "A" * 500})
    chk("company clamps to 120", len(out["company"]) == 120, str(len(out["company"])))
    out, _ = sec.clean_item({"title": "x", "role": 42})
    chk("non-string role is dropped", "role" not in out)
    out, _ = sec.clean_item({"title": "x", "note": "n" * 3000})
    chk("note clamps to 2000", len(out["note"]) == 2000, str(len(out["note"])))

    # a deal must not smuggle a transcript-length blob through `note`
    out, _ = sec.clean_item({"title": "x", "note": "n" * 3_000, "stage": "won"})
    chk("note+stage together are safe", len(out["note"]) == 2000 and out["stage"] == "won")
    return ok

crm_checks()

trend_checks()

# ----------------------------------------------------------- reminders -------
def reminder_checks():
    """The digest decides who gets mail. Every rule here is one that would
    otherwise email someone who should not have been emailed."""
    import datetime as _dt
    ok = 0
    def chk(name, cond, extra=""):
        nonlocal ok
        CHECKS[0] += 1
        if cond:
            print(f"  PASS  {name:44} {extra}"); ok += 1
        else:
            FAILED.append(name); print(f"  FAIL  {name:44} {extra}")

    T = _dt.date(2026, 12, 13)

    # --- parsing
    chk("iso date parses", rem.parse_iso("2026-12-15") == _dt.date(2026, 12, 15))
    chk("jalali does not parse", rem.parse_iso("1403/09/20") is None)
    chk("empty does not parse", rem.parse_iso("") is None)
    chk("garbage does not parse", rem.parse_iso("tomorrow") is None)
    chk("non-string does not parse", rem.parse_iso(20261215) is None)

    # --- buckets
    chk("yesterday is overdue", rem.classify("2026-12-12", T) == ("overdue", -1))
    chk("today is today", rem.classify("2026-12-13", T) == ("today", 0))
    chk("in 7 days is soon", rem.classify("2026-12-20", T) == ("soon", 7))
    chk("in 8 days is nothing", rem.classify("2026-12-21", T) is None)
    chk("2020 is a typo, not a reminder", rem.classify("2020-12-13", T) is None)

    # --- collect
    items = {
        "deals": [
            {"id": "d1", "title": "open deal", "stage": "proposal", "value": 6000, "due": "2026-12-12"},
            {"id": "d2", "title": "won deal", "stage": "won", "due": "2026-12-10"},
            {"id": "d3", "title": "lost deal", "stage": "lost", "due": "2026-12-10"},
            {"id": "d4", "title": "far", "stage": "lead", "due": "2027-06-01"},
            {"id": "d5", "title": "no date", "stage": "lead"},
        ],
        "people": [
            {"id": "p1", "title": "مریم", "next": "2026-12-09"},
            {"id": "p2", "title": "no next"},
            {"id": "p3", "title": "bad date", "next": "1403/09/20"},
        ],
        "tasks": [
            {"id": "t1", "title": "open task", "status": "todo", "due": "2026-12-13"},
            {"id": "t2", "title": "done task", "status": "done", "due": "2026-12-11"},
        ],
    }
    b = rem.collect(items, T)
    ids = {x["id"] for k in b for x in b[k]}
    chk("won deal excluded", "d2" not in ids)
    chk("lost deal excluded", "d3" not in ids)
    chk("done task excluded", "t2" not in ids)
    chk("far date excluded", "d4" not in ids)
    chk("undated item excluded", "d5" not in ids and "p2" not in ids)
    chk("jalali person excluded", "p3" not in ids)
    chk("open deal included", "d1" in ids)
    chk("person with next included", "p1" in ids)
    chk("open task included", "t1" in ids)
    chk("overdue sorts most urgent first",
        [x["days"] for x in b["overdue"]] == sorted(x["days"] for x in b["overdue"]))
    chk("total counts all buckets", rem.total(b) == 3, str(rem.total(b)))
    chk("not empty", rem.is_empty(b) is False)
    chk("empty bundle is empty", rem.is_empty({"overdue": [], "today": [], "soon": []}))

    dline = next(x for x in b["overdue"] if x["id"] == "d1")
    chk("deal line shows value", "6,000" in dline["sub"], dline["sub"])

    # --- render
    subj, text, html = rem.render(b, "مهران")
    chk("subject is Persian digits", "۳" in subj and "3" not in subj, subj)
    chk("text has a section header", "عقب‌افتاده" in text)
    chk("html is a full document", html.startswith("<!doctype html>") and "</html>" in html)
    chk("html escapes a title", "<script>" not in rem.render(
        {"overdue": [{"id": "x", "title": "<script>alert(1)</script>",
                      "kind": "deal", "sub": "", "iso": "2026-12-12", "days": -1}],
         "today": [], "soon": []})[2])

    # --- the once-a-day gate
    chk("never sent -> send", rem.should_send("", _dt.datetime(2026, 12, 13, 9, 0)))
    chk("sent today -> quiet", not rem.should_send("2026-12-13", _dt.datetime(2026, 12, 13, 23, 59)))
    chk("sent yesterday -> send", rem.should_send("2026-12-12", _dt.datetime(2026, 12, 13, 9, 0)))
    chk("garbage last_sent -> send", rem.should_send("nonsense", _dt.datetime(2026, 12, 13)))

    # --- long list is cut, not dumped
    many = {"overdue": [{"id": f"x{i}", "title": f"item {i}", "kind": "deal",
                         "sub": "", "iso": "2026-12-01", "days": -12} for i in range(30)],
            "today": [], "soon": []}
    _, t2, _ = rem.render(many)
    n_lines = sum(1 for l in t2.splitlines() if l.strip().startswith("·"))
    chk("long digest is cut at MAX_LINES", n_lines == rem.MAX_LINES, str(n_lines))
    chk("cut digest says how many are left", "مورد دیگر" in t2)
    return ok


reminder_checks()


# ------------------------------------------------------------- appearance ---
def theme_checks():
    """Appearance is a preference, not a place to hide data. The value is
    painted into every page, so the whitelist is the whole defence."""
    ok = 0
    def chk(name, cond, extra=""):
        nonlocal ok
        CHECKS[0] += 1
        if cond:
            print(f"  PASS  {name:44} {extra}"); ok += 1
        else:
            FAILED.append(name); print(f"  FAIL  {name:44} {extra}")

    c = server._clean_theme
    chk("dark accepted", c({"mode": "dark"}) == {"mode": "dark"})
    chk("light accepted", c({"mode": "light"}) == {"mode": "light"})
    chk("auto accepted", c({"mode": "auto"}) == {"mode": "auto"})
    chk("unknown mode dropped", c({"mode": "neon"}) == {})
    chk("mode is case-folded", c({"mode": "DARK"}) == {"mode": "dark"})
    chk("every accent accepted",
        all(c({"accent": a}) == {"accent": a}
            for a in ("gold", "teal", "blue", "rose", "violet", "green")))
    chk("unknown accent dropped", c({"accent": "chartreuse"}) == {})
    chk("mode and accent together",
        c({"mode": "light", "accent": "teal"}) == {"mode": "light", "accent": "teal"})
    chk("extra keys dropped", c({"mode": "dark", "evil": "<script>"}) == {"mode": "dark"})
    chk("a string is not a theme", c("dark") == {})
    chk("a list is not a theme", c(["dark"]) == {})
    chk("none is not a theme", c(None) == {})
    chk("an empty object stays empty", c({}) == {})
    chk("css injection cannot ride in a mode",
        c({"mode": "dark;background:url(//x)"}) == {})
    return ok


theme_checks()


# ------------------------------------------------------- partial updates -----
def partial_checks():
    """A PATCH carries only what it means to change. This is the one that bit
    the attachment panel: a body with just `attachments` used to blank the
    title, because clean_item wrote a default over every field it knew."""
    ok = 0
    def chk(name, cond, extra=""):
        nonlocal ok
        CHECKS[0] += 1
        if cond:
            print(f"  PASS  {name:44} {extra}"); ok += 1
        else:
            FAILED.append(name); print(f"  FAIL  {name:44} {extra}")

    out_p, _ = sec.clean_item({"attachments": [{"id": "a1", "name": "x.pdf",
                                                "size": 4, "url": "/u"}]},
                              partial=True)
    chk("partial patch does not invent a title", "title" not in out_p)
    chk("partial patch does not invent tags", "tags" not in out_p)
    chk("partial patch keeps the attachment",
        bool(out_p.get("attachments")) and out_p["attachments"][0]["id"] == "a1")

    out_p2, _ = sec.clean_item({"title": "  جدید  "}, partial=True)
    chk("partial patch still cleans the field it carries",
        out_p2.get("title") == "جدید")

    full, _ = sec.clean_item({"title": "x"})
    chk("a full create still gets its defaults",
        full.get("tags") == [] and "title" in full)

    chk("attachments capped at 50",
        len(sec.clean_item({"attachments": [{"id": f"f{i}"} for i in range(80)]})[0]
            ["attachments"]) == 50)
    chk("attachment without an id dropped",
        sec.clean_item({"attachments": [{"name": "no-id.pdf"}]})[0]
        ["attachments"] == [])
    chk("attachment name clipped",
        len(sec.clean_item({"attachments": [{"id": "a", "name": "n" * 400}]})[0]
            ["attachments"][0]["name"]) == 180)
    chk("attachment size never negative",
        sec.clean_item({"attachments": [{"id": "a", "size": -900}]})[0]
        ["attachments"][0]["size"] == 0)
    chk("attachments must be a list",
        sec.clean_item({"attachments": "nope"})[1] is not None)
    return ok


partial_checks()


# ------------------------------------------------------------ databases -----
def database_checks():
    """A database is the one collection the client edits wholesale, so it is
    the one where a bad payload can destroy rows. Each check here is a way
    that could happen."""
    ok = 0
    def chk(name, cond, extra=""):
        nonlocal ok
        CHECKS[0] += 1
        if cond:
            print(f"  PASS  {name:44} {extra}"); ok += 1
        else:
            FAILED.append(name); print(f"  FAIL  {name:44} {extra}")

    # --- field shapes
    out, err = sec.clean_item({"title": "x", "fields": ["نام", "شرکت"]})
    chk("legacy name-only fields survive", not err and len(out["fields"]) == 2,
        str(out.get("fields")))
    chk("legacy field gets an id", all(f.get("id") for f in out["fields"]))
    chk("legacy field becomes text", all(f["type"] == "text" for f in out["fields"]))

    out, err = sec.clean_item({"title": "x", "fields": [
        {"id": "f1", "name": "نام", "type": "text"},
        {"name": "تاریخ", "type": "date"},
    ]})
    chk("object fields survive", not err and len(out["fields"]) == 2)
    chk("missing id is generated", bool(out["fields"][1].get("id")))
    chk("date type kept", out["fields"][1]["type"] == "date")

    out, _ = sec.clean_item({"title": "x", "fields": [{"id": "f1", "name": "a", "type": "banana"}]})
    chk("unknown type coerced to text", out["fields"][0]["type"] == "text")

    out, _ = sec.clean_item({"title": "x", "fields": [
        {"id": "dup", "name": "a"}, {"id": "dup", "name": "b"}]})
    ids = [f["id"] for f in out["fields"]]
    chk("duplicate field ids are split", len(set(ids)) == 2, str(ids))

    out, _ = sec.clean_item({"title": "x", "fields": [{"id": "f1", "name": ""}]})
    chk("nameless field is dropped", out["fields"] == [])

    out, err = sec.clean_item({"title": "x", "fields": "not a list"})
    chk("non-list fields rejected", err is not None)

    many = [{"id": f"f{i}", "name": f"c{i}"} for i in range(40)]
    out, err = sec.clean_item({"title": "x", "fields": many})
    chk("too many fields rejected", err is not None, str(err))

    out, _ = sec.clean_item({"title": "x", "fields": [
        {"id": "f1", "name": "وضعیت", "type": "select", "options": ["جدید", "بسته", ""]}]})
    chk("select options kept", out["fields"][0]["options"] == ["جدید", "بسته"])
    out, _ = sec.clean_item({"title": "x", "fields": [
        {"id": "f1", "name": "تاریخ", "type": "date", "options": ["x"]}]})
    chk("non-select has no options", "options" not in out["fields"][0])

    # --- rows
    out, err = sec.clean_item({"title": "x",
        "fields": [{"id": "f1", "name": "a"}, {"id": "f2", "name": "b"}],
        "rows": [{"id": "r1", "cells": {"f1": "hello", "f2": "world"}}]})
    chk("keyed row survives", not err and out["rows"][0]["cells"] == {"f1": "hello", "f2": "world"})

    out, _ = sec.clean_item({"title": "x",
        "fields": [{"id": "f1", "name": "a"}],
        "rows": [{"id": "r1", "cells": {"f1": "keep", "gone": "drop"}}]})
    chk("cell for a dead column is dropped", out["rows"][0]["cells"] == {"f1": "keep"},
        str(out["rows"][0]["cells"]))

    out, _ = sec.clean_item({"title": "x",
        "fields": [{"id": "f1", "name": "a"}, {"id": "f2", "name": "b"}],
        "rows": [{"id": "r1", "cells": ["one", "two"]}]})
    chk("legacy positional row is keyed", out["rows"][0]["cells"] == {"f1": "one", "f2": "two"},
        str(out["rows"][0]["cells"]))

    out, _ = sec.clean_item({"title": "x",
        "fields": [{"id": "f1", "name": "a"}],
        "rows": [{"id": "r1", "cells": ["one", "two", "three"]}]})
    chk("extra positional cells are cut", out["rows"][0]["cells"] == {"f1": "one"})

    out, _ = sec.clean_item({"title": "x",
        "fields": [{"id": "f1", "name": "a"}],
        "rows": [{"cells": {"f1": "v"}}]})
    chk("row without id gets one", bool(out["rows"][0]["id"]))

    out, err = sec.clean_item({"title": "x",
        "fields": [{"id": "f1", "name": "a"}],
        "rows": [{"id": "r1", "cells": {"f1": "A" * 5000}}]})
    chk("huge cell is clamped", len(out["rows"][0]["cells"]["f1"]) == sec.MAX_CELL,
        str(len(out["rows"][0]["cells"]["f1"])))

    out, err = sec.clean_item({"title": "x",
        "rows": [{"id": f"r{i}", "cells": {}} for i in range(3000)]})
    chk("too many rows rejected", err is not None, str(err))

    out, err = sec.clean_item({"title": "x", "rows": "nope"})
    chk("non-list rows rejected", err is not None)

    # a note must not be dragged through the database rules
    out, err = sec.clean_item({"title": "note", "body": "b"})
    chk("a plain note is untouched", not err and "fields" not in out and "rows" not in out)

    # --- the reorder trap: this is the bug the keyed shape exists to prevent
    before = {"title": "x",
        "fields": [{"id": "f1", "name": "a"}, {"id": "f2", "name": "b"}],
        "rows": [{"id": "r1", "cells": {"f1": "left", "f2": "right"}}]}
    out, _ = sec.clean_item(before)
    reordered = {"title": "x",
        "fields": [{"id": "f2", "name": "b"}, {"id": "f1", "name": "a"}],
        "rows": out["rows"]}
    out2, _ = sec.clean_item(reordered)
    chk("reordering columns moves no data",
        out2["rows"][0]["cells"]["f1"] == "left" and out2["rows"][0]["cells"]["f2"] == "right",
        str(out2["rows"][0]["cells"]))
    return ok

database_checks()


# --------------------------------------------------------------- files ------
def file_checks():
    """Attachments: the boundaries are size, type, ownership and the URL
    signature. Each check is a way one of those could fail open."""
    import tempfile, io
    ok = 0
    def chk(name, cond, extra=""):
        nonlocal ok
        CHECKS[0] += 1
        if cond:
            print(f"  PASS  {name:44} {extra}"); ok += 1
        else:
            FAILED.append(name); print(f"  FAIL  {name:44} {extra}")

    tmp = tempfile.mkdtemp(prefix="thc-files-")
    fstore.ROOT = Path(tmp)

    uid = "user-1234-abcd"

    # --- names
    chk("path traversal in a name is flattened",
        "/" not in fstore.clean_name("../../etc/passwd"),
        fstore.clean_name("../../etc/passwd"))
    chk("null byte removed", "\x00" not in fstore.clean_name("a\x00b.pdf"))
    chk("empty name becomes 'file'", fstore.clean_name("") == "file")
    chk("long name is cut", len(fstore.clean_name("x" * 500)) <= 180)

    # --- types
    chk("pdf allowed", fstore.extension("contract.pdf") == "pdf")
    chk("html refused", fstore.extension("evil.html") == "", "stored-XSS guard")
    chk("js refused", fstore.extension("x.js") == "")
    chk("no extension refused", fstore.extension("README") == "")
    chk("uppercase extension works", fstore.extension("A.PDF") == "pdf")
    chk("mime for pdf", fstore.mime_for("a.pdf") == "application/pdf")
    chk("mime for docx",
        "wordprocessingml" in fstore.mime_for("a.docx"))

    # --- save
    data = b"%PDF-1.4 fake pdf bytes"
    row = fstore.save(uid, "قرارداد.pdf", data)
    chk("save returns an id", row["id"].startswith("a"))
    chk("save keeps the display name", row["name"] == "قرارداد.pdf")
    chk("save records the size", row["size"] == len(data))
    chk("save hashes the bytes", row["hash"] == fstore.content_hash(data))
    chk("bytes are on disk", fstore.stored_path(uid, row["hash"]).is_file())

    # same bytes, different name -> one file, two rows
    row2 = fstore.save(uid, "same-thing.pdf", data)
    chk("identical bytes share one file", row2["hash"] == row["hash"])
    chk("identical bytes get their own row id", row2["id"] != row["id"])
    on_disk = list(fstore.user_dir(uid).iterdir())
    chk("disk holds one copy", len(on_disk) == 1, f"{len(on_disk)} file(s)")

    # --- limits
    try:
        fstore.save(uid, "big.pdf", b"x" * (fstore.MAX_FILE + 1))
        chk("oversize rejected", False)
    except fstore.FileError as e:
        chk("oversize rejected", e.status == 413, str(e.status))
    try:
        fstore.save(uid, "empty.pdf", b"")
        chk("empty rejected", False)
    except fstore.FileError as e:
        chk("empty rejected", e.status == 400)
    try:
        fstore.save(uid, "x.exe", b"MZ")
        chk("exe rejected", False)
    except fstore.FileError as e:
        chk("exe rejected", e.status == 415, str(e.status))
    try:
        fstore.save("ab", "x.pdf", b"1")     # too short to be a uuid
        chk("bad owner id rejected", False)
    except fstore.FileError as e:
        chk("bad owner id rejected", e.status == 401)

    # --- the pre-flight check (before reading the body)
    try:
        fstore.check_upload("evil.html", 100)
        chk("preflight refuses html", False)
    except fstore.FileError as e:
        chk("preflight refuses html", e.status == 415)
    try:
        fstore.check_upload("big.pdf", fstore.MAX_FILE + 1)
        chk("preflight refuses oversize", False)
    except fstore.FileError as e:
        chk("preflight refuses oversize", e.status == 413)
    chk("preflight passes a good file",
        fstore.check_upload("a.pdf", 1000) == "pdf")

    # --- streaming save hashes what it read, not what it was told
    payload = b"hello world, this is a stream"
    row3 = fstore.save_stream(uid, "stream.txt", io.BytesIO(payload), len(payload))
    chk("stream save size matches", row3["size"] == len(payload))
    chk("stream save hash matches", row3["hash"] == fstore.content_hash(payload))
    try:
        fstore.save_stream(uid, "short.txt", io.BytesIO(b"abc"), 99)
        chk("truncated stream rejected", False)
    except fstore.FileError as e:
        chk("truncated stream rejected", e.status == 400)
    leftovers = [f.name for f in fstore.user_dir(uid).iterdir()
                 if f.name.startswith(".incoming")]
    chk("no half-written temp files left", leftovers == [], str(leftovers))

    # --- signed urls
    tok = fstore.sign(uid, row["hash"])
    chk("a fresh signature verifies", fstore.verify(row["hash"], tok) == uid)
    chk("the signature names one file only",
        fstore.verify("someone-elses-file", tok) is None)
    parts = tok.split(".")
    expired = f"{uid}.{int(time.time()) - 10}.{parts[2]}"
    chk("an expired signature fails", fstore.verify(row["hash"], expired) is None)
    bad = f"{uid}.{parts[1]}.{'0' * 32}"
    chk("a forged signature fails", fstore.verify(row["hash"], bad) is None)
    chk("an empty signature fails", fstore.verify(row["hash"], "") is None)
    chk("another uid cannot borrow it",
        fstore.verify(row["hash"], tok.replace(uid, "user-9999-zzzz")) is None)

    # --- path guard
    for bad_id in ("..", "../x", "a/b", "x" * 200):
        try:
            fstore.stored_path(uid, bad_id)
            chk(f"bad digest {bad_id[:10]!r} refused", False)
        except fstore.FileError:
            CHECKS[0] += 1; ok += 1
            print(f"  PASS  {'bad digest refused':44} {bad_id[:14]!r}")

    # --- index
    idx = fstore.Index(Path(tmp) / "idx.json")
    idx.add(row); idx.add(row2); idx.add(row3)
    chk("index lists this owner", len(idx.list(uid)) == 3)
    chk("index does not list another owner", idx.list("user-9999-zzzz") == [])
    chk("index counts duplicates of a hash", idx.count_hash(uid, row["hash"]) == 2)
    got = idx.get(uid, row["id"])
    chk("index gets by id", got and got["name"] == "قرارداد.pdf")
    idx.remove(uid, row2["id"])
    chk("index removes one row", idx.count_hash(uid, row["hash"]) == 1)
    idx.remove(uid, row["id"])
    chk("last row gone", idx.count_hash(uid, row["hash"]) == 0)

    # --- delete only the bytes when the last reference goes
    chk("bytes still there before delete", fstore.stored_path(uid, row3["hash"]).is_file())
    fstore.delete(uid, row3["hash"])
    chk("delete removes the file", not fstore.stored_path(uid, row3["hash"]).is_file())
    chk("delete on a missing file is not an error",
        fstore.delete(uid, "0" * 32) is False)
    return ok

file_checks()


print(f"\n{CHECKS[0] - len(FAILED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
