from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from click.testing import CliRunner
from flickrapi import FlickrError
import requests

from flickr_api_utils.album import album
from flickr_api_utils.flickr import flickr
from flickr_api_utils.photo import photo

SIGNED = "https://live.staticflickr.com/1/12_secret_o.JPG?s=abc%2Bdef"


def response(status=200):
    result = requests.Response()
    result.status_code = status
    result.raw = BytesIO(b"original with EXIF")
    return result


class FlickrDownloadTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.enterContext(self.runner.isolated_filesystem())
        self.csv = Path("sample.csv")
        self.csv.write_text("photo_id\n12\n12\n")
        self.auth = self.enterContext(patch("flickr_api_utils.flickr.auth_flickr"))
        self.sizes = self.auth.return_value.photos.getSizes
        self.sizes.return_value = {
            "sizes": {
                "size": [
                    {"label": "Medium", "source": "preview"},
                    {"label": "Original", "source": SIGNED},
                ]
            }
        }
        self.get = self.enterContext(patch("requests.Session.get"))
        self.get.return_value = response()
        self.sleep = self.enterContext(patch("flickr_api_utils.flickr.sleep"))

    def invoke(self, *args, success=True):
        result = self.runner.invoke(
            flickr, ["download", "-i", str(self.csv), *args], standalone_mode=False
        )
        self.assertEqual(result.exit_code == 0, success, result.exception)
        return str(result.exception)

    def test_signed_original_verbatim_deduplicated_and_resumable(self):
        for _ in range(2):
            self.invoke("--output-dir", "photos")
        self.auth.assert_called_once_with(use_cached_token=True)
        self.sizes.assert_called_once_with(photo_id="12")
        self.get.assert_called_once_with(SIGNED, timeout=(10, 60), stream=True)
        self.assertEqual(Path("photos/12.JPG").read_bytes(), b"original with EXIF")

    def test_invalid_subset_rejected_before_authentication(self):
        for data in ("image_id\n12\n", "photo_id\n12\n../13\n", "photo_id\n"):
            self.csv.write_text(data)
            self.invoke(success=False)
        self.auth.assert_not_called()
        self.assertFalse(Path("downloads").exists())

    def test_missing_original_continues_and_reports_failure(self):
        self.csv.write_text("photo_id\n11\n12\n")
        self.sizes.side_effect = [
            {"sizes": {"size": [{"label": "Medium", "source": "preview"}]}},
            self.sizes.return_value,
        ]
        with self.assertLogs("flickr_api_utils.flickr", "ERROR"):
            self.assertIn("1 of 2", self.invoke("-o", "photos", success=False))
        self.get.assert_called_once_with(SIGNED, timeout=(10, 60), stream=True)
        self.assertEqual(list(Path("photos").iterdir()), [Path("photos/12.JPG")])

    def test_interrupted_transfer_leaves_no_partial_file(self):
        def interrupted(chunk_size):
            yield b"partial"
            raise requests.Timeout()

        self.get.return_value.iter_content = interrupted
        with self.assertLogs("flickr_api_utils.flickr", "WARNING"):
            self.assertIn("1 of 1", self.invoke(success=False))
        self.assertEqual(list(Path("downloads").iterdir()), [])
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(5), call(5)])
        self.sizes.assert_called_once_with(photo_id="12")

    def test_rate_limit_stops_immediately_on_api_or_file_request(self):
        self.csv.write_text("photo_id\n12\n13\n")
        self.sizes.side_effect = FlickrError("Status code 429")
        self.assertIn("429", self.invoke(success=False))
        self.get.assert_not_called()
        self.sizes.side_effect = None
        self.get.return_value = response(429)
        self.assertIn("429", self.invoke(success=False))
        self.assertEqual(self.sizes.call_args_list, [call(photo_id="12")] * 2)
        self.assertEqual(self.get.call_count, 1)
        self.sleep.assert_not_called()


class AlbumDownloadTests(unittest.TestCase):
    def test_album_download_preserves_date_naming_and_inclusive_range(self):
        runner = CliRunner()
        self.assertNotIn("download", photo.commands)
        with (
            runner.isolated_filesystem(),
            patch("flickr_api_utils.album.auth_flickr") as auth,
            patch("flickr_api_utils.album.get_photos") as photos,
            patch("requests.get") as get,
        ):
            photos.return_value = [
                SimpleNamespace(id=i, datetaken="2022-01-02 03:04:05", url_o=f"url-{i}")
                for i in ("11", "12", "13")
            ]
            get.return_value.content = b"album photo"
            result = runner.invoke(
                album,
                [
                    "download",
                    "--album",
                    "https://www.flickr.com/photos/user/albums/123",
                    "--start-id",
                    "12",
                    "--end-id",
                    "12",
                    "--output",
                    "album",
                ],
            )
            self.assertEqual(result.exit_code, 0, result.exception)
            photos.assert_called_once_with(auth.return_value, "123", privacy_filter=3)
            get.assert_called_once_with("url-12")
            self.assertEqual(
                Path("album/20220102_030405_12.jpg").read_bytes(), b"album photo"
            )
