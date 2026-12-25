import hashlib
import hmac
import json
import math
import os
import re
import csv
import io
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, g, jsonify, request, send_from_directory, url_for, render_template_string
from psycopg2.extras import RealDictCursor
from db import UPLOAD_DIR, connect, init_db

BASE_DIR = Path(__file__).resolve().parent

app = Flask(__name__)

def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db

@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()

def safe_filename(company_name, original_filename=""):
    name = re.sub(r"[^\w.-]+", "_", company_name.strip(), flags=re.UNICODE)
    name = name.strip("._") or "video"

    suffix = Path(original_filename).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".webm"

    if not name.lower().endswith(suffix):
        name += suffix

    return name


def make_video_url(filename):
    return request.host_url.rstrip("/") + url_for("serve_media", filename=filename)


WATCH_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ company_name }} — video</title>
  <style>
    body { margin: 0; padding: 24px; font-family: system-ui, -apple-system, sans-serif; background: #f5f5f5; color: #111; }
    main { max-width: 720px; margin: 0 auto; }
    h1 { font-size: 20px; margin: 0 0 16px; }
    video { display: block; width: 100%; max-width: 640px; height: auto; background: #000; }
    #endscreen { margin-top: 24px; padding: 24px; border: 1px solid #ddd; background: #fff; border-radius: 8px; text-align: center; }
    #endscreen a { font-size: 22px; font-weight: 600; }
  </style>
</head>
<body>
  <main>
    <h1>{{ company_name }}</h1>
    <video id="player" width="640" height="360" controls preload="metadata">
      <source src="{{ video_url }}" type="{{ mime_type }}">
      Your browser does not support HTML5 video.
    </video>

    <div id="endscreen" hidden>
      <a href="https://demo.magento.qaddress.com" target="_blank" rel="noopener">
        Try our Demo Shop
      </a>
    </div>
  </main>

  <script>
    (function () {
      var video = document.getElementById("player");
      var endscreen = document.getElementById("endscreen");
      var TOKEN = {{ token | tojson }};
      var watched = 0;
      var lastTs = null;

      function startClock() {
        if (lastTs === null) {
          lastTs = Date.now();
        }
      }

      function stopClock() {
        if (lastTs !== null) {
          watched += (Date.now() - lastTs) / 1000;
          lastTs = null;
        }
      }

      function report() {
        if (watched <= 0) return;
        var payload = JSON.stringify({
          token: TOKEN,
          seconds: Math.round(watched * 10) / 10
        });

        if (navigator.sendBeacon) {
          var blob = new Blob([payload], { type: "application/json" });
          if (navigator.sendBeacon("/watch_progress", blob)) {
            return;
          }
        }

        fetch("/watch_progress", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: payload,
          keepalive: true
        }).catch(function () {});
      }

      video.addEventListener("play", startClock);
      video.addEventListener("playing", startClock);
      video.addEventListener("pause", stopClock);
      video.addEventListener("seeking", stopClock);
      video.addEventListener("waiting", stopClock);
      video.addEventListener("seeked", function () {
        if (!video.paused && !video.ended) {
          startClock();
        }
      });
      video.addEventListener("ended", function () {
        stopClock();
        report();
        endscreen.hidden = false;
      });

      window.addEventListener("pagehide", function () {
        stopClock();
        report();
      });
      window.addEventListener("beforeunload", function () {
        stopClock();
        report();
      });
      document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "hidden") {
          stopClock();
          report();
        } else if (!video.paused && !video.ended) {
          startClock();
        }
      });
    })();
  </script>
</body>
</html>
"""

VIDEO_MIME_TYPES = {
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".ogg": "video/ogg",
    ".ogv": "video/ogg",
    ".mov": "video/quicktime",
}


def watch_secret():
    secret = (os.environ.get("VIDEO_LINK_SECRET") or "").strip()
    if not secret:
        raise RuntimeError("VIDEO_LINK_SECRET is not set")
    return secret


def make_watch_token(company_id):
    return hmac.new(
        watch_secret().encode("utf-8"),
        str(company_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def video_mime_type(video_url):
    suffix = Path(urlparse(video_url).path).suffix.lower()
    return VIDEO_MIME_TYPES.get(suffix, "video/webm")


@app.post("/upload")
def upload_video():
    if "file" not in request.files:
        return jsonify({"error": "поле 'file' обязательно"}), 400

    uploaded_file = request.files["file"]
    company_name = (request.form.get("company_name") or "").strip()

    if not company_name:
        return jsonify({"error": "поле 'company_name' обязательно"}), 400
    if not uploaded_file.filename:
        return jsonify({"error": "имя загружаемого файла пустое"}), 400

    filename = safe_filename(company_name, uploaded_file.filename)
    file_path = (UPLOAD_DIR / filename).resolve()

    if file_path.parent != UPLOAD_DIR.resolve():
        return jsonify({"error": "некорректное имя файла"}), 400

    sidecar_file = request.files.get("sidecar")
    sidecar_path = Path(str(file_path) + ".zoom.json")
    has_zoom = False
    raw_sidecar = None

    if sidecar_file and sidecar_file.filename:
        raw_sidecar = sidecar_file.read()

        try:
            payload = json.loads(raw_sidecar.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return jsonify({"error": "sidecar должен быть корректным JSON"}), 400

        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list):
            return jsonify({"error": "в sidecar нет списка events"}), 400

        has_zoom = bool(events)

    uploaded_file.save(str(file_path))

    if raw_sidecar is not None:
        sidecar_path.write_bytes(raw_sidecar)
    else:
        sidecar_path.unlink(missing_ok=True)

    processed_path = file_path.with_name(file_path.stem + ".zoomed.webm")
    processed_path.unlink(missing_ok=True)

    status = "uploaded" if has_zoom else "skipped"
    video_url = make_video_url(filename)
    processed_url = None if has_zoom else video_url

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO videos (
                company_name, file_path, video_url,
                processed_file_path, processed_video_url,
                processing_status, processing_error, processed_at
            )
            VALUES (%s, %s, %s, NULL, %s, %s, NULL, NULL)
            ON CONFLICT (company_name) DO UPDATE SET
                file_path = EXCLUDED.file_path,
                video_url = EXCLUDED.video_url,
                processed_file_path = NULL,
                processed_video_url = EXCLUDED.processed_video_url,
                processing_status = EXCLUDED.processing_status,
                processing_error = NULL,
                processed_at = NULL,
                updated_at = NOW()
            RETURNING id
            """,
            (company_name, str(file_path), video_url, processed_url, status),
        )
        video_id = cur.fetchone()[0]

    db.commit()

    return jsonify({
        "id": video_id,
        "company_name": company_name,
        "video_url": video_url,
        "processed_video_url": processed_url,
        "processing_status": status,
    }), 200


@app.get("/get_video_url")
def get_video_url():
    company_name = (request.args.get("company_name") or "").strip()
    if not company_name:
        return jsonify({"error": "параметр 'company_name' обязателен"}), 400

    with get_db().cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT id, company_name, video_url, processed_video_url,
                   processing_status, processing_error
            FROM videos
            WHERE company_name = %s
            """,
            (company_name,),
        )
        row = cur.fetchone()

    if row is None:
        return jsonify({"error": "видео не найдено", "company_name": company_name}), 404

    return jsonify(dict(row)), 200

@app.get("/media/<path:filename>")
def serve_media(filename):
    return send_from_directory(str(UPLOAD_DIR), filename, conditional=True)


@app.get("/videos")
def list_videos():
    with get_db().cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""
            SELECT id, company_name, file_path, video_url,
                   processed_file_path, processed_video_url,
                   processing_status, processing_error,
                   created_at::text AS created_at,
                   updated_at::text AS updated_at,
                   processed_at::text AS processed_at
            FROM videos
            ORDER BY id
        """)
        rows = cur.fetchall()

    return jsonify([dict(row) for row in rows])

@app.post("/videos/<int:video_id>/process")
def process_video(video_id):
    db = get_db()

    with db.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            "SELECT id, processing_status FROM videos WHERE id = %s FOR UPDATE",
            (video_id,),
        )
        row = cur.fetchone()

        if row is None:
            return jsonify({"error": "видео не найдено"}), 404

        status = row["processing_status"]

        if status == "skipped":
            return jsonify({"error": "у видео нет событий зума"}), 409

        if status in ("pending", "processing"):
            return jsonify({"error": "видео уже в очереди", "processing_status": status}), 409

        cur.execute(
            """
            UPDATE videos
            SET processing_status = 'pending',
                processing_error = NULL,
                updated_at = NOW()
            WHERE id = %s
            """,
            (video_id,),
        )

    db.commit()
    return jsonify({"id": video_id, "processing_status": "pending"}), 202

@app.get("/upload_companies")
def upload_companies_form():
    return render_template_string("""
        <!doctype html>
        <html>
        <body>
            <form method="post"
                  action="/upload_companies"
                  enctype="multipart/form-data">
                <input type="file" name="file" accept=".csv" required>
                <button type="submit">Upload</button>
            </form>
            <p><a href="/companies">Open /companies</a></p>
        </body>
        </html>
    """)

@app.post("/upload_companies")
def upload_companies():
    uploaded = request.files.get("file")

    if not uploaded or not uploaded.filename:
        return jsonify({"error": "CSV файл обязателен"}), 400

    try:
        content = uploaded.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify({"error": "CSV должен быть в UTF-8"}), 400

    reader = csv.DictReader(
        io.StringIO(content),
        delimiter=";",
        quotechar='"',
    )
    headers = reader.fieldnames or []

    if "Company Name" not in headers or "Web" not in headers:
        return jsonify({
            "error": "нужны колонки Company Name и Web"
        }), 400

    imported = 0
    updated = 0
    total_rows = 0

    db = get_db()

    with db.cursor() as cur:
        for row in reader:
            total_rows += 1
            company_name = (row.get("Company Name") or "").strip()

            if not company_name:
                continue

            def value(key):
                return (row.get(key) or "").strip() or None

            cur.execute(
                """
                INSERT INTO companies (
                    company_name, language, country, postcode, city,
                    street, house_no, web
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (company_name) DO UPDATE SET
                    language = EXCLUDED.language,
                    country = EXCLUDED.country,
                    postcode = EXCLUDED.postcode,
                    city = EXCLUDED.city,
                    street = EXCLUDED.street,
                    house_no = EXCLUDED.house_no,
                    web = EXCLUDED.web,
                    updated_at = NOW()
                RETURNING (xmax = 0) AS inserted
                """,
                (
                    company_name,
                    value("Language"),
                    value("Country"),
                    value("Postcode"),
                    value("City"),
                    value("Street"),
                    value("HouseNo"),
                    value("Web"),
                ),
            )

            if cur.fetchone()[0]:
                imported += 1
            else:
                updated += 1

    db.commit()

    return jsonify({
        "imported": imported,
        "updated": updated,
        "total_rows": total_rows,
    })

COMPANY_COLUMNS = """
    id, company_name, language, country, postcode, city,
    street, house_no, web, status, impressum_url, legal_name,
    postal_address, handelsregister, vat_number, phone, email,
    responsible_person, raw_json,
    link_token, video_opened,
    created_at::text AS created_at,
    updated_at::text AS updated_at
"""


@app.get("/companies")
def list_companies():
    status_arg = request.args.get("status")
    params = []
    where = ""

    if status_arg is not None:
        try:
            status = int(status_arg)
        except ValueError:
            return jsonify({"error": "status должен быть числом"}), 400

        where = " WHERE status = %s"
        params.append(status)

    with get_db().cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            f"SELECT {COMPANY_COLUMNS} FROM companies{where} ORDER BY id",
            params,
        )
        rows = cur.fetchall()

    return jsonify([dict(row) for row in rows])

@app.get("/companies/<path:company_name>")
def get_company(company_name):
    with get_db().cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            f"SELECT {COMPANY_COLUMNS} FROM companies WHERE company_name = %s",
            (company_name,),
        )
        row = cur.fetchone()

    if row is None:
        return jsonify({
            "error": "компания не найдена",
            "company_name": company_name,
        }), 404

    return jsonify(dict(row))

@app.get("/watch")
def watch_video():
    token = (request.args.get("id") or "").strip()
    if not token:
        return "Missing id parameter", 400

    with get_db().cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT c.company_name, v.video_url
            FROM companies c
            JOIN videos v ON v.company_name = c.company_name
            WHERE c.link_token = %s
            """,
            (token,),
        )
        row = cur.fetchone()

    if row is None:
        return "Link invalid or unknown", 404

    return render_template_string(
        WATCH_PAGE,
        company_name=row["company_name"],
        video_url=row["video_url"],
        mime_type=video_mime_type(row["video_url"]),
        token=token,
    )


@app.post("/watch_progress")
def watch_progress():
    payload = request.get_json(silent=True)
    if payload is None:
        raw = request.get_data(as_text=True)
        try:
            payload = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            payload = None

    if not isinstance(payload, dict):
        return jsonify({"error": "invalid JSON body"}), 400

    token = payload.get("token")
    seconds = payload.get("seconds")

    if not isinstance(token, str) or not token.strip():
        return jsonify({"error": "token is required"}), 400

    if isinstance(seconds, bool) or seconds is None:
        return jsonify({"error": "seconds must be a non-negative number"}), 400

    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return jsonify({"error": "seconds must be a non-negative number"}), 400

    if not math.isfinite(seconds) or seconds < 0:
        return jsonify({"error": "seconds must be a non-negative number"}), 400

    seconds = min(seconds, 86400.0)
    token = token.strip()
    db = get_db()

    with db.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT id FROM companies WHERE link_token = %s", (token,))
        if cur.fetchone() is None:
            return jsonify({"error": "link invalid or unknown"}), 404

        stored_seconds = min(86400, int(math.ceil(seconds)))

        if stored_seconds <= 5:
            return jsonify({"ok": True, "stored": False}), 200

        cur.execute(
            """
            UPDATE companies
            SET video_opened = GREATEST(video_opened, %s),
                updated_at = NOW()
            WHERE link_token = %s
            RETURNING video_opened
            """,
            (stored_seconds, token),
        )
        updated = cur.fetchone()

    db.commit()
    return jsonify({"ok": True, "stored": True, "video_opened": updated["video_opened"] if updated else None}), 200


def main():
    init_db()
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", "8000"))
    app.run(host=host, port=port)


if __name__ == "__main__":
    main()
