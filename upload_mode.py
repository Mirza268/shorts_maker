"""
Upload mode for Shorts Maker.

Users can upload a video file instead of pasting a YouTube link. The file is
processed with ffmpeg (fast input seeking), the shorts go to the same storage
as before, and the original upload is always deleted afterwards.

Environment variables (all optional):
    MAX_UPLOAD_MB  max upload size in MB (default 200)
    ALLOW_YT       set to 0 to disable the YouTube link mode (default 1)
"""
import os
import subprocess
import tempfile
import threading
import time
import uuid

from flask import jsonify, request

ALLOWED_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "200"))


def register(app, g):
    """g = globals() of app.py (used to reuse its jobs, profiles, storage, etc.)."""
    OUT = g["OUT"]
    UP = os.path.join(tempfile.gettempdir(), "shorts_uploads")  # not served by /files
    os.makedirs(UP, exist_ok=True)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

    # remove leftovers from crashed jobs
    now = time.time()
    for name in os.listdir(UP):
        p = os.path.join(UP, name)
        try:
            if now - os.path.getmtime(p) > 3600:
                os.remove(p)
        except OSError:
            pass

    def probe_duration(path):
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, check=True)
        return float(r.stdout.strip())

    def make_short_local(src, start, end, out_path, mode, prof):
        graph, label = g["build_graph"](mode, prof)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error",
             "-ss", str(start), "-t", str(end - start), "-i", src,  # input seeking = fast
             "-filter_complex", graph, "-map", label, "-map", "0:a?",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-threads", "1",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
             "-movflags", "+faststart", out_path],
            check=True)

    def run_upload_job(jid, src, title, count, length, mode, platform):
        JOBS = g["JOBS"]
        job = JOBS[jid]
        prof = g["PROFILES"][platform]
        S3_BUCKET = g["S3_BUCKET"]
        folder = os.path.join(OUT, jid)
        try:
            job["msg"] = "Waiting in queue..."
            with g["slot"](job):
                job["state"] = "running"
                job["msg"] = "Reading video..."
                duration = probe_duration(src)
                length = min(length, int(duration), prof["max_len"])
                clips = g["pick_fallback"](duration, count, length)
                job["total"] = len(clips)
                job["title"] = title
                os.makedirs(folder, exist_ok=True)
                for i, (s, e) in enumerate(clips, 1):
                    if job.get("cancel"):
                        raise RuntimeError("Cancelled")
                    job["msg"] = f"Making short {i}/{len(clips)} ({int(s)}s - {int(e)}s)"
                    name = f"short_{i}.mp4"
                    path = os.path.join(folder, name)
                    make_short_local(src, s, e, path, mode, prof)
                    if S3_BUCKET:
                        job["msg"] = f"Saving short {i}/{len(clips)} to cloud..."
                        g["s3"]().upload_file(path, S3_BUCKET, f"{jid}/{name}",
                                              ExtraArgs={"ContentType": "video/mp4"})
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
        except subprocess.CalledProcessError:
            job["state"] = "error"
            job["msg"] = "Could not process this video file. Try an MP4 file."
        except Exception as ex:  # noqa: BLE001
            job["state"] = "error"
            job["msg"] = "Cancelled." if job.get("cancel") else g["friendly_error"](ex)
        finally:
            try:
                os.remove(src)  # the original upload is always deleted
            except OSError:
                pass

    @app.errorhandler(413)
    def too_big(e):
        return jsonify(
            error=f"File too large. The public demo accepts videos up to {MAX_UPLOAD_MB} MB. "
                  "For longer videos, use a YouTube link or run the app locally from GitHub."), 413

    @app.get("/api/config")
    def config():
        worker_mode = bool(g.get("WORKER_MODE"))
        online = (time.time() - g["WORKER_SEEN"]["t"] < 30) if worker_mode else True
        return jsonify(
            allow_yt=os.environ.get("ALLOW_YT", "1") == "1",
            worker_online=online,
            max_mb=MAX_UPLOAD_MB,
        )

    @app.post("/api/upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify(error="Please choose a video file."), 400
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in ALLOWED_EXT:
            return jsonify(error="Unsupported file type. Use MP4, MOV, MKV, WEBM or AVI."), 400
        try:
            count = max(1, min(int(request.form.get("count", 3)), 20))
            length = max(10, min(int(request.form.get("length", 30)), 180))
        except ValueError:
            return jsonify(error="Invalid settings."), 400
        mode = "blur" if request.form.get("mode") == "blur" else "crop"
        platform = request.form.get("platform")
        if platform not in g["PROFILES"]:
            platform = "youtube"

        JOBS = g["JOBS"]
        for j in JOBS.values():  # new job = stop older unfinished ones
            if j["state"] in ("queued", "running"):
                j["cancel"] = True
        jid = uuid.uuid4().hex[:10]
        src = os.path.join(UP, jid + ext)
        f.save(src)
        JOBS[jid] = dict(id=jid, state="queued", msg="", done=0, total=0, files=[], title="")
        threading.Thread(
            target=run_upload_job,
            args=(jid, src, os.path.splitext(f.filename)[0][:80], count, length, mode, platform),
            daemon=True,
        ).start()
        return jsonify(id=jid)