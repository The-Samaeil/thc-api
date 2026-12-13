#!/usr/bin/env bash
# Render start: the app resolves ROOT from __file__, so it must stay at repo root.
cd "$(dirname "$0")"
./pull_shell.sh || true
# Render's PORT is whatever the platform assigns; default to 8080 locally.
exec python3 server.py
