import html
import ipaddress
import os
import re
import socket
import tempfile
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Iterator, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from services.media_downloader import (
    DOWNLOAD_DIR as DL,
    MediaError,
    cleanup_job,
    cleanup_stale_files,
    create_preview,
    download_url,
    get_stream_headers,
    inspect_url,
    public_name,
)

BASE_DIR = Path(__file__).parent.resolve()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    cleanup_stale_files()
    yield


app = FastAPI(title="SocialGrab API", lifespan=lifespan)
media = APIRouter()


class InspectRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    codec_pref: Literal["av01", "vp09", "h264"] = "av01"
    media_type: Literal["video", "images"] = "video"
    max_height: int = Field(1080, ge=144, le=2160)
    item: Optional[int] = Field(None, ge=1)  # 1-based carousel index
    format_id: Optional[str] = None  # exact yt-dlp rendition, e.g. "136+140"


class ZipRequest(BaseModel):
    files: List[str] = []
    url: Optional[str] = None
    items: Optional[List[int]] = None
    codec_pref: Literal["av01", "vp09", "h264"] = "av01"
    media_type: Literal["video", "images"] = "video"
    max_height: int = Field(1080, ge=144, le=2160)
    format_id: Optional[str] = None


@app.get("/api/health")
def health():
    return {"status": "ok"}


@media.post("/inspect")
def inspect(payload: InspectRequest):
    try:
        return inspect_url(payload.url)
    except MediaError as e:
        raise HTTPException(400, str(e))


@media.post("/download")
def download(payload: DownloadRequest, background_tasks: BackgroundTasks):
    try:
        path = download_url(**payload.model_dump())
    except MediaError as e:
        raise HTTPException(400, str(e))
    background_tasks.add_task(cleanup_job, path)
    return FileResponse(path, filename=public_name(path), media_type="application/octet-stream")


@media.get("/download")
def download_get(
    url: str,
    background_tasks: BackgroundTasks,
    codec_pref: Literal["av01", "vp09", "h264"] = "av01",
    media_type: Literal["video", "images"] = "video",
    max_height: int = Query(1080, ge=144, le=2160),
    item: Optional[int] = Query(None, ge=1),
    format_id: Optional[str] = Query(None),
):
    """GET variant so native clients that can only stream URLs can download processed media."""
    return download(
        DownloadRequest(
            url=url,
            codec_pref=codec_pref,
            media_type=media_type,
            max_height=max_height,
            item=item,
            format_id=format_id,
        ),
        background_tasks,
    )


# Served at /api/media/* (spec) and /api/* (frontend).
app.include_router(media, prefix="/api/media", tags=["Media"])
app.include_router(media, prefix="/api", include_in_schema=False)


# --- Remote fetch helpers (preview proxy / direct download) -------------------

@app.get("/api/preview")
def preview_media(
    url: str,
    max_height: int = Query(720, ge=144, le=1080),
    seconds: int = Query(12, ge=3, le=30),
):
    """Short merged clip so browsers can preview videos (YouTube ships audio and video separately)."""
    try:
        path = create_preview(url, max_height=max_height, seconds=seconds)
    except MediaError as e:
        raise HTTPException(404, str(e)) from e
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=3600"})


def _assert_public(url: str) -> None:
    """Reject non-http(s) URLs and hosts resolving to private/loopback addresses (SSRF)."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise HTTPException(400, "Invalid URL")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(400, "Invalid URL")
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(parts.hostname, port)}
    except socket.gaierror:
        raise HTTPException(400, "Unresolvable host")
    if not addrs or not all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs):
        raise HTTPException(400, "Blocked host")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _assert_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_CheckedRedirect)


def _open_remote(url: str, timeout: int, extra_headers: Optional[dict[str, str]] = None):
    _assert_public(url)
    try:
        headers = get_stream_headers(url)
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, headers=headers)
        resp = _opener.open(req, timeout=timeout)
        ct = resp.headers.get("Content-Type", "")
        if "text/html" in ct and any(k in url.lower() for k in ["lookaside.fbsbx.com", "facebook.com/photo"]):
            body = resp.read(2048).decode("utf-8", errors="ignore")
            resp.close()
            m = re.search(r'url=(https?://[^"\'>\s]+)', body) or re.search(r'location\.href\s*=\s*["\'](https?://[^"\']+)["\']', body)
            if m:
                target_url = html.unescape(m.group(1).replace("\\/", "/"))
                _assert_public(target_url)
                hdrs = get_stream_headers(target_url)
                if extra_headers:
                    hdrs.update(extra_headers)
                return _opener.open(urllib.request.Request(target_url, headers=hdrs), timeout=timeout)
        return resp
    except HTTPException:
        raise
    except urllib.error.HTTPError as e:
        if e.code == 206:
            return e
        e.close()
        if e.code == 416:
            raise HTTPException(416, "Range not satisfiable")
        raise HTTPException(e.code, f"Failed to fetch media: {e.reason}")
    except Exception as e:
        raise HTTPException(502, f"Failed to fetch media: {e}")


def _stream(resp, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
    try:
        while chunk := resp.read(chunk_size):
            yield chunk
    finally:
        resp.close()


@app.get("/api/proxy")
def proxy_media(url: str, request: Request):
    req_headers = {}
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    resp = _open_remote(url, timeout=15, extra_headers=req_headers)
    status_code = getattr(resp, "status", 200)
    content_type = resp.headers.get("Content-Type", "")
    ct_base = content_type.lower().split(";")[0].strip()

    if not ct_base.startswith(("image/", "video/", "application/octet-stream", "binary/octet-stream")):
        resp.close()
        raise HTTPException(415, "Only image/video previews are proxied")

    headers_out = {}
    for h in ["Content-Range", "Accept-Ranges", "Content-Length", "Cache-Control"]:
        v = resp.headers.get(h)
        if v:
            headers_out[h] = v
    if "Accept-Ranges" not in headers_out:
        headers_out["Accept-Ranges"] = "bytes"
    if "Cache-Control" not in headers_out and content_type.startswith("image/"):
        headers_out["Cache-Control"] = "public, max-age=3600"

    return StreamingResponse(
        _stream(resp),
        status_code=status_code,
        media_type=content_type or "application/octet-stream",
        headers=headers_out,
    )


def _stream_proxy_url(target: str, base: str) -> str:
    """Wrap a playlist/segment URL so it is fetched through this proxy (keeps headers & HLS relative URLs)."""
    absolute = target if re.match(r"^[a-z][a-z0-9+.-]*://", target, re.I) else urllib.parse.urljoin(base, target)
    return f"/api/stream?url={urllib.parse.quote(absolute, safe='')}"


@app.get("/api/stream")
def stream_media(url: str, request: Request):
    """Stream remote media (mp4/webm) or rewrite HLS playlists so native players can play with server-side headers."""
    range_header = request.headers.get("range")
    resp = _open_remote(url, timeout=30, extra_headers={"Range": range_header} if range_header else None)
    content_type = resp.headers.get("Content-Type", "")
    lower_ct = content_type.lower()

    if urllib.parse.urlsplit(url).path.lower().endswith(".m3u8") or "mpegurl" in lower_ct:
        try:
            body = resp.read().decode("utf-8", errors="ignore")
        finally:
            resp.close()
        lines = []
        for raw_line in body.splitlines():
            line = raw_line.rstrip("\r")
            if line.lstrip().startswith("#"):
                line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{_stream_proxy_url(m.group(1), url)}"', line)
            elif line.strip():
                line = _stream_proxy_url(line.strip(), url)
            lines.append(line)
        return Response("\n".join(lines) + "\n", media_type="application/vnd.apple.mpegurl")

    headers_out = {}
    for h in ["Content-Range", "Accept-Ranges", "Content-Length", "Cache-Control"]:
        value = resp.headers.get(h)
        if value:
            headers_out[h] = value
    headers_out.setdefault("Accept-Ranges", "bytes")
    return StreamingResponse(
        _stream(resp),
        status_code=getattr(resp, "status", 200),
        media_type=content_type or "application/octet-stream",
        headers=headers_out,
    )


@app.get("/api/download-direct")
def download_direct(url: str, filename: str):
    resp = _open_remote(url, timeout=20)
    name = urllib.parse.quote(Path(filename).name or "download")
    return StreamingResponse(
        _stream(resp),
        media_type=resp.headers.get("Content-Type", "application/octet-stream"),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"},
    )


@app.get("/api/files")
def list_files():
    return [public_name(p) for p in DL.glob("*") if p.is_file()]


def _unique_arcname(name: str, seen: set[str]) -> str:
    """Return a unique archive filename so multi-item ZIPs never collide on duplicate names."""
    if name not in seen:
        seen.add(name)
        return name
    stem, dot, ext = name.rpartition(".")
    base = stem if dot else name
    suffix = f".{ext}" if dot else ""
    n = 2
    while f"{base}_{n}{suffix}" in seen:
        n += 1
    unique = f"{base}_{n}{suffix}"
    seen.add(unique)
    return unique


@app.post("/api/download-zip")
def download_zip(payload: ZipRequest, background_tasks: BackgroundTasks):
    added = 0
    temp_paths: List[Path] = []
    errors: List[str] = []
    seen_names: set[str] = set()
    fd, zip_name = tempfile.mkstemp(prefix="socialgrab_", suffix=".zip")
    os.close(fd)
    zip_path = Path(zip_name)

    try:
        if payload.url:
            inspect_info = inspect_url(payload.url)
            total_items = len(inspect_info.get("items", []))
            target_indices = list(dict.fromkeys(payload.items if payload.items else range(1, total_items + 1)))
            if not total_items:
                raise HTTPException(404, "No media items found for this URL")
            invalid = [i for i in target_indices if not 1 <= i <= total_items]
            if invalid:
                raise HTTPException(400, f"Item index out of range: {invalid[0]} (post has {total_items} item(s))")

            is_carousel = bool(inspect_info.get("is_carousel"))

            def _fetch_item(idx: int) -> tuple[Optional[Path], Optional[str]]:
                try:
                    item_info = inspect_info["items"][idx - 1]
                    m_type = "images" if item_info.get("type") == "image" else payload.media_type
                    p = download_url(
                        url=payload.url,
                        codec_pref=payload.codec_pref,
                        media_type=m_type,
                        max_height=payload.max_height,
                        item=idx if is_carousel else None,
                        format_id=payload.format_id if len(target_indices) == 1 else None,
                    )
                    return p, None
                except Exception as e:
                    return None, str(e)

            if len(target_indices) == 1:
                results = [_fetch_item(target_indices[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(target_indices))) as pool:
                    results = list(pool.map(_fetch_item, target_indices))

            temp_paths.extend(p for p, _ in results if p is not None)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
                for p, err in results:
                    if p is not None and p.is_file():
                        zf.write(p, arcname=_unique_arcname(public_name(p), seen_names))
                        cleanup_job(p)
                        added += 1
                    elif err:
                        errors.append(err)
        elif payload.files:
            dl_root = DL.resolve()
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:  # media is already compressed
                for name in dict.fromkeys(Path(f).name for f in payload.files):
                    target = (dl_root / name).resolve()
                    if target.parent == dl_root and target.is_file():
                        zf.write(target, arcname=_unique_arcname(public_name(target), seen_names))
                        added += 1

        if not added:
            detail = "No matching files or media could be packaged"
            if errors:
                detail = f"{detail}: {errors[0]}"
            raise HTTPException(404, detail)
    except BaseException:
        zip_path.unlink(missing_ok=True)
        raise
    finally:
        for p in temp_paths:
            cleanup_job(p)

    background_tasks.add_task(zip_path.unlink, missing_ok=True)
    return FileResponse(
        zip_path,
        filename=f"SocialGrab_Bundle_{uuid.uuid4().hex[:6]}.zip",
        media_type="application/zip",
    )


@app.get("/api/download-zip")
def download_zip_get(
    background_tasks: BackgroundTasks,
    url: str,
    items: Optional[List[int]] = Query(None),
    files: Optional[List[str]] = Query(None),
    codec_pref: Literal["av01", "vp09", "h264"] = "av01",
    media_type: Literal["video", "images"] = "video",
    max_height: int = Query(1080, ge=144, le=2160),
    format_id: Optional[str] = Query(None),
):
    """GET variant of the ZIP endpoint for native clients."""
    return download_zip(
        ZipRequest(
            files=files or [],
            url=url,
            items=items,
            codec_pref=codec_pref,
            media_type=media_type,
            max_height=max_height,
            format_id=format_id,
        ),
        background_tasks,
    )


app.mount("/files", StaticFiles(directory=DL), name="files")
app.mount("/api/files", StaticFiles(directory=DL), name="api_files")

if (BASE_DIR / "static").is_dir():
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    app.mount("/", StaticFiles(directory=BASE_DIR / "static", html=True), name="site")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=os.getenv("RELOAD", "1") == "1")
