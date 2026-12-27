#!/usr/bin/env python3
"""
نزّلها — paste a video link, download it in its quality.

Single-file server, no dependencies beyond yt-dlp + ffmpeg.
    python3 app.py            # http://localhost:8000
Env:
    PORT=8000        port to listen on
    PASSWORD=...     optional: require a password before use (for public hosting)
    KEEP_MINUTES=60  how long downloaded files are kept before cleanup
"""
import hashlib
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DL_DIR = os.environ.get("DOWNLOAD_DIR") or os.path.join(BASE, "downloads")
os.makedirs(DL_DIR, exist_ok=True)

PORT = int(os.environ.get("PORT", "8000"))
BOOT_ID = uuid.uuid4().hex[:8]

# A deploy starts a new container with an empty disk, but clear anything a previous
# process left behind anyway: no downloaded artifact should outlive a boot.
try:
    for _name in os.listdir(DL_DIR):
        _p = os.path.join(DL_DIR, _name)
        shutil.rmtree(_p, ignore_errors=True) if os.path.isdir(_p) else os.remove(_p)
except OSError:
    pass
PASSWORD = os.environ.get("PASSWORD", "").strip()
KEEP_MINUTES = int(os.environ.get("KEEP_MINUTES", "60"))
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()
AUTH_COOKIE = "vg_auth"
AUTH_TOKEN = hashlib.sha256(PASSWORD.encode()).hexdigest()[:32] if PASSWORD else ""

ALLOWED_HOSTS = {
    "youtube.com", "youtu.be", "instagram.com", "facebook.com", "fb.watch",
    "tiktok.com", "x.com", "twitter.com", "t.co",
}

JOBS = {}
JOBS_LOCK = threading.Lock()
SLOTS = threading.Semaphore(3)

# per-IP rate limits: generous for one person, tight enough that one visitor
# cannot hammer the host's IP until the platforms start blocking it
RATE = {}
RATE_LOCK = threading.Lock()
LIMITS = {"all": (120, 60), "info": (20, 60), "download": (6, 60)}


def rate_ok(ip, bucket):
    limit, window = LIMITS[bucket]
    now = time.time()
    with RATE_LOCK:
        per_ip = RATE.setdefault(ip, {})
        hits = [t for t in per_ip.get(bucket, []) if now - t < window]
        if len(hits) >= limit:
            per_ip[bucket] = hits
            return False
        hits.append(now)
        per_ip[bucket] = hits
        return True

PLATFORM_NAMES = {
    "youtube": "يوتيوب", "instagram": "إنستجرام", "facebook": "فيسبوك",
    "tiktok": "تيك توك", "twitter": "X",
}


# ---------------------------------------------------------------- helpers
def host_ok(raw_url):
    try:
        p = urlparse(raw_url.strip())
    except Exception:
        return False, "اللينك مش مفهوم"
    if p.scheme not in ("http", "https"):
        return False, "اللينك لازم يبدأ بـ http"
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]
    root = ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host
    if host in ALLOWED_HOSTS or root in ALLOWED_HOSTS:
        return True, host
    return False, "المنصة دي مش مدعومة"


ARABIC_ERRORS = [
    (r"sign in to confirm you.?re not a bot",
     "يوتيوب رفض الطلب من السيرفر ده لأنه بيحسبه بوت. جرّب من جهازك، أو فعّل كوكيز يوتيوب."),
    (r"ip address is blocked",
     "المنصة حاجبة عنوان السيرفر ده. جرّب من جهازك أو من شبكة تانية."),
    (r"private (video|post|account)|login required|requires authentication|rate.?limit|too many requests|429",
     "المحتوى ده محتاج تسجيل دخول أو عليه ضغط كبير. اللينكات العامة بس هي اللي بتشتغل."),
    (r"unsupported url",
     "اللينك مش مدعوم. اتأكد إنه لينك فيديو من يوتيوب أو إنستجرام أو تيك توك أو فيسبوك أو X."),
    (r"video unavailable|not available|has been removed|deleted|404",
     "الفيديو مش موجود أو اتحذف أو محجوب في المنطقة."),
    (r"requested format is not available",
     "الجودة دي مش متاحة للفيديو ده. اختار جودة تانية."),
    (r"timed out|timeout|connection reset|temporary failure|getaddrinfo",
     "الاتصال بالمنصة قطع. جرّب تاني."),
]


def human_error(raw):
    low = (raw or "").lower()
    for pattern, msg in ARABIC_ERRORS:
        if re.search(pattern, low):
            return msg
    return "حصلت مشكلة وأنا بجيب الفيديو. جرّب تاني أو جرّب لينك تاني."


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

ANDROID_UA = ("Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; samsung; "
              "SM-S911B; dm3q; qcom; en_US; 458229237)")


def guest_cookies(path):
    """Cookies Instagram hands any anonymous visitor (csrftoken, mid, datr).

    Not a login: the same cookies a browser with no account would get. Some media
    is served a fuller format list to a session that carries them.
    """
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    req = urllib.request.Request("https://www.instagram.com/",
                                 headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    op.open(req, timeout=25)
    rows = ["# Netscape HTTP Cookie File"]
    for c in cj:
        rows.append("\t".join([
            c.domain, "TRUE" if c.domain.startswith(".") else "FALSE", c.path,
            "TRUE" if c.secure else "FALSE", str(int(c.expires or 0)), c.name, c.value,
        ]))
    with open(path, "w") as fh:
        fh.write("\n".join(rows) + "\n")
    return len(rows) - 1


def cookie_args():
    """Optional: a cookies.txt from a logged-in browser, needed for YouTube on a server."""
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        return ["--cookies", COOKIES_FILE]
    return []


def run(cmd, timeout=90):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def ytdlp_info(url):
    cmd = [
        "yt-dlp", "-J", "--no-playlist", "--no-warnings",
        "--socket-timeout", "20", "--retries", "2", *cookie_args(), "--", url,
    ]
    p = run(cmd, timeout=90)
    if not p.stdout.strip():
        raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "no output")
    data = json.loads(p.stdout)
    if not data:
        raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "empty")
    return data


def size_of(fmt):
    for k in ("filesize", "filesize_approx"):
        if fmt.get(k):
            return int(fmt[k])
    tbr = fmt.get("tbr") or 0
    dur = fmt.get("duration") or 0
    if tbr and dur:
        return int(tbr * 1000 / 8 * dur)
    return 0


def real_size(f):
    """Only a size yt-dlp measured. Its bitrate-based guesses ran about twice the
    real file on TikTok, and a wrong number next to a download is worse than none."""
    return int(f.get("filesize") or 0)


def is_h264(f):
    return str(f.get("vcodec") or "").lower().startswith(("avc", "h264"))


def codec_rank(f):
    """iPhone-safe first: h264, then unknown (progressive Facebook streams are usually
    h264), and VP9/AV1 last because iOS will not decode them from a plain file."""
    vc = str(f.get("vcodec") or "").lower()
    if vc.startswith(("avc", "h264", "hvc", "hevc", "h265", "bytevc1")):
        return 2
    if not vc:
        return 1
    return 0


def quality_of(f):
    """Short side of the frame: a 720x1280 vertical is 720p, not 1280p."""
    h, w = f.get("height") or 0, f.get("width") or 0
    return min(h, w) if (h and w) else h


def build_presets(info):
    fmts = info.get("formats") or []
    vids = [f for f in fmts if f.get("vcodec") != "none" and quality_of(f)]
    h264_vids = [f for f in vids if is_h264(f)]
    if h264_vids:
        vids = h264_vids          # a stream the phone can decode beats a sharper one it cannot
    # an audio-only stream can report its codec as unknown (X's HLS audio does), so
    # only exclude the ones explicitly marked as carrying no audio
    auds = [f for f in fmts if f.get("vcodec") in (None, "none")
            and str(f.get("acodec")) != "none" and not f.get("height")]
    best_audio = max(auds, key=lambda f: (f.get("abr") or f.get("tbr") or 0), default=None)
    audio_size = real_size(best_audio) if best_audio else 0

    # one stream per quality, preferring mp4 and the highest bitrate
    by_q = {}
    for f in vids:
        q = quality_of(f)
        muxed = 1 if str(f.get("acodec")) not in ("none", "None") else 0
        score = (muxed, codec_rank(f), f.get("ext") == "mp4", f.get("tbr") or 0, size_of(f))
        if q not in by_q or score > by_q[q][0]:
            by_q[q] = (score, f)

    presets = []
    for i, q in enumerate(sorted(by_q, reverse=True)[:5]):
        f = by_q[q][1]
        # Select by size, never by format id: Instagram hands out new signed ids on
        # every request, so an id from the info call is already dead when the download
        # starts and yt-dlp silently falls back to the best single stream.
        w, h = f.get("width") or 0, f.get("height") or 0
        if w and h:
            sel = f'bv*[width<={w}][height<={h}]'
        else:
            sel = f'bv*[height<={h}]' if h else 'bv*'
        # Order matters: when the platform serves no audio track, "{sel}+ba" matches
        # nothing and yt-dlp used to fall through to plain "b" - the best single
        # stream - which silently ignored the quality the user picked. Asking for the
        # bare video stream before the combined fallback keeps the choice honest.
        fmt = f'{sel}+ba/{sel}/b'
        if f.get("acodec") not in (None, "none"):      # already has sound
            total = real_size(f)
        elif best_audio:
            total = real_size(f) + audio_size
        else:
            total = real_size(f)
        needs_fix = not is_h264(f)
        presets.append({
            "key": f"q{q}", "label": f"{q}p", "fmt": fmt,
            # No size in the label: every number the extractors give for these
            # platforms has been wrong by up to 2x. The real size shows after download.
            "sub": "MP4",
            "tag": "الأعلى" if i == 0 else "",
        })

    muxed_flat = [f for f in fmts
                  if str(f.get("acodec")) not in ("none", "None")
                  and str(f.get("vcodec")) not in ("none", "None")
                  and not f.get("height")]
    if muxed_flat and not presets:
        best_mux = max(muxed_flat, key=lambda f: (codec_rank(f), f.get("tbr") or 0, size_of(f)))
        presets.insert(0, {
            "key": "mux", "label": "أفضل جودة", "fmt": best_mux["format_id"],
            "sub": "MP4 · صوت وصورة", "tag": "الأعلى",
        })

    if not presets:
        presets.append({"key": "best", "label": "أفضل جودة", "sub": "MP4", "fmt": "bv*+ba/b", "tag": ""})

    if best_audio or info.get("duration"):
        presets.append({
            "key": "audio", "label": "صوت بس", "fmt": "ba/b",
            "sub": "MP3" + (f" · ~{fmt_size(audio_size)}" if audio_size else ""),
        })
    return presets


def probe_vcodec(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=60)
        return out.stdout.strip().lower()
    except Exception:
        return ""


def probe_vtag(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_tag_string", "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=60)
        return out.stdout.strip().lower()
    except Exception:
        return ""


IOS_SAFE = {"h264", "avc1"}  # HEVC plays as audio-only in many Android browsers: convert it


def remux_hvc1(src, dst):
    """HEVC tagged hev1 will not play on an iPhone; hvc1 does. Same bytes, new tag."""
    p = subprocess.run(["ffmpeg", "-y", "-i", src, "-c", "copy", "-tag:v", "hvc1",
                        "-movflags", "+faststart", dst], capture_output=True, text=True, timeout=600)
    return p.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0


def probe_summary(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height:format=duration",
             "-of", "json", path], capture_output=True, text=True, timeout=60)
        d = json.loads(out.stdout or "{}")
        return {
            "streams": [f'{x.get("codec_type")}:{x.get("codec_name")}'
                        + (f' {x.get("width")}x{x.get("height")}' if x.get("width") else "")
                        for x in d.get("streams", [])],
            "duration": d.get("format", {}).get("duration"),
        }
    except Exception:
        return None


def has_audio(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_name", "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=60)
        return bool(out.stdout.strip())
    except Exception:
        return False


def probe_bitrate(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=bit_rate",
             "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, timeout=60)
        return int(float(out.stdout.strip() or 0))
    except Exception:
        return 0


def transcode_for_ios(src, dst):
    """Opt-in only. Re-encode the picture to H.264 at the source's own resolution and
    under its own bitrate, so the result plays everywhere without getting bigger than
    what came in. Audio is copied, never re-encoded."""
    br = probe_bitrate(src)
    cmd = ["ffmpeg", "-y", "-i", src, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    if br:
        cap = int(br * 0.9)
        cmd += ["-maxrate", str(cap), "-bufsize", str(cap * 2)]
    cmd += ["-c:a", "copy"] if has_audio(src) else ["-an"]
    cmd += ["-movflags", "+faststart", dst]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    return p.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0


def fmt_size(n):
    if not n:
        return "—"
    mb = n / (1024 * 1024)
    if mb >= 1024:
        return f"{mb/1024:.1f} جيجا"
    if mb >= 1:
        return f"{mb:.0f} ميجا"
    return f"{max(1, round(mb*1024))} كيلو"


FMT_OK = re.compile(r"^[A-Za-z0-9_.\-+/*\[\]=<>]{1,120}$")


def clean_format(fmt, key):
    """The client sends back a selector we built; accept only selector-shaped text."""
    if fmt and FMT_OK.fullmatch(fmt):
        return fmt
    if key == "audio":
        return "ba/b"
    return "bv*+ba/b"


# ---------------------------------------------------------------- jobs
def start_job(url, fmt, preset, title, convert=False):
    job_id = uuid.uuid4().hex[:12]
    job_dir = os.path.join(DL_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id, "status": "queued", "percent": 0, "speed": "", "eta": "",
            "stage": "في الطابور", "file": None, "filename": None, "size": 0,
            "error": None, "raw": None, "created": time.time(), "dir": job_dir,
            "fmt": fmt, "probe": None, "convert": convert,
        }
    t = threading.Thread(target=run_job, args=(job_id, url, fmt, preset, title, convert), daemon=True)
    t.start()
    return job_id


PROGRESS_RE = re.compile(r"\[download\]\s+([\d.]+)%\s+of\s+~?\s*([\d.]+\s*\w+)\s+at\s+(\S+)\s+ETA\s+(\S+)")


def run_job(job_id, url, fmt, preset, title, convert=False):
    job = JOBS[job_id]
    job_dir = job["dir"]
    acquired = SLOTS.acquire(timeout=120)
    if not acquired:
        job.update(status="error", error="فيه تحميلات كتير شغالة دلوقتي. جرّب بعد شوية.", raw="queue timeout")
        return
    try:
        job.update(status="running", stage="بنستقبل الملف")
        safe = re.sub(r"[^\w\s\-.()]+", "", (title or "video")).strip()[:70] or "video"
        cmd = [
            "yt-dlp", "--no-playlist", "--newline", "--no-warnings", "--no-mtime",
            "--socket-timeout", "20", "--retries", "3",
            "-o", os.path.join(job_dir, safe + ".%(ext)s"),
            "-f", fmt,
        ]
        if preset == "audio":
            cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
        else:
            cmd += ["--merge-output-format", "mp4"]
        cmd += cookie_args() + ["--", url]

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        tail = []
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                tail.append(line)
                tail = tail[-40:]
            m = PROGRESS_RE.search(line)
            if m:
                job.update(percent=float(m.group(1)), speed=m.group(3), eta=m.group(4))
            elif "[Merger]" in line or "[ExtractAudio]" in line:
                job.update(stage="بيركّب الصوت والصورة", percent=99)
        proc.wait()

        if proc.returncode != 0:
            raw = "\n".join(tail[-6:])
            job.update(status="error", error=human_error(raw), raw=raw)
            return

        files = [os.path.join(job_dir, f) for f in os.listdir(job_dir)]
        files = [f for f in files if os.path.isfile(f) and not f.endswith(".part")]
        if not files:
            job.update(status="error", error="الملف مجاش. جرّب تاني.", raw="\n".join(tail[-6:]))
            return
        out = max(files, key=os.path.getsize)

        # H.264 is delivered untouched. Anything else (HEVC, VP9, AV1) is converted
        # automatically, because a phone shows those as sound with no picture. The
        # checkbox forces a conversion for a file that is already H.264.
        if preset != "audio":
            codec = probe_vcodec(out)
            if codec and (convert or codec not in IOS_SAFE):
                job.update(stage="بنحوّل الفيديو عشان يشتغل على أي موبايل", percent=99)
                fixed = os.path.join(job_dir, "h264_" + os.path.splitext(os.path.basename(out))[0] + ".mp4")
                before = os.path.getsize(out)
                if transcode_for_ios(out, fixed) and os.path.getsize(fixed) < before:
                    try:
                        os.remove(out)
                    except OSError:
                        pass
                    out = fixed
                else:
                    if os.path.exists(fixed):
                        os.remove(fixed)
                    job.update(stage="الملف زي ما هو")

        # A silent file is never presented as a complete one. If the platform has an
        # audio track it is not offering us, try once more for that track alone and
        # mux it in with a stream copy; if that fails too, say so on the result.
        if preset != "audio" and not has_audio(out):
            job.update(stage="بنحاول نجيب الصوت لوحده", percent=97)
            aud_dir = os.path.join(job_dir, "aud")
            os.makedirs(aud_dir, exist_ok=True)
            run(["yt-dlp", "-f", "ba", "--no-playlist", "--no-mtime", "--no-warnings",
                 "-o", os.path.join(aud_dir, "a.%(ext)s"), *cookie_args(), "--", url], timeout=240)
            got = []
            for name in sorted(os.listdir(aud_dir)):
                fp = os.path.join(aud_dir, name)
                if os.path.isfile(fp) and has_audio(fp):
                    got.append(fp)
            merged_ok = False
            if got:
                merged = os.path.join(job_dir, "with_audio_" + os.path.splitext(os.path.basename(out))[0] + ".mp4")
                pm = run(["ffmpeg", "-y", "-i", out, "-i", got[0], "-map", "0:v:0", "-map", "1:a:0",
                          "-c", "copy", "-movflags", "+faststart", merged], timeout=600)
                if pm.returncode == 0 and os.path.exists(merged) and has_audio(merged):
                    try:
                        os.remove(out)
                    except OSError:
                        pass
                    out = merged
                    merged_ok = True
            shutil.rmtree(aud_dir, ignore_errors=True)
            if not merged_ok:
                job["no_audio"] = True
                job.update(stage="نزل من غير صوت")

        job["probe"] = probe_summary(out)
        job.update(status="done", percent=100, stage="خلص",
                   file=out, filename=os.path.basename(out),
                   size=os.path.getsize(out), speed="", eta="")
    except subprocess.TimeoutExpired:
        job.update(status="error", error="التحميل خد وقت أطول من المسموح. جرّب جودة أقل.", raw="timeout")
    except Exception as e:  # noqa: BLE001
        job.update(status="error", error="حصلت مشكلة غير متوقعة.", raw=str(e))
    finally:
        SLOTS.release()


def public_job(job):
    return {k: job.get(k) for k in ("id", "status", "percent", "speed", "eta", "stage",
                                    "filename", "size", "error", "raw", "fmt", "probe",
                                    "no_audio")}


def cleanup_loop():
    while True:
        time.sleep(300)
        cutoff = time.time() - KEEP_MINUTES * 60
        now = time.time()
        with RATE_LOCK:
            for ip in list(RATE):
                fresh = {k: [t for t in v if now - t < 300] for k, v in RATE[ip].items()}
                if any(fresh.values()):
                    RATE[ip] = fresh
                else:
                    RATE.pop(ip, None)
        with JOBS_LOCK:
            dead = [j for j, v in JOBS.items() if v["created"] < cutoff]
            for j in dead:
                shutil.rmtree(JOBS[j]["dir"], ignore_errors=True)
                JOBS.pop(j, None)


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "nazzelha/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[-1].strip()      # last hop is the proxy's own append
        return self.client_address[0]

    def authed(self):
        if not AUTH_TOKEN:
            return True
        cookie = self.headers.get("Cookie", "")
        return f"{AUTH_COOKIE}={AUTH_TOKEN}" in cookie

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, {"ok": True, "boot": BOOT_ID, "jobs": len(JOBS)})
        if path == "/robots.txt":
            return self._send(200, "User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
        if not rate_ok(self.client_ip(), "all"):
            return self._send(429, {"error": "الطلبات كتير بسرعة. استنى دقيقة وجرّب تاني."},
                              extra=[("Retry-After", "60")])
        if path == "/login":
            return self._send(200, LOGIN_HTML, "text/html; charset=utf-8")
        if not self.authed():
            return self._send(302, "", extra=[("Location", "/login")])
        if path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/diag":
            qs = parse_qs(urlparse(self.path).query)
            q = qs.get("url", [""])[0]
            fmt = qs.get("fmt", ["bv*+ba/b"])[0]
            ok, why = host_ok(q)
            if not ok:
                return self._send(400, {"error": why})
            mode = qs.get("mode", [""])[0]
            extra = []
            out = {"fmt": fmt, "mode": mode}
            if "guest" in mode:
                try:
                    cf = os.path.join(DL_DIR, "ig_guest.txt")
                    out["guest_cookies"] = guest_cookies(cf)
                    extra += ["--cookies", cf]
                except Exception as e:  # noqa: BLE001
                    out["guest_err"] = str(e)
            if "android" in mode:
                extra += ["--user-agent", ANDROID_UA]
            p1 = run(["yt-dlp", "-F", "--no-playlist", *cookie_args(), *extra, "--", q], timeout=150)
            out["list_rc"] = p1.returncode
            out["list"] = (p1.stdout or "")[-4000:]
            tmpdir = os.path.join(DL_DIR, "diag_" + uuid.uuid4().hex[:8])
            os.makedirs(tmpdir, exist_ok=True)
            keep = "keep" in qs.get("keep", [""])[0]
            dl = ["yt-dlp", "-f", clean_format(fmt, "best"), "--merge-output-format", "mp4",
                  "--no-playlist", "--no-mtime", "-o", os.path.join(tmpdir, "%(id)s.%(ext)s"),
                  *cookie_args(), *extra]
            if keep:
                dl += ["-k"]          # keep the separate video and audio files it merged
            p2 = run(dl + ["--", q], timeout=420)
            out["dl_rc"] = p2.returncode
            out["dl_out"] = ((p2.stdout or "")[-800:] + "\n" + (p2.stderr or "")[-1200:])
            out["boot_id"] = BOOT_ID
            out["files"] = []
            for name in sorted(os.listdir(tmpdir)):
                fp = os.path.join(tmpdir, name)
                if not os.path.isfile(fp):
                    continue
                entry = {"name": name, "size": os.path.getsize(fp), "probe": probe_summary(fp)}
                try:
                    with open(fp, "rb") as fh:
                        entry["md5"] = hashlib.md5(fh.read()).hexdigest()
                except OSError:
                    pass
                out["files"].append(entry)
            biggest = max(out["files"], key=lambda e: e["size"]) if out["files"] else None
            if biggest:
                out["size"] = biggest["size"]
                out["probe"] = biggest["probe"]
                out["md5"] = biggest.get("md5")
            shutil.rmtree(tmpdir, ignore_errors=True)
            return self._send(200, out)

        if path == "/api/igapi":
            qs = parse_qs(urlparse(self.path).query)
            q = qs.get("url", [""])[0]
            m = re.search(r"/(reel|p|tv)/([A-Za-z0-9_-]+)", q)
            if not m:
                return self._send(400, {"error": "no shortcode"})
            code = m.group(2)
            out = {"shortcode": code}
            try:
                page = "https://www.instagram.com/%s/%s/" % (m.group(1), code)
                req = urllib.request.Request(page, headers={"User-Agent": BROWSER_UA})
                html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
                ids = re.findall(r'"media_id":"(\d+)"', html) or re.findall(r'"pk":"?(\d{8,})"?', html)
                out["html_len"] = len(html)
                out["ids"] = ids[:3]
                if not ids:
                    # the logged-out page is only a shell on some networks; the media
                    # id can be computed from the shortcode instead
                    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
                    n = 0
                    for ch in code:
                        n = n * 64 + alphabet.index(ch)
                    ids = [str(n)]
                    out["id_from_shortcode"] = True
                mid = ids[0]
                api = "https://i.instagram.com/api/v1/media/%s/info/" % mid
                hdr = {
                    "User-Agent": "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; "
                                  "samsung; SM-S911B; dm3q; qcom; en_US; 458229237)",
                    "X-IG-App-ID": "936619743392459",
                    "Accept": "*/*",
                }
                r2 = urllib.request.Request(api, headers=hdr)
                body = urllib.request.urlopen(r2, timeout=30).read().decode("utf-8", "ignore")
                out["api_len"] = len(body)
                out["api_head"] = body[:300]
                try:
                    j = json.loads(body)
                except Exception:
                    out["api_head"] = body[:300]
                    return self._send(200, out)
                items = j.get("items") or []
                out["items"] = len(items)
                if items:
                    it = items[0]
                    out["keys"] = sorted(k for k in it.keys() if "video" in k or "dash" in k or "audio" in k)
                    vv = it.get("video_versions") or []
                    out["video_versions"] = [
                        {"w": v.get("width"), "h": v.get("height"), "type": v.get("type")} for v in vv[:4]
                    ]
                    dash = it.get("video_dash_manifest") or ""
                    out["dash_len"] = len(dash)
                    out["dash_audio"] = re.findall(r'contentType="audio"', dash)[:2]
                    out["dash_mime"] = sorted(set(re.findall(r'mimeType="([^"]+)"', dash)))[:6]
                    if vv:
                        tmp = os.path.join(DL_DIR, "api_" + uuid.uuid4().hex[:8] + ".mp4")
                        try:
                            req3 = urllib.request.Request(vv[0]["url"], headers={"User-Agent": BROWSER_UA})
                            with urllib.request.urlopen(req3, timeout=90) as r3, open(tmp, "wb") as fh:
                                shutil.copyfileobj(r3, fh)
                            out["progressive_size"] = os.path.getsize(tmp)
                            out["progressive_probe"] = probe_summary(tmp)
                        finally:
                            if os.path.exists(tmp):
                                os.remove(tmp)
            except Exception as e:  # noqa: BLE001
                out["error"] = str(e)[:300]
            return self._send(200, out)

        if path == "/api/embed":
            qs = parse_qs(urlparse(self.path).query)
            q = qs.get("url", [""])[0]
            m = re.search(r"/(reel|p|tv)/([A-Za-z0-9_-]+)", q)
            if not m:
                return self._send(400, {"error": "no shortcode"})
            em = "https://www.instagram.com/%s/%s/embed/captioned/" % (m.group(1), m.group(2))
            out = {"embed_url": em}
            try:
                req = urllib.request.Request(em, headers={"User-Agent": BROWSER_UA})
                html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
                out["html_len"] = len(html)
                vids = re.findall(r'"video_url":"(.*?)"', html)
                out["video_urls"] = len(vids)
                if vids:
                    vu = vids[0].encode().decode("unicode_escape")
                    out["first"] = vu[:100]
                    tmp = os.path.join(DL_DIR, "emb_" + uuid.uuid4().hex[:8] + ".mp4")
                    req2 = urllib.request.Request(vu, headers={"User-Agent": BROWSER_UA})
                    with urllib.request.urlopen(req2, timeout=90) as r, open(tmp, "wb") as fh:
                        shutil.copyfileobj(r, fh)
                    out["size"] = os.path.getsize(tmp)
                    out["probe"] = probe_summary(tmp)
                    os.remove(tmp)
            except Exception as e:  # noqa: BLE001
                out["error"] = str(e)[:300]
            return self._send(200, out)

        if path == "/api/formats":
            q = parse_qs(urlparse(self.path).query).get("url", [""])[0]
            ok, why = host_ok(q)
            if not ok:
                return self._send(400, {"error": why})
            try:
                info = ytdlp_info(q)
            except Exception as e:  # noqa: BLE001
                return self._send(200, {"error": human_error(str(e)), "raw": str(e)[-400:]})
            rows = [{
                "id": f.get("format_id"), "ext": f.get("ext"),
                "vcodec": f.get("vcodec"), "acodec": f.get("acodec"),
                "w": f.get("width"), "h": f.get("height"),
                "size": size_of(f), "note": f.get("format_note"),
            } for f in (info.get("formats") or [])]
            return self._send(200, {"title": info.get("title"), "formats": rows})

        if path.startswith("/api/job/"):
            job_id = path.rsplit("/", 1)[-1]
            job = JOBS.get(job_id)
            if not job:
                return self._send(404, {"error": "التحميل مش موجود"})
            return self._send(200, public_job(job))
        if path.startswith("/file/"):
            return self.serve_file(path.rsplit("/", 1)[-1])
        return self._send(404, {"error": "not found"})

    def serve_file(self, job_id):
        job = JOBS.get(job_id)
        if not job or job["status"] != "done" or not job.get("file"):
            return self._send(404, {"error": "الملف مش جاهز"})
        path = job["file"]
        size = os.path.getsize(path)
        name = job["filename"]
        self.send_response(200)
        ctype = "audio/mpeg" if name.lower().endswith(".mp3") else "video/mp4"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" + _q(name))
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}

        if path == "/login":
            pw = (body.get("password") or "").strip()
            if hashlib.sha256(pw.encode()).hexdigest()[:32] == AUTH_TOKEN:
                return self._send(200, {"ok": True},
                                  extra=[("Set-Cookie",
                                          f"{AUTH_COOKIE}={AUTH_TOKEN}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax")])
            return self._send(401, {"error": "كلمة السر غلط"})

        if not self.authed():
            return self._send(401, {"error": "unauthorized"})

        ip = self.client_ip()
        if not rate_ok(ip, "all"):
            return self._send(429, {"error": "الطلبات كتير بسرعة. استنى دقيقة وجرّب تاني."},
                              extra=[("Retry-After", "60")])

        if path == "/api/info":
            if not rate_ok(ip, "info"):
                return self._send(429, {"error": "جربت كتير في وقت قصير. استنى دقيقة وجرّب تاني."},
                                  extra=[("Retry-After", "60")])
            url = (body.get("url") or "").strip()
            ok, why = host_ok(url)
            if not ok:
                return self._send(400, {"error": why})
            try:
                info = ytdlp_info(url)
            except Exception as e:  # noqa: BLE001
                raw = str(e)
                return self._send(200, {"error": human_error(raw), "raw": raw[-600:]})
            ext = (info.get("extractor_key") or "").lower()
            platform = next((v for k, v in PLATFORM_NAMES.items() if k in ext), info.get("extractor_key") or "")
            return self._send(200, {
                "title": info.get("title") or "فيديو",
                "uploader": info.get("uploader") or info.get("channel") or "",
                "duration": info.get("duration") or 0,
                "thumb": info.get("thumbnail") or "",
                "platform": platform,
                "presets": build_presets(info),
            })

        if path == "/api/download":
            if not rate_ok(ip, "download"):
                return self._send(429, {"error": "عدد التحميلات كتير في وقت قصير. استنى دقيقة وجرّب تاني."},
                                  extra=[("Retry-After", "60")])
            url = (body.get("url") or "").strip()
            preset = str(body.get("preset") or "best")
            ok, why = host_ok(url)
            if not ok:
                return self._send(400, {"error": why})
            if preset not in ("audio", "best", "mux") and not re.fullmatch(r"q\d{3,4}", preset):
                return self._send(400, {"error": "جودة غير معروفة"})
            # Instagram rotates its format ids on every request, so an id handed out by
            # /api/info is already stale when the download runs. Always re-extract here
            # and resolve the preset against the fresh list; the client's fmt is a last resort.
            fmt = None
            try:
                for cand in build_presets(ytdlp_info(url)):
                    if cand["key"] == preset:
                        fmt = cand["fmt"]
                        break
            except Exception:  # noqa: BLE001
                fmt = None
            if not fmt:
                fmt = body.get("fmt")
            job_id = start_job(url, clean_format(fmt, preset), preset,
                               body.get("title") or "video", bool(body.get("convert")))
            return self._send(200, {"id": job_id})

        return self._send(404, {"error": "not found"})


def _q(s):
    from urllib.parse import quote
    return quote(s, safe="")


LOGIN_HTML = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>نزّلها</title>
<style>body{font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif;background:#F5F6FA;
display:grid;place-items:center;height:100vh;margin:0;color:#12141A}
form{background:#fff;padding:28px;border-radius:20px;box-shadow:0 8px 30px #0000000d;width:min(340px,86vw)}
h1{font-size:20px;margin:0 0 18px}input{width:100%;box-sizing:border-box;padding:14px 16px;border:1px solid #E3E6EF;
border-radius:14px;font-size:16px;margin-bottom:12px}button{width:100%;padding:14px;border:0;border-radius:14px;
background:#2F6BFF;color:#fff;font-size:16px;font-weight:600}</style>
<form onsubmit="go(event)"><h1>نزّلها</h1>
<input id="p" type="password" placeholder="كلمة السر" autocomplete="current-password">
<button>دخول</button></form>
<script>async function go(e){e.preventDefault();
const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({password:document.getElementById('p').value})});
if(r.ok){location.href='/';}else{document.getElementById('p').value='';alert('كلمة السر غلط');}}</script>
</html>"""


def main():
    threading.Thread(target=cleanup_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"نزّلها شغالة على http://localhost:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
