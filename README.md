# Shorts Maker

Turn a YouTube link into ready-to-post vertical shorts. Shorts Maker finds the most-watched moments of a video using YouTube's replay heatmap, cuts them, reframes them to 9:16 (or 4:5) and delivers the clips in a clean web interface.

<!-- Add a screenshot or demo GIF here -->
<!-- ![Shorts Maker demo](docs/demo.gif) -->

## Features

- **Smart clip selection:** picks the highest-engagement segments from YouTube's heatmap. Falls back to evenly spaced clips when no heatmap exists.
- **Platform presets:** YouTube Shorts (9:16), Instagram Reels (9:16) and Instagram Feed (4:5), each with its own size and maximum length.
- **Two video styles:** blurred-background (full video stays visible in the center) or center crop.
- **Efficient downloads:** only the needed segments are downloaded, never the whole video, so even multi-hour videos stay fast.
- **Live progress:** per-clip progress, cancel button, and clips appear on the page as soon as each one is ready.
- **Cloud storage:** finished shorts go to any S3-compatible bucket (Backblaze B2, Cloudflare R2, etc.), so the server's disk stays empty.
- **Worker architecture (optional):** run the website in the cloud and the heavy download and render work on your own machine.
- **Access control:** optional password protection for public hosting.

## How it works

```
Browser ──► Web app (Flask) ──► Job queue
                                   │
              ┌────────────────────┴───────────────────┐
              │ Local mode                             │ Worker mode
              ▼                                        ▼
     Runs in the same process              Home PC worker polls the web app,
     (yt-dlp + ffmpeg)                     downloads and renders the clips
              │                                        │
              └──────────────► S3-compatible bucket ◄──┘
                                        │
                              Presigned links ──► Browser
```

1. The user pastes a YouTube link and chooses a platform, style, number of clips and clip length.
2. The app reads the video metadata and heatmap with `yt-dlp` and selects the best segments.
3. For each segment, only that time range is downloaded, then `ffmpeg` reframes it to vertical.
4. Each finished short is uploaded to the bucket and shown on the page with a download button.

### Why a worker mode?

YouTube blocks most datacenter IP addresses (including free hosting tiers) with a bot check, and cookies expire often. In worker mode the public site runs in the cloud while the actual downloading runs from a residential connection, which avoids the problem without paid proxies.

## Tech stack

| Area | Tools |
|---|---|
| Backend | Python, Flask |
| Download | yt-dlp (with Deno as JS runtime) |
| Video processing | ffmpeg |
| Storage | S3-compatible (boto3), tested with Backblaze B2 |
| Frontend | Vanilla HTML, CSS and JavaScript (single file) |
| Hosting | Render (web app), any PC for the optional worker |

## Getting started (local)

### Prerequisites

- Python 3.10+
- [ffmpeg](https://ffmpeg.org/download.html) on your `PATH`
- [Deno](https://deno.com) on your `PATH` (used by yt-dlp for YouTube's JS challenges)

### Install and run

```bash
git clone https://github.com/Mirza268/shorts_maker.git
cd shorts_maker
pip install flask yt-dlp boto3 requests
python app.py
```

Open <http://localhost:5000>. Without any storage settings, shorts are saved to the local `output/` folder.

## Configuration

All settings are environment variables. Everything is optional for local use.

| Variable | Description |
|---|---|
| `APP_PASSWORD` | Enables HTTP basic auth (any username, this password). |
| `S3_BUCKET` | Bucket name. When set, shorts are uploaded there and removed from local disk. |
| `S3_ENDPOINT` | S3 endpoint, e.g. `https://s3.us-west-004.backblazeb2.com`. |
| `S3_REGION` | Bucket region, e.g. `us-west-004`. |
| `S3_KEY_ID` / `S3_SECRET` | Access key credentials (restrict the key to a single bucket). |
| `YT_COOKIES` | Path to a Netscape-format `cookies.txt`, for servers that YouTube blocks. |
| `WORKER_MODE` | Set to `1` on the web app to queue jobs for a remote worker. |
| `WORKER_TOKEN` | Shared secret between the web app and the worker. |
| `HOST` / `PORT` | Bind address and port (defaults: `127.0.0.1` / `5000`). |

## Deploying

### Web app on Render

1. Create a new **Web Service** from this repository.
2. Add the environment variables above (at minimum the `S3_*` settings, `APP_PASSWORD` and `HOST=0.0.0.0`).
3. Make sure `ffmpeg` and Deno are available in the build (for example through a Dockerfile).
4. Use the bucket in **private** mode. The app serves clips through short-lived presigned links.

### Worker on your own machine (recommended for YouTube links)

1. On the web app, set `WORKER_MODE=1` and a long random `WORKER_TOKEN`.
2. On your PC, set the same token plus the `S3_*` variables and the site address:

   ```bat
   set SITE_URL=https://your-app.onrender.com
   set WORKER_TOKEN=your-token
   set S3_BUCKET=...
   set S3_ENDPOINT=...
   set S3_REGION=...
   set S3_KEY_ID=...
   set S3_SECRET=...
   python worker.py
   ```

3. Keep the worker running (Task Scheduler on Windows, systemd on Linux). The web app shows a clear message when the worker is offline.

The worker only makes outbound requests, so no port forwarding or tunnel is needed.

## Project structure

```
.
├── app.py        # Flask app: API, job queue, UI, local processing
├── worker.py     # Optional remote worker (download + render)
└── output/       # Local output when no bucket is configured
```

## Limitations

- YouTube may block or rate-limit requests from datacenter IPs. Use worker mode or cookies if this happens.
- One job runs at a time to keep CPU and memory usage low.
- Job state is held in memory, so a restart of the web app clears running jobs. Finished shorts stay in the bucket.
- Keep `yt-dlp` up to date (`pip install -U yt-dlp`), since YouTube changes often.

## Roadmap

- [ ] Video upload mode (no YouTube link needed) with a file-size limit
- [ ] Automatic captions
- [ ] Persistent job storage
- [ ] Bucket lifecycle cleanup for old shorts

## Responsible use

Only process videos you own or have permission to use. Downloading or republishing other people's content may violate YouTube's Terms of Service and copyright law. This project is intended for educational and personal use.

## License

Add a license of your choice (for example MIT) in a `LICENSE` file.

## Author

Built by [Mirza268](https://github.com/Mirza268).
