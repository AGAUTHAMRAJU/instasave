from flask import Flask, request, jsonify, send_file, after_this_request, Response, stream_with_context
from flask_cors import CORS
from yt_dlp import YoutubeDL
from pathlib import Path
from urllib.parse import urlparse
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import logging
import re
import requests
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

# Preview links are temporary and remain in memory on this Render instance.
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


def ydl_options():
    return {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "max_filesize": 100 * 1024 * 1024
    }


def choose_preview_format(info):
    """Choose a browser-friendly MP4 format and return its URL and headers."""
    formats = info.get("formats") or []

    # Prefer a single MP4 stream containing both video and audio.
    candidates = [
        item for item in formats
        if item.get("url")
        and item.get("ext") == "mp4"
        and item.get("vcodec") not in (None, "none")
        and item.get("acodec") not in (None, "none")
    ]

    # Some Instagram extraction results expose video-only formats.
    if not candidates:
        candidates = [
            item for item in formats
            if item.get("url")
            and item.get("vcodec") not in (None, "none")
            and item.get("ext") in ("mp4", "m4v")
        ]

    if candidates:
        selected = max(
            candidates,
            key=lambda item: (
                item.get("height") or 0,
                item.get("tbr") or 0
            )
        )
        return selected["url"], selected.get("http_headers") or info.get("http_headers") or {}

    # Fallback for extractors that provide a direct URL but no formats list.
    direct_url = info.get("url")
    if direct_url:
        return direct_url, info.get("http_headers") or {}

    raise ValueError("No playable video format was returned by Instagram.")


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

    try:
        with YoutubeDL(ydl_options()) as ydl:
            info = ydl.extract_info(media_url.strip(), download=False)

        media_stream_url, media_headers = choose_preview_format(info)

        preview_id = uuid.uuid4().hex
        now = time.time()
        preview_cache[preview_id] = {
            "url": media_stream_url,
            "headers": media_headers,
            "created": now
        }

        # Remove expired preview entries.
        for key, value in list(preview_cache.items()):
            if now - value["created"] > PREVIEW_TTL_SECONDS:
                preview_cache.pop(key, None)

        owner = info.get("uploader") or info.get("channel") or info.get("uploader_id") or "instagram_user"

        return jsonify({
            "success": True,
            "title": info.get("title") or "Instagram Reel",
            "owner": owner,
            "thumbnail": info.get("thumbnail"),
            "preview_url": f"https://instasave-backend-8a6v.onrender.com/api/preview/{preview_id}",
            "duration": info.get("duration")
        })

    except Exception as error:
        app.logger.exception("Reel inspection failed: %s", error)
        return jsonify({
            "success": False,
            "message": "Unable to load this Reel preview. It may be unavailable, or Instagram may not provide a playable format."
        }), 400


@app.get("/api/preview/<preview_id>")
@limiter.limit("30 per minute")
def preview_reel(preview_id):
    item = preview_cache.get(preview_id)
    if not item or time.time() - item["created"] > PREVIEW_TTL_SECONDS:
        preview_cache.pop(preview_id, None)
        return jsonify({
            "success": False,
            "message": "Preview expired. Please load the Reel again."
        }), 404

    headers = dict(item["headers"])
    range_header = request.headers.get("Range")
    if range_header:
        headers["Range"] = range_header

    try:
        upstream = requests.get(
            item["url"],
            headers=headers,
            stream=True,
            timeout=(15, 60),
            allow_redirects=True
        )

        if upstream.status_code not in (200, 206):
            app.logger.warning("Preview upstream returned HTTP %s", upstream.status_code)
            upstream.close()
            return jsonify({
                "success": False,
                "message": "Instagram's video server did not allow preview playback. Please try downloading instead."
            }), 502

        response_headers = {}
        for name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if name in upstream.headers:
                response_headers[name] = upstream.headers[name]

        response_headers.setdefault("Content-Type", "video/mp4")
        response_headers["Cache-Control"] = "no-store"

        def generate():
            try:
                for chunk in upstream.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                upstream.close()

        return Response(
            stream_with_context(generate()),
            status=upstream.status_code,
            headers=response_headers,
            direct_passthrough=True
        )

    except requests.RequestException as error:
        app.logger.exception("Preview streaming failed: %s", error)
        return jsonify({
            "success": False,
            "message": "Unable to stream this Reel preview right now."
        }), 502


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
        options = {
            **ydl_options(),
            "outtmpl": output_template,
            "format": "best"
        }

        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(media_url.strip(), download=True)
            filename = Path(ydl.prepare_filename(info))

        if not filename.exists():
            raise FileNotFoundError("Downloaded file not found.")

        owner = info.get("uploader") or info.get("channel") or info.get("uploader_id") or "instagram_user"
        safe_owner = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(owner)).strip("_")[:50]
        download_name = f"{safe_owner or 'instagram_user'}_video_from_instasave_goutham{filename.suffix}"

        @after_this_request
        def cleanup(response):
            response.call_on_close(lambda: filename.unlink(missing_ok=True))
            return response

        return send_file(
            filename,
            as_attachment=True,
            download_name=download_name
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
