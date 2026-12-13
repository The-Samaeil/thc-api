#!/usr/bin/env bash
# THE HUMAN CODE — workspace. The app resolves ROOT from __file__, so it must
# run from the repo root. Render assigns PORT; server.py reads it.
cd "$(dirname "$0")"
exec python3 server.py
