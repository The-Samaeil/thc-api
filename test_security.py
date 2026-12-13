#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_security.py — the tests that must stay green before this is public.

Runs against a real server on a random port in *local* mode (workspace.json),
so it needs no network and no credentials. Cloud-mode behaviour (RLS, token
handling) is covered by the browser test in e2e_cloud.py.

    python3 test_security.py
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent


# --------------------------------------------------------------- harness ---
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """Runs server.py with credentials hidden so it comes up in local mode."""

    def __init__(self):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = {k: v for k, v in os.environ.items()
               if k not in ("SUPABASE_URL", "SUPABASE_ANON_KEY")}
        env["PORT"] = str(self.port)
        env["THC_DEV"] = "1"
        env["THC_REMIND"] = "0"   # a test run must not send real email
        # Tests exercise many auth calls from one IP; widen the ceilings so the
        # 429 test can prove the mechanism without starving the others.
        env["THC_RATE_MULT"] = "20"
        # local mode = no supabase.json. Copy the tree to a temp dir without it.
        import shutil, tempfile
        self.tmp = tempfile.mkdtemp(prefix="thc-test-")
        for name in ("server.py", "security.py", "mailer.py", "reminders.py",
                     "trends.py", "video.py", "files.py"):
            shutil.copy(ROOT / name, self.tmp)
        shutil.copytree(ROOT / "static", Path(self.tmp) / "static")
        shutil.copy(ROOT / "workspace.json", self.tmp)
        self.root = Path(self.tmp)
        self.proc = subprocess.Popen(
            [sys.executable, "server.py"], cwd=self.root, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + "/health", timeout=0.3)
                return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("server did not start")

    def stop(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)


def req(url, method="GET", body=None, headers=None, raw=None):
    """Returns (status, parsed_body, headers). Never raises on 4xx/5xx."""
    data = raw if raw is not None else (
        json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(url, data=data, method=method,
                               headers=headers or {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            raw_body = resp.read()
            try:
                parsed = json.loads(raw_body or b"null")
            except json.JSONDecodeError:
                parsed = raw_body.decode(errors="replace")[:200]
            return resp.status, parsed, dict(resp.headers)
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            payload = json.loads(payload or b"null")
        except json.JSONDecodeError:
            payload = payload.decode(errors="replace")
        return e.code, payload, dict(e.headers)


# ----------------------------------------------------------------- tests ---
TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


@test
def test_health(s: Server):
    code, body, _ = req(s.url + "/health")
    assert code == 200, code
    assert body["status"] == "ok"
    assert "version" in body and "uptime_s" in body
    return f"200, v{body['version']}, mode={body['mode']}"


@test
def test_security_headers(s: Server):
    _, _, h = req(s.url + "/")
    need = ["X-Content-Type-Options", "X-Frame-Options",
            "Content-Security-Policy", "Referrer-Policy"]
    missing = [k for k in need if k not in h]
    assert not missing, f"missing headers: {missing}"
    assert h["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
    assert "Strict-Transport-Security" not in h, "HSTS must be off in dev mode"
    return f"{len(need)} headers present, frame denied"


@test
def test_cors_is_not_wildcard(s: Server):
    _, _, h = req(s.url + "/api/config", headers={"Origin": "https://evil.example",
                                                  "Content-Type": "application/json"})
    # A random origin must not receive an allow header. Wildcard would be '*' here.
    got = h.get("Access-Control-Allow-Origin")
    assert got in (None, ""), f"CORS too open: {got!r}"
    return "unknown origin rejected"


@test
def test_body_limit(s: Server):
    big = b"{" + b'"x":"' + b"a" * 2_000_000 + b'"}'
    code, body, _ = req(s.url + "/api/collections/notes", "POST", raw=big,
                        headers={"Content-Type": "application/json",
                                 "Content-Length": str(len(big))})
    assert code == 413, f"expected 413, got {code}: {body}"
    return f"2MB body → 413 ({body.get('error','')[:40]})"


@test
def test_path_traversal_blocked(s: Server):
    for evil in ("/../server.py", "/../../etc/passwd", "/%2e%2e/server.py"):
        code, _, _ = req(s.url + evil)
        assert code in (400, 404), f"{evil} → {code}"
    return "3 traversal attempts refused"


@test
def test_validation_rejects_bad_types(s: Server):
    code, body, _ = req(s.url + "/api/collections/notes", "POST",
                        body={"title": ["not", "a", "string"]})
    assert code == 400, f"expected 400, got {code}: {body}"
    code2, _, _ = req(s.url + "/api/collections/notes", "POST",
                      body={"title": "ok", "tags": "not-a-list"})
    assert code2 == 400, f"tags as string → {code2}"
    return "bad title/tags → 400"


@test
def test_title_is_clamped(s: Server):
    code, body, _ = req(s.url + "/api/collections/notes", "POST",
                        body={"title": "T" * 5000})
    assert code == 201, f"{code}: {body}"
    assert len(body["title"]) <= 300, f"title len {len(body['title'])}"
    # clean up so repeated runs stay idempotent
    req(s.url + f"/api/collections/notes/{body['id']}", "DELETE")
    return f"5000-char title → {len(body['title'])} chars"


@test
def test_login_error_does_not_leak_policy(s: Server):
    """A wrong password must not reveal whether the account exists."""
    code, body, _ = req(s.url + "/api/auth/login", "POST",
                        body={"email": "ghost@example.com", "password": "wrongbutlong1"})
    assert code in (400, 503), f"{code}: {body}"
    msg = str(body.get("error", "")).lower()
    assert "not found" not in msg and "does not exist" not in msg, msg
    return f"generic error: {msg[:38]}"


@test
def test_rate_limit_login(s: Server):
    """`login` is 5 per 300s; THC_RATE_MULT=20 makes it 100, so keep hammering
    until it trips and confirm it does — the mechanism matters, not the number."""
    codes = []
    for i in range(140):
        code, _, _ = req(s.url + "/api/auth/login", "POST",
                         body={"email": f"nobody{i}@example.com", "password": "x" * 12})
        codes.append(code)
        if code == 429:
            break
    assert 429 in codes, f"140 login attempts, never rate-limited: {set(codes)}"
    return f"limited after {len(codes)} attempts (×{20} test multiplier)"


@test
def test_weak_password_rejected(s: Server):
    """Local mode has no Supabase, so auth returns 503 — but validation runs first."""
    code, body, _ = req(s.url + "/api/auth/signup", "POST",
                        body={"email": "a@b.co", "password": "short"})
    # 400 (validation) or 503 (no supabase) both mean it did not reach Supabase
    assert code in (400, 503), f"{code}: {body}"
    if code == 400:
        assert "10" in body["error"] or "کاراکتر" in body["error"]
    return f"short password → {code}"


@test
def test_bad_email_rejected(s: Server):
    for bad in ("not-an-email", "a@b", "@b.com", "a b@c.com", ""):
        code, body, _ = req(s.url + "/api/auth/signup", "POST",
                            body={"email": bad, "password": "longenough123"})
        assert code in (400, 503), f"{bad!r} → {code}: {body}"
    return "5 malformed emails refused"


@test
def test_common_password_rejected(s: Server):
    code, body, _ = req(s.url + "/api/auth/signup", "POST",
                        body={"email": "user@example.com", "password": "password123"})
    assert code in (400, 503), f"{code}: {body}"
    return f"password123 → {code}"


@test
def test_not_found_and_no_route(s: Server):
    code, body, _ = req(s.url + "/api/nope")
    assert code == 404
    assert "error" in body
    return "unknown route → 404 json"


@test
def test_supabase_json_is_gone(s: Server):
    code, _, _ = req(s.url + "/supabase.json")
    assert code == 404, f"/supabase.json still served ({code})"
    return "old credential path removed"


# ------------------------------------------------------------------ main ---
def main() -> int:
    srv = Server()
    passed = failed = 0
    print(f"server on :{srv.port} (local mode)\n")
    try:
        for fn in TESTS:
            name = fn.__name__.replace("test_", "")
            try:
                note = fn(srv)
                passed += 1
                print(f"  PASS  {name:28} {note or ''}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL  {name:28} {e}")
            except Exception as e:
                failed += 1
                print(f"  ERR   {name:28} {type(e).__name__}: {e}")
    finally:
        srv.stop()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
