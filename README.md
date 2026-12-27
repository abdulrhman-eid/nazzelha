---
title: Nazzelha
emoji: ⬇️
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# نزّلها — paste a link, get the video

A one-page site: paste a video link from YouTube, Instagram, TikTok, Facebook or X,
pick a quality, download the file. Small Python server, no framework, no database.

## What runs it

- `app.py` — the whole server (stdlib `http.server` + `yt-dlp` subprocesses)
- `index.html` — the page (Arabic RTL, mobile-first)
- `yt-dlp` + `ffmpeg` on the machine — that's the actual downloader

## Run locally

```bash
./run.sh            # then open http://localhost:8000
```

or with Docker:

```bash
docker build -t nazzelha .
docker run -p 8000:8000 nazzelha      # http://localhost:8000
```

## Host it

Any host that runs a container works (Hugging Face Spaces, Render, Fly, a VPS).
Two things the host must allow: outbound network, and a real `yt-dlp` process.

Environment variables:

| var | meaning | default |
| --- | --- | --- |
| `PORT` | port to listen on | `8000` (`7860` in Docker) |
| `PASSWORD` | if set, the page asks for a password first | empty (open) |
| `KEEP_MINUTES` | how long a downloaded file stays on the server | `60` |
| `DOWNLOAD_DIR` | where files are written | `./downloads` |

**Set `PASSWORD` on any public host.** Without it the URL is an open downloader
that anyone can use, and heavy use gets the host's IP throttled by the platforms.

## What works where

Tested from a datacenter IP (Dec 2026):

| platform | result |
| --- | --- |
| TikTok | works, no cookies (`curl_cffi` needed for impersonation) |
| Instagram | works for public reels/posts |
| Facebook | works for public videos |
| X | works for public posts with video |
| YouTube | **blocked** from datacenter IPs: "Sign in to confirm you're not a bot" |

YouTube works from a home connection. From a server it needs cookies from a
logged-in session (`--cookies cookies.txt`) or a residential proxy.

## Keeping it alive

Platforms change their players constantly. `yt-dlp` is the thing that breaks
first, so keep it current:

```bash
pip install -U yt-dlp
```

Rebuild the Docker image (or restart the Space) to pick up the new version.
