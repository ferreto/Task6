import io
import sys
import tempfile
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


def load_web_service():
    # web_service.init_db() connects to PostgreSQL at import time; stub it out.
    with mock.patch("psycopg2.connect"):
        import web_service
    return web_service


@requires_web_deps
class UploadVideoUrlTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = mock.MagicMock()
        patches = [
            mock.patch.object(self.web_service, "UPLOAD_DIR", Path(self.tmp.name)),
            mock.patch.object(self.web_service, "get_db", return_value=self.db),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.client = self.web_service.app.test_client()

    def upload(self, company_name, filename="clip.webm"):
        return self.client.post(
            "/upload",
            data={"company_name": company_name, "file": (io.BytesIO(b"data"), filename)},
            content_type="multipart/form-data",
        )

    def test_video_url_is_percent_encoded(self):
        response = self.upload("nutrimmun GmbH")
        self.assertEqual(response.status_code, 200)
        video_url = response.get_json()["video_url"]
        self.assertTrue(video_url.endswith("/media/nutrimmun%20GmbH.webm"), video_url)
        self.assertNotIn(" ", video_url)

    def test_non_ascii_company_name_is_encoded(self):
        response = self.upload("Müller Käse", "clip.mp4")
        self.assertEqual(response.status_code, 200)
        video_url = response.get_json()["video_url"]
        self.assertTrue(video_url.endswith("/media/M%C3%BCller%20K%C3%A4se.mp4"), video_url)

    def test_video_url_is_relative_media_path(self):
        response = self.upload("ACME GmbH")
        self.assertEqual(response.status_code, 200)
        video_url = response.get_json()["video_url"]
        self.assertEqual(video_url, "/media/ACME%20GmbH.webm")

    def test_encoded_url_resolves_to_saved_file(self):
        response = self.upload("nutrimmun GmbH")
        path = "/media/" + response.get_json()["video_url"].split("/media/", 1)[1]
        media = self.client.get(path)
        self.assertEqual(media.status_code, 200)
        self.assertEqual(media.data, b"data")
        media.close()

    def test_unsupported_extension_is_rejected(self):
        for filename in ("evil.html", "script.php", "archive.zip"):
            with self.subTest(filename=filename):
                response = self.upload("ACME GmbH", filename)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_upload_ensures_company_row_exists(self):
        response = self.upload("New Company GmbH")
        self.assertEqual(response.status_code, 200)
        cur = self.db.cursor.return_value.__enter__.return_value
        queries = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(
            any("INSERT INTO companies" in query for query in queries), queries
        )


class UniqueUploadFilenameTests(unittest.TestCase):
    def setUp(self):
        if flask is None:
            self.skipTest("Flask or psycopg2 is not installed")
        self.web_service = load_web_service()

    def test_same_company_keeps_its_filename(self):
        cur = mock.MagicMock()
        cur.fetchone.return_value = {"company_name": "ACME GmbH"}
        name = self.web_service._unique_upload_filename(
            cur, "ACME GmbH", "ACME GmbH", ".webm"
        )
        self.assertEqual(name, "ACME GmbH.webm")

    def test_collision_with_another_company_gets_suffix(self):
        cur = mock.MagicMock()
        cur.fetchone.side_effect = [{"company_name": "A.B"}, None]
        name = self.web_service._unique_upload_filename(cur, "A_B", "A_B", ".webm")
        self.assertEqual(name, "A_B_1.webm")


@requires_web_deps
class ParseCompaniesCsvTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()

    def parse(self, text):
        return self.web_service._parse_companies_csv(text.encode("utf-8"))

    def test_valid_csv(self):
        rows = self.parse(
            "URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web\n"
            "https://a.de;ACME GmbH;German;Germany;;;;;https://a.de\n"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company_name"], "ACME GmbH")
        self.assertEqual(rows[0]["web"], "https://a.de")
        self.assertIsNone(rows[0]["postcode"])

    def test_bom_and_spaces_in_header(self):
        rows = self.parse("﻿URL; Company Name ;Web\nhttps://a.de;ACME GmbH;a.de\n")
        self.assertEqual(rows[0]["company_name"], "ACME GmbH")
        self.assertEqual(rows[0]["web"], "a.de")

    def test_header_only_file_is_valid_and_empty(self):
        self.assertEqual(self.parse("URL;Company Name;Web\n"), [])

    def test_comma_delimited_file_is_rejected(self):
        with self.assertRaises(self.web_service.csv.Error) as ctx:
            self.parse("URL,Company Name,Web\nhttps://a.de,ACME GmbH,a.de\n")
        self.assertIn("Company Name", str(ctx.exception))

    def test_missing_company_name_column_is_rejected(self):
        with self.assertRaises(self.web_service.csv.Error):
            self.parse("URL;Name;Web\nhttps://a.de;ACME GmbH;a.de\n")

    def test_missing_web_column_is_rejected(self):
        with self.assertRaises(self.web_service.csv.Error) as ctx:
            self.parse("URL;Company Name\nhttps://a.de;ACME GmbH\n")
        self.assertIn("Web", str(ctx.exception))

    def test_empty_file_is_rejected(self):
        for text in ("", "\n", "   \n"):
            with self.subTest(text=text):
                with self.assertRaises(self.web_service.csv.Error):
                    self.parse(text)

    def test_only_provided_columns_are_present_in_row(self):
        rows = self.parse("URL;Company Name;Web\nhttps://a.de;ACME GmbH;a.de\n")
        self.assertEqual(set(rows[0]), {"company_name", "web"})

    def test_blank_optional_cell_is_present_as_none(self):
        rows = self.parse("Company Name;Web;Postcode;City\nACME GmbH;a.de;;Berlin\n")
        self.assertIn("postcode", rows[0])
        self.assertIsNone(rows[0]["postcode"])
        self.assertEqual(rows[0]["city"], "Berlin")


@requires_web_deps
class UploadCompaniesEndpointTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()
        self.get_db = mock.patch.object(
            self.web_service, "get_db", return_value=mock.MagicMock()
        ).start()
        self.addCleanup(mock.patch.stopall)
        self.client = self.web_service.app.test_client()

    def post_csv(self, text):
        return self.client.post(
            "/upload_companies",
            data={"file": (io.BytesIO(text.encode("utf-8")), "companies.csv")},
            content_type="multipart/form-data",
        )

    def test_wrong_delimiter_returns_400_and_does_not_touch_db(self):
        response = self.post_csv("URL,Company Name,Web\nhttps://a.de,ACME GmbH,a.de\n")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Company Name", response.get_json()["error"])
        self.get_db.assert_not_called()

    def test_missing_company_name_column_returns_400(self):
        response = self.post_csv("URL;Name;Web\nhttps://a.de;ACME GmbH;a.de\n")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.get_json()["error"].startswith("Invalid CSV"))

    def test_missing_web_column_returns_400(self):
        response = self.post_csv("URL;Company Name\nhttps://a.de;ACME GmbH\n")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Web", response.get_json()["error"])
        self.get_db.assert_not_called()

    def test_valid_file_is_imported(self):
        with mock.patch.object(
            self.web_service, "_upsert_company", side_effect=["imported", "updated"]
        ):
            response = self.post_csv(
                "URL;Company Name;Web\n"
                "https://a.de;ACME GmbH;a.de\n"
                "https://b.de;Beta GmbH;b.de\n"
                "https://c.de;;c.de\n"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(), {"imported": 1, "updated": 1, "total_rows": 3}
        )


@requires_web_deps
class UpsertCompanyTests(unittest.TestCase):
    def setUp(self):
        self.web_service = load_web_service()

    def upsert(self, row, existed=False):
        cur = mock.MagicMock()
        cur.fetchone.return_value = (1,) if existed else None
        result = self.web_service._upsert_company(cur, row)
        query, params = cur.execute.call_args_list[1][0]
        return result, " ".join(query.split()), params

    def test_only_provided_columns_are_written(self):
        result, query, params = self.upsert(
            {"company_name": "ACME GmbH", "web": "acme.de"}
        )
        self.assertEqual(result, "imported")
        self.assertIn("INSERT INTO companies (company_name, web)", query)
        self.assertIn(
            "ON CONFLICT (company_name) DO UPDATE SET web = EXCLUDED.web", query
        )
        self.assertEqual(params, ("ACME GmbH", "acme.de"))
        for column in ("language", "country", "postcode", "city", "street", "house_no"):
            self.assertNotIn(column, query)

    def test_blank_provided_column_is_written_as_null(self):
        _, query, params = self.upsert(
            {
                "company_name": "ACME GmbH",
                "web": "acme.de",
                "postcode": None,
                "city": "Berlin",
            },
            existed=True,
        )
        self.assertIn("postcode = EXCLUDED.postcode", query)
        self.assertIn("city = EXCLUDED.city", query)
        self.assertEqual(params, ("ACME GmbH", None, "Berlin", "acme.de"))
        self.assertNotIn("country", query)

    def test_omitted_columns_do_not_touch_existing_values(self):
        _, query, _ = self.upsert(
            {"company_name": "ACME GmbH", "web": "acme.de"}, existed=True
        )
        for column in (
            "language",
            "country",
            "postcode",
            "city",
            "street",
            "house_no",
            "status",
            "legal_name",
            "postal_address",
            "raw_json",
            "created_at",
            "updated_at",
        ):
            self.assertNotIn(column, query)


if __name__ == "__main__":
    unittest.main()
