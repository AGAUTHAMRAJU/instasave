
from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from yt_dlp import YoutubeDL
from pathlib import Path
from urllib.parse import urlparse
import uuid
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

app = Flask(__name__)
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://"
)

FRONTEND_URL = "https://instasave.instasave-goutham.workers.dev"

CORS(app, resources={
    r"/api/*": {"origins": [FRONTEND_URL]}
})

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)


@app.get("/api/health")
def health():
    return jsonify({
        "success": True,
        "message": "InstaSave Python backend is running!"
    })


@app.post("/api/download")
@limiter.limit("5 per minute")
def download():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "")

    if not isinstance(media_url, str):
        return jsonify({
            "success": False,
            "message": "Please provide a valid Instagram Reel link."
        }), 400

    media_url = media_url.strip()
    parsed = urlparse(media_url)

    allowed_hosts = {"instagram.com", "www.instagram.com"}

    if (
        parsed.scheme != "https"
        or parsed.hostname not in allowed_hosts
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.path.startswith(("/reel/", "/reels/"))
    ):
        return jsonify({
            "success": False,
            "message": "Please enter a valid HTTPS Instagram Reel link."
        }), 400

    filename = None

    try:
        job_id = uuid.uuid4().hex
        output_template = str(DOWNLOAD_DIR / f"{job_id}.%(ext)s")

        options = {
            "outtmpl": output_template,
            "format": "best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "max_filesize": 100 * 1024 * 1024
        }

        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(media_url, download=True)
            filename = Path(ydl.prepare_filename(info))

        if not filename.exists():
            raise FileNotFoundError("Downloaded file not found.")

        @after_this_request
        def cleanup(response):
            response.call_on_close(
                lambda: filename.unlink(missing_ok=True)
            )
            return response

        return send_file(
            filename,
            as_attachment=True,
            download_name="instasave-media" + filename.suffix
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
        "message": "Too many download requests. Please wait a minute and try again."
    }), 429




if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
