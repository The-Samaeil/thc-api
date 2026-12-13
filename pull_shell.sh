#!/usr/bin/env bash
# The big UI file lives in the public thc-gate repo (same account), so it is
# pulled at boot instead of sitting inside this Python repo. Standard library
# only — no curl/wget assumption.
set -e
cd "$(dirname "$0")"
mkdir -p static
python3 - <<'PY'
import urllib.request
url = "https://raw.githubusercontent.com/The-Samaeil/thc-gate/main/static/index.html"
dst = "static/index.html"
try:
    data = urllib.request.urlopen(url, timeout=20).read()
    open(dst, "wb").write(data)
    print("shell synced: %d bytes" % len(data), flush=True)
except Exception as e:
    print("shell sync FAILED: %s" % e, flush=True)
PY
