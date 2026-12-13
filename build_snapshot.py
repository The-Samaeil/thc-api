#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_snapshot.py — یک فایل HTML مستقل از فضای کاری می‌سازد.

نسخهٔ واقعی index.html استفاده می‌شود، ولی همهٔ فراخوانی‌های /api/*
از دادهٔ درون‌ریز (snapshot) جواب می‌گیرند. نتیجه:
- بدون سرور باز می‌شود
- بدون شبکه کار می‌کند (پیش‌نمایش sandbox هم جواب می‌دهد)
- همهٔ صفحه‌ها واقعی‌اند، فقط نوشتن غیرفعال است

    python3 build_snapshot.py
"""
import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT.parent / "نمونه_فضای_کاری.html"
COLLECTIONS = ("notes", "docs", "tasks", "databases", "people",
               "deals", "meetings", "media", "skills")


def login(base: str) -> str:
    """Get a fresh token. The old one from /tmp expires after an hour and
    building a snapshot at the wrong moment then fails with a 401."""
    import os
    creds = json.load(open('/tmp/creds.json'))
    body = json.dumps({"email": creds["email"],
                       "password": os.environ.get("THC_PASSWORD") or creds["password"]}).encode()
    req = urllib.request.Request(
        base + "/api/auth/login", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    return json.load(urllib.request.urlopen(req, timeout=30))["access_token"]


def fetch_all(base: str, token: str) -> dict:
    headers = {"Authorization": "Bearer " + token}

    def get(path):
        req = urllib.request.Request(base + path, headers=headers)
        return json.load(urllib.request.urlopen(req, timeout=30))

    return {
        "state": get("/api/state"),
        "collections": {c: get(f"/api/collections/{c}") for c in COLLECTIONS},
        "trends": get("/api/trends"),
    }


SHIM = """
<script>
/* ---- offline snapshot: answers /api/* from inlined data ---- */
(function(){
  const SNAP = %s;
  const json = (o) => Promise.resolve(new Response(JSON.stringify(o),
                   {status:200, headers:{'Content-Type':'application/json'}}));

  window.fetch = function(url, opts){
    const u = String(url);
    if (u.indexOf('/api/config') === 0)
      return json({mode:'local', url:'snapshot', anon_key:''});
    if (u.indexOf('/api/state') === 0)   return json(SNAP.state);
    if (u.indexOf('/api/trends') === 0)  return json(SNAP.trends);
    if (u.indexOf('/api/search') === 0){
      const q = decodeURIComponent((u.split('q=')[1]||'')).toLowerCase().trim();
      if (!q) return json([]);
      const hits = [];
      Object.keys(SNAP.collections).forEach(k=>{
        (SNAP.collections[k]||[]).forEach(it=>{
          if (JSON.stringify(it).toLowerCase().indexOf(q) >= 0)
            hits.push({kind:k, id:it.id, title:it.title||'',
                       snippet:(it.body||it.title||'').slice(0,90)});
        });
      });
      return json(hits.slice(0,20));
    }
    const m = u.match(/\\/api\\/collections\\/([^\\/?]+)/);
    if (m){
      if (opts && opts.method && opts.method !== 'GET')
        return json({ok:false, readonly:true});   /* snapshot is read-only */
      return json(SNAP.collections[m[1]] || []);
    }
    return json({});
  };
})();
</script>
"""


def safe_json(obj) -> str:
    """JSON must not close the <script> element it lives inside."""
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace("</", "<\\/").replace("<!--", "<\\!--")


BASE = "http://127.0.0.1:8080"
SHIM = SHIM % safe_json(fetch_all(BASE, login(BASE)))

BANNER = """<div class="toast" id="toast"></div>
<div style="position:fixed;bottom:0;inset-inline-start:0;z-index:95;background:rgba(20,16,10,.94);
     border:1px solid rgba(185,154,100,.4);border-inline-start:0;border-bottom:0;
     padding:7px 14px;font-size:11px;color:#dcc08c;border-start-end-radius:9px">
  نمونهٔ آفلاین — داده واقعی است، ولی این فایل فقط می‌خواند
</div>"""


def main():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    marker = "<script>\n\n\n/* ============================ state"
    if marker not in html:
        raise SystemExit("لنگر اسکریپت پیدا نشد — index.html تغییر کرده؟")
    # inject a *separate* <script> before the app's script — never inside it
    html = html.replace(marker, SHIM + "\n<script>\n\n\n/* ============================ state", 1)
    html = html.replace('<div class="toast" id="toast"></div>', BANNER, 1)
    OUT.write_text(html, encoding="utf-8")
    print(f"{OUT}  ({len(html)//1024} KB)")


if __name__ == "__main__":
    main()
