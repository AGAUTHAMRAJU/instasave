from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
from yt_dlp import YoutubeDL
from pathlib import Path
import threading
import uuid

app = Flask(__name__)
CORS(app)

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

jobs = {}
lock = threading.Lock()


@app.get("/api/health")
def health():
    return jsonify({
        "success": True,
        "message": "InstaSave Python backend is running!"
    })


@app.post("/api/download")
def download():
    data = request.get_json(silent=True) or {}
    media_url = data.get("url", "").strip()

    if not media_url.startswith(("https://www.instagram.com/", "https://instagram.com/")):
        return jsonify({
            "success": False,
            "message": "Please provide a valid Instagram URL."
        }), 400

    job_id = uuid.uuid4().hex
    output_template = str(DOWNLOAD_DIR / f"{job_id}.%(ext)s")

    try:
        options = {
            "outtmpl": output_template,
            "format": "best",
            "noplaylist": True,
            "quiet": True
        }

        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(media_url, download=True)
            filename = Path(ydl.prepare_filename(info))

        if not filename.exists():
            return jsonify({
                "success": False,
                "message": "Downloaded file could not be found."
            }), 500

        return send_file(
            filename,
            as_attachment=True,
            download_name=filename.name
        )

    except Exception:
        return jsonify({
            "success": False,
            "message": "Unable to download this media. Please try another link."
        }), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
