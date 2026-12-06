from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from yt_dlp import YoutubeDL
from pathlib import Path
from urllib.parse import urlparse
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import re
import uuid

app = Flask(__name__)
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://"
)

FRONTEND_URL = "https://instasave.instasave-goutham.workers.dev"
CORS(app, resources={r"/api/*": {"origins": [FRONTEND_URL]}},
     expose_headers=["Content-Disposition"])

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)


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
        and re.match(r"^/(reel|reels)/[^/]+/?$", parsed.path) is not None
    )


def ydl_options():
    return {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "max_filesize": 100 * 1024 * 1024
    }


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
    media_url = data.get("url", "").strip()

    if not valid_reel_url(media_url):
        return jsonify({
            "success": False,
            "message": "Please enter a valid HTTPS Instagram Reel link."
        }), 400

    try:
        with YoutubeDL(ydl_options()) as ydl:
            info = ydl.extract_info(media_url, download=False)

        return jsonify({
            "success": True,
            "title": info.get("title") or "Instagram Reel",
            "owner": info.get("uploader") or info.get("channel") or "instagram_user",
            "thumbnail": info.get("thumbnail"),
            "preview_url": info.get("url"),
            "duration": info.get("duration")
        })
    except Exception:
        return jsonify({
            "success": False,
            "message": "Unable to load this Reel. It may be private or unavailable."
        }), 400


@app.post("/api/download")
@limiter.limit("5 per minute")
def download():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "").strip()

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
            info = ydl.extract_info(media_url, download=True)
            filename = Path(ydl.prepare_filename(info))

        if not filename.exists():
            raise FileNotFoundError("Downloaded file not found.")

        owner = info.get("uploader") or info.get("channel") or "instagram_user"
        safe_owner = re.sub(r"[^a-zA-Z0-9_-]+", "_", owner).strip("_")[:50]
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

    except Exception:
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
