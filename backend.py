from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from yt_dlp import YoutubeDL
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


@contextmanager
def extraction_slot():
    acquired = JOB_SLOTS.acquire(blocking=False)
    if not acquired:
        raise RuntimeError("InstaSave is busy processing other requests. Please try again shortly.")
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
            try:
                value["path"].unlink(missing_ok=True)
            except OSError:
                app.logger.warning("Could not remove expired preview file: %s", value["path"])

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
        return jsonify({
            "success": False,
            "message": "Please enter a valid public Instagram Reel, post, or story link."
        }), 400

    preview_path = None
    try:
        cleanup_expired_previews()
        cleanup_orphaned_files()
        preview_id = uuid.uuid4().hex
        output_template = str(DOWNLOAD_DIR / f"preview_{preview_id}.%(ext)s")

        with extraction_slot():
            with YoutubeDL(ydl_options(output_template)) as ydl:
                info = ydl.extract_info(media_url.strip(), download=True)
                preview_path = downloaded_file_path(ydl, info)

        preview_cache[preview_id] = {
            "path": preview_path,
            "created": time.time()
        }

        return jsonify({
            "success": True,
            "title": info.get("title") or "Instagram Reel",
            "owner": safe_owner_name(info),
            "thumbnail": info.get("thumbnail"),
            "preview_url": f"{FRONTEND_URL}/api/preview/{preview_id}",
            "duration": info.get("duration")
        })

    except RuntimeError as error:
        if preview_path and preview_path.exists():
            preview_path.unlink(missing_ok=True)
        return jsonify({"success": False, "message": str(error)}), 503
    except Exception as error:
        app.logger.exception("Instagram media preview preparation failed: %s", error)
        if preview_path and preview_path.exists():
            preview_path.unlink(missing_ok=True)
        error_text = str(error).lower()
        if "there is no video in this post" in error_text:
            message = "This Instagram post does not contain a video. InstaSave can process video Reels, video posts, and supported video stories only."
        else:
            message = "Unable to prepare this public Instagram media. It may be expired, unavailable, or require login."
        return jsonify({"success": False, "message": message}), 400


@app.get("/api/preview/<preview_id>")
@limiter.limit("30 per minute")
def preview_reel(preview_id):
    cleanup_expired_previews()
    item = preview_cache.get(preview_id)

    if not item or not item["path"].exists():
        return jsonify({
            "success": False,
            "message": "Preview expired. Please load the Instagram media again."
        }), 404

    content_type = mimetypes.guess_type(str(item["path"]))[0] or "video/mp4"
    response = send_file(
        item["path"],
        mimetype=content_type,
        as_attachment=False,
        conditional=True,
        etag=True
    )
    response.headers["Accept-Ranges"] = "bytes"
    return response


@app.post("/api/download")
@limiter.limit("3 per minute")
def download():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "")

    if not valid_instagram_media_url(media_url):
        return jsonify({
            "success": False,
            "message": "Please enter a valid HTTPS Instagram Reel link."
        }), 400

    filename = None
    try:
        media_format = str(data.get("format", "mp4")).lower()
        if media_format not in {"mp4", "mp3"}:
            return jsonify({"success": False, "message": "Choose MP4 or MP3 format."}), 400

        cleanup_orphaned_files()
        job_id = uuid.uuid4().hex
        output_template = str(DOWNLOAD_DIR / f"{job_id}.%(ext)s")

        with extraction_slot():
            with YoutubeDL(ydl_options(output_template, media_format)) as ydl:
                info = ydl.extract_info(media_url.strip(), download=True)
                filename = downloaded_file_path(ydl, info, media_format)

        media_label = "audio" if media_format == "mp3" else "video"
        download_name = f"{safe_owner_name(info)}_{media_label}_from_instasave_goutham{filename.suffix}"

        @after_this_request
        def cleanup(response):
            response.call_on_close(lambda: filename.unlink(missing_ok=True))
            return response

        return send_file(
            filename,
            as_attachment=True,
            download_name=download_name,
            mimetype=mimetypes.guess_type(str(filename))[0] or "application/octet-stream"
        )

    except RuntimeError as error:
        if filename and filename.exists():
            filename.unlink(missing_ok=True)
        return jsonify({"success": False, "message": str(error)}), 503
    except Exception as error:
        app.logger.exception("Instagram media download failed: %s", error)
        if filename and filename.exists():
            filename.unlink(missing_ok=True)
        error_text = str(error).lower()
        if "there is no video in this post" in error_text:
            message = "This Instagram post does not contain a video. InstaSave can download video Reels, video posts, and supported video stories only."
        else:
            message = "Unable to download this Instagram media. It may be expired, unavailable, or require login."
        return jsonify({"success": False, "message": message}), 500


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
