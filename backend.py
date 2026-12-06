from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from yt_dlp import YoutubeDL
import instaloader
from pathlib import Path
from urllib.parse import urlparse
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from contextlib import contextmanager
import imageio_ffmpeg
import logging
import os
import hmac
import mimetypes
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024  # API accepts only a tiny JSON URL payload.

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://"
)

FRONTEND_URL = "https://gminsta.instasave-goutham.workers.dev"
GATEWAY_SECRET = os.environ.get("GATEWAY_SECRET", "")
CORS(
    app,
    resources={r"/api/*": {"origins": [FRONTEND_URL]}},
    expose_headers=["Content-Disposition", "Content-Range", "Accept-Ranges"]
)

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

# FFmpeg is bundled by imageio-ffmpeg; no system binary is required.
FFMPEG_PATH = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

preview_cache = {}
PREVIEW_TTL_SECONDS = 15 * 60

# Limit expensive yt-dlp/FFmpeg jobs so a burst cannot exhaust the free instance.
JOB_SLOTS = threading.BoundedSemaphore(value=2)

# Instagram may throttle anonymous automated requests. Escalate the pause
# after consecutive 429s instead of retrying at the same short interval.
INSTAGRAM_COOLDOWN_STEPS = (180, 360, 720, 1440, 3600)
_instagram_cooldown_until = 0.0
_instagram_429_streak = 0
_instagram_cooldown_lock = threading.Lock()


class InstagramRateLimitError(RuntimeError):
    pass


class ServiceBusyError(RuntimeError):
    """Raised when all extraction slots are occupied."""

    pass


def instagram_cooldown_remaining():
    with _instagram_cooldown_lock:
        return max(0, int(_instagram_cooldown_until - time.monotonic()))


def activate_instagram_cooldown():
    global _instagram_cooldown_until, _instagram_429_streak
    with _instagram_cooldown_lock:
        seconds = INSTAGRAM_COOLDOWN_STEPS[min(_instagram_429_streak, len(INSTAGRAM_COOLDOWN_STEPS) - 1)]
        _instagram_429_streak += 1
        _instagram_cooldown_until = time.monotonic() + seconds
        return seconds


def reset_instagram_cooldown():
    global _instagram_cooldown_until, _instagram_429_streak
    with _instagram_cooldown_lock:
        _instagram_cooldown_until = 0.0
        _instagram_429_streak = 0


def is_instagram_rate_limit_error(error):
    return bool(re.search(r"(?:HTTP Error|HTTP)\s*429|Too Many Requests", str(error), re.IGNORECASE))


@contextmanager
def extraction_slot():
    acquired = JOB_SLOTS.acquire(blocking=False)
    if not acquired:
        raise ServiceBusyError("InstaSave is busy processing other requests. Please try again shortly.")
    try:
        yield
    finally:
        JOB_SLOTS.release()


def valid_instagram_media_url(media_url):
    if not isinstance(media_url, str) or len(media_url) > 2048:
        return False

    try:
        parsed = urlparse(media_url.strip())
        return (
            parsed.scheme == "https"
            and parsed.hostname in {"instagram.com", "www.instagram.com"}
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and re.fullmatch(r"/(?:reel|reels|p)/[^/]+/?|/stories/[^/]+/[^/]+/?", parsed.path) is not None
        )
    except ValueError:
        return False


def ydl_options(output_template=None, media_format="mp4"):
    options = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        # Instagram can omit separate Reel audio streams on IPv6 routes.
        # Prefer IPv4 for consistent media manifest/CDN responses.
        "source_address": "0.0.0.0",
        "max_filesize": 100 * 1024 * 1024,
        "ffmpeg_location": FFMPEG_PATH,
    }
    if media_format == "mp3":
        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        options.update({
            "format": "bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
        })
    if output_template:
        options["outtmpl"] = output_template
    return options



def list_media_files(target_dir):
    allowed = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov", ".m4v", ".webm"}
    return sorted(
        (
            path for path in target_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in allowed
            and not path.name.endswith(".part")
        ),
        key=lambda path: str(path.relative_to(target_dir)).lower()
    )


def extract_with_ytdlp(media_url, target_dir):
    target_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(target_dir / "%(autonumber)02d.%(ext)s")
    options = ydl_options(output_template, "mp4")
    options.update({
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 1,
        "extractor_retries": 1,
        "fragment_retries": 1,
        "ignoreerrors": False,
    })
    with YoutubeDL(options) as ydl:
        ydl.extract_info(media_url, download=True)
    files = list_media_files(target_dir)
    if not files:
        raise RuntimeError("yt-dlp did not return a downloadable media file.")
    return files


def extract_with_gallery_dl(media_url, target_dir):
    target_dir.mkdir(parents=True, exist_ok=True)
    command = [
        shutil.which("gallery-dl") or "gallery-dl",
        "--no-input", "--quiet", "--retries", "1",
        "--http-timeout", "15",
        "--directory", str(target_dir),
        "--filename", "{num:>02}.{extension}", media_url
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=40)
    files = list_media_files(target_dir)
    if result.returncode != 0 or not files:
        detail = (result.stderr or result.stdout or "gallery-dl returned no media").strip()
        raise RuntimeError(detail[-800:])
    return files


def extract_with_instaloader(media_url, target_dir):
    """Try Instaloader for public single posts and mixed-media carousels."""
    match = re.search(r"/(?:p|reel|reels)/([^/?#]+)", urlparse(media_url).path)
    if not match:
        raise RuntimeError("This Instagram URL is not a supported single post or Reel URL.")
    target_dir.mkdir(parents=True, exist_ok=True)
    loader = instaloader.Instaloader(
        dirname_pattern=str(target_dir),
        filename_pattern="{shortcode}_{mediaid}",
        download_pictures=True,
        download_videos=True,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        post_metadata_txt_pattern="",
        max_connection_attempts=1,
        request_timeout=15,
        quiet=True,
    )
    post = instaloader.Post.from_shortcode(loader.context, match.group(1))
    loader.download_post(post, target="")
    files = list_media_files(target_dir)
    if not files:
        raise RuntimeError("Instaloader did not return any media files.")
    return files


def extract_instagram_gallery(media_url, target_dir):
    """
    Use the video-focused extractor for Reels and gallery-dl for posts.
    Each engine has a strict timeout; a stalled Instagram request must not
    leave the browser waiting for 150 seconds. Stop immediately on HTTP 429:
    other extractors share the same outbound IP and are unlikely to succeed.
    """
    remaining = instagram_cooldown_remaining()
    if remaining:
        raise InstagramRateLimitError(
            f"Instagram temporarily rate-limited this server. Try again in about {remaining} seconds."
        )
    target_dir.mkdir(parents=True, exist_ok=True)
    path = urlparse(media_url).path.lower()
    is_reel = path.startswith(("/reel/", "/reels/"))

    # Photo posts and mixed carousels need image-aware extractors; yt-dlp
    # is retained only as a final video-capable fallback.
    attempts = (
        (extract_with_ytdlp, extract_with_gallery_dl, extract_with_instaloader)
        if is_reel
        else (extract_with_gallery_dl, extract_with_instaloader, extract_with_ytdlp)
    )
    errors = []
    for extractor in attempts:
        # Keep each fallback isolated so a partial/failed first attempt cannot
        # be mistaken for a complete preview or included in a ZIP.
        for child in target_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            elif child.is_file():
                child.unlink(missing_ok=True)
        try:
            files = extractor(media_url, target_dir)
            if files:
                reset_instagram_cooldown()
                return files
        except Exception as error:
            detail = str(error)
            errors.append(f"{extractor.__name__}: {detail[:350]}")
            app.logger.warning("Instagram extractor %s failed: %s", extractor.__name__, error)
            if is_instagram_rate_limit_error(detail):
                activate_instagram_cooldown()
                raise InstagramRateLimitError(
                    "Instagram returned HTTP 429. The server has paused further attempts to avoid repeated requests."
                ) from error

    raise RuntimeError("All Instagram extractors failed. " + " | ".join(errors))


def safe_owner_name(info):
    owner = (
        info.get("uploader")
        or info.get("channel")
        or info.get("uploader_id")
        or "instagram_user"
    )
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", str(owner)).strip("_")[:50] or "instagram_user"


def downloaded_file_path(ydl, info, media_format="mp4"):
    """
    Return the final post-processed file, never an individual video/audio stream.
    yt-dlp's requested_downloads may contain separate silent video and audio files.
    """
    extension = ".mp3" if media_format == "mp3" else ".mp4"
    candidates = []

    # yt-dlp sets filepath to the final file after merging/post-processing.
    if info.get("filepath"):
        candidates.append(Path(info["filepath"]))

    prepared = Path(ydl.prepare_filename(info))
    candidates.extend([prepared.with_suffix(extension), prepared])

    # Prefer only the requested final container; don't return a raw stream.
    for candidate in candidates:
        if candidate.suffix.lower() == extension and candidate.exists() and candidate.is_file():
            return candidate

    raise FileNotFoundError(f"The final {media_format.upper()} file was not created.")


def cleanup_expired_previews():
    now = time.time()
    for key, value in list(preview_cache.items()):
        if now - value["created"] > PREVIEW_TTL_SECONDS:
            preview_cache.pop(key, None)
            paths = value.get("paths", [])
            for path in paths:
                path.unlink(missing_ok=True)
            if paths:
                shutil.rmtree(paths[0].parent, ignore_errors=True)

def cleanup_orphaned_files():
    """Remove abandoned temporary media left behind by interrupted requests/restarts."""
    cutoff = time.time() - 60 * 60
    try:
        for path in DOWNLOAD_DIR.iterdir():
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                app.logger.warning("Could not clean temporary media file: %s", path.name)
    except OSError:
        app.logger.exception("Temporary media cleanup failed")


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.before_request
def require_gateway():
    # Browser CORS preflight requests do not carry the gateway header.
    # Flask-CORS validates the allowed origin and adds the preflight response headers.
    if request.method == "OPTIONS":
        return None

    # The Render service accepts API traffic only from the Cloudflare Worker gateway.
    # Set the same high-entropy GATEWAY_SECRET in Render and Cloudflare Worker secrets.
    if request.path.startswith("/api/"):
        if not GATEWAY_SECRET:
            return jsonify({"success": False, "message": "API gateway is not configured."}), 503
        supplied = request.headers.get("X-InstaSave-Gateway", "")
        if not hmac.compare_digest(supplied, GATEWAY_SECRET):
            return jsonify({"success": False, "message": "Direct API access is not allowed."}), 403


@app.get("/api/health")
@limiter.limit("30 per minute")
def health():
    return jsonify({
        "success": True,
        "message": "InstaSave Python backend is running!"
    })


@app.post("/api/inspect")
@limiter.limit("5 per minute")
def inspect_reel():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "")
    if not valid_instagram_media_url(media_url):
        return jsonify({"success": False, "message": "Please enter a valid public Instagram media link."}), 400
    preview_dir = None
    try:
        remaining = instagram_cooldown_remaining()
        if remaining:
            response = jsonify({"success": False, "message": f"Instagram is temporarily rate-limiting requests. Please wait about {remaining} seconds before trying again."})
            response.headers["Retry-After"] = str(remaining)
            return response, 429
        cleanup_expired_previews()
        cleanup_orphaned_files()
        preview_id = uuid.uuid4().hex
        preview_dir = DOWNLOAD_DIR / ("preview_" + preview_id)
        with extraction_slot():
            files = extract_instagram_gallery(media_url.strip(), preview_dir)
        items = []
        for index, path in enumerate(files):
            kind = "video" if path.suffix.lower() in {".mp4", ".mov", ".m4v", ".webm"} else "photo"
            items.append({"kind": kind, "url": FRONTEND_URL + "/api/preview/" + preview_id + "/" + str(index), "name": path.name})
        preview_cache[preview_id] = {"paths": files, "created": time.time()}
        return jsonify({"success": True, "title": "Instagram media", "owner": "public Instagram", "items": items, "count": len(items), "has_video": any(item["kind"] == "video" for item in items)})
    except ServiceBusyError as error:
        response = jsonify({"success": False, "message": str(error)})
        response.headers["Retry-After"] = "10"
        return response, 503
    except InstagramRateLimitError as error:
        app.logger.warning("Instagram preview paused due to rate limiting: %s", error)
        if preview_dir and preview_dir.exists():
            shutil.rmtree(preview_dir, ignore_errors=True)
        remaining = max(instagram_cooldown_remaining(), 1)
        response = jsonify({"success": False, "message": f"Instagram is temporarily limiting requests from the server. Please wait about {remaining} seconds and try again."})
        response.headers["Retry-After"] = str(remaining)
        return response, 429
    except Exception as error:
        app.logger.exception("Instagram media preview preparation failed: %s", error)
        if preview_dir and preview_dir.exists():
            shutil.rmtree(preview_dir, ignore_errors=True)
        return jsonify({"success": False, "message": "Unable to access this public Instagram media. It may be expired, unavailable, or require login."}), 400


@app.get("/api/preview/<preview_id>/<int:index>")
@limiter.limit("60 per minute")
def preview_reel(preview_id, index):
    cleanup_expired_previews()
    item = preview_cache.get(preview_id)
    if not item or index < 0 or index >= len(item.get("paths", [])):
        return jsonify({"success": False, "message": "Preview expired. Please load the Instagram media again."}), 404
    path = item["paths"][index]
    if not path.exists():
        return jsonify({"success": False, "message": "Preview expired. Please load the Instagram media again."}), 404
    return send_file(path, mimetype=mimetypes.guess_type(str(path))[0] or "application/octet-stream", as_attachment=False, conditional=True, etag=True)


@app.post("/api/download")
@limiter.limit("3 per minute")
def download():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "")
    if not valid_instagram_media_url(media_url):
        return jsonify({"success": False, "message": "Please enter a valid public Instagram media link."}), 400
    media_format = str(data.get("format", "original")).lower()
    if media_format not in {"original", "zip", "mp3"}:
        return jsonify({"success": False, "message": "Choose original media, ZIP, or MP3."}), 400
    work_dir = DOWNLOAD_DIR / uuid.uuid4().hex
    try:
        remaining = instagram_cooldown_remaining()
        if remaining:
            response = jsonify({"success": False, "message": f"Instagram is temporarily rate-limiting requests. Please wait about {remaining} seconds before trying again."})
            response.headers["Retry-After"] = str(remaining)
            return response, 429
        cleanup_orphaned_files()
        if media_format == "mp3":
            work_dir.mkdir(parents=True, exist_ok=True)
            output_template = str(work_dir / "%(title).80s.%(ext)s")
            with extraction_slot():
                with YoutubeDL(ydl_options(output_template, "mp3")) as ydl:
                    info = ydl.extract_info(media_url.strip(), download=True)
                    filename = downloaded_file_path(ydl, info, "mp3")
            download_name = "instagram_audio.mp3"
        else:
            with extraction_slot():
                files = extract_instagram_gallery(media_url.strip(), work_dir)
            if media_format == "zip" or len(files) > 1:
                archive = DOWNLOAD_DIR / (work_dir.name + ".zip")
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                    for path in files:
                        bundle.write(path, arcname=path.name)
                filename = archive
                download_name = "instagram_media.zip"
            else:
                filename = files[0]
                download_name = "instagram_media" + filename.suffix.lower()
        @after_this_request
        def cleanup(response):
            response.call_on_close(lambda: (shutil.rmtree(work_dir, ignore_errors=True), filename.unlink(missing_ok=True) if filename.suffix.lower() == ".zip" else None))
            return response
        return send_file(filename, as_attachment=True, download_name=download_name, mimetype=mimetypes.guess_type(str(filename))[0] or "application/octet-stream")
    except ServiceBusyError as error:
        shutil.rmtree(work_dir, ignore_errors=True)
        response = jsonify({"success": False, "message": str(error)})
        response.headers["Retry-After"] = "10"
        return response, 503
    except InstagramRateLimitError as error:
        app.logger.warning("Instagram download paused due to rate limiting: %s", error)
        shutil.rmtree(work_dir, ignore_errors=True)
        remaining = max(instagram_cooldown_remaining(), 1)
        response = jsonify({"success": False, "message": f"Instagram is temporarily limiting requests from the server. Please wait about {remaining} seconds and try again."})
        response.headers["Retry-After"] = str(remaining)
        return response, 429
    except Exception as error:
        if is_instagram_rate_limit_error(error):
            seconds = activate_instagram_cooldown()
            app.logger.warning("Instagram MP3 download rate-limited; cooldown increased to %s seconds", seconds)
            shutil.rmtree(work_dir, ignore_errors=True)
            response = jsonify({"success": False, "message": f"Instagram is temporarily limiting requests from the server. Please wait about {seconds} seconds and try again."})
            response.headers["Retry-After"] = str(seconds)
            return response, 429
        app.logger.exception("Instagram media download failed: %s", error)
        shutil.rmtree(work_dir, ignore_errors=True)
        return jsonify({"success": False, "message": "Unable to download this public Instagram media. It may be expired, unavailable, or require login."}), 500


@app.errorhandler(413)
def request_too_large(error):
    return jsonify({
        "success": False,
        "message": "Request is too large. Please send only an Instagram Reel link."
    }), 413


@app.errorhandler(429)
def rate_limit_error(error):
    return jsonify({
        "success": False,
        "message": "Too many requests. Please wait a minute and try again."
    }), 429


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
