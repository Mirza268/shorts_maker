#!/usr/bin/env python3
"""
Shorts Maker (web) - YouTube link -> viral shorts
Features: heatmap se best moments, blur background.

Install:
    pip install flask yt-dlp
    (ffmpeg must be installed on your system)

Run:
    python app.py
    then open in your browser: http://localhost:5000
"""
import hmac
import math
import os
import subprocess
from sys import platform
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager

from flask import Flask, Response, jsonify, redirect, request, send_from_directory
from yt_dlp import YoutubeDL
from yt_dlp.utils import download_range_func

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "output")
os.makedirs(OUT, exist_ok=True)

# ---- Optional cloud storage (Backblaze B2 / Cloudflare R2 / any S3-compatible) ----
# S3_BUCKET set ho to shorts bucket mein save hoti hain aur server se delete ho jati hain.
S3_BUCKET = os.environ.get("S3_BUCKET")
_s3 = None


def s3():
    global _s3
    if _s3 is None:
        import boto3
        from botocore.config import Config
        _s3 = boto3.client(
            "s3",
            endpoint_url=os.environ["S3_ENDPOINT"],
            aws_access_key_id=os.environ["S3_KEY_ID"],
            aws_secret_access_key=os.environ["S3_SECRET"],
            region_name=os.environ.get("S3_REGION", "auto"),
            config=Config(signature_version="s3v4"),
        )
    return _s3

# When packaged with PyInstaller, keep ffmpeg.exe and deno.exe in the
# application\'s bin folder so yt-dlp and subprocess can find them.
BIN_DIR = os.path.join(BASE, "bin")
if os.path.isdir(BIN_DIR):
    os.environ["PATH"] = BIN_DIR + os.pathsep + os.environ.get("PATH", "")

app = Flask(__name__)

# Optional password for public hosting: set APP_PASSWORD (any username works)
APP_PASSWORD = os.environ.get("APP_PASSWORD")

WORKER_MODE = os.environ.get("WORKER_MODE") == "1"
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "")
QUEUE = []                 # jobs jo worker ka intezaar kar rahi hain
WORKER_SEEN = {"t": 0}     # worker ne aakhri baar kab poocha

@app.before_request
def guard():
    if request.path.startswith("/worker/"):
        return None
    if not APP_PASSWORD:
        return None
    a = request.authorization
    if a and hmac.compare_digest(str(a.password or ""), APP_PASSWORD):
        return None
    return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Shorts Maker"'})


def cookie_opts():
    """Optional: set YT_COOKIES=/path/cookies.txt if YouTube blocks your server IP."""
    p = os.environ.get("YT_COOKIES")
    return {"cookiefile": p} if p and os.path.exists(p) else {}
JOBS = {}
RUN_SLOT = threading.Semaphore(1)  # one job at a time = low load

# Platform profiles: size, caption font/margins (safe zone), max length (sec)
PROFILES = {
    "youtube": dict(w=1080, h=1920, font=84, side=60, margin_v=420, max_len=180),
    "reels":   dict(w=1080, h=1920, font=80, side=100, margin_v=480, max_len=90),
    "feed":    dict(w=1080, h=1350, font=72, side=60, margin_v=150, max_len=60),
}


CURRENT = {"id": None}


@contextmanager
def slot(job):
    """Waits for the single run slot; shows what is ahead; can be cancelled while waiting."""
    while not RUN_SLOT.acquire(timeout=1):
        if job.get("cancel"):
            raise RuntimeError("Cancelled")
        cur = JOBS.get(CURRENT["id"]) or {}
        if cur.get("cancel"):
            job["msg"] = "Waiting for the previous job to stop..."
        else:
            job["msg"] = "Waiting for another job to finish: " + (cur.get("msg") or "starting")
    CURRENT["id"] = job["id"]
    try:
        yield
    finally:
        CURRENT["id"] = None
        RUN_SLOT.release()


# ---------------------------------------------------------------- clip picking
def pick_from_heatmap(heatmap, duration, count, length):
    seg = heatmap[0]["end_time"] - heatmap[0]["start_time"]
    n = max(1, math.ceil(length / seg))
    vals = [h["value"] for h in heatmap]
    used = [False] * len(vals)
    picks = []
    for _ in range(count):
        best, best_i = -1, None
        for i in range(0, len(vals) - n + 1):
            if any(used[i:i + n]):
                continue
            score = sum(vals[i:i + n])
            if score > best:
                best, best_i = score, i
        if best_i is None:
            break
        for j in range(best_i, best_i + n):
            used[j] = True
        start = heatmap[best_i]["start_time"]
        picks.append((start, min(start + length, duration)))
    return sorted(picks)


def pick_fallback(duration, count, length):
    begin = duration * 0.08
    usable = duration * 0.84 - length
    if usable <= 0:
        return [(0, min(length, duration))]
    step = usable / (count - 1) if count > 1 else 0
    return [(begin + i * step, begin + i * step + length) for i in range(count)]

OUT_SCALE = float(os.environ.get("OUT_SCALE", "0.667"))

def enc_args():
    enc = os.environ.get("ENCODER", "libx264")

    if enc == "h264_nvenc":
        return [
            "-c:v", "h264_nvenc",
            "-preset", "p3",
            "-cq", os.environ.get("CRF", "28")
        ]

    if enc == "h264_qsv":
        return [
            "-c:v", "h264_qsv",
            "-global_quality", os.environ.get("CRF", "28")
        ]

    return [
        "-c:v", "libx264",
        "-preset", os.environ.get("X264_PRESET", "veryfast"),
        "-crf", os.environ.get("CRF", "28"),
        "-threads", os.environ.get("FFMPEG_THREADS", "0")
    ]

# ---------------------------------------------------------------- render
def build_graph(mode, prof):
    W = int(prof["w"] * OUT_SCALE) // 2 * 2
    H = int(prof["h"] * OUT_SCALE) // 2 * 2
    if mode == "blur":
        bw, bh = W // 4, (H // 4) // 2 * 2
        # blur a small frame (cheap), then upscale; real video in the center
        chain = (
            "[0:v]split=2[a][b];"
            f"[a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
            f"boxblur=6:1,scale={W}:{H}[bg];"
            f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2"
        )
    else:
        chain = (
            f"[0:v]crop=w='min(iw,ih*{W}/{H})':h='min(ih,iw*{H}/{W})',"
            f"scale={W}:{H}"
        )
    return chain + "[v]", "[v]"

def yt_base():
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "js_runtimes": {"deno": {}},
        "remote_components": ["ejs:github"],
        **cookie_opts(),
    }

def make_short(url, start, end, out_path, mode, prof):
    with tempfile.TemporaryDirectory() as tmp:
        opts = {
            **yt_base(),
            "format": "bv*[height<=720]+ba/b[height<=720]",
            "download_ranges": download_range_func(None, [(start, end)]),
            "force_keyframes_at_cuts": False,
            "concurrent_fragment_downloads": 4,
            "outtmpl": os.path.join(tmp, "clip.%(ext)s"),
            "merge_output_format": "mp4",
        }
        with YoutubeDL(opts) as ydl:
            ydl.download([url])

        graph, label = build_graph(mode, prof)
        pix_fmt = (
            "nv12"
            if os.environ.get("ENCODER") == "h264_qsv"
            else "yuv420p"
)
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", "clip.mp4",
                "-filter_complex", graph, "-map", label, "-map", "0:a?",
                *enc_args(),
                "-pix_fmt", pix_fmt, "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", out_path,
            ],
            check=True,
            cwd=tmp,
        )

def friendly_error(ex):
    m = str(ex)
    if "Sign in to confirm" in m:
        return "YouTube blocked this request (bot check). Please try again later."
    if "not made this video available in your country" in m:
        return "This video isn't available in this region. Please try a different video."
    if "Private video" in m or "Video unavailable" in m:
        return "This video is private or unavailable."
    return "Error: " + m[:300]

def run_job(jid, url, count, length, mode, platform):
    job = JOBS[jid]
    prof = PROFILES[platform]
    try:
        job["msg"] = "Waiting in queue..."
        with slot(job):
            job["state"] = "running"
            job["msg"] = "Fetching video info..."
            with YoutubeDL({**yt_base(), "skip_download": True}) as ydl:
                info = ydl.extract_info(url, download=False)
            duration = info["duration"]
            length = min(length, int(duration), prof["max_len"])
            heatmap = info.get("heatmap")
            clips = (
                pick_from_heatmap(heatmap, duration, count, length)
                if heatmap
                else pick_fallback(duration, count, length)
            )
            job["total"] = len(clips)
            job["title"] = info.get("title", "")
            job["heatmap"] = bool(heatmap)

            folder = os.path.join(OUT, jid)
            os.makedirs(folder, exist_ok=True)
            for i, (s, e) in enumerate(clips, 1):
                if job.get("cancel"):
                    raise RuntimeError("Cancelled")
                job["msg"] = f"Making short {i}/{len(clips)} ({int(s)}s - {int(e)}s)"
                name = f"short_{i}.mp4"
                path = os.path.join(folder, name)
                make_short(url, s, e, path, mode, prof)
                if S3_BUCKET:
                    job["msg"] = f"Saving short {i}/{len(clips)} to cloud..."
                    s3().upload_file(path, S3_BUCKET, f"{jid}/{name}", ExtraArgs={"ContentType": "video/mp4"})
                    os.remove(path)
                job["files"].append(f"{jid}/{name}")
                job["done"] = i
        if S3_BUCKET:
            try:
                os.rmdir(folder)
            except OSError:
                pass
        job["state"] = "done"
        job["msg"] = "Done! Your shorts are ready."
    except Exception as ex:  # noqa: BLE001
        job["state"] = "error"
        job["msg"] = "Cancelled." if job.get("cancel") else f"Error: {str(ex)[:300]}"


# ---------------------------------------------------------------- routes
@app.post("/api/start")
def start():
        if os.environ.get("ALLOW_YT", "1") != "1":
            return jsonify(error="YouTube links are disabled on this demo. Please upload a video."), 403
        d = request.get_json(force=True)
        url = (d.get("url") or "").strip()
        if "youtube.com" not in url and "youtu.be" not in url:
            return jsonify(error="Please enter a valid YouTube link"), 400
        count = max(1, min(int(d.get("count", 3)), 20))
        length = max(10, min(int(d.get("length", 30)), 180))
        mode = "blur" if d.get("mode") == "blur" else "crop"
        platform = d.get("platform") if d.get("platform") in PROFILES else "youtube"
        if WORKER_MODE and time.time() - WORKER_SEEN["t"] > 30:
            return jsonify(error="The video worker is offline right now. Please try again later."), 503
        for j in JOBS.values():  # new job = stop older unfinished ones
            if j["state"] in ("queued", "running"):
                j["cancel"] = True
        jid = uuid.uuid4().hex[:10]
        JOBS[jid] = dict(id=jid, state="queued", msg="", done=0, total=0, files=[], title="")
        if WORKER_MODE:
            JOBS[jid]["msg"] = "Waiting for the worker..."
            JOBS[jid]["req"] = dict(url=url, count=count, length=length, mode=mode, platform=platform)
            QUEUE.append(jid)
        else:
            threading.Thread(
            target=run_job, args=(jid, url, count, length, mode, platform), daemon=True
        ).start()
        return jsonify(id=jid)

def worker_auth():
    t = request.headers.get("X-Worker-Token", "")
    return bool(WORKER_TOKEN) and hmac.compare_digest(t, WORKER_TOKEN)


@app.get("/worker/next")
def worker_next():
    if not worker_auth():
        return "", 403
    WORKER_SEEN["t"] = time.time()
    while QUEUE:
        jid = QUEUE.pop(0)
        job = JOBS.get(jid)
        if job and not job.get("cancel"):
            job["state"] = "running"
            job["msg"] = "Starting..."
            return jsonify(id=jid, job=job["req"])
    return jsonify(job=None)


@app.post("/worker/update/<jid>")
def worker_update(jid):
    if not worker_auth():
        return "", 403
    job = JOBS.get(jid)
    if not job:
        return jsonify(cancel=True)
    d = request.get_json(force=True)
    for k in ("state", "msg", "done", "total", "files", "title", "heatmap"):
        if k in d:
            job[k] = d[k]
    return jsonify(cancel=bool(job.get("cancel")))

@app.get("/api/status/<jid>")
def status(jid):
    return jsonify(JOBS.get(jid) or {"state": "error", "msg": "Job not found"})


@app.post("/api/cancel/<jid>")
def cancel(jid):
    if jid in JOBS:
        JOBS[jid]["cancel"] = True
    return jsonify(ok=True)


@app.get("/files/<path:p>")
def files(p):
    if S3_BUCKET:
        params = {"Bucket": S3_BUCKET, "Key": p}
        if request.args.get("dl"):
            params["ResponseContentDisposition"] = 'attachment; filename="%s"' % p.replace("/", "_")
        return redirect(s3().generate_presigned_url("get_object", Params=params, ExpiresIn=3600))
    return send_from_directory(OUT, p)


@app.get("/")
def index():
    return Response(INDEX, mimetype="text/html")


INDEX = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Shorts Maker</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@600;800&family=Instrument+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{color-scheme:dark;--bg:#07060d;--ink:#f6f3ff;--mut:#9d97b8;--ok:#5eead4;--g:linear-gradient(135deg,#ff3d7f,#ff7a3d);--glass:linear-gradient(180deg,rgba(255,255,255,.075),rgba(255,255,255,.03));--bd:rgba(255,255,255,.1)}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;color:var(--ink);font:16px/1.55 "Instrument Sans",system-ui,sans-serif;min-height:100vh;overflow-x:hidden}
.aur{position:fixed;inset:-20vmax;z-index:-2;background:radial-gradient(40vmax 40vmax at 18% 18%,rgba(124,92,255,.38),transparent 60%),radial-gradient(36vmax 36vmax at 82% 28%,rgba(255,61,127,.3),transparent 60%),radial-gradient(42vmax 42vmax at 50% 95%,rgba(255,122,61,.18),transparent 60%);animation:drift 26s ease-in-out infinite alternate}
@keyframes drift{to{transform:translate3d(3vmax,2vmax,0) rotate(7deg) scale(1.1)}}
.grain{position:fixed;inset:0;z-index:-1;opacity:.07;pointer-events:none;background:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='160' height='160'><filter id='n'><feTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='2' stitchTiles='stitch'/></filter><rect width='100%' height='100%' filter='url(%23n)'/></svg>")}
main{max-width:1100px;margin:0 auto;padding:26px 18px 90px}
.brand{display:flex;align-items:center;gap:10px;font:800 19px "Bricolage Grotesque",system-ui,sans-serif;letter-spacing:-.01em}
.logo{width:32px;height:32px;border-radius:10px;background:var(--g);display:grid;place-items:center;box-shadow:0 8px 24px -6px rgba(255,61,127,.7)}
h1{font:800 clamp(42px,7.4vw,88px)/.95 "Bricolage Grotesque",system-ui,sans-serif;letter-spacing:-.04em;margin:46px 0 16px;max-width:12ch;background:linear-gradient(180deg,#fff 30%,#b3a9de);-webkit-background-clip:text;background-clip:text;color:transparent}
.lead{color:var(--mut);font-size:18px;margin:0 0 38px;max-width:50ch}
.grid{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:22px;align-items:start}
.panel{background:var(--glass);border:1px solid var(--bd);border-radius:30px;padding:30px;backdrop-filter:blur(24px) saturate(150%);-webkit-backdrop-filter:blur(24px) saturate(150%);box-shadow:inset 0 1px 0 rgba(255,255,255,.1),0 50px 90px -50px #000}
.field{margin-top:24px}
label,.lab{display:block;font-weight:600;font-size:15px;margin-bottom:10px}
.help{color:var(--mut);font-weight:400;font-size:13.5px}
.urlrow{display:flex;gap:10px}
input[type=text]{flex:1;min-width:0;padding:17px 18px;border-radius:16px;border:1px solid var(--bd);background:rgba(0,0,0,.35);color:var(--ink);font:inherit;font-size:16px;transition:box-shadow .2s,border-color .2s}
input[type=text]::placeholder{color:#6c668a}
input[type=text]:focus{outline:0;border-color:#ff5c93;box-shadow:0 0 0 4px rgba(255,61,127,.22)}
button{font:inherit;color:inherit;cursor:pointer}
.ghost{padding:0 20px;border-radius:16px;border:1px solid var(--bd);background:rgba(255,255,255,.06);font-weight:600;transition:background .2s}
.ghost:hover{background:rgba(255,255,255,.12)}
:focus-visible{outline:3px solid var(--ok);outline-offset:2px}
.seg{position:relative;display:grid;grid-template-columns:repeat(var(--n),1fr);padding:5px;background:rgba(0,0,0,.4);border:1px solid var(--bd);border-radius:18px}
.seg button{position:relative;z-index:1;background:none;border:0;padding:12px 8px;border-radius:13px;text-align:center;font-weight:600;font-size:14.5px;line-height:1.25;color:var(--mut);transition:color .25s}
.seg button.on{color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.3)}
.seg small{display:block;font-size:12px;font-weight:400;opacity:.85;margin-top:2px}
.thumb{position:absolute;top:5px;bottom:5px;left:0;width:0;border-radius:13px;background:linear-gradient(135deg,#e8336f,#ff6b3d);box-shadow:0 10px 26px -8px rgba(255,61,127,.75),inset 0 1px 0 rgba(255,255,255,.3);transition:transform .4s cubic-bezier(.3,1.25,.4,1),width .4s}
.rng{display:flex;align-items:center;gap:16px}
input[type=range]{-webkit-appearance:none;appearance:none;flex:1;height:28px;background:transparent;margin:0}
input[type=range]::-webkit-slider-runnable-track{height:6px;border-radius:6px;background:linear-gradient(90deg,#ff3d7f,#ff7a3d) 0/var(--p,0%) 100% no-repeat,rgba(255,255,255,.13)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;margin-top:-8px;border-radius:50%;background:#fff;box-shadow:0 0 0 5px rgba(255,61,127,.28),0 4px 14px rgba(0,0,0,.6)}
input[type=range]::-moz-range-track{height:6px;border-radius:6px;background:rgba(255,255,255,.13)}
input[type=range]::-moz-range-progress{height:6px;border-radius:6px;background:#ff5a63}
input[type=range]::-moz-range-thumb{width:22px;height:22px;border:0;border-radius:50%;background:#fff;box-shadow:0 0 0 5px rgba(255,61,127,.28)}
output{min-width:70px;text-align:center;padding:5px 12px;border-radius:99px;background:rgba(255,255,255,.07);border:1px solid var(--bd);font-weight:700;font-size:14px;font-variant-numeric:tabular-nums}
.sw{display:flex;align-items:center;justify-content:space-between;gap:12px}
.sw label{margin:0}
.tg{appearance:none;-webkit-appearance:none;width:52px;height:30px;border-radius:99px;background:rgba(255,255,255,.14);position:relative;cursor:pointer;flex:none;transition:background .25s;margin:0}
.tg::after{content:"";position:absolute;top:3px;left:3px;width:24px;height:24px;border-radius:50%;background:#fff;box-shadow:0 2px 8px rgba(0,0,0,.4);transition:transform .3s cubic-bezier(.3,1.3,.4,1)}
.tg:checked{background:var(--g)}.tg:checked::after{transform:translateX(22px)}
#go{position:relative;overflow:hidden;margin-top:30px;width:100%;padding:19px;border:0;border-radius:20px;background:var(--g);color:#fff;font:800 19px "Bricolage Grotesque",system-ui,sans-serif;text-shadow:0 1px 3px rgba(0,0,0,.28);box-shadow:0 22px 44px -14px rgba(255,61,127,.7),inset 0 1px 0 rgba(255,255,255,.4);display:flex;align-items:center;justify-content:center;gap:10px;transition:transform .15s}
#go:hover:not(:disabled){transform:translateY(-2px)}
#go:active:not(:disabled){transform:translateY(0)}
#go::after{content:"";position:absolute;inset:0;background:linear-gradient(110deg,transparent 30%,rgba(255,255,255,.4) 50%,transparent 70%);transform:translateX(-120%)}
#go:hover::after,#go.busy::after{animation:shine 1.3s ease-in-out infinite}
@keyframes shine{to{transform:translateX(120%)}}
#go:disabled{cursor:wait}
#st{margin-top:18px;color:var(--mut);min-height:24px}#st.err{color:#ff8fa3}
.bar{height:7px;background:rgba(255,255,255,.1);border-radius:7px;margin-top:8px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--g);border-radius:7px;box-shadow:0 0 16px rgba(255,61,127,.8);transition:width .5s}
.preview{position:sticky;top:20px;text-align:center;padding:30px 20px 24px}
.float{animation:float 6s ease-in-out infinite}
@keyframes float{50%{transform:translateY(-9px)}}
.phone{--rx:0deg;--ry:0deg;position:relative;width:236px;margin:0 auto;padding:9px;border-radius:42px;border:1px solid rgba(255,255,255,.2);background:linear-gradient(145deg,#2d2850,#0d0b17);transform:perspective(900px) rotateY(var(--ry)) rotateX(var(--rx));transition:transform .18s;box-shadow:0 60px 80px -34px rgba(255,61,127,.55),0 0 0 1px #000}
.phone::before{content:"";position:absolute;top:15px;left:50%;width:56px;height:16px;margin-left:-28px;border-radius:12px;background:#05040a;z-index:3}
.screen{position:relative;overflow:hidden;border-radius:33px;background:#000;aspect-ratio:9/16;transition:aspect-ratio .3s}
.bgblur{position:absolute;inset:-20%;background:linear-gradient(160deg,#ffb36b,#ff4d8d 45%,#3b2a8f);filter:blur(16px) brightness(.6)}
.clip{position:absolute;left:0;right:0;top:50%;transform:translateY(-50%);aspect-ratio:16/9;background:linear-gradient(160deg,#ffb36b,#ff4d8d 45%,#3b2a8f);display:grid;place-items:center}
.clip::after{content:"";width:34%;aspect-ratio:1;border-radius:50%;background:rgba(255,255,255,.9);box-shadow:0 0 40px rgba(255,255,255,.6)}
[data-mode=crop] .bgblur{display:none}
[data-mode=crop] .clip{top:0;bottom:0;transform:none;aspect-ratio:auto}
.ui{position:absolute;inset:0;pointer-events:none}
.rail{position:absolute;right:9px;bottom:24%;display:grid;gap:11px}
.rail b{width:27px;height:27px;border-radius:50%;background:rgba(255,255,255,.3)}
.handle{position:absolute;left:12px;right:56px;bottom:12px;display:grid;gap:6px}
.handle i{display:block;height:7px;border-radius:4px;background:rgba(255,255,255,.45)}
.handle i:first-child{width:45%}.handle i:last-child{width:85%}
[data-plat=feed] .ui{display:none}
.pcap{position:absolute;left:8%;right:8%;text-align:center;font:800 20px/1.15 "Bricolage Grotesque",system-ui,sans-serif;color:#fff;-webkit-text-stroke:4px #000;paint-order:stroke fill;transition:bottom .3s}
.pcap span{display:inline-block;transition:color .15s,transform .15s}
.pcap span.on{color:#ffe14d;transform:scale(1.12)}
.busy-ph .screen::after{content:"";position:absolute;left:0;right:0;height:30%;background:linear-gradient(transparent,rgba(255,255,255,.22),transparent);animation:scan 1.6s linear infinite;z-index:2}
@keyframes scan{from{top:-30%}to{top:100%}}
#pnote{color:var(--mut);font-size:13.5px;margin:22px 0 0}
.rh{font:800 30px "Bricolage Grotesque",system-ui,sans-serif;letter-spacing:-.02em;margin:52px 0 0}
.res{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:16px;margin-top:18px}
.cc{background:var(--glass);border:1px solid var(--bd);border-radius:22px;padding:10px;transition:transform .2s,box-shadow .2s}
.cc:hover{transform:translateY(-4px);box-shadow:0 30px 50px -28px rgba(255,61,127,.55)}
.tag{display:flex;align-items:center;gap:8px;font-weight:600;font-size:13.5px;margin:2px 4px 9px;color:var(--mut)}
.tag::before{content:"";width:8px;height:8px;border-radius:50%;background:var(--g)}
.cc video{width:100%;display:block;border-radius:14px;background:#000}
.sk{border-radius:14px;background:linear-gradient(100deg,rgba(255,255,255,.05) 30%,rgba(255,255,255,.14) 50%,rgba(255,255,255,.05) 70%) 0 0/200% 100%;animation:sh 1.4s linear infinite}
@keyframes sh{to{background-position:-200% 0}}
.dl{display:block;text-align:center;margin-top:10px;padding:11px;border-radius:13px;border:1px solid var(--bd);color:#fff;font-weight:700;text-decoration:none;transition:background .2s,border-color .2s}
.dl:hover{background:var(--g);border-color:transparent}
input[type=file]{width:100%;padding:10px;border-radius:16px;border:1.5px dashed rgba(255,255,255,.22);background:rgba(0,0,0,.35);color:var(--mut);font:inherit;font-size:14.5px;cursor:pointer;transition:border-color .2s,background .2s}
input[type=file]:hover{border-color:#ff5c93;background:rgba(255,61,127,.07)}
input[type=file]::file-selector-button{margin-right:14px;padding:11px 18px;border:0;border-radius:12px;background:var(--g);color:#fff;font:700 14px "Instrument Sans",system-ui,sans-serif;cursor:pointer;box-shadow:0 10px 22px -10px rgba(255,61,127,.7);transition:transform .15s}
input[type=file]::file-selector-button:hover{transform:translateY(-1px)}
.badge{display:inline-flex;align-items:center;gap:7px;margin-left:10px;padding:3px 11px;border-radius:99px;border:1px solid var(--bd);background:rgba(255,255,255,.06);font-size:12.5px;font-weight:600;color:var(--mut);vertical-align:middle}
.badge::before{content:"";width:8px;height:8px;border-radius:50%;background:#6c668a}
.badge.on{color:var(--ok)}.badge.on::before{background:var(--ok);box-shadow:0 0 10px var(--ok)}
.badge.off{color:#ff8fa3}.badge.off::before{background:#ff5c7a}
input[type=text]:disabled,.ghost:disabled{opacity:.45;cursor:not-allowed}
@media(max-width:860px){.grid{grid-template-columns:1fr}.preview{position:static;order:-1}.phone{width:170px}.panel{padding:22px}.seg small{display:none}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
</style></head><body>
<div class="aur"></div><div class="grain"></div>
<main>
<div class="brand"><span class="logo"><svg width="14" height="14" viewBox="0 0 14 14"><path d="M3 1.5v11l9-5.5z" fill="#fff"/></svg></span>Shorts Maker</div>
<h1>One link. Viral shorts.</h1>
<p class="lead">Paste a YouTube link. We pick the most-watched moments and turn them into vertical clips.</p>
<div class="grid">
<section class="panel">
  <label for="url">YouTube link <span class="badge" id="wbadge">Checking...</span></label>
  <div class="urlrow"><input type="text" id="url" placeholder="https://www.youtube.com/watch?v=..." autocomplete="off"><button class="ghost" id="paste" type="button">Paste</button></div>
  <div class="field" id="upbox"><label for="file">Or upload a video <span class="help" id="uphelp"></span></label>
  <input type="file" id="file" accept="video/*"></div>
  <div id="notice" class="help" style="margin-top:12px"></div>
  <div class="field"><span class="lab" id="l1">Platform</span>
    <div class="seg" id="plat" style="--n:3" role="radiogroup" aria-labelledby="l1"><i class="thumb"></i>
      <button type="button" role="radio" aria-checked="true" data-v="youtube" class="on">YouTube Shorts<small>9:16</small></button>
      <button type="button" role="radio" aria-checked="false" data-v="reels">Instagram Reels<small>9:16</small></button>
      <button type="button" role="radio" aria-checked="false" data-v="feed">Instagram Feed<small>4:5</small></button>
    </div></div>

  <div class="field"><span class="lab" id="l2">Video style</span>
    <div class="seg" id="mode" style="--n:2" role="radiogroup" aria-labelledby="l2"><i class="thumb"></i>
      <button type="button" role="radio" data-v="blur" >Blur background<small>full video in the center</small></button>
      <button type="button" role="radio" aria-checked="true" data-v="crop" class="on">Center crop</button>
    </div></div>

  <div class="field"><label for="count">Number of shorts</label>
    <div class="rng"><input type="range" id="count" min="1" max="20" value="3"><output id="cv">3</output></div></div>

  <div class="field"><label for="len">Length of each short</label>
    <div class="rng"><input type="range" id="len" min="10" max="180" value="30"><output id="lv">30 sec</output></div></div>

  <button id="go" type="button"><span id="gol">Generate shorts</span><svg width="18" height="18" viewBox="0 0 18 18" fill="none"><path d="M3 9h11M10 4l5 5-5 5" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
  <button class="ghost" id="cancel" type="button" hidden style="width:100%;margin-top:10px;padding:13px">Cancel</button>
  <div id="st" role="status" aria-live="polite"></div><div class="bar"><i id="pb"></i></div>
</section>

<aside class="panel preview" aria-label="Preview" id="shell" data-plat="youtube">
  <div class="float"><div class="phone" id="phone" data-mode="blur"><div class="screen" id="screen"><div class="bgblur"></div><div class="clip"></div>
    <div class="ui"><div class="rail"><b></b><b></b><b></b></div><div class="handle"><i></i><i></i></div></div>
</div></div></div>
  <p id="pnote"></p>
</aside>
</div>
<h2 class="rh" id="rh" hidden>Your shorts</h2>
<section class="res" id="res"></section>
</main>
<script>
const $=id=>document.getElementById(id);
const P={youtube:{ar:"9/16",mv:21.9,max:180,size:"1080x1920"},reels:{ar:"9/16",mv:25,max:90,size:"1080x1920"},feed:{ar:"4/5",mv:11.1,max:60,size:"1080x1350"}};
const RM=matchMedia("(prefers-reduced-motion:reduce)").matches;
let plat="youtube",mode="crop",timer=null,runAr="9/16",cards=[],filled=0,curId=null;
let CFG={allow_yt:true,worker_online:true,max_mb:200};
function applyCfg(c){CFG=c;
  $("uphelp").textContent="(max "+c.max_mb+" MB)";
  const on=c.worker_online,hide=!c.allow_yt,b=$("wbadge");
  document.querySelector("label[for=url]").hidden=hide;
  document.querySelector(".urlrow").hidden=hide;
  $("url").disabled=!on;$("paste").disabled=!on;
  b.textContent=on?"Worker: online":"Worker: offline";
  b.className="badge "+(on?"on":"off");
  $("notice").textContent=hide?"Upload a video to get started.":(on?"":"YouTube link mode is offline. Upload a video instead, or message the author on LinkedIn to switch it on.");
}
function loadCfg(){fetch("/api/config").then(r=>r.json()).then(applyCfg).catch(()=>{});}
loadCfg();setInterval(loadCfg,20000);
function place(g){const b=g.querySelector(".on"),t=g.querySelector(".thumb");t.style.width=b.offsetWidth+"px";t.style.transform="translateX("+b.offsetLeft+"px)";}
function seg(id,cb){$(id).addEventListener("click",e=>{const b=e.target.closest("button");if(!b)return;
  $(id).querySelectorAll("button").forEach(x=>{x.classList.toggle("on",x===b);x.setAttribute("aria-checked",x===b)});cb(b.dataset.v);sync();});}
function fill(r){r.style.setProperty("--p",((r.value-r.min)/(r.max-r.min)*100)+"%");}
function sync(){
  const p=P[plat],l=$("len");
  l.max=p.max;if(+l.value>p.max)l.value=p.max;
  $("lv").textContent=l.value+" sec";$("cv").textContent=$("count").value;
  fill($("count"));fill(l);place($("plat"));place($("mode"));
  $("screen").style.aspectRatio=p.ar;
  $("phone").dataset.mode=mode;$("shell").dataset.plat=plat;
  $("pnote").textContent=p.size+" px.";
}
seg("plat",v=>plat=v);seg("mode",v=>mode=v);
["count","len"].forEach(i=>$(i).addEventListener("input",sync));
addEventListener("resize",sync);if(document.fonts)document.fonts.ready.then(sync);sync();
if(!RM){
  document.addEventListener("pointermove",e=>{const x=e.clientX/innerWidth-.5,y=e.clientY/innerHeight-.5;
    $("phone").style.setProperty("--ry",(x*16)+"deg");$("phone").style.setProperty("--rx",(-y*12)+"deg");});
}
function setSt(m,err){$("st").textContent=m;$("st").classList.toggle("err",!!err);}
function finish(){clearInterval(timer);$("go").disabled=false;$("go").classList.remove("busy");$("shell").classList.remove("busy-ph");$("cancel").hidden=true;$("gol").textContent="Generate shorts";}
$("cancel").onclick=()=>{if(curId){fetch("/api/cancel/"+curId,{method:"POST"});setSt("Cancelling...");}};
$("paste").onclick=async()=>{try{$("url").value=await navigator.clipboard.readText();}catch(e){$("url").focus();}};
$("url").addEventListener("keydown",e=>{if(e.key==="Enter")$("go").click();});
$("go").onclick=async()=>{
  const url=$("url").value.trim(),file=$("file").files[0];
  if(!url&&!file){setSt("Enter a YouTube link or choose a video file.",true);return;}
  if(file&&file.size>CFG.max_mb*1024*1024){setSt("File is too large. Max "+CFG.max_mb+" MB.",true);return;}
  $("res").innerHTML="";$("rh").hidden=true;cards=[];filled=0;$("pb").style.width="0";runAr=P[plat].ar;
  $("go").disabled=true;$("go").classList.add("busy");$("gol").textContent="Generating...";$("shell").classList.add("busy-ph");setSt("Starting...");
  try{
        let r;
    if(file){
      setSt("Uploading video...");
      const fd=new FormData();
      fd.append("file",file);fd.append("count",$("count").value);fd.append("length",$("len").value);
      fd.append("mode",mode);fd.append("platform",plat);
      r=await fetch("/api/upload",{method:"POST",body:fd});
    }else{
      r=await fetch("/api/start",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({url:url,count:+$("count").value,length:+$("len").value,mode:mode,platform:plat})});
    }
    const d=await r.json();
    if(!r.ok){setSt(d.error||"Something went wrong.",true);finish();return;}
    curId=d.id;$("cancel").hidden=false;
    timer=setInterval(()=>poll(d.id),1500);
  }catch(e){setSt("Can't reach the server. Is the app running in the terminal?",true);finish();}
};
async function poll(id){
  let s;try{s=await (await fetch("/api/status/"+id)).json();}catch(e){return;}
  setSt(s.msg||"",s.state==="error");
  if(s.total&&!cards.length){
    $("rh").hidden=false;
    for(let i=0;i<s.total;i++){const c=document.createElement("article");c.className="cc";
      c.innerHTML='<div class="tag">Short '+(i+1)+'</div><div class="sk"></div>';
      c.querySelector(".sk").style.aspectRatio=runAr;$("res").append(c);cards.push(c);}
  }
  if(s.total)$("pb").style.width=(s.done/s.total*100)+"%";
  for(;filled<s.files.length&&cards[filled];filled++){
    const f=s.files[filled],c=cards[filled];c.querySelector(".sk").remove();
    const v=document.createElement("video");v.src="/files/"+f;v.controls=true;v.preload="metadata";v.style.aspectRatio=runAr;
    const a=document.createElement("a");a.href="/files/"+f+"?dl=1";a.download="";a.textContent="Download";a.className="dl";
    c.append(v,a);
  }
  if(s.state==="done"||s.state==="error")finish();
}
</script></body></html>
"""

import upload_mode
upload_mode.register(app, globals())

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), threaded=True)
