import contextlib
import hashlib
import hmac
import io
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import flask  # noqa: F401
    import psycopg2  # noqa: F401
except ImportError:  # the web service needs Flask and a DB driver
    flask = None

requires_web_deps = unittest.skipIf(flask is None, "Flask or psycopg2 is not installed")

TOKEN = "a" * 64
VIDEO_URL = "http://localhost:8000/media/ACME%20GmbH.webm"


def load_web_service():
    # web_service.init_db() connects to PostgreSQL at import time; stub it out.
    with mock.patch("psycopg2.connect"):
        import web_service
    return web_service


class FakeCursor:
    def __init__(self, fetchone=None, fetchall=None):
        self.fetchone_result = fetchone
        self.fetchall_result = fetchall if fetchall is not None else []
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))

    def fetchone(self):
        return self.fetchone_result

    def fetchall(self):
        return list(self.fetchall_result)


class FakeDB:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


@requires_web_deps
class WatchRouteTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()
        self.client = self.web_service.app.test_client()
        self.cursor = FakeCursor(
            fetchone={"company_name": "ACME GmbH", "video_url": VIDEO_URL}
        )
        self.db = FakeDB(self.cursor)
        patcher = mock.patch.object(self.web_service, "get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_id_returns_400(self):
        for path in ("/watch", "/watch?id=", "/watch?id=%20%20"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 400, path)
        self.web_service.get_db.assert_not_called()

    def test_valid_token_renders_native_video_player(self):
        response = self.client.get(f"/watch?id={TOKEN}")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)

        self.assertIn("<video", html)
        self.assertIn('id="player"', html)
        self.assertIn("controls", html)
        self.assertIn(
            '<source src="http://localhost:8000/media/ACME%20GmbH.webm" '
            'type="video/webm">',
            html,
        )
        self.assertIn("ACME GmbH", html)
        self.assertIn("your browser does not support html5 video".lower(), html.lower())

    def test_page_contains_hidden_endscreen_link(self):
        html = self.client.get(f"/watch?id={TOKEN}").get_data(as_text=True)
        self.assertRegex(html, r'<div id="endscreen"\s+hidden>')
        self.assertIn('href="https://demo.magento.qaddress.com"', html)
        self.assertIn("Try our Demo Shop", html)
        self.assertIn('target="_blank"', html)
        self.assertIn('rel="noopener noreferrer"', html)
        self.assertIn('<meta name="referrer" content="no-referrer">', html)

    def test_page_contains_view_tracking_script(self):
        html = self.client.get(f"/watch?id={TOKEN}").get_data(as_text=True)
        self.assertIn("/watch_progress", html)
        self.assertIn("sendBeacon", html)
        self.assertIn("keepalive", html)
        self.assertIn("pagehide", html)
        self.assertIn("visibilitychange", html)
        self.assertIn("stop();", html)
        self.assertIn("endscreen.hidden = false", html)
        self.assertIn(f'var TOKEN = "{TOKEN}"', html)

    def test_lookup_uses_parameterized_token_query(self):
        self.client.get(f"/watch?id={TOKEN}")
        query, params = self.cursor.executed[0]
        self.assertIn("JOIN videos", query)
        self.assertIn("WHERE c.link_token = %s", query)
        self.assertEqual(params, (TOKEN,))
        self.assertNotIn(TOKEN, query)

    def test_raw_sequential_id_is_not_leaked(self):
        html = self.client.get("/watch?id=" + TOKEN).get_data(as_text=True)
        self.assertNotIn("123", html)
        self.assertNotIn("company_id", html)

    def test_unknown_token_returns_generic_404(self):
        self.cursor.fetchone_result = None
        response = self.client.get("/watch?id=deadbeef")
        self.assertEqual(response.status_code, 404)
        body = response.get_data(as_text=True)
        self.assertNotIn("<video", body)
        self.assertNotIn("deadbeef", body)

    def test_mp4_url_sets_mp4_mime_type(self):
        self.cursor.fetchone_result = {
            "company_name": "ACME GmbH",
            "video_url": "http://localhost:8000/media/clip.mp4",
        }
        html = self.client.get(f"/watch?id={TOKEN}").get_data(as_text=True)
        self.assertIn('type="video/mp4"', html)

    def test_mime_type_helper(self):
        mime = self.web_service._mime_type_for
        self.assertEqual(mime("http://h/media/a.webm"), "video/webm")
        self.assertEqual(mime("http://h/media/a.mp4?x=1"), "video/mp4")
        self.assertEqual(mime("http://h/media/a.ogv"), "video/ogg")
        self.assertEqual(mime("/media/a.mov"), "video/quicktime")

    def test_company_name_is_html_escaped(self):
        self.cursor.fetchone_result = {
            "company_name": "<b>ACME & Co</b>",
            "video_url": VIDEO_URL,
        }
        html = self.client.get(f"/watch?id={TOKEN}").get_data(as_text=True)
        self.assertIn("&lt;b&gt;ACME &amp; Co&lt;/b&gt;", html)
        self.assertNotIn("<b>ACME", html)


@requires_web_deps
class CompanyReadEndpointTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()
        self.client = self.web_service.app.test_client()
        self.cursor = FakeCursor(fetchone={"id": 1, "company_name": "ACME GmbH"})
        self.db = FakeDB(self.cursor)
        patcher = mock.patch.object(self.web_service, "get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_list_companies_does_not_select_link_token_or_raw_json(self):
        response = self.client.get("/companies")
        self.assertEqual(response.status_code, 200)
        query, _ = self.cursor.executed[0]
        self.assertNotIn("link_token", query)
        self.assertNotIn("raw_json", query)
        self.assertNotIn("SELECT *", query)
        self.assertIn("video_opened", query)

    def test_get_company_does_not_select_link_token_or_raw_json(self):
        response = self.client.get("/companies/ACME%20GmbH")
        self.assertEqual(response.status_code, 200)
        query, params = self.cursor.executed[0]
        self.assertNotIn("link_token", query)
        self.assertNotIn("raw_json", query)
        self.assertNotIn("SELECT *", query)
        self.assertEqual(params, ("ACME GmbH",))


@requires_web_deps
class WatchProgressTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()
        self.client = self.web_service.app.test_client()
        self.cursor = FakeCursor(fetchone=(42,))
        self.db = FakeDB(self.cursor)
        patcher = mock.patch.object(self.web_service, "get_db", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, payload):
        return self.client.post("/watch_progress", json=payload)

    def test_long_view_updates_longest_time(self):
        response = self.post({"token": TOKEN, "seconds": 7.5})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["video_opened"], 42)
        self.assertTrue(self.db.committed)

        query, params = self.cursor.executed[0]
        self.assertIn("GREATEST(video_opened, %s)", query)
        self.assertIn("WHERE link_token = %s", query)
        self.assertEqual(params, (7.5, TOKEN))
        self.assertNotIn(TOKEN, query)

    def test_view_of_five_seconds_is_not_stored(self):
        response = self.post({"token": TOKEN, "seconds": 5})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ignored")
        self.web_service.get_db.assert_not_called()
        self.assertFalse(self.db.committed)

    def test_zero_and_small_views_are_not_stored(self):
        for seconds in (0, 0.1, 4.99, 5.0):
            response = self.post({"token": TOKEN, "seconds": seconds})
            self.assertEqual(response.status_code, 200, seconds)
        self.web_service.get_db.assert_not_called()

    def test_threshold_is_strictly_greater_than_five(self):
        response = self.post({"token": TOKEN, "seconds": 5.01})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.db.committed)

    def test_unknown_token_returns_404(self):
        self.cursor.fetchone_result = None
        response = self.post({"token": "unknown", "seconds": 10})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.db.committed)

    def test_absurd_seconds_are_clamped_to_24h(self):
        self.post({"token": TOKEN, "seconds": 10 ** 9})
        _, params = self.cursor.executed[0]
        self.assertEqual(params, (86400.0, TOKEN))

    def test_huge_integer_seconds_are_clamped_without_overflow(self):
        response = self.post({"token": TOKEN, "seconds": 10 ** 400})
        self.assertEqual(response.status_code, 200)
        _, params = self.cursor.executed[0]
        self.assertEqual(params, (86400.0, TOKEN))

    def test_huge_negative_integer_returns_400(self):
        response = self.post({"token": TOKEN, "seconds": -(10 ** 400)})
        self.assertEqual(response.status_code, 400)
        self.web_service.get_db.assert_not_called()

    def test_invalid_payloads_return_400(self):
        bad_bodies = [
            b"not json",
            b"[]",
            b'{"seconds": 10}',
            b'{"token": "", "seconds": 10}',
            b'{"token": 5, "seconds": 10}',
            b'{"token": "x"}',
            b'{"token": "x", "seconds": "10"}',
            b'{"token": "x", "seconds": true}',
            b'{"token": "x", "seconds": -1}',
            b'{"token": "x", "seconds": NaN}',
            b'{"token": "x", "seconds": Infinity}',
        ]
        for body in bad_bodies:
            response = self.client.post(
                "/watch_progress", data=body, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400, body)
        self.web_service.get_db.assert_not_called()


class LinkTokenTests(unittest.TestCase):
    def test_token_matches_hmac_sha256(self):
        from link_tokens import generate_link_token

        expected = hmac.new(b"top-secret", b"123", hashlib.sha256).hexdigest()
        self.assertEqual(generate_link_token(123, "top-secret"), expected)
        self.assertEqual(generate_link_token("123", "top-secret"), expected)
        self.assertRegex(expected, r"^[0-9a-f]{64}$")

    def test_token_is_not_a_plain_hash_or_reversible_encoding(self):
        from link_tokens import generate_link_token

        token = generate_link_token(123, "top-secret")
        plain = hashlib.sha256(b"123").hexdigest()
        self.assertNotEqual(token, plain)
        self.assertNotIn("123", token)

    def test_different_ids_and_secrets_produce_different_tokens(self):
        from link_tokens import generate_link_token

        self.assertNotEqual(
            generate_link_token(123, "top-secret"),
            generate_link_token(124, "top-secret"),
        )
        self.assertNotEqual(
            generate_link_token(123, "top-secret"),
            generate_link_token(123, "other-secret"),
        )

    def test_secret_is_read_from_environment(self):
        from link_tokens import generate_link_token

        with mock.patch.dict(os.environ, {"VIDEO_LINK_SECRET": "env-secret"}):
            expected = hmac.new(b"env-secret", b"7", hashlib.sha256).hexdigest()
            self.assertEqual(generate_link_token(7), expected)

    def test_missing_secret_raises(self):
        from link_tokens import MissingSecretError, generate_link_token

        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(MissingSecretError):
                generate_link_token(1)


@requires_web_deps
class MakeVideoLinksTests(unittest.TestCase):
    def setUp(self):
        import make_video_links

        self.module = make_video_links
        self.cursor = FakeCursor(fetchall=[(1, "ACME GmbH"), (2, "Beta AG")])
        self.conn = FakeDB(self.cursor)
        connect_patcher = mock.patch.object(
            self.module.psycopg2, "connect", return_value=self.conn
        )
        self.connect = connect_patcher.start()
        self.addCleanup(connect_patcher.stop)

    def run_main(self, argv, env=None):
        base_env = {
            "VIDEO_LINK_SECRET": "unit-secret",
            "VIDEO_BASE_URL": "http://localhost:8000",
        }
        if env is not None:
            base_env = env
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, base_env, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = self.module.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_generates_stores_and_prints_links(self):
        code, stdout, _ = self.run_main([])
        self.assertEqual(code, 0)
        self.assertTrue(self.conn.committed)

        select_query, _ = self.cursor.executed[0]
        self.assertIn("JOIN videos", select_query)
        self.assertIn("link_token IS NULL", select_query)

        for company_id, name in ((1, "ACME GmbH"), (2, "Beta AG")):
            expected = hmac.new(b"unit-secret", str(company_id).encode(), hashlib.sha256).hexdigest()
            self.assertIn(
                f"{name}: http://localhost:8000/watch?id={expected}", stdout
            )
        update_calls = self.cursor.executed[1:]
        self.assertEqual(len(update_calls), 2)
        for call, company_id in zip(update_calls, (1, 2)):
            query, params = call
            self.assertIn("UPDATE companies SET link_token = %s WHERE id = %s", query)
            token, target_id = params
            self.assertEqual(target_id, company_id)
            self.assertRegex(token, r"^[0-9a-f]{64}$")

    def test_missing_secret_exits_with_error(self):
        code, stdout, stderr = self.run_main([], env={})
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("VIDEO_LINK_SECRET", stderr)
        self.connect.assert_not_called()

    def test_company_filter_and_base_url_override(self):
        code, stdout, _ = self.run_main(
            ["--company", "ACME GmbH", "--base-url", "https://videos.example.com/"]
        )
        self.assertEqual(code, 0)
        _, params = self.cursor.executed[0]
        self.assertEqual(params, ("ACME GmbH",))
        self.assertIn("https://videos.example.com/watch?id=", stdout)
        self.assertNotIn("//watch?id=", stdout)

    def test_force_regenerates_existing_tokens(self):
        self.run_main(["--force"])
        select_query, _ = self.cursor.executed[0]
        self.assertNotIn("link_token IS NULL", select_query)

    def test_nothing_to_update_returns_zero(self):
        self.cursor.fetchall_result = []
        code, stdout, stderr = self.run_main([])
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn("--force", stderr)


if __name__ == "__main__":
    unittest.main()
