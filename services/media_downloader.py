"""Unified social media downloader and inspector powered by yt-dlp and custom extractors.
Supports YouTube, TikTok, Instagram (photos, reels, carousels), Threads, X/Twitter (photos & videos), and Facebook.
"""
import datetime
import hashlib
import html
import io
import json
import os
import re
import shutil
import ssl
import struct
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
import urllib.request
import urllib.error
import urllib.parse

import imageio_ffmpeg
import yt_dlp
from yt_dlp.extractor.instagram import InstagramIE
from yt_dlp.extractor.twitter import TwitterIE
from yt_dlp.utils import ExtractorError, YoutubeDLError

DOWNLOAD_DIR = Path(os.getenv("MEDIA_DOWNLOAD_DIR", "downloads")).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

JOB_RE = re.compile(r"^(job_[a-f0-9]+)_")
CODEC_SORT = {"av01": "av01", "vp09": "vp9", "h264": "h264"}
VIDEO_EXTS = {"mp4", "webm", "mov", "mkv", "m4v"}

PLATFORM_PREFIXES = {
    "instagram": "IG",
    "facebook": "FB",
    "tiktok": "TT",
    "twitter": "TW",
    "x": "TW",
    "threads": "TH",
    "youtube": "YT",
}

# SSL context for remote image/media fetching
_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE


class MediaError(Exception):
    """User-facing extraction/download failure."""


@lru_cache
def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()


def _opts(**extra: Any) -> dict[str, Any]:
    cookies = os.getenv("COOKIES_FILE") or "cookies.txt"
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "noplaylist": True,
        "ffmpeg_location": _ffmpeg(),
        **({"cookiefile": cookies} if os.path.isfile(cookies) else {}),
        **extra,
    }


def get_platform_prefix(extractor_key: str) -> str:
    key = (extractor_key or "").lower()
    for platform, prefix in PLATFORM_PREFIXES.items():
        if platform in key:
            return prefix
    return "DL"


def build_filename(info: dict[str, Any], index: Optional[int] = None) -> str:
    prefix = get_platform_prefix(info.get("extractor_key", "") or info.get("platform", ""))
    uploader = re.sub(r"[^\w.-]", "", info.get("uploader") or info.get("uploader_id") or "user") or "user"
    date = info.get("upload_date") or "00000000"
    post_id = re.sub(r"[^\w.-]", "", str(info.get("id") or "unknown")) or "unknown"
    ext = (info.get("ext") or "mp4").lstrip(".")
    idx_str = f"_{index}" if index is not None else ""
    return f"{prefix}_{uploader}_{date}_{post_id}{idx_str}.{ext}"


def _clean_title(title: str, uploader: str = "") -> str:
    """Remove social media view/reaction prefixes/suffixes like '338K views · 2.3K reactions | ' without stripping brackets/quotes."""
    if not title:
        return ""
    cleaned = html.unescape(title).strip()
    metric_item = r"\d+[\d.,]*\s*[kmbKMB]?\s*(?:views?|reactions?|likes?|shares?|comments?)"
    sep = r"\s*[|·•–—/,\-:]+\s*|\s+"
    # Pattern to match sequence of metrics with separators
    pattern_leading = rf"^(?:{metric_item}(?:{sep})*)+"
    cleaned = re.sub(pattern_leading, "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[|·•–—/,\-:\s]+", "", cleaned)
    pattern_trailing = rf"(?:(?:{sep})*{metric_item})+$"
    cleaned = re.sub(pattern_trailing, "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[|·•–—/,\-:\s]+$", "", cleaned)

    # Strip trailing uploader or site branding if title is longer than that branding
    if uploader and uploader.lower() not in ("user", "facebook_user", "instagram_user", "threads user"):
        cleaned = re.sub(rf"\s*[|·•–—/,\-:]+\s*{re.escape(uploader)}\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*[|·•–—/,\-:]+\s*(?:Facebook|Instagram|Twitter|X|Threads|TikTok|YouTube)\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[|·•–—/,\-:\s]+$", "", cleaned)
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


def _is_generic_title(title: Optional[str]) -> bool:
    """Return True if title is empty or just a placeholder like 'Facebook Post' or 'Reel by user'."""
    if not title:
        return True
    t = title.strip().lower()
    if t in (
        "", "media", "post", "video", "photo", "reel", "carousel",
        "facebook post", "instagram post", "threads post", "tweet",
        "facebook", "instagram", "threads", "tiktok", "twitter", "x", "youtube",
        "untitled"
    ):
        return True
    if any(k in t for k in [
        "log into facebook", "log in to facebook", "see posts, photos and more on facebook",
        "see photos and videos from", "welcome back to instagram"
    ]):
        return True
    if re.fullmatch(r"(?:post|video|reel|photo)\s+by\s+@?[\w.-]+", t, re.IGNORECASE):
        return True
    return False


def truncate_title(title: str, max_len: int = 100) -> str:
    """Ensure title does not exceed max_len (default 100). If exceeded, append '...'."""
    if not title:
        return "media"
    cleaned = html.unescape(title).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip(". \t\n\r") + "..."
    return cleaned


def format_bytes(num: Optional[int | float]) -> Optional[str]:
    if num is None or num <= 0:
        return None
    val = float(num)
    for unit in ["B", "KB", "MB", "GB"]:
        if val < 1024.0:
            return f"{val:.1f} {unit}" if unit in ["MB", "GB"] else f"{int(val)} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


_CACHE_LOCK = threading.RLock()
_STREAM_HEADERS_CACHE: dict[str, dict[str, str]] = {}
_STREAM_HEADERS_CACHE_MAX = 2048
_DOMAIN_COOKIES: dict[str, str] = {}
_DOMAIN_COOKIES_MAX = 256


def _cache_stream_headers(media_url: str, headers: dict[str, str]) -> None:
    """Store per-URL stream headers, evicting the oldest entries to keep memory bounded."""
    if not media_url or not headers:
        return
    with _CACHE_LOCK:
        if media_url not in _STREAM_HEADERS_CACHE:
            while len(_STREAM_HEADERS_CACHE) >= _STREAM_HEADERS_CACHE_MAX:
                victim = next(iter(_STREAM_HEADERS_CACHE), None)
                if victim is None:
                    break
                _STREAM_HEADERS_CACHE.pop(victim, None)
        _STREAM_HEADERS_CACHE[media_url] = dict(headers)


def _cache_domain_cookies(cookiejar: Any) -> None:
    """Store cookies scoped by their domain so cookies never leak across platforms."""
    by_domain: dict[str, list[str]] = {}
    for c in cookiejar:
        dom = (getattr(c, "domain", "") or "").lstrip(".").lower()
        name = getattr(c, "name", "")
        value = getattr(c, "value", "")
        if dom and name:
            by_domain.setdefault(dom, []).append(f"{name}={value}")
    if not by_domain:
        return
    with _CACHE_LOCK:
        for dom, pairs in by_domain.items():
            if dom not in _DOMAIN_COOKIES and len(_DOMAIN_COOKIES) >= _DOMAIN_COOKIES_MAX:
                victim = next(iter(_DOMAIN_COOKIES), None)
                if victim is not None:
                    _DOMAIN_COOKIES.pop(victim, None)
            _DOMAIN_COOKIES[dom] = "; ".join(pairs)


def get_stream_headers(media_url: str) -> dict[str, str]:
    """Retrieve optimal headers (including domain-scoped session cookies and referers) for streaming or proxying."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
    }
    if not media_url:
        return headers

    parsed = urllib.parse.urlsplit(media_url)
    parsed_netloc = parsed.netloc.lower()
    host = (parsed.hostname or "").lower()

    with _CACHE_LOCK:
        if media_url in _STREAM_HEADERS_CACHE:
            headers.update(_STREAM_HEADERS_CACHE[media_url])
        else:
            for cached_url, cached_hdrs in _STREAM_HEADERS_CACHE.items():
                if urllib.parse.urlsplit(cached_url).netloc == parsed.netloc:
                    headers.update(cached_hdrs)
                    break

        if "Cookie" not in headers and host:
            matched_cookies = [
                cookie_str
                for dom, cookie_str in _DOMAIN_COOKIES.items()
                if host == dom or host.endswith("." + dom)
            ]
            if matched_cookies:
                headers["Cookie"] = "; ".join(matched_cookies)

    if (
        parsed_netloc in ("x.com", "twitter.com")
        or parsed_netloc.endswith((".x.com", ".twitter.com"))
        or "twimg.com" in parsed_netloc
    ):
        headers["Referer"] = "https://twitter.com/"
    elif (
        "tiktok.com" in parsed_netloc
        or "tiktokv.com" in parsed_netloc
        or "tiktokcdn" in parsed_netloc
        or "byteoversea.com" in parsed_netloc
        or "ibyteimg.com" in parsed_netloc
        or "musical.ly" in parsed_netloc
    ):
        headers["Referer"] = "https://www.tiktok.com/"
    elif "facebook.com" in parsed_netloc or "fbcdn.net" in parsed_netloc or "fbsbx.com" in parsed_netloc:
        headers["User-Agent"] = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
        headers["Referer"] = "https://www.facebook.com/"
    elif "instagram.com" in parsed_netloc or "cdninstagram.com" in parsed_netloc:
        headers["Referer"] = "https://www.instagram.com/"

    return headers


def parse_image_dimensions(data: bytes) -> Optional[tuple[int, int]]:
    """Parse pixel width and height from initial bytes of PNG, GIF, WebP, or JPEG."""
    if len(data) < 16:
        return None
    # PNG
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    # WebP
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        vp8 = data[12:16]
        if vp8 == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            return w & 0x3FFF, h & 0x3FFF
        elif vp8 == b"VP8L" and len(data) >= 25:
            b1, b2, b3, b4 = data[21:25]
            w = 1 + (((b2 & 0x3F) << 8) | b1)
            h = 1 + (((b4 & 0xF) << 10) | (b3 << 2) | ((b2 & 0xC0) >> 6))
            return w, h
        elif vp8 == b"VP8X" and len(data) >= 30:
            w = 1 + struct.unpack("<I", data[24:27] + b"\x00")[0]
            h = 1 + struct.unpack("<I", data[27:30] + b"\x00")[0]
            return w, h
    # JPEG
    if data.startswith(b"\xff\xd8"):
        stream = io.BytesIO(data)
        stream.read(2)
        b = stream.read(1)
        while b:
            while b != b"\xff":
                b = stream.read(1)
                if not b:
                    return None
            while b == b"\xff":
                b = stream.read(1)
                if not b:
                    return None
            marker = ord(b)
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                stream.read(3)  # length (2 bytes) + precision (1 byte)
                raw_dims = stream.read(4)
                if len(raw_dims) == 4:
                    h, w = struct.unpack(">HH", raw_dims)
                    return w, h
                return None
            elif marker in (0xD9, 0xDA):
                break
            else:
                length_bytes = stream.read(2)
                if len(length_bytes) < 2:
                    break
                length = struct.unpack(">H", length_bytes)[0]
                if length < 2:
                    break
                stream.read(length - 2)
            b = stream.read(1)
    return None


def probe_image_info(url: Optional[str]) -> tuple[Optional[tuple[int, int]], Optional[int]]:
    """Probe Content-Length and image dimensions by reading first ~32KB via Range request."""
    if not url or not url.startswith(("http://", "https://")):
        return None, None
    try:
        headers = {"Range": "bytes=0-32768", **get_stream_headers(url)}
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=2.5, context=_ssl_ctx) as resp:
            cr = resp.headers.get("Content-Range")
            cl = resp.headers.get("Content-Length")
            total_size = None
            if cr:
                m = re.search(r"/(\d+)", cr)
                if m:
                    total_size = int(m.group(1))
            if not total_size and cl and cl.isdigit():
                total_size = int(cl)
            data = resp.read(32769)
            dims = parse_image_dimensions(data)
            return dims, total_size
    except Exception:
        pass
    return None, None


def probe_file_size(url: Optional[str]) -> Optional[int]:
    """Probe Content-Length via HTTP HEAD request."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    try:
        headers = get_stream_headers(url)
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=2.0, context=_ssl_ctx) as resp:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit():
                return int(cl)
    except Exception:
        pass
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_share_url(url: str) -> str:
    """Resolve redirect links (like Facebook/Threads/Instagram share links) to canonical URL."""
    url = url.strip()
    url = re.sub(r"(https?://(?:www\.)?instagram\.com)/share/(p|reel|reels)/([^/?#&]+)", r"\1/\2/\3", url)

    if any(k in url for k in [
        "facebook.com/share/", "fb.watch", "threads.com/share/", "threads.net/share/", "t.co/",
        "vt.tiktok.com/", "vm.tiktok.com/", "tiktok.com/t/"
    ]):
        opener = urllib.request.build_opener(_NoRedirectHandler)
        current = url
        for _ in range(5):
            try:
                req = urllib.request.Request(current, headers={"User-Agent": "curl/8.4.0", "Accept": "*/*"})
                with opener.open(req, timeout=8):
                    pass
                break
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
                e.close()
                if loc:
                    current = urllib.parse.urljoin(current, loc)
                    continue
                break
            except Exception:
                break
        return current
    return url


def _enrich_items_metadata(items: list[dict[str, Any]]) -> None:
    """Probe missing resolution and filesize metadata concurrently across items."""
    targets = [
        it for it in items
        if (it.get("filesize") is None or (it.get("type") == "image" and not it.get("resolution")))
        and (it.get("direct_url") or it.get("thumbnail"))
    ]
    if not targets:
        return

    def _probe(it: dict[str, Any]) -> None:
        url = it.get("direct_url") or it.get("thumbnail")
        if not url:
            return
        if it.get("type") == "image" and not it.get("resolution"):
            dims, p_size = probe_image_info(url)
            if dims:
                it["resolution"] = f"{dims[0]}x{dims[1]}"
            if p_size and not it.get("filesize"):
                it["filesize"] = p_size
                it["filesize_formatted"] = format_bytes(p_size)
        if it.get("filesize") is None:
            size = probe_file_size(url)
            if size:
                it["filesize"] = size
                it["filesize_formatted"] = format_bytes(size)

    if len(targets) == 1:
        _probe(targets[0])
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            list(pool.map(_probe, targets))


def _download_direct_file(media_url: str, dest_path: Path, _depth: int = 0) -> Path:
    """Download an image or video file directly via HTTP with appropriate headers to dest_path."""
    if _depth > 3:
        raise MediaError("Too many redirects while downloading media")
    headers = get_stream_headers(media_url)
    req = urllib.request.Request(media_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25, context=_ssl_ctx) as resp:
            ct = resp.headers.get("Content-Type", "")
            if "text/html" in ct and any(k in media_url.lower() for k in ["lookaside.fbsbx.com", "facebook.com/photo"]):
                body = resp.read(2048).decode("utf-8", errors="ignore")
                m = re.search(r'url=(https?://[^"\'>\s]+)', body) or re.search(r'location\.href\s*=\s*["\'](https?://[^"\']+)["\']', body)
                if m:
                    target_url = html.unescape(m.group(1).replace("\\/", "/"))
                    return _download_direct_file(target_url, dest_path, _depth + 1)
            with open(dest_path, "wb") as f_out:
                shutil.copyfileobj(resp, f_out)
    except Exception as e:
        if dest_path.is_file():
            dest_path.unlink(missing_ok=True)
        raise MediaError(f"Failed to download media file: {e}") from e

    if not dest_path.is_file() or dest_path.stat().st_size == 0:
        dest_path.unlink(missing_ok=True)
        raise MediaError("Downloaded file is empty")

    if dest_path.stat().st_size < 4096:
        try:
            with open(dest_path, "rb") as f_check:
                head = f_check.read(128).lower()
                if b"<html" in head or b"<!doctype html" in head:
                    dest_path.unlink(missing_ok=True)
                    raise MediaError("Downloaded file is an HTML redirect or error page, not media")
        except MediaError:
            raise
        except Exception:
            pass

    return dest_path


# --- Specialized Platform Extractors -----------------------------------------

def _meta_contents(content: str, *names: str) -> list[str]:
    """Extract meta content values for any property/name regardless of attribute order."""
    joined = "|".join(names)
    pattern1 = rf'<meta[^>]+(?:property|name)=["\'](?:{joined})["\'][^>]+content=["\']([^"\']+)["\']'
    pattern2 = rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:{joined})["\']'
    found = re.findall(pattern1, content, re.IGNORECASE) + re.findall(pattern2, content, re.IGNORECASE)
    return list(dict.fromkeys(html.unescape(v) for v in found))


def _extract_facebook(url: str, *, resolved_url: Optional[str] = None) -> dict[str, Any]:
    resolved = resolved_url or resolve_share_url(url)
    req = urllib.request.Request(
        resolved,
        headers={"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)", "Accept": "*/*"}
    )
    try:
        with urllib.request.urlopen(req, timeout=12, context=_ssl_ctx) as resp:
            content = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        raise MediaError(f"Unable to access Facebook post: {e}") from e

    og_imgs = _meta_contents(content, "og:image")
    og_vids = _meta_contents(content, "og:video", "og:video:secure_url", "og:video:url")
    og_titles = _meta_contents(content, "og:title")
    og_descs = _meta_contents(content, "og:description", "description")

    if not og_imgs and not og_vids:
        raise MediaError("No media found on Facebook post (may be private or removed)")

    raw_title = og_titles[0].strip() if og_titles else ""
    raw_desc = og_descs[0].strip() if og_descs else ""

    # Extract author / userid from title or resolved URL (matching IG format: "Post by {user}" / "Video by {user}")
    author = "facebook_user"
    author_m = re.search(r"\|\s*([^|•·\n\r]+)$", raw_title)
    if author_m and len(author_m.group(1).strip()) > 1:
        author = author_m.group(1).strip()
    elif len(raw_title) <= 40 and not any(k in raw_title for k in ["http", "/", "\\", "..."]):
        author = raw_title.strip()
    else:
        url_user_m = re.search(r"facebook\.com/(?:people/)?([^/?#]+)/", resolved)
        if url_user_m and url_user_m.group(1) not in ["share", "reel", "watch", "permalink.php", "posts", "photo", "groups"]:
            author = url_user_m.group(1).strip()

    resolved_lower = resolved.lower()
    is_reel = any(k in resolved_lower for k in ["/reel/", "/reels/", "/share/r/"])
    is_video = bool(og_vids) or any(k in resolved_lower for k in ["/share/v/", "/watch", "video"])
    # A single video/video post exposes its poster as og:image; don't expose it as a second item.
    image_items = [] if og_vids else og_imgs
    total_count = len(og_vids) + len(image_items)

    if is_reel:
        fallback = f"Reel by {author}"
    elif is_video:
        fallback = f"Video by {author}"
    elif total_count > 1:
        fallback = f"Post by {author}"
    else:
        fallback = f"Photo by {author}"

    clean_t = _clean_title(raw_title, author)
    clean_d = _clean_title(raw_desc, author)

    if not _is_generic_title(clean_d):
        title = clean_d
    elif not _is_generic_title(clean_t) and clean_t.lower() != author.lower():
        title = clean_t
    else:
        title = fallback

    title = truncate_title(title, 100)
    uploader = author
    upload_date = "00000000"

    safe_match = re.search(r"pfbid[A-Za-z0-9]+", resolved) or re.search(r"\d+", resolved)
    post_id = safe_match.group(0) if safe_match else uuid.uuid4().hex[:8]

    og_vid_w = _meta_contents(content, "og:video:width")
    og_vid_h = _meta_contents(content, "og:video:height")
    vid_res = f"{og_vid_w[0]}x{og_vid_h[0]}" if og_vid_w and og_vid_h and og_vid_w[0].isdigit() and og_vid_h[0].isdigit() else None
    og_img_w = _meta_contents(content, "og:image:width")
    og_img_h = _meta_contents(content, "og:image:height")
    img_res = f"{og_img_w[0]}x{og_img_h[0]}" if og_img_w and og_img_h and og_img_w[0].isdigit() and og_img_h[0].isdigit() else None

    items: list[dict[str, Any]] = []
    for idx, v in enumerate(og_vids, 1):
        v_url = v
        _cache_stream_headers(v_url, {
            "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
            "Referer": "https://www.facebook.com/",
        })
        item_filename = build_filename({
            "platform": "facebook",
            "uploader": uploader,
            "upload_date": upload_date,
            "id": post_id,
            "ext": "mp4"
        }, index=idx if total_count > 1 else None)

        item_title = title if not _is_generic_title(title) else (f"Reel by {uploader}" if is_reel else f"Video by {uploader}")

        items.append({
            "index": idx,
            "id": f"{post_id}_v{idx}",
            "type": "video",
            "ext": "mp4",
            "title": truncate_title(item_title, 60),
            "thumbnail": og_imgs[0] if og_imgs else None,
            "preview_url": v_url,
            "direct_url": v_url,
            "resolution": vid_res,
            "uploader": uploader,
            "upload_date": upload_date,
            "filesize": None,
            "filesize_formatted": None,
            "filename": item_filename,
        })

    start_idx = len(items) + 1
    for idx, img in enumerate(image_items, start_idx):
        img_url = img
        _cache_stream_headers(img_url, {
            "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
            "Referer": "https://www.facebook.com/",
        })

        item_filename = build_filename({
            "platform": "facebook",
            "uploader": uploader,
            "upload_date": upload_date,
            "id": post_id,
            "ext": "jpg"
        }, index=idx if total_count > 1 else None)

        item_title = title if not _is_generic_title(title) else f"Photo by {uploader}"
        items.append({
            "index": idx,
            "id": f"{post_id}_i{idx}",
            "type": "image",
            "ext": "jpg",
            "title": truncate_title(item_title, 60),
            "thumbnail": img_url,
            "preview_url": img_url,
            "direct_url": img_url,
            "resolution": img_res,
            "uploader": uploader,
            "upload_date": upload_date,
            "filesize": None,
            "filesize_formatted": None,
            "filename": item_filename,
        })

    _enrich_items_metadata(items)

    return {
        "id": post_id,
        "url": url,
        "platform": "facebook",
        "title": title,
        "thumbnail": items[0]["thumbnail"] if items else None,
        "duration": None,
        "has_av1": False,
        "has_vp9": False,
        "is_image_only": all(i["type"] == "image" for i in items),
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": len(items) > 1,
        "count": len(items),
        "available_resolutions": [],
        "items": items,
    }


def _extract_threads(url: str, *, resolved_url: Optional[str] = None) -> dict[str, Any]:
    resolved = resolved_url or resolve_share_url(url)
    target = resolved.replace("threads.com", "threads.net")

    req = urllib.request.Request(target, headers={
        "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
        "Accept": "*/*"
    })
    try:
        with urllib.request.urlopen(req, timeout=12, context=_ssl_ctx) as resp:
            content = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        raise MediaError(f"Unable to access Threads: {e}") from e

    if "This content isn't available to everyone" in content:
        raise MediaError("This Threads post is age-restricted or requires login")

    # Try parsing BarcelonaPostPageTargetQuery JSON from data-sjs scripts to get actual images and carousels
    def _find_threads_media(o: Any) -> Optional[dict[str, Any]]:
        if isinstance(o, dict):
            if "carousel_media" in o or "image_versions2" in o:
                return o
            for v in o.values():
                res = _find_threads_media(v)
                if res:
                    return res
        elif isinstance(o, list):
            for item in o:
                res = _find_threads_media(item)
                if res:
                    return res
        return None

    post_media = None
    scripts = re.findall(r'<script[^>]*data-sjs[^>]*>([^<]+)</script>', content)
    for s in scripts:
        if "BarcelonaPostPageTargetQuery" in s or "carousel_media" in s or "image_versions2" in s:
            try:
                obj = json.loads(s)
                m = _find_threads_media(obj)
                if m:
                    post_media = m
                    break
            except Exception:
                pass
        if post_media:
            break

    shortcode_m = re.search(r"/post/([A-Za-z0-9_-]+)", target)
    shortcode = shortcode_m.group(1) if shortcode_m else "threads_post"

    items: list[dict[str, Any]] = []
    title = "Threads Post"
    uploader = "Threads User"
    upload_date = "00000000"

    if post_media:
        user_obj = post_media.get("user") or {}
        uploader = user_obj.get("username") or uploader
        if post_media.get("taken_at"):
            dt = datetime.datetime.fromtimestamp(post_media["taken_at"], tz=datetime.timezone.utc)
            upload_date = dt.strftime("%Y%m%d")
        caption = post_media.get("caption")
        if caption and caption.get("text"):
            raw_title = caption["text"].replace("\n", " ").strip()
            title = _clean_title(raw_title)

        carousel = post_media.get("carousel_media") or []
        raw_items = carousel if carousel else [post_media]
        total_items = len(raw_items)

        for idx, it in enumerate(raw_items, 1):
            is_vid = bool(it.get("video_versions")) or it.get("media_type") == 2
            cands = it.get("image_versions2", {}).get("candidates") or []
            cands.sort(key=lambda x: (x.get("width") or 0) * (x.get("height") or 0), reverse=True)
            best_img = cands[0]["url"] if cands else None

            v_url = None
            if is_vid:
                v_versions = it.get("video_versions") or []
                v_url = v_versions[0].get("url") if v_versions else None

            res_str = None
            if cands:
                res_str = f"{cands[0].get('width')}x{cands[0].get('height')}"

            direct_target = v_url if is_vid else best_img
            ext = "mp4" if is_vid else "jpg"

            item_filename = build_filename({
                "platform": "threads",
                "uploader": uploader,
                "upload_date": upload_date,
                "id": shortcode,
                "ext": ext
            }, index=idx if total_items > 1 else None)

            items.append({
                "index": idx,
                "id": str(it.get("pk") or it.get("id") or f"{shortcode}_{idx}"),
                "type": "video" if is_vid else "image",
                "ext": ext,
                "title": truncate_title(title, 60),
                "thumbnail": best_img,
                "preview_url": best_img,
                "direct_url": direct_target,
                "resolution": res_str,
                "uploader": uploader,
                "upload_date": upload_date,
                "filesize": None,
                "filesize_formatted": None,
                "filename": item_filename,
            })
    else:
        # Fallback to OG meta tags
        og_imgs = _meta_contents(content, "og:image")
        og_titles = _meta_contents(content, "og:title")
        raw_title = og_titles[0].strip() if og_titles else "Threads Post"
        title = _clean_title(raw_title)
        total_items = len(og_imgs)

        for idx, img_url in enumerate(og_imgs, 1):
            item_filename = build_filename({
                "platform": "threads",
                "uploader": uploader,
                "upload_date": upload_date,
                "id": shortcode,
                "ext": "jpg"
            }, index=idx if total_items > 1 else None)

            items.append({
                "index": idx,
                "id": f"{shortcode}_{idx}",
                "type": "image",
                "ext": "jpg",
                "title": truncate_title(title, 60),
                "thumbnail": img_url,
                "preview_url": img_url,
                "direct_url": img_url,
                "resolution": None,
                "uploader": uploader,
                "upload_date": upload_date,
                "filesize": None,
                "filesize_formatted": None,
                "filename": item_filename,
            })

    _enrich_items_metadata(items)

    if not items:
        raise MediaError("No media found in Threads post (may be text-only or restricted)")

    if _is_generic_title(title):
        title = f"Post by {uploader}"

    return {
        "id": shortcode,
        "url": url,
        "platform": "threads",
        "title": truncate_title(title, 100),
        "thumbnail": items[0]["thumbnail"] if items else None,
        "duration": None,
        "has_av1": False,
        "has_vp9": False,
        "is_image_only": all(i["type"] == "image" for i in items),
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": len(items) > 1,
        "count": len(items),
        "available_resolutions": [],
        "items": items,
    }


def _extract_instagram_embed(shortcode: str, url: str) -> dict[str, Any]:
    embed_url = f"https://www.instagram.com/p/{shortcode}/embed/captioned/"
    req = urllib.request.Request(
        embed_url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
    )
    with urllib.request.urlopen(req, timeout=12, context=_ssl_ctx) as resp:
        content = resp.read().decode("utf-8", errors="ignore")

    matches = re.findall(r'https?:\\?/\\?/[^"\'\s<>]*(?:cdninstagram\.com|fbcdn\.net)[^"\'\s<>]*', content)
    cleaned = [html.unescape(m.replace('\\/', '/')) for m in matches]
    candidates = [
        m for m in cleaned
        if ("t51." in m or "dst-jpg" in m) and not any(s in m for s in ["s100x100", "s150x150", "s240x240", "rsrc.php"])
    ]
    if not candidates:
        candidates = [m for m in cleaned if "t51." in m or "dst-jpg" in m]
    if not candidates:
        raise MediaError("Instagram post not available")

    best_img = candidates[0]
    for c in candidates:
        if "1080" in c:
            best_img = c
            break

    uploader = "instagram_user"
    upload_date = "00000000"
    dims, p_size = probe_image_info(best_img)
    res_str = f"{dims[0]}x{dims[1]}" if dims else "1080x1080"
    size = p_size or probe_file_size(best_img)
    item_filename = build_filename({
        "platform": "instagram",
        "uploader": uploader,
        "upload_date": upload_date,
        "id": shortcode,
        "ext": "jpg"
    })

    url_lower = url.lower()
    is_reel = "/reel/" in url_lower or "/reels/" in url_lower
    title = truncate_title(f"Reel by {uploader}" if is_reel else f"Photo by {uploader}", 100)

    item = {
        "index": 1,
        "id": f"ig_{shortcode}",
        "type": "image",
        "ext": "jpg",
        "title": title,
        "thumbnail": best_img,
        "preview_url": best_img,
        "direct_url": best_img,
        "resolution": res_str,
        "uploader": uploader,
        "upload_date": upload_date,
        "filesize": size,
        "filesize_formatted": format_bytes(size),
        "filename": item_filename,
    }
    return {
        "id": shortcode,
        "url": url,
        "platform": "instagram",
        "title": title,
        "thumbnail": best_img,
        "duration": None,
        "has_av1": False,
        "has_vp9": False,
        "is_image_only": True,
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": False,
        "count": 1,
        "available_resolutions": [],
        "items": [item],
    }


def _extract_instagram(url: str) -> dict[str, Any]:
    clean_url = url.split("?")[0].rstrip("/") + "/"
    ydl = yt_dlp.YoutubeDL(_opts(skip_download=True))
    ie = InstagramIE(ydl)
    ie.raise_no_formats = lambda msg, expected=True: None

    try:
        res = ie._real_extract(clean_url)
    except ExtractorError as e:
        m = re.search(r"/(?:p|reel|reels)/([A-Za-z0-9_-]+)", clean_url)
        if m:
            try:
                return _extract_instagram_embed(m.group(1), url)
            except Exception:
                pass
        raise MediaError(str(e).removeprefix("ERROR: ").strip()[:250]) from e

    entries = [e for e in (res.get("entries") or [res]) if e]
    # Prefer Instagram handle / username (channel or regex match from title) over display name
    ig_handle = res.get("channel")
    if not ig_handle and res.get("title"):
        m_handle = re.search(r"(?:Post|Video|Reel|Photo)\s+by\s+([A-Za-z0-9._]+)", res["title"], re.IGNORECASE)
        if m_handle:
            ig_handle = m_handle.group(1)
    uploader = ig_handle or res.get("uploader_id") or res.get("uploader") or "Instagram"
    upload_date = "00000000"
    if res.get("timestamp"):
        dt = datetime.datetime.fromtimestamp(res["timestamp"], tz=datetime.timezone.utc)
        upload_date = dt.strftime("%Y%m%d")

    clean_lower = clean_url.lower()
    is_reel = "/reel/" in clean_lower or "/reels/" in clean_lower
    has_vid = any(bool(e.get("formats")) or bool(e.get("duration")) for e in entries)

    raw_desc = res.get("description") or res.get("title") or ""
    candidate = _clean_title(raw_desc, uploader)

    if not _is_generic_title(candidate):
        post_title = candidate
    else:
        if is_reel:
            post_title = f"Reel by {uploader}"
        elif len(entries) > 1:
            post_title = f"Post by {uploader}"
        elif has_vid:
            post_title = f"Video by {uploader}"
        else:
            post_title = f"Photo by {uploader}"

    post_title = truncate_title(post_title, 100)
    items: list[dict[str, Any]] = []
    total_items = len(entries)

    for idx, e in enumerate(entries, 1):
        formats = e.get("formats") or []
        thumbs = e.get("thumbnails") or []
        best_thumb = thumbs[-1].get("url") if thumbs else e.get("thumbnail")
        is_vid = bool(formats) or bool(e.get("duration"))
        
        v_url = None
        filesize = None
        if is_vid and formats:
            chosen = _pick_format(e, True)
            if chosen:
                v_url = chosen.get("url")
                filesize = chosen.get("filesize") or chosen.get("filesize_approx")
        if e.get("http_headers"):
            for target_u in (v_url, best_thumb):
                if target_u:
                    _cache_stream_headers(target_u, e["http_headers"])

        res_str = None
        if e.get("width") and e.get("height"):
            res_str = f"{e['width']}x{e['height']}"
        elif thumbs:
            for t in reversed(thumbs):
                w, h = t.get("width"), t.get("height")
                if w and h:
                    res_str = f"{w}x{h}"
                    break

        direct_target = v_url if is_vid else best_thumb
        ext = "mp4" if is_vid else "jpg"
        post_id = e.get("id") or res.get("id") or f"ig_{idx}"

        item_filename = build_filename({
            "platform": "instagram",
            "uploader": uploader,
            "upload_date": upload_date,
            "id": post_id,
            "ext": ext
        }, index=idx if total_items > 1 else None)

        item_title = post_title if not _is_generic_title(post_title) else (f"Reel by {uploader}" if is_reel else (f"Video by {uploader}" if is_vid else f"Photo by {uploader}"))
        items.append({
            "index": idx,
            "id": post_id,
            "type": "video" if is_vid else "image",
            "ext": ext,
            "title": truncate_title(item_title, 60),
            "thumbnail": best_thumb,
            "preview_url": best_thumb,
            "direct_url": direct_target,
            "resolution": res_str,
            "uploader": uploader,
            "upload_date": upload_date,
            "filesize": filesize,
            "filesize_formatted": format_bytes(filesize),
            "filename": item_filename,
        })

    _enrich_items_metadata(items)

    return {
        "id": res.get("id") or "instagram_media",
        "url": url,
        "platform": "instagram",
        "title": post_title,
        "thumbnail": items[0]["thumbnail"] if items else None,
        "duration": res.get("duration"),
        "has_av1": False,
        "has_vp9": False,
        "is_image_only": all(i["type"] == "image" for i in items),
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": len(items) > 1,
        "count": len(items),
        "available_resolutions": [],
        "items": items,
    }


def _extract_twitter(url: str) -> dict[str, Any]:
    m = re.search(r"/status/(\d+)", url)
    if not m:
        raise MediaError("Invalid X/Twitter status URL")
    twid = m.group(1)

    ydl = yt_dlp.YoutubeDL(_opts(skip_download=True))
    ie = TwitterIE(ydl)
    try:
        status = ie._extract_status(twid)
    except Exception as e:
        raise MediaError(f"Unable to extract tweet: {e}") from e

    user = status.get("user") or {}
    uploader = user.get("name") or "Twitter"
    full_text = status.get("full_text") or status.get("text") or ""
    clean_tweet = re.sub(r"\s*https?://\S+", "", full_text).replace("\n", " ").strip()
    candidate = _clean_title(clean_tweet, uploader)
    if not _is_generic_title(candidate):
        title = candidate
    else:
        title = f"Post by {uploader}"
    title = truncate_title(title, 100)

    upload_date = "00000000"
    if status.get("created_at"):
        try:
            dt = datetime.datetime.strptime(status["created_at"], "%a %b %d %H:%M:%S %z %Y")
            upload_date = dt.strftime("%Y%m%d")
        except Exception:
            pass

    media_list = status.get("extended_entities", {}).get("media") or status.get("entities", {}).get("media") or []
    items: list[dict[str, Any]] = []
    total_items = len(media_list)

    for idx, med in enumerate(media_list, 1):
        m_type = med.get("type")
        if m_type in ("video", "animated_gif"):
            variants = med.get("video_info", {}).get("variants", [])
            mp4s = [v for v in variants if v.get("content_type") == "video/mp4"]
            mp4s.sort(key=lambda x: x.get("bitrate", 0), reverse=True)
            v_url = mp4s[0].get("url") if mp4s else None
            if v_url:
                _cache_stream_headers(v_url, {
                    "Referer": "https://twitter.com/",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                })
            thumb = med.get("media_url_https")

            w = med.get("original_info", {}).get("width") or med.get("sizes", {}).get("large", {}).get("w")
            h = med.get("original_info", {}).get("height") or med.get("sizes", {}).get("large", {}).get("h")
            vid_res = f"{w}x{h}" if w and h else None

            item_filename = build_filename({
                "platform": "twitter",
                "uploader": uploader,
                "upload_date": upload_date,
                "id": twid,
                "ext": "mp4"
            }, index=idx if total_items > 1 else None)

            items.append({
                "index": idx,
                "id": f"tw_{twid}_{idx}",
                "type": "video",
                "ext": "mp4",
                "title": truncate_title(title, 60),
                "thumbnail": thumb,
                "preview_url": thumb,
                "direct_url": v_url,
                "resolution": vid_res,
                "uploader": uploader,
                "upload_date": upload_date,
                "filesize": None,
                "filesize_formatted": None,
                "filename": item_filename,
            })
        else:  # photo
            orig_url = med.get("media_url_https")
            high_res = f"{orig_url}?format=jpg&name=orig" if orig_url else None
            direct_target = high_res or orig_url

            w = med.get("original_info", {}).get("width") or med.get("sizes", {}).get("large", {}).get("w")
            h = med.get("original_info", {}).get("height") or med.get("sizes", {}).get("large", {}).get("h")
            img_res = f"{w}x{h}" if w and h else None

            item_filename = build_filename({
                "platform": "twitter",
                "uploader": uploader,
                "upload_date": upload_date,
                "id": twid,
                "ext": "jpg"
            }, index=idx if total_items > 1 else None)

            items.append({
                "index": idx,
                "id": f"tw_{twid}_{idx}",
                "type": "image",
                "ext": "jpg",
                "title": truncate_title(title, 60),
                "thumbnail": orig_url,
                "preview_url": orig_url,
                "direct_url": direct_target,
                "resolution": img_res,
                "uploader": uploader,
                "upload_date": upload_date,
                "filesize": None,
                "filesize_formatted": None,
                "filename": item_filename,
            })

    if not items:
        return _extract_generic(url)

    _enrich_items_metadata(items)

    return {
        "id": twid,
        "url": url,
        "platform": "twitter",
        "title": truncate_title(title, 100),
        "thumbnail": items[0]["thumbnail"] if items else None,
        "duration": None,
        "has_av1": False,
        "has_vp9": False,
        "is_image_only": all(i["type"] == "image" for i in items),
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": len(items) > 1,
        "count": len(items),
        "available_resolutions": [],
        "items": items,
    }


def _pick_format(entry: dict[str, Any], is_video: bool) -> Optional[dict[str, Any]]:
    """Pick the best format: muxed audio+video for videos, largest frame for images."""
    formats = [f for f in (entry.get("formats") or []) if f.get("url")]
    if not formats:
        return None
    if not is_video:
        return max(formats, key=lambda f: (f.get("width") or 0) * (f.get("height") or 0))

    def quality(f: dict[str, Any]) -> tuple[int, float]:
        return (f.get("height") or 0, f.get("tbr") or f.get("bitrate") or 0)

    muxed = [
        f for f in formats
        if (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") != "none"
    ]
    if muxed:
        return max([f for f in muxed if f.get("ext") == "mp4"] or muxed, key=quality)
    video_only = [f for f in formats if (f.get("vcodec") or "none") != "none"] or formats
    return max([f for f in video_only if f.get("ext") == "mp4"] or video_only, key=quality)


_CODEC_LABELS = {"h264": "H.264", "vp9": "VP9", "av1": "AV1"}
_CODEC_ORDER = ("h264", "vp9", "av1")


def _codec_family(vcodec: str) -> Optional[str]:
    value = (vcodec or "").lower()
    if value.startswith(("avc", "h264")):
        return "h264"
    if value.startswith(("vp09", "vp9")):
        return "vp9"
    if value.startswith(("av01", "av1")):
        return "av1"
    return None


def _best_audio_format(formats: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Prefer AAC (m4a) so the merged MP4 plays in phone galleries and desktop players."""
    audio = [
        f for f in formats
        if (f.get("vcodec") or "none") == "none"
        and (f.get("acodec") or "none") != "none"
        and f.get("url")
    ]
    if not audio:
        return None
    aac = [f for f in audio if (f.get("acodec") or "").startswith("mp4a") or f.get("ext") == "m4a"]
    return max(aac or audio, key=lambda f: (f.get("abr") or f.get("tbr") or 0, f.get("filesize") or 0))


def _default_codec(group: dict[str, Any], preferred: Optional[str] = None) -> Optional[str]:
    """H.264 up to 1080p (plays everywhere); AV1 above it (smaller, modern players only)."""
    ids = {c["id"] for c in group["codecs"]}
    if preferred in ids:
        return preferred
    order = ("h264", "av1", "vp9") if group["height"] <= 1080 else ("av1", "vp9", "h264")
    for codec_id in order:
        if codec_id in ids:
            return codec_id
    return group["codecs"][0]["id"] if group["codecs"] else None


def _build_format_options(
    entries: list[dict[str, Any]], info: dict[str, Any]
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """Group real renditions into height buckets (short side) with only the codecs that exist."""
    formats = [f for e in entries for f in (e.get("formats") or []) if f.get("url")]
    if not formats:
        return [], None

    duration = info.get("duration") or 0

    def est_size(f: Optional[dict[str, Any]]) -> Optional[int]:
        if not f:
            return None
        size = f.get("filesize") or f.get("filesize_approx")
        if size:
            return int(size)
        tbr = f.get("tbr") or f.get("vbr") or f.get("abr")
        if tbr and duration:
            return int(tbr * 1000 / 8 * duration)
        return None

    audio = _best_audio_format(formats)
    best: dict[tuple[int, str], tuple[tuple[bool, bool, float], dict[str, Any]]] = {}
    for f in formats:
        if f.get("has_drm"):
            continue
        codec = _codec_family(f.get("vcodec"))
        if not codec:
            continue
        width, height = f.get("width") or 0, f.get("height") or 0
        # Portrait clips report 1080x1920: people (and YouTube) label those by the short side.
        short = min(width, height) if width and height else (height or width)
        if not short:
            continue
        note = (f.get("format_note") or "").lower()
        # YouTube also lists premium/high-bitrate variants with no note and no size; those 403 for most accounts.
        standard = bool(f.get("format_note") or f.get("filesize") or f.get("filesize_approx"))
        rank = (
            standard and "premium" not in note,
            f.get("ext") == "mp4",
            f.get("tbr") or f.get("vbr") or 0,
        )
        key = (short, codec)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, f)

    buckets: dict[int, list[dict[str, Any]]] = {}
    for (short, codec), (_, fmt) in best.items():
        video_size = est_size(fmt)
        has_audio = (fmt.get("acodec") or "none") != "none"
        audio_size = est_size(audio) if not has_audio else None
        size = video_size + audio_size if video_size and audio_size else video_size
        audio_id = (audio or {}).get("format_id") if not has_audio else None
        buckets.setdefault(short, []).append({
            "id": codec,
            "label": _CODEC_LABELS.get(codec, codec.upper()),
            "format_id": f"{fmt['format_id']}+{audio_id}" if audio_id else str(fmt["format_id"]),
            "size": size,
            "size_formatted": format_bytes(size),
            "fps": fmt.get("fps"),
            "compatible": codec == "h264",
        })

    options: list[dict[str, Any]] = []
    for short in sorted(buckets, reverse=True):
        options.append({
            "height": short,
            "label": "4K" if short >= 2160 else f"{short}p",
            "codecs": sorted(buckets[short], key=lambda c: _CODEC_ORDER.index(c["id"])),
        })

    if not options:
        return [], None

    # Keep the 720p+ ladder, but never hide a low-resolution source: surface its best rendition.
    visible = [o for o in options if o["height"] >= 720]
    if not visible:
        visible = options[:1]
        visible[0]["fallback"] = True

    default_group = next((o for o in visible if o["height"] == 1080), None)
    if default_group is None:
        below = [o for o in visible if o["height"] < 1080]
        default_group = below[0] if below else visible[0]
    defaults = {"height": default_group["height"], "codec": _default_codec(default_group)}
    return visible, defaults


def _extract_generic(url: str) -> dict[str, Any]:
    info = _extract(_opts(skip_download=True), url, download=False)
    entries = [e for e in (info.get("entries") or [info]) if e]
    vcodecs = [
        f.get("vcodec") or "" for e in entries for f in e.get("formats") or []
    ]
    formats = [f for e in entries for f in (e.get("formats") or [])] or (info.get("formats") or [])
    heights = {f.get("height") for f in formats if f.get("height")}
    available_resolutions = [str(h) for h in sorted(heights) if h in [360, 480, 720, 1080, 1440, 2160]]

    def _has_video(entry: dict[str, Any]) -> bool:
        return (
            bool(entry.get("duration"))
            or entry.get("ext") in VIDEO_EXTS
            or any(
                (f.get("vcodec") or "none") != "none" or f.get("ext") in VIDEO_EXTS
                for f in entry.get("formats") or []
            )
        )

    def _best_thumbnail(entry: dict[str, Any]) -> Optional[str]:
        thumbs = entry.get("thumbnails") or []
        return (thumbs[-1].get("url") if thumbs else None) or entry.get("thumbnail")

    extractor = (info.get("extractor_key") or info.get("extractor") or "").lower()
    format_options: list[dict[str, Any]] = []
    format_defaults: Optional[dict[str, Any]] = None
    if "youtube" in extractor:
        format_options, format_defaults = _build_format_options(entries, info)
        _remember_sources(url, entries)

    # The item's own resolution/size should describe the rendition a plain download would produce
    # (the default pick), not the largest stream the source happens to expose.
    default_rendition: Optional[dict[str, Any]] = None
    if format_options and format_defaults:
        group = next((g for g in format_options if g["height"] == format_defaults.get("height")), None)
        codecs = (group or {}).get("codecs") or []
        chosen_codec = next((c for c in codecs if c["id"] == format_defaults.get("codec")), codecs[0] if codecs else None)
        if chosen_codec:
            default_rendition = {**chosen_codec, "label": group["label"]}
    uploader = info.get("uploader") or info.get("uploader_id") or "user"
    upload_date = info.get("upload_date") or "00000000"
    raw_title_candidate = info.get("title") or info.get("description") or ""
    candidate = _clean_title(raw_title_candidate, uploader)
    total_items = len(entries)

    url_lower = url.lower()
    is_reel = any(k in url_lower for k in ["/reel/", "/reels/", "/share/r/"])
    has_any_video = any(_has_video(e) for e in entries) or any(k in url_lower for k in ["/share/v/", "/watch", "video"])
    if is_reel:
        fallback_title = f"Reel by {uploader}"
    elif has_any_video:
        fallback_title = f"Video by {uploader}"
    elif total_items > 1:
        fallback_title = f"Post by {uploader}"
    else:
        fallback_title = f"Photo by {uploader}"

    if not _is_generic_title(candidate):
        title = candidate
    else:
        title = fallback_title

    title = truncate_title(title, 100)

    items = []
    for i, e in enumerate(entries, 1):
        is_vid = _has_video(e)
        ext = e.get("ext") or ("mp4" if is_vid else "jpg")
        if is_vid and "youtube" in extractor:
            # yt-dlp reports the source container (usually webm); the downloader always merges to MP4.
            ext = "mp4"
        post_id = str(e.get("id") or info.get("id") or f"item_{i}")
        
        # Determine direct_url and filesize
        e_formats = e.get("formats") or []
        chosen = _pick_format(e, is_vid)
        # Prefer the muxed stream for previews so videos have audio; keep yt-dlp's URL otherwise.
        direct_url = (chosen.get("url") if chosen and (is_vid or not e.get("url")) else e.get("url"))
        if direct_url:
            matched = next((f for f in e_formats if f.get("url") == direct_url), None)
            chosen = matched or chosen

        size = None
        if chosen:
            size = chosen.get("filesize") or chosen.get("filesize_approx")
        size = size or e.get("filesize") or e.get("filesize_approx")

        item_filename = build_filename({
            "extractor_key": extractor,
            "platform": extractor,
            "uploader": uploader,
            "upload_date": upload_date,
            "id": post_id,
            "ext": ext
        }, index=i if total_items > 1 else None)

        w = e.get("width") or (chosen.get("width") if chosen else None)
        h = e.get("height") or (chosen.get("height") if chosen else None)
        res_str = f"{w}x{h}" if w and h else None

        if is_vid and "youtube" in extractor and default_rendition:
            res_str = default_rendition["label"]
            size = default_rendition.get("size") or size

        item_candidate = _clean_title(e.get("title") or e.get("description") or (candidate if total_items == 1 else "") or "", uploader)
        if not _is_generic_title(item_candidate):
            item_title = item_candidate
        else:
            item_title = f"Video by {uploader}" if is_vid else f"Photo by {uploader}"

        items.append({
            "index": i,
            "id": post_id,
            "type": "video" if is_vid else "image",
            "thumbnail": _best_thumbnail(e),
            "preview_url": _best_thumbnail(e),
            "ext": ext,
            "direct_url": direct_url,
            "resolution": res_str,
            "uploader": uploader,
            "upload_date": upload_date,
            "filesize": size,
            "filesize_formatted": format_bytes(size),
            "filename": item_filename,
            "title": truncate_title(item_title, 60),
        })

    # Cache stream headers and cookies before probing so probes carry valid auth/referers.
    for e in entries:
        e_headers = dict(e.get("http_headers") or info.get("http_headers") or {})
        if extractor in ("tiktok",):
            e_headers["Referer"] = "https://www.tiktok.com/"
        elif extractor in ("twitter", "x"):
            e_headers["Referer"] = "https://twitter.com/"
        elif extractor in ("facebook", "fb"):
            e_headers["Referer"] = "https://www.facebook.com/"
            e_headers["User-Agent"] = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
        if e.get("url"):
            _cache_stream_headers(e["url"], e_headers)
        for f in e.get("formats") or []:
            if f.get("url"):
                _cache_stream_headers(f["url"], e_headers)
    for it in items:
        if it.get("direct_url"):
            with _CACHE_LOCK:
                already_cached = it["direct_url"] in _STREAM_HEADERS_CACHE
            if not already_cached:
                _cache_stream_headers(it["direct_url"], get_stream_headers(it["direct_url"]))

    _enrich_items_metadata(items)

    return {
        "id": info.get("id"),
        "url": url,
        "platform": extractor,
        "title": title,
        "thumbnail": _best_thumbnail(info) or (items[0]["thumbnail"] if items else None),
        "duration": info.get("duration"),
        "has_av1": any("av01" in c for c in vcodecs),
        "has_vp9": any("vp09" in c or "vp9" in c for c in vcodecs),
        "is_image_only": all(i["type"] == "image" for i in items),
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": len(entries) > 1,
        "count": len(items),
        "available_resolutions": available_resolutions,
        "formats": format_options,
        "defaults": format_defaults,
        "items": items,
    }


def _extract(opts: dict[str, Any], url: str, download: bool) -> dict[str, Any]:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise MediaError("Invalid URL")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(url, download=download)
            try:
                if hasattr(ydl, "cookiejar") and ydl.cookiejar:
                    _cache_domain_cookies(ydl.cookiejar)
            except Exception:
                pass
            return res
    except YoutubeDLError as e:
        raise MediaError(str(e).removeprefix("ERROR: ").strip()[:250]) from e


def _fetch_tikwm(url: str) -> dict[str, Any]:
    """Fetch metadata and media URLs from TikWM API (supports photo carousels & unwatermarked video)."""
    encoded = urllib.parse.quote(url, safe="")
    api_get_url = f"https://www.tikwm.com/api/?url={encoded}&hd=1"
    req_get = urllib.request.Request(
        api_get_url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req_get, timeout=12, context=_ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if data.get("code") == 0 and data.get("data"):
                return data["data"]
            if data.get("code") != 0 and data.get("msg"):
                msg = data["msg"]
                if "Url parsing is failed" not in msg:
                    raise MediaError(f"TikTok error: {msg}")
    except MediaError:
        raise
    except Exception:
        pass

    # Fallback to POST
    post_data = urllib.parse.urlencode({"url": url, "hd": 1}).encode("utf-8")
    req_post = urllib.request.Request(
        "https://www.tikwm.com/api/",
        data=post_data,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
    )
    try:
        with urllib.request.urlopen(req_post, timeout=12, context=_ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if data.get("code") == 0 and data.get("data"):
                return data["data"]
            if data.get("msg"):
                raise MediaError(f"TikTok error: {data['msg']}")
    except MediaError:
        raise
    except Exception as e:
        raise MediaError(f"Failed to access TikTok media: {e}") from e

    raise MediaError("Unable to extract TikTok media")


def _extract_tiktok_from_tikwm(url: str) -> dict[str, Any]:
    data = _fetch_tikwm(url)

    post_id = str(data.get("id") or "")
    if not post_id:
        m = re.search(r"/(?:photo|video)/(\d+)", url)
        post_id = m.group(1) if m else "tiktok_media"

    author_obj = data.get("author") or {}
    uploader = author_obj.get("unique_id") or author_obj.get("nickname") or "tiktok_user"

    upload_date = "00000000"
    if data.get("create_time"):
        try:
            dt = datetime.datetime.fromtimestamp(data["create_time"], tz=datetime.timezone.utc)
            upload_date = dt.strftime("%Y%m%d")
        except Exception:
            pass

    images = data.get("images") or []
    is_image_post = bool(images)

    raw_title = data.get("title") or ""
    candidate = _clean_title(raw_title, uploader)

    if not _is_generic_title(candidate):
        title = candidate
    else:
        if is_image_post:
            title = f"Post by {uploader}" if len(images) > 1 else f"Photo by {uploader}"
        else:
            title = f"Video by {uploader}"

    title = truncate_title(title, 100)
    items: list[dict[str, Any]] = []

    if is_image_post:
        total_items = len(images)
        for idx, img_url in enumerate(images, 1):
            _cache_stream_headers(img_url, {
                "Referer": "https://www.tiktok.com/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            })

            item_filename = build_filename({
                "extractor_key": "tiktok",
                "platform": "tiktok",
                "uploader": uploader,
                "upload_date": upload_date,
                "id": post_id,
                "ext": "jpg"
            }, index=idx if total_items > 1 else None)

            items.append({
                "index": idx,
                "id": f"tt_{post_id}_{idx}",
                "type": "image",
                "ext": "jpg",
                "title": truncate_title(title, 60),
                "thumbnail": img_url,
                "preview_url": img_url,
                "direct_url": img_url,
                "resolution": None,
                "uploader": uploader,
                "upload_date": upload_date,
                "filesize": None,
                "filesize_formatted": None,
                "filename": item_filename,
            })
        _enrich_items_metadata(items)
    else:
        video_url = data.get("hdplay") or data.get("play") or ""
        if not video_url:
            raise MediaError("No media found on TikTok post")

        _cache_stream_headers(video_url, {
            "Referer": "https://www.tiktok.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        })
        cover_url = data.get("cover") or data.get("origin_cover")
        if cover_url:
            _cache_stream_headers(cover_url, {
                "Referer": "https://www.tiktok.com/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            })

        size = data.get("hd_size") or data.get("size") or probe_file_size(video_url)
        item_filename = build_filename({
            "extractor_key": "tiktok",
            "platform": "tiktok",
            "uploader": uploader,
            "upload_date": upload_date,
            "id": post_id,
            "ext": "mp4"
        })

        items.append({
            "index": 1,
            "id": f"tt_{post_id}_1",
            "type": "video",
            "ext": "mp4",
            "title": truncate_title(title, 60),
            "thumbnail": cover_url,
            "preview_url": cover_url,
            "direct_url": video_url,
            "resolution": "HD" if data.get("hdplay") else "SD",
            "uploader": uploader,
            "upload_date": upload_date,
            "filesize": size,
            "filesize_formatted": format_bytes(size),
            "filename": item_filename,
        })

    return {
        "id": post_id,
        "url": url,
        "platform": "tiktok",
        "title": title,
        "thumbnail": items[0]["thumbnail"] if items else None,
        "duration": data.get("duration"),
        "has_av1": False,
        "has_vp9": False,
        "is_image_only": is_image_post,
        "uploader": uploader,
        "upload_date": upload_date,
        "is_carousel": len(items) > 1,
        "count": len(items),
        "available_resolutions": [],
        "items": items,
    }


def _extract_tiktok(url: str) -> dict[str, Any]:
    is_photo_url = "/photo/" in url.lower()

    # If it's explicitly a /photo/ link, parse directly via TikWM (yt-dlp doesn't support /photo/)
    if is_photo_url:
        return _extract_tiktok_from_tikwm(url)

    # For non-photo URLs, try generic yt-dlp first
    try:
        res = _extract_generic(url)
        items = res.get("items") or []
        # Check if yt-dlp only produced an audio-only entry for what is actually a photo slide
        has_real_video = any(
            i.get("type") == "video" and (i.get("ext") or "").lower() in ("mp4", "webm")
            and i.get("resolution")
            for i in items
        )
        if has_real_video:
            return res
    except Exception:
        pass

    # Fallback to TikWM (handles photo slideshows on /video/ URLs, or IP blocks)
    return _extract_tiktok_from_tikwm(url)


# --- Public API -------------------------------------------------------------

_INSPECT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_INSPECT_CACHE_TTL = 300  # seconds
_INSPECT_CACHE_MAX = 256


def _remember_inspection(key: str, value: dict[str, Any]) -> None:
    """Cache an inspection result, dropping expired keys and evicting the oldest entries."""
    now = time.time()
    with _CACHE_LOCK:
        for cached_key, (cached_at, _) in list(_INSPECT_CACHE.items()):
            if now - cached_at >= _INSPECT_CACHE_TTL:
                _INSPECT_CACHE.pop(cached_key, None)
        while len(_INSPECT_CACHE) >= _INSPECT_CACHE_MAX:
            oldest = min(_INSPECT_CACHE, key=lambda k: _INSPECT_CACHE[k][0])
            _INSPECT_CACHE.pop(oldest, None)
        _INSPECT_CACHE[key] = (now, value)


def inspect_url(url: str) -> dict[str, Any]:
    """Inspect a URL across all supported platforms, extracting full metadata & media items."""
    resolved = resolve_share_url(url)
    now = time.time()
    with _CACHE_LOCK:
        if resolved in _INSPECT_CACHE:
            cached_time, cached_val = _INSPECT_CACHE[resolved]
            if now - cached_time < _INSPECT_CACHE_TTL:
                return cached_val
            _INSPECT_CACHE.pop(resolved, None)

    lower = resolved.lower()

    if "facebook.com" in lower or "fb.watch" in lower:
        if any(p in lower for p in ["/share/p/", "/permalink.php", "/posts/", "/photo", "fbid="]):
            res = _extract_facebook(resolved, resolved_url=resolved)
        else:
            try:
                res = _extract_generic(resolved)
            except MediaError:
                res = _extract_facebook(resolved, resolved_url=resolved)
    elif "threads.net" in lower or "threads.com" in lower:
        res = _extract_threads(resolved, resolved_url=resolved)
    elif "instagram.com" in lower:
        res = _extract_instagram(resolved)
    elif "twitter.com" in lower or "x.com" in lower:
        res = _extract_twitter(resolved)
    elif "tiktok.com" in lower or "tiktokv.com" in lower:
        res = _extract_tiktok(resolved)
    else:
        res = _extract_generic(resolved)

    _remember_inspection(resolved, res)
    return res


def download_url(
    url: str,
    codec_pref: str = "av01",
    media_type: str = "video",
    max_height: int = 1080,
    item: Optional[int] = None,
    format_id: Optional[str] = None,
) -> Path:
    """Download into DOWNLOAD_DIR as `job_<id>_<filename>` and return the file path."""
    job = f"job_{uuid.uuid4().hex[:12]}"

    info = inspect_url(url)
    items = info.get("items") or []
    target_item = items[item - 1] if item and 1 <= item <= len(items) else (items[0] if items else None)

    is_target_image = (
        media_type == "images"
        or (target_item and target_item.get("type") == "image")
        or info.get("is_image_only")
    )

    if target_item and target_item.get("filename"):
        clean_filename = target_item["filename"]
    else:
        clean_filename = build_filename({
            "platform": info.get("platform"),
            "uploader": info.get("uploader") or (target_item.get("uploader") if target_item else "user"),
            "upload_date": info.get("upload_date") or (target_item.get("upload_date") if target_item else "00000000"),
            "id": info.get("id") or (target_item.get("id") if target_item else "unknown"),
            "ext": (target_item.get("ext") if target_item else ("jpg" if is_target_image else "mp4")),
        }, index=item if info.get("is_carousel") else None)

    final_dest = DOWNLOAD_DIR / f"{job}_{clean_filename}"

    # Handle image downloads
    if is_target_image:
        img_dest = final_dest.with_suffix(".jpg") if final_dest.suffix.lower().lstrip(".") in VIDEO_EXTS else final_dest
        if target_item:
            if target_item.get("type") == "video":
                img_url = target_item.get("thumbnail") or target_item.get("preview_url")
            else:
                img_url = target_item.get("direct_url") or target_item.get("thumbnail")
            if img_url:
                try:
                    return _download_direct_file(img_url, img_dest)
                except Exception:
                    pass

        # Fallback to yt-dlp thumbnail extraction
        common: dict[str, Any] = {"outtmpl": str(DOWNLOAD_DIR / f"{job}_raw_%(id)s.%(ext)s")}
        if item:
            common["playlist_items"] = str(item)
        opts = _opts(
            skip_download=True,
            writethumbnail=True,
            postprocessors=[{"key": "FFmpegThumbnailsConvertor", "format": "png"}],
            **common,
        )
        try:
            _extract(opts, url, download=True)
            files = [
                f for f in sorted(DOWNLOAD_DIR.glob(f"{job}_raw_*"))
                if f.is_file() and not f.name.endswith((".part", ".ytdl"))
            ]
            if files:
                dest = img_dest.with_suffix(files[0].suffix)
                shutil.move(str(files[0]), str(dest))
                for extra in files[1:]:
                    extra.unlink(missing_ok=True)
                return dest
        except Exception:
            pass

        cleanup_job(job)
        raise MediaError("No image media could be retrieved for this URL")

    # Handle video downloads
    platform = (info.get("platform") or "").lower()
    # Threads has no yt-dlp video extractor, so download direct video if available
    if platform == "threads" and target_item and target_item.get("type") == "video" and target_item.get("direct_url"):
        return _download_direct_file(target_item["direct_url"], final_dest)

    # Standard yt-dlp video pipeline (YouTube, TikTok, Twitter/X, Instagram, Facebook)
    common_vid: dict[str, Any] = {"outtmpl": str(DOWNLOAD_DIR / f"{job}_raw_%(id)s.%(ext)s")}
    if item:
        common_vid["playlist_items"] = str(item)

    codec = CODEC_SORT.get(codec_pref, "h264")
    if format_id:
        # Exact rendition chosen by the client: no heuristics, works for portrait clips too.
        opts = _opts(format=format_id, merge_output_format="mp4", **common_vid)
    else:
        opts = _opts(
            format=f"bv*[height<=?{max_height}]+ba/b[height<=?{max_height}]",
            format_sort=["res", f"vcodec:{codec}", "acodec:aac" if codec == "h264" else "acodec:opus"],
            merge_output_format="mp4",
            **common_vid,
        )

    try:
        _extract(opts, url, download=True)
        files = [
            f for f in sorted(DOWNLOAD_DIR.glob(f"{job}_raw_*"))
            if f.is_file() and not f.name.endswith((".part", ".ytdl"))
        ]
        result = next((f for f in files if f.suffix == ".mp4"), None) or (files[0] if files else None)
        if result:
            # Name the file after the container that was actually produced, never the source container.
            dest = final_dest.with_suffix(result.suffix)
            shutil.move(str(result), str(dest))
            for extra in DOWNLOAD_DIR.glob(f"{job}_raw_*"):
                extra.unlink(missing_ok=True)
            return dest

        if target_item and target_item.get("direct_url"):
            return _download_direct_file(target_item["direct_url"], final_dest)
        raise MediaError("No media was produced for this URL")
    except Exception:
        if target_item and target_item.get("direct_url"):
            try:
                return _download_direct_file(target_item["direct_url"], final_dest)
            except Exception:
                pass
        cleanup_job(job)
        raise


def cleanup_job(job_or_path: Path | str) -> None:
    """Delete every file (media, thumbnails, partials) belonging to one job."""
    m = JOB_RE.match(Path(job_or_path).name + "_")
    if m:
        for f in DOWNLOAD_DIR.glob(f"{m[1]}_*"):
            f.unlink(missing_ok=True)


PREVIEW_DIR = DOWNLOAD_DIR / "previews"
PREVIEW_TTL = 6 * 60 * 60

# Raw renditions from the last inspection, so previews don't re-run yt-dlp extraction.
_SOURCE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_SOURCE_TTL = 15 * 60
_SOURCE_MAX = 12


def _remember_sources(url: str, entries: list[dict[str, Any]]) -> None:
    now = time.time()
    with _CACHE_LOCK:
        for key, (cached_at, _) in list(_SOURCE_CACHE.items()):
            if now - cached_at >= _SOURCE_TTL:
                _SOURCE_CACHE.pop(key, None)
        while len(_SOURCE_CACHE) >= _SOURCE_MAX:
            _SOURCE_CACHE.pop(min(_SOURCE_CACHE, key=lambda k: _SOURCE_CACHE[k][0]), None)
        _SOURCE_CACHE[url] = (now, entries)


def _preview_streams_from(
    entries: list[dict[str, Any]], height: int
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Pick a <= height H.264 video stream plus the best AAC audio from cached renditions."""
    formats = [f for f in (entries[0].get("formats") or []) if f.get("url")]
    videos = [
        f for f in formats
        if (f.get("vcodec") or "none") != "none" and (f.get("height") or 0) <= height
    ]
    h264 = [f for f in videos if (f.get("vcodec") or "").lower().startswith(("avc", "h264"))]
    pool = h264 or videos or [f for f in formats if (f.get("vcodec") or "none") != "none"]
    video = max(pool, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0)) if pool else None
    return video, _best_audio_format(formats)


def _ffmpeg_input_args(fmt: dict[str, Any]) -> list[str]:
    """ffmpeg input flags carrying yt-dlp's UA/headers (googlevideo rejects bare requests)."""
    headers = fmt.get("http_headers") or {}
    user_agent = headers.get("User-Agent") or "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
    args = ["-user_agent", user_agent]
    if extra:
        args += ["-headers", extra]
    return args


def create_preview(url: str, max_height: int = 720, seconds: int = 12) -> Path:
    """Cut a short H.264/AAC clip so browsers can preview videos.

    YouTube has no muxed progressive stream left: video and audio ship as separate
    renditions, and its HLS manifests cannot be played by <video> outside Safari.
    Merging the first N seconds with ffmpeg gives one small MP4 that plays everywhere.
    """
    url = url.strip()
    height = max(144, min(int(max_height or 720), 1080))
    secs = max(3, min(int(seconds or 12), 30))
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    key = hashlib.sha1(f"{url}|{height}|{secs}".encode()).hexdigest()[:16]
    dest = PREVIEW_DIR / f"preview_{key}.mp4"
    now = time.time()
    if dest.exists() and dest.stat().st_size > 1024 and now - dest.stat().st_mtime < PREVIEW_TTL:
        return dest

    selector = (
        f"bv*[height<={height}][vcodec^=avc1]+ba[acodec^=mp4a]/"
        f"bv*[height<={height}][vcodec^=avc1]+ba/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}]/b"
    )
    with _CACHE_LOCK:
        cached = _SOURCE_CACHE.get(url)
    video: Optional[dict[str, Any]] = None
    audio: Optional[dict[str, Any]] = None
    if cached and time.time() - cached[0] < _SOURCE_TTL:
        video, audio = _preview_streams_from(cached[1], height)

    if not video:
        info = _extract(_opts(skip_download=True, format=selector), url, download=False)
        streams = info.get("requested_formats") or [info]
        video = next((f for f in streams if (f.get("vcodec") or "none") != "none" and f.get("url")), None)
        audio = next((f for f in streams if (f.get("acodec") or "none") != "none" and f.get("url")), None)
    if not video:
        raise MediaError("This video has no playable stream to preview")

    tmp = dest.with_name(f"{dest.stem}.{uuid.uuid4().hex[:6]}.part.mp4")
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y"]
    cmd += _ffmpeg_input_args(video) + ["-i", video["url"]]
    if audio:
        cmd += _ffmpeg_input_args(audio) + ["-i", audio["url"]]
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-map", "0:v:0"]
    cmd += ["-t", str(secs), "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)]

    try:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=45)
        except subprocess.TimeoutExpired as e:
            raise MediaError("The preview clip took too long to build") from e
        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024:
            detail = (proc.stderr or b"").decode("utf-8", errors="ignore").strip().splitlines()
            raise MediaError(f"Could not build a preview clip: {detail[-1] if detail else 'ffmpeg failed'}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)

    for old in PREVIEW_DIR.glob("preview_*.mp4"):
        if now - old.stat().st_mtime >= PREVIEW_TTL:
            old.unlink(missing_ok=True)
    return dest


def cleanup_stale_files(max_age_seconds: int = 3600) -> None:
    """Remove orphaned job_* artifacts and expired preview clips from DOWNLOAD_DIR."""
    now = time.time()
    for p in DOWNLOAD_DIR.glob("job_*"):
        try:
            if p.is_file() and now - p.stat().st_mtime >= max_age_seconds:
                p.unlink(missing_ok=True)
        except OSError:
            pass
    if PREVIEW_DIR.is_dir():
        for p in PREVIEW_DIR.glob("preview_*"):
            try:
                if p.is_file() and (".part." in p.name or now - p.stat().st_mtime >= PREVIEW_TTL):
                    p.unlink(missing_ok=True)
            except OSError:
                pass


def public_name(path: Path | str) -> str:
    """Filename without the internal job prefix."""
    return JOB_RE.sub("", Path(path).name)
