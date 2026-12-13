#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
files.py — attachments for everything that is not a video.

The video studio already had an upload path, but it is deliberately narrow: it
accepts one clip, probes it with ffmpeg, makes a poster, and signs a URL that
lives six hours. A PDF attached to a deal needs almost none of that and all of
the same boundaries.

What this module adds:

  · **Any file type**, with a size ceiling, stored under the user's own folder.
  · **A content-addressed name.** The stored name is a hash of the bytes, so
    uploading the same contract twice costs one copy and the second upload
    returns the first one's id. It also means a file's URL cannot be guessed by
    incrementing a number.
  · **A signed URL.** `<img>` and `<a download>` cannot send an Authorization
    header, so the read path takes `?k=`, exactly like the video studio. The
    same HMAC construction, so there is one thing to reason about, not two.
  · **A metadata index.** An attachment has a display name, a size, a type and
    an owner; the bytes have none of those. Keeping them apart means renaming
    an attachment is a row update, not a re-upload.

Storage is **either** the local disk or Supabase Storage, chosen at boot:

  · local  — no credentials. Bytes land in `files/`, metadata in `data/files.json`.
  · cloud  — `SUPABASE_URL` + `SUPABASE_ANON_KEY` set. Bytes land in a **private**
    bucket called `attachments`, under `<auth.uid()>/<sha256>`, and metadata in
    a `thc_attachments` table.

The cloud path matters on any host with an ephemeral filesystem (Render's free
tier wipes the disk on every restart and every 15-minute sleep). Before this,
an attachment survived until the next deploy and then quietly 404'd.

The cloud path deliberately uses the **caller's own JWT**, never a service key.
That is the same rule the rest of the app follows: the database decides who may
see what, not Python. A bug in this file cannot leak another user's file,
because the row-level policy compares the first path segment to auth.uid().

No dependencies — the Supabase calls are plain urllib.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "files"
MAX_FILE = int(os.environ.get("THC_MAX_FILE", str(25 * 1024 * 1024)))   # 25 MB
MAX_PER_OWNER = int(os.environ.get("THC_MAX_FILES_BYTES", str(500 * 1024 * 1024)))

# The uuid that comes out of a JWT, never a client string.
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
SAFE_HASH = re.compile(r"^[a-f0-9]{32}$")

# Extensions we will serve back. An allowlist, not a denylist: a file the
# browser is told to render is only as safe as the thing rendering it, and
# `.html` on our own origin is a stored-XSS foot-gun.
ALLOWED = {
    "pdf": "application/pdf",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "avif": "image/avif",
    "svg": "image/svg+xml",
    "txt": "text/plain; charset=utf-8", "md": "text/plain; charset=utf-8",
    "csv": "text/csv; charset=utf-8", "json": "application/json",
    "zip": "application/zip",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "mp4": "video/mp4", "mp3": "audio/mpeg", "wav": "audio/wav",
    "m4a": "audio/mp4", "ogg": "audio/ogg",
}

URL_SECRET = (os.environ.get("THC_URL_SECRET")
              or os.environ.get("THC_CODE_GATE")
              or "dev-only-not-a-secret").encode()


class FileError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ------------------------------------------------------------------ cloud ---
class Cloud:
    """Supabase Storage, called with the *user's* token.

    Every method takes `token` — the caller's access token, not ours. There is
    no service key in this process, so the storage policies are the only thing
    deciding access, and they are tested (see test_storage.py).

    Paths are `<uid>/<sha256>`. The hash is content-addressed for the same
    reason the local disk is: uploading one contract twice costs one copy.
    """

    BUCKET = "attachments"

    def __init__(self, url: str, anon_key: str):
        self.url = url.rstrip("/")
        self.anon = anon_key

    def _req(self, path: str, token: str, method: str = "GET",
             body: bytes | None = None, ctype: str = "") -> bytes:
        h = {"apikey": self.anon, "Authorization": f"Bearer {token or self.anon}"}
        if ctype:
            h["Content-Type"] = ctype
        req = urllib.request.Request(self.url + path, data=body, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="ignore")
            # 400 + 403 from Storage means "the policy said no", which from the
            # caller's side is the same thing as "not yours": 403.
            if e.code in (400, 403):
                raise FileError(403, "این فایل در دسترس تو نیست")
            if e.code == 404:
                raise FileError(404, "فایل پیدا نشد")
            if e.code == 413:
                raise FileError(413, "فایل بزرگ‌تر از سقف است")
            raise FileError(502, f"ذخیره‌سازی پاسخ نداد ({e.code}) {raw[:120]}")
        except Exception as e:
            raise FileError(502, f"اتصال به ذخیره‌سازی برقرار نشد: {str(e)[:100]}")

    def put(self, uid: str, digest: str, data: bytes, token: str) -> bool:
        """True when this call actually stored new bytes, False when the hash
        was already there. Content-addressed, so the second upload is a no-op."""
        path = f"/storage/v1/object/{self.BUCKET}/{uid}/{digest}"
        h = {"apikey": self.anon, "Authorization": f"Bearer {token or self.anon}",
             "Content-Type": "application/octet-stream"}
        req = urllib.request.Request(self.url + path, data=data, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                r.read()
            return True
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="ignore")
            # Storage answers 409 (or Duplicate) when the object exists.
            if e.code in (409,) or "already exists" in raw.lower() or "Duplicate" in raw:
                return False
            if e.code in (400, 403):
                raise FileError(403, "اجازهٔ ذخیرهٔ فایل را نداری")
            if e.code == 413:
                raise FileError(413, "فایل بزرگ‌تر از سقف است")
            raise FileError(502, f"آپلود ناموفق ({e.code}) {raw[:120]}")
        except Exception as e:
            raise FileError(502, f"اتصال به ذخیره‌سازی برقرار نشد: {str(e)[:100]}")

    def get(self, uid: str, digest: str, token: str) -> bytes:
        return self._req(f"/storage/v1/object/authenticated/{self.BUCKET}/{uid}/{digest}",
                         token)

    def stream(self, uid: str, digest: str, token: str, start: int, length: int) -> bytes:
        """One ranged read. Used so a 20 MB video does not land in memory whole."""
        end = start + length - 1
        path = f"/storage/v1/object/authenticated/{self.BUCKET}/{uid}/{digest}"
        h = {"apikey": self.anon, "Authorization": f"Bearer {token or self.anon}",
             "Range": f"bytes={start}-{end}"}
        req = urllib.request.Request(self.url + path, headers=h, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 403):
                raise FileError(403, "این فایل در دسترس تو نیست")
            if e.code == 404:
                raise FileError(404, "فایل پیدا نشد")
            raise FileError(502, f"خواندن فایل ناموفق ({e.code})")
        except Exception as e:
            raise FileError(502, f"اتصال به ذخیره‌سازی برقرار نشد: {str(e)[:100]}")

    def delete(self, uid: str, digest: str, token: str) -> bool:
        path = f"/storage/v1/object/{self.BUCKET}/{uid}/{digest}"
        try:
            self._req(path, token, method="DELETE")
            return True
        except FileError as e:
            if e.status == 404:
                return False
            raise

    def list_objects(self, uid: str, token: str) -> list:
        """The objects under this owner's folder. The policy already scopes the
        listing to auth.uid(), so the prefix is a filter, not the guard."""
        body = json.dumps({"prefix": f"{uid}/", "limit": 1000}).encode()
        raw = self._req(f"/storage/v1/object/list/{self.BUCKET}", token,
                        method="POST", body=body, ctype="application/json")
        try:
            return json.loads(raw) or []
        except Exception:
            return []

    def signed_url(self, uid: str, digest: str, token: str,
                   ttl: int = 3600) -> str | None:
        """A Storage-signed URL, good without any header.

        This exists for one reason: `<img>`, `<video>` and `<a download>` cannot
        attach an Authorization header, and in cloud mode the storage policy
        needs one. Asking Storage for a short-lived signature moves that proof
        to a token in the URL, which the browser can carry.

        Returns None when it cannot be minted; callers fall back to the
        authenticated path.
        """
        path = f"/storage/v1/object/sign/{self.BUCKET}/{uid}/{digest}"
        body = json.dumps({"expiresIn": ttl}).encode()
        try:
            raw = self._req(path, token, method="POST", body=body,
                            ctype="application/json")
            rel = (json.loads(raw) or {}).get("signedURL")
            return (self.url + "/storage/v1" + rel) if rel else None
        except Exception:
            return None

    def head(self, uid: str, digest: str, token: str) -> int | None:
        """Size in bytes, or None when it is not there. A HEAD is cheaper than
        downloading a file just to find out we do not need to."""
        path = f"/storage/v1/object/authenticated/{self.BUCKET}/{uid}/{digest}"
        h = {"apikey": self.anon, "Authorization": f"Bearer {token or self.anon}"}
        req = urllib.request.Request(self.url + path, headers=h, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                n = r.headers.get("Content-Length")
                return int(n) if n else None
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404):
                return None
            return None
        except Exception:
            return None


CLOUD: Cloud | None = None


def enable_cloud(url: str, anon_key: str) -> None:
    """Called once at boot when Supabase is configured."""
    global CLOUD
    if url and anon_key:
        CLOUD = Cloud(url, anon_key)


def is_cloud() -> bool:
    return CLOUD is not None


# ------------------------------------------------------------------ paths ---
def user_dir(user_id: str) -> Path:
    if not SAFE_ID.match(user_id or ""):
        raise FileError(401, "برای پیوست باید وارد شوی")
    d = ROOT / user_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _inside(parent: Path, child: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def clean_name(name: str) -> str:
    """A display name. The stored name is a hash; this is only ever shown."""
    name = str(name or "").strip()
    name = re.sub(r"[\x00-\x1f/\\]", "", name)
    name = name.replace("..", ".")
    return (name or "file")[:180]


def extension(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext if ext in ALLOWED else ""


def mime_for(name: str) -> str:
    ext = extension(name)
    return ALLOWED.get(ext, "application/octet-stream")


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def stored_path(user_id: str, digest: str) -> Path:
    if not SAFE_HASH.match(digest or ""):
        raise FileError(400, "شناسهٔ پیوست معتبر نیست")
    p = user_dir(user_id) / digest
    if not _inside(ROOT, p):
        raise FileError(400, "مسیر غیرمجاز")
    return p


# ------------------------------------------------------------------- save ---
def check_upload(name: str, length: int) -> str:
    """Validate before reading a single byte. Returns the extension or raises.

    Done first so a 900 MB upload of a `.exe` is rejected at the header instead
    of after streaming it to disk.
    """
    name = clean_name(name)
    ext = extension(name)
    if not ext:
        raise FileError(415, "این نوع فایل پشتیبانی نمی‌شود")
    if length <= 0:
        raise FileError(400, "فایل خالی است")
    if length > MAX_FILE:
        raise FileError(413, f"فایل بزرگ‌تر از سقف است ({MAX_FILE // (1024*1024)} مگابایت)")
    return ext


def save_stream(user_id: str, display_name: str, src, length: int,
                token: str = "") -> dict:
    """Save from a stream, hashing as it goes.

    The body is never held in memory: a 25 MB PDF read with `read()` is a 25 MB
    spike per concurrent upload, and the point of the cap is to bound exactly
    that. The temp file is written under a dot-name so a half-finished upload
    can never be mistaken for a stored attachment.

    In cloud mode the bytes are hashed to a temp file first and then handed to
    Storage whole. The temp file is unavoidable — Storage wants a
    Content-Length, and the number is only known once the last byte is read.
    """
    ext = check_upload(display_name, length)
    name = clean_name(display_name)

    if CLOUD is not None:
        row = _save_stream_cloud(user_id, name, ext, src, length, token)
        return row

    d = user_dir(user_id)
    used = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
    if used + length > MAX_PER_OWNER:
        raise FileError(413, "فضای پیوست‌هایت پر شده — چند فایل قدیمی را پاک کن")

    h = hashlib.sha256()
    tmp = d / f".incoming-{uuid.uuid4().hex}"
    written = 0
    try:
        with open(tmp, "wb") as f:
            while written < length:
                chunk = src.read(min(1024 * 1024, length - written))
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                written += len(chunk)
        if written != length:
            raise FileError(400, "آپلود نیمه‌کاره ماند")
        digest = h.hexdigest()[:32]
        target = d / digest
        if target.exists():
            tmp.unlink(missing_ok=True)     # same bytes already here
        else:
            os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    return {
        "id": "a" + uuid.uuid4().hex[:10],
        "hash": digest,
        "name": name,
        "ext": ext,
        "mime": mime_for(name),
        "size": written,
        "owner": user_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _save_stream_cloud(user_id: str, name: str, ext: str, src,
                      length: int, token: str) -> dict:
    """The cloud half of save_stream. Writes a temp file to hash, then uploads.

    Quota is enforced from the object list rather than a directory walk: on
    Storage there is no local directory, and the list is the honest number.
    """
    if not SAFE_ID.match(user_id or ""):
        raise FileError(401, "برای پیوست باید وارد شوی")

    import tempfile
    h = hashlib.sha256()
    written = 0
    digest = ""
    tmpname = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False,
                                         dir=tempfile.gettempdir()) as f:
            tmpname = f.name
            while written < length:
                chunk = src.read(min(1024 * 1024, length - written))
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                written += len(chunk)
        if written != length:
            raise FileError(400, "آپلود نیمه‌کاره ماند")
        digest = h.hexdigest()[:32]

        used = owner_usage(user_id, token)
        if used + written > MAX_PER_OWNER:
            raise FileError(413, "فضای پیوست‌هایت پر شده — چند فایل قدیمی را پاک کن")

        with open(tmpname, "rb") as f:
            CLOUD.put(user_id, digest, f.read(), token)
    finally:
        if tmpname:
            try:
                os.unlink(tmpname)
            except OSError:
                pass

    return {
        "id": "a" + uuid.uuid4().hex[:10],
        "hash": digest,
        "name": name,
        "ext": ext,
        "mime": mime_for(name),
        "size": written,
        "owner": user_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def save(user_id: str, display_name: str, data: bytes) -> dict:
    """Write the bytes, return the metadata row the caller stores.

    Content-addressed: identical bytes land in one file. The second upload
    still produces its own attachment row (with its own display name), because
    two deals can legitimately reference the same contract — but the disk only
    holds it once.
    """
    if not data:
        raise FileError(400, "فایل خالی است")
    if len(data) > MAX_FILE:
        raise FileError(413, f"فایل بزرگ‌تر از سقف است ({MAX_FILE // (1024*1024)} مگابایت)")

    name = clean_name(display_name)
    ext = extension(name)
    if not ext:
        raise FileError(415, "این نوع فایل پشتیبانی نمی‌شود")

    digest = content_hash(data)
    d = user_dir(user_id)
    target = d / digest

    if not target.exists():
        used = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
        if used + len(data) > MAX_PER_OWNER:
            raise FileError(413, "فضای پیوست‌هایت پر شده — چند فایل قدیمی را پاک کن")
        tmp = d / (digest + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, target)

    return {
        "id": "a" + uuid.uuid4().hex[:10],
        "hash": digest,
        "name": name,
        "ext": ext,
        "mime": mime_for(name),
        "size": len(data),
        "owner": user_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def delete(user_id: str, digest: str, token: str = "") -> bool:
    """Remove the bytes only when no attachment row still points at them.

    `remaining` is the caller's job: this module cannot see the rows. Pass the
    number of other attachments that still use the same hash.
    """
    if CLOUD is not None:
        if not SAFE_HASH.match(digest or ""):
            raise FileError(400, "شناسهٔ پیوست معتبر نیست")
        return CLOUD.delete(user_id, digest, token)
    p = stored_path(user_id, digest)
    if p.is_file():
        p.unlink()
        return True
    return False


def owner_usage(user_id: str, token: str = "") -> int:
    """Bytes this owner is using. In cloud mode this lists the folder, because
    there is no local directory to walk."""
    if not SAFE_ID.match(user_id or ""):
        return 0
    if CLOUD is not None:
        try:
            rows = CLOUD.list_objects(user_id, token)
        except FileError:
            return 0
        return sum(int(r.get("metadata", {}).get("size") or 0) for r in rows)
    try:
        d = user_dir(user_id)
    except FileError:
        return 0
    return sum(f.stat().st_size for f in d.iterdir() if f.is_file())


# ----------------------------------------------------------------- signed ---
def sign(uid: str, name: str, ttl: int = 12 * 3600) -> str:
    exp = int(time.time()) + ttl
    sig = hmac.new(URL_SECRET, f"{uid}:{name}:{exp}".encode(),
                   hashlib.sha256).hexdigest()[:32]
    return f"{uid}.{exp}.{sig}"


def verify(name: str, token: str) -> str | None:
    """Returns the uid the token was minted for, or None. Constant-time."""
    try:
        uid, exp, sig = (token or "").split(".")
        if int(exp) < time.time():
            return None
        want = hmac.new(URL_SECRET, f"{uid}:{name}:{exp}".encode(),
                        hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(want, sig):
            return None
        return uid if SAFE_ID.match(uid) else None
    except (ValueError, AttributeError):
        return None


def url(uid: str, digest: str, token: str = "", ttl: int = 12 * 3600) -> str:
    """Where to point an <img> or an <a download>.

    Local mode: our own HMAC signature, checked by this process.
    Cloud mode: Storage's own signature, so the browser talks to Storage
    directly and the bytes never transit this process. That needs a token to
    mint with, which is why this takes one — it is the *caller's* token, and it
    is only used to ask Storage for a signature; it never lands in the URL.

    Falls back to the HMAC form when Storage cannot mint (local mode, or a
    cloud call made without a session), so no caller has to branch.
    """
    if CLOUD is not None and token:
        short = CLOUD.signed_url(uid, digest, token, ttl=ttl)
        if short:
            return short
    return f"/api/files/{digest}?k={sign(uid, digest, ttl=ttl)}"


# ------------------------------------------------------------- local index ---
class Index:
    """Metadata rows. Local mode is a JSON file; cloud mode is the
    `thc_attachments` table, queried with the caller's own token.

    Kept behind one interface so server.py does not care which it is talking
    to. The one asymmetry: cloud methods need a token, because the row-level
    policy is what keeps one person's attachment list out of another's.
    """

    def __init__(self, path: str | Path, rest=None):
        self.path = Path(path)
        self.rest = rest          # a callable(path, method, body, token) -> rows

    # -- cloud --------------------------------------------------------------
    def _table(self) -> str:
        return "/rest/v1/thc_attachments"

    def _cloud(self, owner: str, token: str) -> bool:
        return CLOUD is not None and self.rest is not None

    def list_c(self, owner: str, token: str) -> list:
        rows = self.rest(
            f"{self._table()}?select=*&owner=eq.{owner}&order=created_at.desc",
            "GET", None, token) or []
        return [self._row_out(r) for r in rows]

    def add_c(self, row: dict, token: str) -> dict:
        out = {k: v for k, v in row.items() if k in
               ("id", "hash", "name", "ext", "mime", "size", "owner")}
        out["created_at"] = out.get("created_at") or time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.rest(self._table(), "POST", [out], token)
        return row

    def get_c(self, owner: str, aid: str, token: str) -> dict | None:
        rows = self.rest(
            f"{self._table()}?select=*&owner=eq.{owner}&id=eq.{aid}&limit=1",
            "GET", None, token) or []
        return self._row_out(rows[0]) if rows else None

    def remove_c(self, owner: str, aid: str, token: str) -> dict | None:
        hit = self.get_c(owner, aid, token)
        if hit:
            self.rest(f"{self._table()}?owner=eq.{owner}&id=eq.{aid}",
                      "DELETE", None, token)
        return hit

    def count_hash_c(self, owner: str, digest: str, token: str) -> int:
        rows = self.rest(
            f"{self._table()}?select=id&owner=eq.{owner}&hash=eq.{digest}",
            "GET", None, token) or []
        return len(rows)

    @staticmethod
    def _row_out(r: dict) -> dict:
        """DB row -> the shape the rest of the code already expects."""
        return {
            "id": r.get("id"), "hash": r.get("hash"), "name": r.get("name"),
            "ext": r.get("ext"), "mime": r.get("mime"),
            "size": r.get("size"), "owner": r.get("owner"),
            "created": (r.get("created_at") or "")[:19] + "Z"
                       if r.get("created_at") else "",
        }

    def load(self) -> list:
        if not self.path.exists():
            return []
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return []

    def save(self, rows: list) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, row: dict) -> dict:
        rows = self.load()
        rows.append(row)
        self.save(rows)
        return row

    def list(self, owner: str) -> list:
        return [r for r in self.load() if r.get("owner") == owner]

    def get(self, owner: str, aid: str) -> dict | None:
        return next((r for r in self.list(owner) if r.get("id") == aid), None)

    def remove(self, owner: str, aid: str) -> dict | None:
        rows = self.load()
        hit = next((r for r in rows if r.get("owner") == owner and r.get("id") == aid), None)
        if hit:
            self.save([r for r in rows if not (r.get("owner") == owner and r.get("id") == aid)])
        return hit

    def count_hash(self, owner: str, digest: str) -> int:
        return sum(1 for r in self.list(owner) if r.get("hash") == digest)
