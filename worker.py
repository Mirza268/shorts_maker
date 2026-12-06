import os
import tempfile
import time

import requests
from yt_dlp import YoutubeDL

from app import (PROFILES, S3_BUCKET, friendly_error, make_short,
                 pick_fallback, pick_from_heatmap, s3, yt_base)

SITE = os.environ["SITE_URL"].rstrip("/")
H = {"X-Worker-Token": os.environ["WORKER_TOKEN"]}


def post(jid, **kw):
    try:
        r = requests.post(f"{SITE}/worker/update/{jid}", json=kw, headers=H, timeout=30)
        return bool(r.json().get("cancel"))
    except Exception as ex:
        print("update failed:", ex, flush=True)
        return False


def process(jid, req):
    url = req["url"]
    if "youtube.com" not in url and "youtu.be" not in url:
        post(jid, state="error", msg="Invalid link.")
        return
    prof = PROFILES[req["platform"]]
    files = []
    try:
        post(jid, state="running", msg="Fetching video info...")
        with YoutubeDL({**yt_base(), "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        duration = info["duration"]
        length = min(req["length"], int(duration), prof["max_len"])
        heatmap = info.get("heatmap")
        clips = (pick_from_heatmap(heatmap, duration, req["count"], length)
                 if heatmap else pick_fallback(duration, req["count"], length))
        post(jid, total=len(clips), title=info.get("title", ""), heatmap=bool(heatmap))
        with tempfile.TemporaryDirectory() as tmp:
            for i, (s, e) in enumerate(clips, 1):
                if post(jid, msg=f"Making short {i}/{len(clips)} ({int(s)}s - {int(e)}s)"):
                    post(jid, state="error", msg="Cancelled.")
                    return
                name = f"short_{i}.mp4"
                path = os.path.join(tmp, name)
                make_short(url, s, e, path, req["mode"], prof)
                post(jid, msg=f"Saving short {i}/{len(clips)} to cloud...")
                s3().upload_file(path, S3_BUCKET, f"{jid}/{name}",
                                 ExtraArgs={"ContentType": "video/mp4"})
                files.append(f"{jid}/{name}")
                post(jid, files=files, done=i)
        post(jid, state="done", msg="Done! Your shorts are ready.")
    except Exception as ex:  # noqa: BLE001
        print("job failed:", ex, flush=True)
        post(jid, state="error", msg=friendly_error(ex))


def main():
    print("Worker started. Waiting for jobs...", flush=True)
    while True:
        try:
            r = requests.get(f"{SITE}/worker/next", headers=H, timeout=60)
            if r.status_code == 403:
                print("Wrong WORKER_TOKEN", flush=True)
                time.sleep(30)
                continue
            data = r.json()
            if data.get("job"):
                process(data["id"], data["job"])
                continue
        except Exception as ex:  # noqa: BLE001
            print("poll error:", ex, flush=True)
        time.sleep(3)


if __name__ == "__main__":
    main()