#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
video.py — the reel editor's engine.

Everything that touches ffmpeg lives here, so server.py stays about HTTP and
auth. Three jobs:

  1. probe(path)        — read the real duration/size/codec, not what the
                          client claims
  2. poster(path, out)  — grab one frame so the editor has something to show
  3. render(...)        — cut, crop to 9:16, burn subtitles, write a file

The binary is whatever imageio-ffmpeg shipped (no apt, no build); if the
environment has a system ffmpeg it is used instead.

Security notes that matter here:
  * every path is resolved and must stay inside the uploads root — a project
    name from the client never becomes a path on its own
  * the subtitle file is generated from validated start/end/text triples; it
    is never a client-supplied SRT, so it cannot carry ASS overrides
  * ffmpeg runs with `-nostdin` and a hard timeout; a stuck encode cannot hold
    a worker forever
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

# --------------------------------------------------------------------------- #
# where the binary comes from
# --------------------------------------------------------------------------- #
def _ffmpeg() -> str:
    env = os.environ.get("THC_FFMPEG")
    if env and Path(env).is_file():
        return env
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return ""


FFMPEG = _ffmpeg()
HAVE_FFMPEG = bool(FFMPEG)
VERSION = None


def version() -> str:
    global VERSION
    if VERSION is None:
        if not FFMPEG:
            VERSION = ""
        else:
            try:
                out = subprocess.run([FFMPEG, "-version"], capture_output=True,
                                     text=True, timeout=20).stdout
                VERSION = out.splitlines()[0][:120] if out else ""
            except Exception:
                VERSION = ""
    return VERSION


# --------------------------------------------------------------------------- #
# storage: one folder per account, files keyed by an id we generate
# --------------------------------------------------------------------------- #
ROOT = Path(os.environ.get("THC_DATA_DIR") or (Path(__file__).parent / "data")) / "video"
ROOT.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD = int(os.environ.get("THC_MAX_VIDEO", str(300 * 1024 * 1024)))
MAX_SECONDS = int(os.environ.get("THC_MAX_SECONDS", "600"))     # 10 min
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


class VideoError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def user_dir(user_id: str) -> Path:
    """A folder named after a UUID we got from the JWT — never a client string."""
    if not SAFE_ID.match(user_id or ""):
        raise VideoError(401, "برای ویرایش ویدیو باید وارد شوی")
    d = ROOT / user_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _inside(base: Path, p: Path) -> bool:
    try:
        return str(p.resolve()).startswith(str(base.resolve()))
    except OSError:
        return False


def clip_path(user_id: str, clip_id: str) -> Path:
    if not SAFE_ID.match(clip_id or ""):
        raise VideoError(400, "شناسهٔ ویدیو معتبر نیست")
    p = user_dir(user_id) / f"{clip_id}.mp4"
    if not _inside(ROOT, p) or not p.is_file():
        raise VideoError(404, "ویدیو پیدا نشد")
    return p


def new_clip_id() -> str:
    return uuid.uuid4().hex[:16]


# --------------------------------------------------------------------------- #
# signed URLs
#
# <img> and <video> cannot send an Authorization header, so a poster or a
# preview file would 401 even for its owner. Instead the server hands out a
# URL with a short HMAC: `?k=<uid>.<exp>.<sig>`. It names one file, expires,
# and is useless against any other path.
# --------------------------------------------------------------------------- #
URL_SECRET = (os.environ.get("THC_URL_SECRET")
              or os.environ.get("THC_CODE_GATE")
              or "dev-only-not-a-secret").encode()


def sign(uid: str, name: str, ttl: int = 6 * 3600) -> str:
    exp = int(time.time()) + ttl
    msg = f"{uid}:{name}:{exp}".encode()
    sig = hmac.new(URL_SECRET, msg, hashlib.sha256).hexdigest()[:32]
    return f"{uid}.{exp}.{sig}"


def verify(name: str, token: str) -> str | None:
    """Returns the uid the token was minted for, or None."""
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


def clip_urls(uid: str, cid: str) -> dict:
    return {
        "poster": f"/api/video/poster/{cid}?k={sign(uid, cid + '.jpg')}",
        "src": f"/api/video/file/{cid}.mp4?k={sign(uid, cid + '.mp4')}",
    }


def file_url(uid: str, name: str) -> str:
    return f"/api/video/file/{name}?k={sign(uid, name)}"


# --------------------------------------------------------------------------- #
# probe / poster
# --------------------------------------------------------------------------- #
def _run(cmd: list[str], timeout: int = 180) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stderr or "") + (r.stdout or "")
    except subprocess.TimeoutExpired:
        raise VideoError(504, "پردازش ویدیو طول کشید — دوباره امتحان کن")
    except FileNotFoundError:
        raise VideoError(503, "ffmpeg روی سرور نیست")


def probe(path: Path) -> dict:
    """Duration and dimensions, from ffmpeg's own report.

    `ffprobe` is not always shipped with the bundled build, so this parses the
    banner ffmpeg prints for the input file. It gives duration and the first
    video stream's WxH, which is all the editor needs.
    """
    if not HAVE_FFMPEG:
        raise VideoError(503, "ffmpeg روی سرور نیست")
    code, err = _run([FFMPEG, "-nostdin", "-hide_banner", "-i", str(path),
                      "-f", "null", "-"], timeout=60)
    dur = 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    wh = None
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    if m:
        wh = (int(m.group(1)), int(m.group(2)))
    if not dur or not wh:
        raise VideoError(400, "این فایل ویدیوی سالمی نیست")
    return {"duration": round(dur, 2), "width": wh[0], "height": wh[1],
            "bytes": path.stat().st_size}


def poster(path: Path, out: Path, at: float = 0.6) -> Path:
    if out.is_file() and out.stat().st_size > 0:
        return out
    code, err = _run([FFMPEG, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                      "-ss", f"{max(at, 0):.2f}", "-i", str(path),
                      "-frames:v", "1", "-vf", "scale=360:-2",
                      "-q:v", "4", str(out)], timeout=90)
    if code != 0 or not out.is_file():
        # some files refuse an early seek; one retry from zero
        code, err = _run([FFMPEG, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                          "-i", str(path), "-frames:v", "1", "-vf", "scale=360:-2",
                          "-q:v", "4", str(out)], timeout=90)
    return out


# --------------------------------------------------------------------------- #
# subtitles: we write the SRT, so we control every byte of it
# --------------------------------------------------------------------------- #
def _ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600); m = int((sec % 3600) // 60)
    s = int(sec % 60); ms = int(round((sec - int(sec)) * 1000))
    if ms == 1000:
        s += 1; ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def srt_from(cues: list[dict]) -> str:
    """cues: [{start, end, text}] already validated by the caller."""
    out = []
    n = 1
    for c in cues:
        text = " ".join(str(c.get("text") or "").split())[:180]
        if not text:
            continue
        out.append(f"{n}\n{_ts(c['start'])} --> {_ts(c['end'])}\n{text}\n")
        n += 1
    return "\n".join(out)


def clean_cues(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    cues = []
    for c in raw[:400]:                       # a 10-min reel never needs more
        if not isinstance(c, dict):
            continue
        try:
            a = float(c.get("start", 0)); b = float(c.get("end", 0))
        except (TypeError, ValueError):
            continue
        t = " ".join(str(c.get("text") or "").split())[:180]
        if not t:
            continue
        if b <= a:
            b = a + 1.0
        cues.append({"start": round(a, 2), "end": round(b, 2), "text": t})
    cues.sort(key=lambda c: c["start"])
    return cues


# --------------------------------------------------------------------------- #
# render
# --------------------------------------------------------------------------- #
def _even(n: int) -> int:
    return n - (n % 2)


def _escape_filter_path(p: Path) -> str:
    """libass takes a filter-graph path: colon and backslash need escaping."""
    s = str(p).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return s


def render(src: Path, out: Path, *, start: float, end: float,
           cues: list[dict] | None = None, font_size: int = 13,
           margin_v: int = 70, style: str = "clean",
           on_progress: "callable | None" = None) -> dict:
    """Cut [start, end], fit to 1080x1920, burn subtitles, write `out`.

    The crop is centre-weighted: scale up so the short side covers, then crop
    the middle. That is what a phone reel looks like, and it never stretches.
    """
    if not HAVE_FFMPEG:
        raise VideoError(503, "ffmpeg روی سرور نیست")
    meta = probe(src)
    total = meta["duration"]
    start = max(0.0, min(start, total - 0.1))
    end = max(start + 0.3, min(end, total))
    dur = end - start

    vf = ["scale=1080:1920:force_original_aspect_ratio=increase",
          "crop=1080:1920",
          "setsar=1"]

    tmp_srt = None
    if cues:
        tmp_srt = Path(tempfile.mkstemp(suffix=".srt", dir=str(out.parent))[1])
        # shift cues into clip time and drop anything outside the cut
        local = []
        for c in cues:
            a, b = c["start"] - start, c["end"] - start
            if b <= 0 or a >= dur:
                continue
            local.append({"start": max(0.0, a), "end": min(dur, b), "text": c["text"]})
        tmp_srt.write_text(srt_from(local), encoding="utf-8")
        color = "&H00F2F2F2" if style == "clean" else "&H00D8C8A8"
        border = 4 if style == "clean" else 3
        ass = (f"subtitles={_escape_filter_path(tmp_srt)}:"
               f"force_style='FontName=DejaVu Sans,FontSize={int(font_size)},"
               f"PrimaryColour={color},BorderStyle=3,Outline={border},"
               f"Shadow=0,MarginV={int(margin_v)},Alignment=2'")
        vf.append(ass)

    cmd = [FFMPEG, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
           "-vf", ",".join(vf), "-r", "24",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           "-c:a", "aac", "-b:a", "128k",
           str(out)]
    try:
        code, err = _run(cmd, timeout=900)
    finally:
        if tmp_srt and tmp_srt.exists():
            tmp_srt.unlink(missing_ok=True)
    if code != 0 or not out.is_file() or out.stat().st_size == 0:
        raise VideoError(500, "رندر انجام نشد — برش یا زیرنویس را چک کن")
    return {"seconds": round(dur, 2), "bytes": out.stat().st_size}


# --------------------------------------------------------------------------- #
# jobs: a render is slow, so it runs in the background and the UI polls
# --------------------------------------------------------------------------- #
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
JOB_TTL = 3600


def start_job(user_id: str, clip_id: str, opts: dict) -> str:
    job_id = new_clip_id()
    with JOBS_LOCK:
        JOBS[job_id] = {"state": "queued", "user": user_id, "clip": clip_id,
                        "started": time.time(), "error": None, "result": None}
    t = threading.Thread(target=_run_job, args=(job_id, user_id, clip_id, opts),
                         daemon=True)
    t.start()
    return job_id


def _run_job(job_id: str, user_id: str, clip_id: str, opts: dict) -> None:
    job = JOBS[job_id]
    job["state"] = "rendering"
    try:
        src = clip_path(user_id, clip_id)
        out = user_dir(user_id) / f"{clip_id}-cut-{job_id[:6]}.mp4"
        res = render(src, out,
                     start=float(opts.get("start") or 0),
                     end=float(opts.get("end") or 0),
                     cues=clean_cues(opts.get("cues")),
                     font_size=int(opts.get("font_size") or 20),
                     margin_v=int(opts.get("margin_v") or 90),
                     style=str(opts.get("style") or "clean"))
        job["result"] = {"file": out.name, "url": file_url(user_id, out.name), **res}
        job["state"] = "done"
    except VideoError as e:
        job["state"] = "error"; job["error"] = e.message
    except Exception as e:                     # never leave a job stuck
        job["state"] = "error"; job["error"] = f"خطای غیرمنتظره: {type(e).__name__}"
    finally:
        _sweep()


def job_status(job_id: str, user_id: str) -> dict:
    job = JOBS.get(job_id)
    if not job or job["user"] != user_id:
        raise VideoError(404, "این رندر پیدا نشد")
    return {"state": job["state"], "error": job["error"], "result": job["result"]}


def _sweep() -> None:
    now = time.time()
    with JOBS_LOCK:
        for k in [k for k, j in JOBS.items() if now - j["started"] > JOB_TTL]:
            JOBS.pop(k, None)


def file_for(user_id: str, name: str) -> Path:
    if not SAFE_ID.match(name.rsplit(".", 1)[0]) or not name.endswith(".mp4"):
        raise VideoError(400, "نام فایل معتبر نیست")
    p = user_dir(user_id) / name
    if not _inside(user_dir(user_id), p) or not p.is_file():
        raise VideoError(404, "فایل پیدا نشد")
    return p


def stats() -> dict:
    return {"ffmpeg": HAVE_FFMPEG, "version": version(),
            "max_upload": MAX_UPLOAD, "max_seconds": MAX_SECONDS}
