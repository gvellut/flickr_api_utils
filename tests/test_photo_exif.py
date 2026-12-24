from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import call, patch

from click.testing import CliRunner
from flickrapi import FlickrError
import requests

from flickr_api_utils.photo import photo

SERVICE_UNAVAILABLE = (
    b'<rsp stat="fail"><err code="201" '
    b'msg="Sorry, the Flickr API service is not currently available."/></rsp>'
)


def xml(image_id):
    return (
        '<?xml version="1.0" encoding="utf-8" ?>\n<rsp stat="ok">\n'
        f'  <photo id="{image_id}"><exif><raw>Café &amp; tea</raw></exif></photo>\n'
        "</rsp>\n"
    ).encode()


class PhotoExifTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.enterContext(self.runner.isolated_filesystem())
        Path("api_key.json").write_text('{"key": "test", "secret": "test"}')
        with closing(sqlite3.connect("photos.sqlite", autocommit=True)) as db:
            db.executescript(
                """CREATE TABLE photos (
                       photo_id INTEGER PRIMARY KEY,
                       upload_date INTEGER NOT NULL,
                       raw_xml BLOB NOT NULL
                   );
                   INSERT INTO photos VALUES (123, 1, X''), (456, 2, X'');"""
            )
        self.client = self.enterContext(patch("flickrapi.FlickrAPI"))
        self.get_exif = self.client.return_value.photos.getExif
        self.now = 0.0
        self.enterContext(
            patch("flickr_api_utils.flickr_exif.monotonic", lambda: self.now)
        )
        self.sleep = self.enterContext(
            patch("flickr_api_utils.flickr_exif.sleep", side_effect=self.advance)
        )

    def advance(self, seconds):
        self.now += seconds

    def invoke(self, *args, success=True):
        result = self.runner.invoke(
            photo,
            ["exif", *args],
            env={"FAU_PHOTOS_DB": "photos.sqlite", "FAU_EXIF_DB": "cache/exif.sqlite"},
            standalone_mode=False,
        )
        self.assertEqual(result.exit_code == 0, success, result.exception)
        return str(result.exception)

    def records(self, path="cache/exif.sqlite"):
        with closing(sqlite3.connect(path)) as db:
            return db.execute(
                "SELECT image_id, raw_xml, status_code FROM flickr_exif "
                "ORDER BY image_id"
            ).fetchall()

    def test_raw_xml_and_fully_cached_run(self):
        self.get_exif.side_effect = [xml("123"), xml("456")]
        self.invoke()
        self.assertEqual(
            self.records(),
            [("123", xml("123").decode(), None), ("456", xml("456").decode(), None)],
        )
        self.assertEqual(
            [call.kwargs["format"] for call in self.get_exif.call_args_list],
            ["rest", "rest"],
        )
        self.client.return_value.token_valid.assert_not_called()
        self.sleep.assert_called_once_with(1.1)
        self.invoke()
        self.assertEqual(self.client.call_count, 1)
        self.assertIn("--force", self.invoke("--force", success=False))

    def test_explicit_paths_and_start_to_start_pacing(self):
        Path("photos.sqlite").rename("other.sqlite")

        def fetch(photo_id, **kwargs):
            self.advance(0.4)
            return xml(photo_id)

        self.get_exif.side_effect = fetch
        self.invoke("--input-db", "other.sqlite", "--output-db", "out.sqlite")
        self.assertFalse(Path("cache/exif.sqlite").exists())
        self.assertEqual(len(self.records("out.sqlite")), 2)
        self.assertEqual(self.sleep.call_count, 1)
        self.assertAlmostEqual(self.sleep.call_args.args[0], 0.7)

    def test_backup_cannot_be_used_as_the_cache(self):
        error = self.invoke("--output-db", "photos.sqlite", success=False)
        self.assertIn("must be separate", error)
        self.client.assert_not_called()

    def test_missing_photo_is_cached_but_permission_denied_is_retried_next_run(self):
        self.get_exif.side_effect = [
            b'<rsp stat="fail"><err code="1" msg="Photo not found"/></rsp>',
            b'<rsp stat="fail"><err code="2" msg="Permission denied"/></rsp>',
        ]
        self.invoke()
        self.assertEqual(
            [call.kwargs["photo_id"] for call in self.get_exif.call_args_list],
            ["123", "456"],
        )
        self.sleep.assert_called_once_with(1.1)
        self.assertEqual(self.records(), [("123", "", 3)])

        self.get_exif.side_effect = [xml("456")]
        self.invoke()
        self.assertEqual(self.get_exif.call_count, 3)
        self.assertEqual(self.get_exif.call_args.kwargs["photo_id"], "456")
        self.assertEqual(
            self.records(), [("123", "", 3), ("456", xml("456").decode(), None)]
        )

    def test_existing_cache_adds_status_and_preserves_saved_xml(self):
        with closing(sqlite3.connect("old.sqlite", autocommit=True)) as db:
            db.execute(
                "CREATE TABLE flickr_exif (image_id TEXT PRIMARY KEY NOT NULL, "
                "raw_xml TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO flickr_exif VALUES (?, ?)", ("123", xml("123").decode())
            )

        self.get_exif.side_effect = FlickrError("Photo not found", code=1)
        self.invoke("--output-db", "old.sqlite")
        self.assertEqual(
            self.records("old.sqlite"),
            [("123", xml("123").decode(), None), ("456", "", 3)],
        )
        self.invoke("--output-db", "old.sqlite")
        self.get_exif.assert_called_once_with(photo_id="456", format="rest", timeout=60)

    def test_retry_limit_and_continue_after_bad_responses(self):
        self.get_exif.side_effect = [
            requests.Timeout(),
            b"<truncated",
            xml("999"),
            b'<rsp stat="fail"><err code="105" msg="Unavailable"/></rsp>',
            xml("456"),
        ]
        self.assertIn("1 of 2 photos", self.invoke(success=False))
        self.assertEqual(
            [call.kwargs["photo_id"] for call in self.get_exif.call_args_list],
            ["123", "123", "123", "123", "456"],
        )
        self.assertAlmostEqual(self.now, 16.1)
        self.assertEqual(self.records(), [("456", xml("456").decode(), None)])

    def test_service_unavailable_retries_same_photo_and_resets_after_success(self):
        self.get_exif.side_effect = [
            SERVICE_UNAVAILABLE,
            requests.Timeout(),
            SERVICE_UNAVAILABLE,
            xml("123"),
            SERVICE_UNAVAILABLE,
            xml("456"),
        ]
        self.invoke()
        self.assertEqual(
            [request.kwargs["photo_id"] for request in self.get_exif.call_args_list],
            ["123"] * 4 + ["456"] * 2,
        )
        self.assertEqual(self.sleep.call_args_list[:3], [call(300), call(5), call(600)])
        self.sleep.assert_called_with(300)
        self.assertEqual(len(self.records()), 2)

    def test_outage_message_and_code_share_one_backoff_schedule(self):
        self.get_exif.side_effect = [
            SERVICE_UNAVAILABLE.replace(b'code="201"', b'code="0"'),
            FlickrError("Service unavailable", code=201),
            FlickrError("The Flickr API service is not currently available", code=99),
            xml("123"),
            xml("456"),
        ]
        with self.assertLogs("flickr_api_utils.flickr_exif", level="WARNING") as logs:
            self.invoke()
        self.assertIn("unavailable (0)", logs.output[0])
        self.assertEqual(
            self.sleep.call_args_list[:3], [call(300), call(600), call(1200)]
        )
        self.assertEqual(len(self.records()), 2)

    def test_unrelated_code_zero_error_does_not_trigger_outage_retries(self):
        self.get_exif.side_effect = FlickrError("Other error", code=0)
        self.assertIn("Other error", self.invoke(success=False))
        self.sleep.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_service_unavailable_after_hour_wait_stops_batch(self):
        self.get_exif.side_effect = [SERVICE_UNAVAILABLE] * 6
        error = self.invoke(success=False)
        self.assertIn("201", error)
        self.assertIn("123", error)
        self.assertEqual(
            self.sleep.call_args_list,
            [call(300), call(600), call(1200), call(2400), call(3600)],
        )
        self.assertEqual(
            [request.kwargs["photo_id"] for request in self.get_exif.call_args_list],
            ["123"] * 6,
        )
        self.assertEqual(self.records(), [])

    def test_rate_limit_stops_and_resume_skips_saved_photo(self):
        self.get_exif.side_effect = [
            FlickrError("do_request: Status code 503 received"),
            xml("123"),
            FlickrError("do_request: Status code 429 received"),
        ]
        self.assertIn("429", self.invoke(success=False))
        self.assertAlmostEqual(self.now, 6.1)
        self.assertEqual(self.records(), [("123", xml("123").decode(), None)])
        self.get_exif.side_effect = [xml("456")]
        self.invoke()
        self.assertEqual(self.get_exif.call_count, 4)
        self.assertEqual(self.get_exif.call_args.kwargs["photo_id"], "456")
        self.assertEqual(len(self.records()), 2)
