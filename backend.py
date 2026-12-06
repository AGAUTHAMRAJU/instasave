from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from yt_dlp import YoutubeDL
from pathlib import Path
from urllib.parse import urlparse
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import imageio_ffmpeg
import logging
import mimetypes
import re
import time
import uuid

app = Flask(__name__)

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://"
)

FRONTEND_URL = "https://instasave.instasave-goutham.workers.dev"
CORS(
    app,
    resources={r"/api/*": {"origins": [FRONTEND_URL]}},
    expose_headers=["Content-Disposition", "Content-Range", "Accept-Ranges"]
)

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

# imageio-ffmpeg supplies an FFmpeg binary without requiring a system install.
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()

preview_cache = {}
PREVIEW_TTL_SECONDS = 15 * 60


def valid_reel_url(media_url):
    if not isinstance(media_url, str):
        return False

    parsed = urlparse(media_url.strip())
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"instagram.com", "www.instagram.com"}
        and parsed.port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and re.fullmatch(r"/(reel|reels)/[^/]+/?", parsed.path) is not None
    )


def ydl_options(output_template=None):
    options = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "max_filesize": 100 * 1024 * 1024,
        "ffmpeg_location": FFMPEG_PATH,
        # Prefer separate MP4 video + M4A audio, then a combined MP4.
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
    }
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


def downloaded_file_path(ydl, info):
    candidates = []

    for item in info.get("requested_downloads") or []:
        if item.get("filepath"):
            candidates.append(Path(item["filepath"]))

    if info.get("_filename"):
        candidates.append(Path(info["_filename"]))

    prepared = Path(ydl.prepare_filename(info))
    candidates.extend([prepared, prepared.with_suffix(".mp4")])

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate

    raise FileNotFoundError("The processed video file was not created.")


def cleanup_expired_previews():
    now = time.time()
    for key, value in list(preview_cache.items()):
        if now - value["created"] > PREVIEW_TTL_SECONDS:
            preview_cache.pop(key, None)
            try:
                value["path"].unlink(missing_ok=True)
            except OSError:
                app.logger.warning("Could not remove expired preview file: %s", value["path"])


@app.get("/api/health")
def health():
    return jsonify({
        "success": True,
        "message": "InstaSave Python backend is running!"
    })


@app.post("/api/inspect")
@limiter.limit("10 per minute")
def inspect_reel():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "")

    if not valid_reel_url(media_url):
        return jsonify({
            "success": False,
            "message": "Please enter a valid HTTPS Instagram Reel link."
        }), 400

    preview_path = None
    try:
        cleanup_expired_previews()

        preview_id = uuid.uuid4().hex
        output_template = str(DOWNLOAD_DIR / f"preview_{preview_id}.%(ext)s")

        with YoutubeDL(ydl_options(output_template)) as ydl:
            info = ydl.extract_info(media_url.strip(), download=True)
            preview_path = downloaded_file_path(ydl, info)

        if preview_path.suffix.lower() != ".mp4":
            app.logger.warning("Preview output is not MP4: %s", preview_path.suffix)

        preview_cache[preview_id] = {
            "path": preview_path,
            "created": time.time()
        }

        return jsonify({
            "success": True,
            "title": info.get("title") or "Instagram Reel",
            "owner": safe_owner_name(info),
            "thumbnail": info.get("thumbnail"),
            "preview_url": f"https://instasave-backend-8a6v.onrender.com/api/preview/{preview_id}",
            "duration": info.get("duration")
        })

    except Exception as error:
        app.logger.exception("Reel preview preparation failed: %s", error)
        if preview_path and preview_path.exists():
            preview_path.unlink(missing_ok=True)
        return jsonify({
            "success": False,
            "message": "Unable to prepare this Reel preview with audio. Please try another public Reel."
        }), 400


@app.get("/api/preview/<preview_id>")
@limiter.limit("30 per minute")
def preview_reel(preview_id):
    cleanup_expired_previews()
    item = preview_cache.get(preview_id)

    if not item or not item["path"].exists():
        return jsonify({
            "success": False,
            "message": "Preview expired. Please load the Reel again."
        }), 404

    content_type = mimetypes.guess_type(str(item["path"]))[0] or "video/mp4"
    response = send_file(
        item["path"],
        mimetype=content_type,
        as_attachment=False,
        conditional=True,
        etag=True
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Accept-Ranges"] = "bytes"
    return response


@app.post("/api/download")
@limiter.limit("5 per minute")
def download():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "")

    if not valid_reel_url(media_url):
        return jsonify({
            "success": False,
            "message": "Please enter a valid HTTPS Instagram Reel link."
        }), 400

    filename = None
    try:
        job_id = uuid.uuid4().hex
        output_template = str(DOWNLOAD_DIR / f"{job_id}.%(ext)s")

        with YoutubeDL(ydl_options(output_template)) as ydl:
            info = ydl.extract_info(media_url.strip(), download=True)
            filename = downloaded_file_path(ydl, info)

        download_name = f"{safe_owner_name(info)}_video_from_instasave_goutham{filename.suffix}"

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

    except Exception as error:
        app.logger.exception("Reel download failed: %s", error)
        if filename and filename.exists():
            filename.unlink(missing_ok=True)
        return jsonify({
            "success": False,
            "message": "Unable to download this Reel. Please try another public link."
        }), 500


@app.errorhandler(429)
def rate_limit_error(error):
    return jsonify({
        "success": False,
        "message": "Too many requests. Please wait a minute and try again."
    }), 429


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
