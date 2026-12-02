# SocialGrab

Local media inspector & downloader powered by **FastAPI** and **yt-dlp** (Instagram, Facebook, TikTok, Threads, X, YouTube).

## Quickstart
```bash
uv run main.py            # then open http://localhost:8000
uv pip install -U yt-dlp  # update when platforms change extraction rules
```
`main.py` serves `./static/` at `/` if the folder exists; the API works without it.

## API
`POST /api/media/inspect` (also `/api/inspect`) — `{ "url": "..." }` →
`id, title, thumbnail, duration, has_av1, has_vp9, is_image_only, uploader, is_carousel, items[{index, type, thumbnail}]`.

YouTube results also return the renditions that actually exist, so clients never offer a quality/codec that isn't there:

```json
"formats": [
  { "height": 1080, "label": "1080p", "codecs": [
      { "id": "h264", "label": "H.264", "format_id": "137+140", "size": 84400000, "size_formatted": "80.5 MB", "compatible": true },
      { "id": "av1",  "label": "AV1",   "format_id": "399+140", "size": 33800000, "size_formatted": "32.3 MB", "compatible": false } ] }
],
"defaults": { "height": 1080, "codec": "h264" }
```

- Heights use the short side, so portrait Shorts report `1080`, not `1920`.
- Only heights ≥ 720 are listed; a source below that returns its single best rendition with `"fallback": true`.
- `defaults` is H.264 at 1080p when available (plays in phone galleries, Windows and browsers); above 1080p only AV1/VP9 exist and AV1 is preferred.
- `items[].resolution` / `filesize` describe that default rendition (e.g. `"1080p"` / `80.5 MB`), not the largest stream the source exposes.

`GET /api/preview?url=...&max_height=1080&seconds=12` → a short `video/mp4` clip for in-browser/app previews.
- YouTube no longer serves muxed progressive streams: audio and video are separate renditions and its HLS manifests only play in Safari. The server merges the first `seconds` of a ≤ `max_height` H.264 video with AAC audio via ffmpeg, so the clip plays everywhere and has sound.
- Clips are cached under `downloads/previews/` for 6 hours; subsequent opens are instant.
- Other platforms keep playing their direct MP4 through `/api/proxy` / `/api/stream`.

`POST /api/media/download` (also `/api/download`, and `GET` with the same fields as query parameters for native clients) —
```json
{ "url": "https://...", "codec_pref": "av01", "media_type": "video", "max_height": 1080, "item": 1, "format_id": "137+140" }
```
- `format_id`: exact rendition from `formats[].codecs[].format_id` (recommended; handles portrait videos correctly).
- `codec_pref`: `av01` | `vp09` | `h264` — used only when `format_id` is omitted; preferred codec at the best resolution <= `max_height`, falling back to the next available.
- `media_type`: `video` (merged `.mp4`) | `images` (highest-res still, PNG when a thumbnail exists, otherwise the raw image).
- `item`: optional 1-based carousel index.
- The file is always named after the container that was actually produced (YouTube sources are usually webm, the merged output is mp4).
- The temp files are deleted after the response is sent.

Other helpers: `GET /api/proxy?url=` (image/video preview), `GET /api/download-direct?url=&filename=`, `POST /api/download-zip {files}`.
Proxy endpoints refuse non-public hosts.

## Configuration
- `MEDIA_DOWNLOAD_DIR`: download path (default `./downloads`).
- `COOKIES_FILE`: path to `cookies.txt` for private Instagram/Facebook content (or put `cookies.txt` in the project root).
- ffmpeg: system `ffmpeg` if present, otherwise the bundled `imageio-ffmpeg` binary.
- `PORT`: server port (default `8000`).

## Use Anywhere (Outside LAN)
To use the Android APK from anywhere over mobile data or external Wi-Fi, host the FastAPI backend at a public HTTPS URL and paste it into the app's **Server Settings** (⚙️ icon):

- **Cloud hosting (Docker):** Deploy this repo to Render (uses [render.yaml](render.yaml)), Railway, Fly.io, or any VPS with [Dockerfile](Dockerfile). Health check path: `GET /api/health`.
- **Instant PC tunnel (zero setup):** Run the server locally (`uv run main.py`) and expose it with Cloudflare Tunnel:
  ```bash
  cloudflared tunnel --url http://localhost:8000
  ```
  Paste the generated `https://*.trycloudflare.com` URL into the app's ⚙️ Server Settings.
