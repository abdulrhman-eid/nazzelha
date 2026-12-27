#!/usr/bin/env bash
# One-command run on your own machine. Needs Python 3.9+ and ffmpeg.
set -e
cd "$(dirname "$0")"
python3 -m pip install --quiet --upgrade "yt-dlp" "curl_cffi<0.17"
echo "افتح http://localhost:${PORT:-8000}"
PORT="${PORT:-8000}" exec python3 app.py
