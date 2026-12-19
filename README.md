# Task 6 - Shareable HTML5 Video Player with Obfuscated Company Links

Dockerized Flask + Apache (`mod_wsgi`) + PostgreSQL service (the Task 1 stack with the
Task 3 companies table) that exposes a native HTML5 `<video>` player for the videos
recorded and uploaded in Tasks 1 and 5. Each company gets an opaque shareable link:

```
http://<host>/watch?id=<token>
```

The token is `HMAC-SHA256(key = VIDEO_LINK_SECRET, message = str(company_id))` in hex,
so the sequential company id never appears in a URL and cannot be guessed or recomputed
without the server-side secret. The page also tracks actual watch time (> 5 s) and shows
a static end screen with a "Try our Demo Shop" link when playback finishes.

## Architecture

- **web** - Apache + `mod_wsgi` serving `web_service.py` on host port `8000`.
- **db** - PostgreSQL 16 with `companies` and `videos` tables, persisted in `db_data`.
- **uploads** - named volume mounted at `/app/uploads`; Apache serves it under `/media/`
  (`Alias /media/ /app/uploads/`), so seeking/HTTP Range requests work.
- **schema.sql** - idempotent DDL; applied on every WSGI start by `web_service.init_db()`.
- **link_tokens.py** - HMAC-SHA256 token helper shared by the service and the script.
- **make_video_links.py** - generates, stores and prints the `/watch?id=...` links.
- **seed_demo_data.py** - imports the demo companies and uploads the Task 1/5 videos.
- **web_service.py** - existing Task 1/3 endpoints plus `GET /watch` and
  `POST /watch_progress`; the player template lives in `PLAYER_TEMPLATE`.

## Configuration

Create `.env` in the project root (never commit it; it is in `.gitignore`):

```dotenv
DB_HOST=db
DB_PORT=5432
DB_NAME=videos
DB_USER=video_user
DB_PASSWORD=video_pass

# Required: HMAC key for shareable links. Generate a long random value, e.g.
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
VIDEO_LINK_SECRET=replace-with-a-long-random-secret

# Base URL used by make_video_links.py when printing links (and by seed_demo_data.py).
VIDEO_BASE_URL=http://localhost:8000
```

`docker-compose.yml` refuses to start without `VIDEO_LINK_SECRET`, so the key cannot be
accidentally omitted. `.env.example` lists all supported variables. A copy of
`.env.example` with a real `VIDEO_LINK_SECRET` produces a working `.env`.

## Quick start

```bash
docker compose up --build -d
```

Wait until `http://localhost:8000/videos` responds, then seed demo data (optional for
a real deployment, required to try the feature with the previously recorded videos).
The script runs on the host against the HTTP API and needs the `requests` package
(`pip install requests`):

```bash
python seed_demo_data.py
```

The host `uploads/` folder is tracked in git and provides the video files that
`seed_demo_data.py` uploads; inside the container the videos live in the `uploads`
named volume (excluded from the Docker build context by `.dockerignore`).

Generate the shareable links inside the `web` container (it already has `DB_*`,
`VIDEO_LINK_SECRET` and access to the `db` service; Compose does not publish the
PostgreSQL port to the host):

```bash
docker compose exec web python make_video_links.py
docker compose exec web python make_video_links.py --company "Acme Corp" --base-url http://localhost:8000
docker compose exec web python make_video_links.py --force   # regenerate after secret rotation
```

Running `make_video_links.py` directly on the host also works if `DB_*` and
`VIDEO_LINK_SECRET` are exported and the database is reachable from the host (for
example, a host PostgreSQL or a Compose override that publishes port `5432`).

The script prints one link per company that has an uploaded video and no token yet
(all of them with `--force`; re-running without `--force` is idempotent). Open a printed
link in a browser to watch that company's video.

## How it works

### Token generation and storage

- `schema.sql` adds `companies.link_token TEXT UNIQUE` (NULL until a link is generated,
  indexed by the UNIQUE constraint for O(1) lookup) and
  `companies.video_opened INTEGER NOT NULL DEFAULT 0` (longest observed view time in
  seconds; 0 means never watched long enough).
- `make_video_links.py` computes `HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id))` in hex,
  stores it in `companies.link_token` and prints `<base-url>/watch?id=<token>` for every
  company that has a row in `videos`.
- A plain `SHA256(id)` or `base64(id)` would be reversible/enumerable and is NOT used;
  the keyed HMAC is what makes the link opaque.
- Rotating `VIDEO_LINK_SECRET` invalidates all previously printed links; rerun the
  script with `--force` to regenerate them.

### `GET /watch?id=<token>`

1. Missing/blank `id` returns `400` with a short message.
2. The token is looked up with a single parameterized query:
   `companies JOIN videos ON company_name WHERE link_token = %s`.
3. No row returns a generic `404` (does not reveal whether the token is wrong or the
   company has no video).
4. Otherwise the page renders a native `<video id="player" controls>` element whose
   `<source src>` is `videos.video_url` and `type` is derived from the file extension
   (`.webm` -> `video/webm`, `.mp4` -> `video/mp4`, ...). New uploads store `video_url`
   as a relative `/media/<filename>` path, so the player works from any host that serves
   the page. The company name is shown as a caption/title; the raw database id is never
   rendered or put in a URL/comment.

### View tracking (`POST /watch_progress`)

The player page uses plain vanilla JavaScript (no frameworks):

- A timer starts on `play`/`playing` and stops on `pause`, `seeking`, `waiting`,
  `ended`, `error` and `emptied`, so paused, buffering and seeking time is never counted.
- The accumulated seconds are reported together with the opaque token via
  `navigator.sendBeacon` (falling back to `fetch(..., { keepalive: true })`) on the
  video's `ended` event, when the tab becomes hidden (`visibilitychange`), and on
  `pagehide`, so closing the tab mid-video still reports. Repeat reports only send a
  larger total; the server keeps the longest view via `GREATEST` anyway.
- The endpoint accepts `{"token": "<link_token>", "seconds": <float>}`:
  - invalid JSON, missing token or non-finite/negative `seconds` -> `400`;
  - `seconds <= 5` -> `200`, nothing stored;
  - `seconds > 24h` is clamped to 24h;
  - otherwise `UPDATE companies SET video_opened = GREATEST(video_opened, %s),
    updated_at = NOW() WHERE link_token = %s RETURNING video_opened` (the longest view
    wins across repeated openings; values are never summed or overwritten by a shorter
    view);
  - unknown token -> generic `404`.

### End screen

When the video fires `ended`, the hidden `#endscreen` div is revealed. It contains the
static text "Try our Demo Shop" as a link to `https://demo.magento.qaddress.com`
(`target="_blank" rel="noopener noreferrer"`). The page also sends
`<meta name="referrer" content="no-referrer">`, so the opaque token from `/watch?id=...`
is never leaked in the `Referer` header. There is no auto-navigation and no autoplay.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/upload` | Upload/upsert a company video (`file`, `company_name`), store in `uploads/` and `videos`, ensure the `companies` row exists; only known video extensions are accepted and the returned URL is relative (`/media/...`) |
| GET | `/media/<filename>` | Serve uploaded media (in Docker Apache serves `/media/` directly from the `uploads` volume via `Alias`; the Flask route is the fallback) |
| GET | `/videos` | List `videos` rows |
| GET | `/get_video_url?company_name=...` | Look up a company's video URL |
| GET/POST | `/upload_companies` | CSV import form / import companies (Task 3) |
| GET | `/companies`, `/companies/<name>` | List / fetch companies (includes `video_opened`; `link_token` and `raw_json` are never returned) |
| GET | `/watch?id=<token>` | Opaque-link HTML5 player page |
| POST | `/watch_progress` | View-time tracking endpoint |

## Security notes

- `VIDEO_LINK_SECRET` comes only from the environment; there is no default or hard-coded
  value, and `.env` is ignored by git/Docker build context.
- All SQL uses `%s` placeholders; tokens are never interpolated into SQL strings.
- `/watch` and `/watch_progress` return generic errors and never expose database ids.
- `/companies` and `/companies/<name>` select an explicit column list and never return
  `link_token` or `raw_json`, so the shareable link secret is not leaked through the API.
- Database errors are logged server-side and returned as a generic 500 message.
- `/upload` only accepts known video extensions (no `.html`/`.php` uploads under `/media/`)
  and gives colliding sanitized company names distinct file names.
- The player page never sends the token in `Referer` (`noreferrer` + no-referrer meta).
- The token is only as safe as the secret: use a long random value and keep it server-side.

## Tests

Unit tests (no Docker needed) require `Flask` and `psycopg2` in the Python environment.
`pip install -r requirements.txt` inside the Docker image (or a Linux venv with
`apache2-dev`/`gcc`) installs everything, including `mod_wsgi`; on Windows/macOS
`mod_wsgi` cannot be built, so install just the test dependencies there:

```bash
pip install Flask psycopg2-binary requests
python -m unittest discover -s tests -v
```

Tests without `Flask`/`psycopg2` are skipped. The suite covers the Task 3 endpoints
(`tests/test_web_service.py`) and the Task 6 additions (`tests/test_task6.py`): HMAC
token generation, `/watch` status codes/HTML/MIME/escaping, `/watch_progress`
validation (including huge integer clamping)/threshold/GREATEST update, company
endpoints not exposing `link_token`, upload extension validation, and
`make_video_links.py` generation, idempotency, `--force`, `--company` and `--base-url`.

## Files

```
Dockerfile, apache-config.conf, web_service.wsgi   Apache + mod_wsgi + Flask image
docker-compose.yml                                 web + PostgreSQL 16 services
requirements.txt                                   Python dependencies
.env.example                                       template for .env (copy it to .env)
web_service.py                                     Flask app + player template
schema.sql                                         videos + companies + Task 6 columns
link_tokens.py                                     HMAC-SHA256 token helper
make_video_links.py                                generate/store/print /watch links
seed_demo_data.py                                  import demo companies + upload videos
video_client.py                                    small upload/get-URL client helper
data/                                              demo company CSVs (Tasks 1/3/5)
uploads/                                           videos recorded in Tasks 1/5 (tracked in git, seed sources)
tests/                                             unit tests
```
