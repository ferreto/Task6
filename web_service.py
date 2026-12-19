import csv
import io
import math
import mimetypes
import os
import time
import psycopg2
import psycopg2.extras
from pathlib import Path
from urllib.parse import quote, urlparse
from flask import Flask, Response, request, jsonify, g, send_from_directory, render_template_string

app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
SCHEMA_PATH = BASE_DIR / "schema.sql"

# Создаем папку uploads при старте, если ее нет
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Забираем настройки БД из переменных окружения (Docker передаст их)
DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = os.environ.get("DB_PORT", "5432")
DB_NAME = os.environ.get("DB_NAME", "videos")
DB_USER = os.environ.get("DB_USER", "video_user")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "video_pass")

COMPANY_FIELD_MAP = {
    "company name": "company_name",
    "language": "language",
    "country": "country",
    "postcode": "postcode",
    "city": "city",
    "street": "street",
    "houseno": "house_no",
    "web": "web",
}

COMPANY_COLUMNS = (
    "company_name",
    "language",
    "country",
    "postcode",
    "city",
    "street",
    "house_no",
    "web",
)

# Columns exposed by the read-only company endpoints. link_token is
# deliberately omitted: it is the opaque shareable-link secret and must only
# be used by /watch and make_video_links.py.
COMPANY_READ_COLUMNS = (
    "id",
    "company_name",
    "language",
    "country",
    "postcode",
    "city",
    "street",
    "house_no",
    "web",
    "status",
    "impressum_url",
    "legal_name",
    "postal_address",
    "handelsregister",
    "vat_number",
    "phone",
    "email",
    "responsible_person",
    "created_at",
    "updated_at",
    "video_opened",
)
COMPANY_READ_SQL = ", ".join(COMPANY_READ_COLUMNS)

UPLOAD_FORM = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Upload companies CSV</title>
</head>
<body>
  <h1>Upload companies CSV</h1>
  <form method="post" action="/upload_companies" enctype="multipart/form-data">
    <input type="file" name="file" accept=".csv,text/csv" required>
    <button type="submit">Upload</button>
  </form>
  <p>CSV format: <code>URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web</code></p>
  <p><a href="/companies">View companies</a></p>
</body>
</html>
"""

VIDEO_MIME_TYPES = {
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".ogg": "video/ogg",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

WATCH_MIN_SECONDS = 5.0
WATCH_MAX_SECONDS = 24 * 60 * 60

PLAYER_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <link rel="icon" href="data:,">
  <title>{{ company_name }} — video</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 2rem; }
    video { max-width: 100%; height: auto; background: #000; }
    #endscreen { margin-top: 1rem; font-size: 1.25rem; }
  </style>
</head>
<body>
  <h1>{{ company_name }}</h1>
  <video id="player" width="640" height="360" controls preload="metadata">
    <source src="{{ video_url }}" type="{{ mime_type }}">
    Your browser does not support HTML5 video.
  </video>

  <div id="endscreen" hidden>
    <a href="https://demo.magento.qaddress.com" target="_blank" rel="noopener noreferrer">Try our Demo Shop</a>
  </div>

  <script>
    (function () {
      var TOKEN = {{ token | tojson }};
      var watched = 0;
      var lastTs = null;
      var reportedSeconds = 0;
      var video = document.getElementById('player');
      var endscreen = document.getElementById('endscreen');

      function start() {
        if (lastTs === null) {
          lastTs = Date.now();
        }
      }

      function stop() {
        if (lastTs !== null) {
          watched += (Date.now() - lastTs) / 1000;
          lastTs = null;
        }
      }

      video.addEventListener('play', start);
      video.addEventListener('playing', start);
      ['pause', 'seeking', 'waiting', 'ended', 'error', 'emptied'].forEach(function (name) {
        video.addEventListener(name, stop);
      });

      function report() {
        stop();
        var seconds = Math.round(watched * 10) / 10;
        if (seconds <= 0 || seconds <= reportedSeconds) {
          return;
        }
        reportedSeconds = seconds;
        var payload = JSON.stringify({ token: TOKEN, seconds: seconds });
        var blob = new Blob([payload], { type: 'application/json' });
        if (navigator.sendBeacon && navigator.sendBeacon('/watch_progress', blob)) {
          return;
        }
        try {
          fetch('/watch_progress', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: payload,
            keepalive: true
          });
        } catch (err) {}
      }

      video.addEventListener('ended', function () {
        report();
        endscreen.hidden = false;
      });

      document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'hidden') {
          report();
        } else if (!video.paused && !video.seeking && !video.ended && video.readyState >= 3) {
          start();
        }
      });

      window.addEventListener('pagehide', report);
    })();
  </script>
</body>
</html>
"""


def _mime_type_for(video_url):
    """Return the MIME type that matches the video file extension."""
    path = urlparse(video_url or "").path
    extension = os.path.splitext(path)[1].lower()
    if extension in VIDEO_MIME_TYPES:
        return VIDEO_MIME_TYPES[extension]
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def get_db():
    """Открывает соединение с PostgreSQL для текущего контекста запроса."""
    db = getattr(g, '_database', None)
    if db is None:
        # psycopg2 не является потокобезопасным, поэтому открываем
        # новое соединение на каждый запрос (через flask.g)
        db = g._database = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            dbname=DB_NAME,
            user=DB_USER,
            password=DB_PASSWORD
        )
        # Используем DictCursor, чтобы обращаться к колонкам по имени (row['name'])
        db.cursor_factory = psycopg2.extras.DictCursor
    return db


@app.teardown_appcontext
def close_db(exception):
    """Закрывает соединение с БД после завершения запроса."""
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()


def init_db():
    """Применяет idempotent schema.sql. Ждет, пока база данных полностью загрузится."""
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    retries = 10
    for attempt in range(retries):
        try:
            # Открываем соединение напрямую, без контекста Flask (так как это запуск)
            with psycopg2.connect(
                host=DB_HOST,
                port=DB_PORT,
                dbname=DB_NAME,
                user=DB_USER,
                password=DB_PASSWORD
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute(schema)
                conn.commit()
            print("[web_service] Database initialized successfully.")
            return
        except psycopg2.OperationalError as e:
            print(f"[web_service] Database not ready (attempt {attempt + 1}/{retries}). Waiting 2 seconds...")
            time.sleep(2)

    print("[web_service] ERROR: Could not connect to the database.")
    raise RuntimeError("Database initialization failed")


def _sanitize_filename(name):
    """Очищает имя файла от недопустимых символов."""
    return "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip() or "video"


def _unique_upload_filename(cur, company_name, safe_name, ext):
    """Return a file name that no other company's video already uses."""
    candidate = f"{safe_name}{ext}"
    for suffix in range(1, 1000):
        cur.execute(
            "SELECT company_name FROM videos WHERE file_path = %s",
            (str(UPLOAD_DIR / candidate),),
        )
        row = cur.fetchone()
        owner = row["company_name"] if row is not None else None
        if not isinstance(owner, str) or owner == company_name:
            return candidate
        candidate = f"{safe_name}_{suffix}{ext}"
    raise RuntimeError("Could not allocate a unique upload file name")


def _parse_companies_csv(raw_bytes):
    """Разбирает semicolon-separated CSV с UTF-8 BOM и пробелами в заголовках."""
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.DictReader(
        io.StringIO(text),
        delimiter=";",
        quotechar='"',
        skipinitialspace=True,
    )

    # Without this check a file with the wrong delimiter or without the
    # required columns parses "successfully" and every row is skipped.
    fieldnames = reader.fieldnames
    if not fieldnames:
        raise csv.Error("file is empty")

    def header_error(column):
        header = ";".join(name or "" for name in fieldnames)
        if len(header) > 100:
            header = header[:100] + "..."
        return csv.Error(
            f"header must contain a '{column}' column and use ';' as the "
            f"delimiter, got: {header!r}"
        )

    known = {COMPANY_FIELD_MAP.get((name or "").strip().lower()) for name in fieldnames}
    if "company_name" not in known:
        raise header_error("Company Name")
    if "web" not in known:
        raise header_error("Web")

    rows = []
    for raw in reader:
        row = {}
        for key, value in raw.items():
            if key is None:
                continue
            canonical = COMPANY_FIELD_MAP.get(key.strip().lower())
            if canonical is None:
                continue
            cleaned = (value or "").strip()
            row[canonical] = cleaned or None
        rows.append(row)
    return rows


def _upsert_company(cur, row):
    """Upsert по company_name, обновляя только колонки из CSV-заголовка."""
    cur.execute(
        "SELECT 1 FROM companies WHERE company_name = %s",
        (row["company_name"],),
    )
    existed = cur.fetchone() is not None

    provided = [column for column in COMPANY_COLUMNS if column in row and column != "company_name"]
    columns = ["company_name"] + provided
    placeholders = ", ".join(["%s"] * len(columns))
    query = f"""
        INSERT INTO companies ({", ".join(columns)})
        VALUES ({placeholders})
    """
    if provided:
        assignments = ",\n            ".join(f"{column} = EXCLUDED.{column}" for column in provided)
        query += f"""
        ON CONFLICT (company_name) DO UPDATE SET
            {assignments}
        """
    else:
        query += """
        ON CONFLICT (company_name) DO NOTHING
        """

    values = [row["company_name"]] + [row[column] for column in provided]
    cur.execute(query, tuple(values))
    return "updated" if existed else "imported"


@app.route('/upload', methods=['POST'])
def upload():
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400

    file = request.files['file']
    company_name = request.form.get('company_name', '').strip()

    if not file or file.filename == '':
        return jsonify({"error": "No selected file"}), 400
    if not company_name:
        return jsonify({"error": "No company_name provided"}), 400

    safe_name = _sanitize_filename(company_name)
    ext = os.path.splitext(file.filename)[1].lower() or ".webm"
    if ext not in VIDEO_MIME_TYPES:
        return jsonify({"error": "Unsupported video file type"}), 400

    db = get_db()
    try:
        with db.cursor() as cur:
            # Ensure the company has a row so /watch and make_video_links.py can
            # resolve companies.id -> company_name -> videos.video_url.
            cur.execute(
                """
                INSERT INTO companies (company_name)
                VALUES (%s)
                ON CONFLICT (company_name) DO NOTHING
                """,
                (company_name,),
            )
            filename = _unique_upload_filename(cur, company_name, safe_name, ext)
            filepath = UPLOAD_DIR / filename
            file.save(filepath)
            # Relative URL: the browser resolves /media/... against whatever
            # host actually serves the player page.
            # The file name keeps spaces and non-ASCII letters from the company
            # name, so it has to be percent-encoded to form a valid URL.
            video_url = f"/media/{quote(filename)}"
            # Синтаксис PostgreSQL: плейсхолдеры %s и EXCLUDED для Upsert
            cur.execute("""
                INSERT INTO videos (company_name, file_path, video_url)
                VALUES (%s, %s, %s)
                ON CONFLICT (company_name) DO UPDATE SET
                    file_path = EXCLUDED.file_path,
                    video_url = EXCLUDED.video_url,
                    updated_at = NOW()
            """, (company_name, str(filepath), video_url))
        db.commit()
    except Exception:
        db.rollback()
        app.logger.exception("Failed to store uploaded video for %r", company_name)
        return jsonify({"error": "Internal server error"}), 500

    return jsonify({
        "company_name": company_name,
        "video_url": video_url
    }), 200


@app.route('/get_video_url', methods=['GET'])
def get_video_url():
    company_name = request.args.get('company_name', '').strip()
    if not company_name:
        return jsonify({"error": "company_name is required"}), 400

    db = get_db()
    with db.cursor() as cur:
        # Синтаксис PostgreSQL: %s вместо ?
        cur.execute("SELECT video_url FROM videos WHERE company_name = %s", (company_name,))
        row = cur.fetchone()

    if row:
        return jsonify({
            "company_name": company_name,
            "video_url": row["video_url"]
        }), 200
    else:
        return jsonify({"error": "Not found"}), 404


@app.route('/media/<path:filename>', methods=['GET'])
def serve_media(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route('/videos', methods=['GET'])
def list_videos():
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT * FROM videos ORDER BY updated_at DESC")
        rows = cur.fetchall()
    return jsonify([dict(r) for r in rows]), 200


@app.route('/upload_companies', methods=['GET'])
def upload_companies_form():
    return render_template_string(UPLOAD_FORM), 200


@app.route('/upload_companies', methods=['POST'])
def upload_companies():
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400

    file = request.files['file']
    if not file or file.filename == '':
        return jsonify({"error": "No selected file"}), 400

    try:
        rows = _parse_companies_csv(file.read())
    except UnicodeDecodeError:
        return jsonify({"error": "File must be UTF-8 encoded"}), 400
    except csv.Error as e:
        return jsonify({"error": f"Invalid CSV: {e}"}), 400

    imported = 0
    updated = 0
    skipped = 0
    db = get_db()
    try:
        with db.cursor() as cur:
            for row in rows:
                if not row.get("company_name"):
                    skipped += 1
                    app.logger.warning("Skipping CSV row without Company Name")
                    continue
                result = _upsert_company(cur, row)
                if result == "imported":
                    imported += 1
                else:
                    updated += 1
        db.commit()
    except Exception:
        db.rollback()
        app.logger.exception("Failed to import companies CSV")
        return jsonify({"error": "Internal server error"}), 500

    return jsonify({
        "imported": imported,
        "updated": updated,
        "total_rows": len(rows),
    }), 200


@app.route('/companies', methods=['GET'])
def list_companies():
    status_raw = request.args.get('status')
    params = []
    query = f"SELECT {COMPANY_READ_SQL} FROM companies"
    if status_raw is not None and status_raw.strip() != "":
        try:
            status_value = int(status_raw)
        except ValueError:
            return jsonify({"error": "status must be an integer"}), 400
        query += " WHERE status = %s"
        params.append(status_value)
    query += " ORDER BY id"

    db = get_db()
    with db.cursor() as cur:
        cur.execute(query, tuple(params))
        rows = cur.fetchall()
    return jsonify([dict(r) for r in rows]), 200


@app.route('/companies/<path:company_name>', methods=['GET'])
def get_company(company_name):
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            f"SELECT {COMPANY_READ_SQL} FROM companies WHERE company_name = %s",
            (company_name,),
        )
        row = cur.fetchone()
    if row is None:
        return jsonify({"error": "Not found"}), 404
    return jsonify(dict(row)), 200


@app.route('/watch', methods=['GET'])
def watch():
    """Render the HTML5 player for the company referenced by an opaque token."""
    token = (request.args.get('id') or '').strip()
    if not token:
        return Response("Missing id parameter", status=400, mimetype="text/plain")

    db = get_db()
    with db.cursor() as cur:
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
        # Generic 404: do not reveal whether the token is wrong or the
        # company simply has no uploaded video.
        return Response("Link invalid or unknown", status=404, mimetype="text/plain")

    video_url = row["video_url"]
    return render_template_string(
        PLAYER_TEMPLATE,
        company_name=row["company_name"],
        video_url=video_url,
        mime_type=_mime_type_for(video_url),
        token=token,
    ), 200


@app.route('/watch_progress', methods=['POST'])
def watch_progress():
    """Store the longest observed view time reported by the player page."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON body required"}), 400

    token = data.get("token")
    seconds = data.get("seconds")
    if not isinstance(token, str) or not token.strip():
        return jsonify({"error": "token is required"}), 400
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return jsonify({"error": "seconds must be a number"}), 400

    if isinstance(seconds, int):
        # Compare as int first: float() raises OverflowError for huge JSON ints.
        if seconds < 0:
            return jsonify({"error": "seconds must be a finite non-negative number"}), 400
        if seconds > WATCH_MAX_SECONDS:
            seconds = float(WATCH_MAX_SECONDS)
        else:
            seconds = float(seconds)
    else:
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds < 0:
            return jsonify({"error": "seconds must be a finite non-negative number"}), 400
        if seconds > WATCH_MAX_SECONDS:
            seconds = float(WATCH_MAX_SECONDS)

    token = token.strip()
    if seconds <= WATCH_MIN_SECONDS:
        # Views of 5 seconds or less do not count and are not stored.
        return jsonify({"status": "ignored"}), 200

    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """
            UPDATE companies
            SET video_opened = GREATEST(video_opened, %s), updated_at = NOW()
            WHERE link_token = %s
            RETURNING video_opened
            """,
            (seconds, token),
        )
        updated = cur.fetchone()

    if updated is None:
        return jsonify({"error": "Not found"}), 404

    db.commit()
    return jsonify({"status": "ok", "video_opened": updated[0]}), 200


# Вызываем инициализацию при старте WSGI-приложения (Apache загрузит этот файл)
init_db()

# app.run() отсюда удален — Apache + mod_wsgi сами запустят сервер
