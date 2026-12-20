from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import mock_open, patch
from urllib.parse import parse_qs
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from click.testing import CliRunner, Result
from flickrapi import FlickrAPI
from flickrapi.auth import FlickrAccessToken
from requests import PreparedRequest, Response
from requests.exceptions import Timeout

from flickr_api_utils.__main__ import cli
from flickr_api_utils.backup.flickr import SEARCH_EXTRAS, SEARCH_LIMIT, parse_search_xml
from flickr_api_utils.backup.storage import (
    cli_lock,
    find_coverage,
    open_backup,
    save_page,
)

PHOTO_ID = 55642012242
ALBUM_ID = 72177720336330019
OWNER_ID = "123@N01"


def make_photo(photo_id: int, timestamp: int) -> bytes:
    return (
        f"<photo id='{photo_id}' dateupload = '{timestamp}' title='&#x26;'>"
        "<description><![CDATA[café </photo> here]]></description></photo >"
    ).encode()


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "test.sqlite3"
        self.env = {
            "FAU_PHOTOS_DB": str(self.path),
            "FAU_BACKUP_PHOTO_PAGE_SIZE": "3",
            "FAU_BACKUP_ALBUM_LIST_PAGE_SIZE": "2",
            "FAU_BACKUP_ALBUM_PHOTOS_PAGE_SIZE": "3",
            "FAU_BACKUP_PHOTO_MAX_RETRIES": "2",
            "FAU_BACKUP_PHOTO_RETRY_DELAY": "0",
            "FAU_BACKUP_ALBUM_MAX_RETRIES": "2",
            "FAU_BACKUP_ALBUM_RETRY_DELAY": "0",
        }
        self.enterContext(patch.dict(os.environ, clear=True))
        self.enterContext(patch("flickr_api_utils.__main__.setup_logging"))
        self.enterContext(
            patch("flickr_api_utils.backup.storage.CLI_LOCK_PATH", root / "cli.lock")
        )
        self.enterContext(
            patch(
                "flickr_api_utils.api_auth.open",
                mock_open(read_data='{"key": "test-key", "secret": "test-secret"}'),
            )
        )
        token = FlickrAccessToken(
            "test-token", "test-token-secret", "write", user_nsid=OWNER_ID
        )
        self.client = FlickrAPI(
            "test-key", "test-secret", token=token, format="parsed-json"
        )
        self.client_factory = self.enterContext(
            patch("flickrapi.FlickrAPI", return_value=self.client)
        )
        self.runner = CliRunner()
        self.photos: list[tuple[int, int]] = []
        self.calls: list[tuple[int, int, int]] = []
        self.photo_info_calls: list[int] = []
        self.failures: dict[int, int | BaseException] = {}
        self.snapshot = 100
        self.album_list = [ALBUM_ID + offset for offset in range(5)]
        self.album_titles: dict[int, str] = {}
        self.album_photos = {ALBUM_ID: [PHOTO_ID + offset for offset in range(5)]}
        self.album_videos: dict[int, int] = {}
        self.album_calls: list[tuple[str, int | None, int]] = []

    def send_search(self, request: PreparedRequest, **_kwargs: object) -> Response:
        body = (
            request.body.decode() if isinstance(request.body, bytes) else request.body
        )
        params = parse_qs(body)
        if params["method"] == ["flickr.photos.getInfo"]:
            self.assertEqual(params["format"], ["rest"])
            self.assertIn(b'oauth_token="test-token"', request.headers["Authorization"])
            photo_id = int(params["photo_id"][0])
            self.photo_info_calls.append(photo_id)
            posted = dict(self.photos)[photo_id]
            response = Response()
            response.request = request
            response.url = request.url
            response.status_code = 200
            response._content = (
                f"<rsp stat='ok'><photo id='{photo_id}'>"
                f"<owner nsid='{OWNER_ID}'/>"
                f"<dates posted='{posted}' taken='2000-01-01 00:00:00'/>"
                "</photo></rsp>"
            ).encode()
            return response
        self.assertEqual(params["method"], ["flickr.photos.search"])
        self.assertEqual(params["user_id"], ["me"])
        self.assertEqual(params["sort"], ["date-posted-desc"])
        self.assertEqual(params["format"], ["rest"])
        self.assertEqual(params["extras"], [SEARCH_EXTRAS])
        extras = params["extras"][0].split(",")
        self.assertTrue(
            {"date_upload", "count_faves", "can_download", "sizes", "url_f", "url_6k"}
            <= set(extras)
        )
        self.assertEqual(len(extras), len(set(extras)))
        self.assertIn(b'oauth_token="test-token"', request.headers["Authorization"])
        lower, upper, page, size = (
            int(params[name][0])
            for name in ("min_upload_date", "max_upload_date", "page", "per_page")
        )
        self.calls.append((lower, upper, page))

        failure = self.failures.pop(len(self.calls), None)
        if isinstance(failure, BaseException):
            raise failure
        response = Response()
        response.request = request
        response.url = request.url
        response.status_code = failure or 200
        if failure == 429:
            response.headers["Retry-After"] = "60"
        offset = (page - 1) * size
        results = sorted(
            (
                (photo_id, date)
                for photo_id, date in self.photos
                if lower <= date <= upper
            ),
            key=lambda photo: photo[1],
            reverse=True,
        )[:SEARCH_LIMIT]
        fragments = b"\n".join(
            make_photo(*photo) for photo in results[offset : offset + size]
        )
        response._content = (
            (
                f"<rsp stat='ok'><photos total='{len(results)}' "
                f"perpage='{size}' page='{page}'>"
            ).encode()
            + fragments
            + b"</photos></rsp>"
        )
        return response

    def run_backup(self, *args: str) -> tuple[Result, str]:
        with (
            patch("requests.adapters.HTTPAdapter.send", side_effect=self.send_search),
            patch(
                "flickr_api_utils.backup.photos.time.time",
                return_value=self.snapshot + 1,
            ),
            self.assertLogs("flickr_api_utils.backup") as logs,
        ):
            result = self.runner.invoke(cli, ["backup", "photo", *args], env=self.env)
        return result, "\n".join(logs.output)

    def saved_photos(self) -> list[tuple[int, int, bytes]]:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT photo_id, upload_date, raw_xml FROM photos ORDER BY photo_id"
            ).fetchall()

    def send_album(self, request: PreparedRequest, **_kwargs: object) -> Response:
        body = (
            request.body.decode() if isinstance(request.body, bytes) else request.body
        )
        params = parse_qs(body)
        method = params["method"][0].rsplit(".", 1)[-1]
        self.assertEqual(params["user_id"], [OWNER_ID])
        self.assertEqual(params["format"], ["rest"])
        self.assertNotIn("extras", params)
        self.assertNotIn("primary_photo_extras", params)
        self.assertIn(b'oauth_token="test-token"', request.headers["Authorization"])
        album_id = int(params["photoset_id"][0]) if "photoset_id" in params else None
        page = int(params.get("page", ["1"])[0])
        self.album_calls.append((method, album_id, page))
        failure = self.failures.pop(len(self.album_calls), None)
        if isinstance(failure, BaseException):
            raise failure

        if method == "getInfo":
            total = len(self.album_photos.get(album_id, []))
            videos = self.album_videos.get(album_id, 0)
            title = escape(self.album_titles.get(album_id, "Detail"))
            xml = (
                f"<photoset id='{album_id}' owner='{OWNER_ID}' photos='{total}' "
                f"count_photos='{total - videos}' count_videos='{videos}' "
                "date_create='1735689600'>"
                f"<title>{title}</title></photoset>"
            )
        else:
            size = int(params["per_page"][0])
            if method == "getList":
                self.assertEqual(size, 2)
                self.assertIsNone(album_id)
                ids = self.album_list
                wrapper = "photosets"
                attributes = ""
                items = []
                for item in ids:
                    videos = self.album_videos.get(item, 0)
                    photos = len(self.album_photos.get(item, [])) - videos
                    title = (
                        escape(self.album_titles[item])
                        if item in self.album_titles
                        else "&#x26;"
                    )
                    items.append(
                        f"<photoset id='{item}' photos='{photos}' "
                        f"videos='{videos}' date_create='1735689600'>"
                        f"<title>{title}</title></photoset>"
                    )
            else:
                self.assertEqual(method, "getPhotos")
                self.assertEqual(size, 3)
                ids = self.album_photos.get(album_id, [])
                wrapper = "photoset"
                attributes = f" id='{album_id}'"
                items = [f"<photo id='{item}' title='&#x26;' />" for item in ids]
            offset = (page - 1) * size
            content = "".join(items[offset : offset + size])
            pages = (len(ids) + size - 1) // size
            xml = (
                f"<{wrapper}{attributes} page='{page}' perpage='{size}' "
                f"pages='{pages}' total='{len(ids)}'>"
                f"{content}</{wrapper}>"
            )

        response = Response()
        response.request = request
        response.url = request.url
        response.status_code = failure or 200
        response._content = f"<rsp stat='ok'>{xml}</rsp>".encode()
        return response

    def run_albums(self, *args: str) -> Result:
        self.album_calls.clear()
        with patch("requests.adapters.HTTPAdapter.send", side_effect=self.send_album):
            return self.runner.invoke(cli, ["backup", "album", *args], env=self.env)

    def saved_albums(self) -> dict[int, tuple[int | None, bytes, bytes]]:
        with closing(sqlite3.connect(self.path)) as db:
            return {
                album_id: (position, info, photos)
                for album_id, position, info, photos in db.execute(
                    'SELECT album_id, "order", info, photos FROM albums'
                )
            }

    def saved_album_counts(self) -> dict[int, int | None]:
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("SELECT album_id, photo_count FROM albums"))

    def test_cli_overrides_environment_before_opening_the_backup(self) -> None:
        unused = self.path.with_suffix(".unused")
        self.env.update(
            FAU_PHOTOS_DB=str(unused),
            FAU_BACKUP_PHOTO_REQUEST_TIMEOUT="30",
            FAU_BACKUP_PHOTO_START_ID="invalid",
            FAU_BACKUP_PHOTO_FORCE="1",
        )
        self.photos = [(PHOTO_ID, 90)]
        result, logs = self.run_backup(
            "--db",
            str(self.path),
            "--request-timeout",
            "17",
            "--start-id",
            str(PHOTO_ID),
            "--no-force",
        )
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.client_factory.call_args.kwargs["timeout"], 17)
        self.assertFalse(unused.exists())
        self.assertIn("Added 1 new photos so far.", logs)
        self.assertEqual(self.calls, [(90, 100, 1)])

    def test_invalid_options_do_not_create_a_database(self) -> None:
        for args in [
            ["photo", "--page-size", "501"],
            ["album", "--photos-page-size", "0"],
            ["album", "--list-page-size", "0"],
            ["photo", "--request-timeout", "0"],
            ["album", "--max-retries", "-1"],
            ["photo", "--retry-delay", "-1"],
            ["album", "--log-every", "0"],
        ]:
            with self.subTest(args=args):
                result = self.runner.invoke(cli, ["backup", *args], env=self.env)
                self.assertEqual(result.exit_code, 2, result.output)
        self.client_factory.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_output_commands_use_environment_without_authenticating(self) -> None:
        with open_backup(self.path) as db, db:
            db.execute("INSERT INTO photos VALUES (42, 0, ?)", (b"<photo/>",))
        output = self.path.with_suffix(".xml")
        report = self.path.with_suffix(".toml")
        self.env.update(
            FAU_BACKUP_EXPORT_PHOTO_ID="42",
            FAU_BACKUP_EXPORT_PHOTO_OUTPUT=str(output),
            FAU_BACKUP_SUMMARY_OUTPUT=str(report),
        )
        for args in [["export", "photo"], ["summary"]]:
            result = self.runner.invoke(cli, ["backup", *args], env=self.env)
            self.assertEqual(result.exit_code, 0, result.output)
        self.client_factory.assert_not_called()
        self.assertEqual(output.read_bytes(), b"<photo/>")
        self.assertEqual(tomllib.loads(report.read_text())["photos"]["total"], 1)

    def test_album_cutoff_is_inclusive_and_updates_all_saved_positions(self) -> None:
        first, second, third, fourth, fifth = self.album_list
        self.env["FAU_BACKUP_ALBUM_LOG_EVERY"] = "2"
        with self.assertLogs("flickr_api_utils.backup") as captured:
            result = self.run_albums()
        self.assertEqual(result.exit_code, 0, result.exception)
        logs = "\n".join(captured.output)
        startup = [
            "INFO:flickr_api_utils.backup.albums:Album backup. Reading from Flickr.",
            "INFO:flickr_api_utils.backup.flickr:Albums found 5.",
            "INFO:flickr_api_utils.backup.flickr:Page 1/3.",
        ]
        first_line = captured.output.index(startup[0])
        self.assertEqual(captured.output[first_line : first_line + 3], startup)
        self.assertIn("Page 2/3.", logs)
        self.assertLess(
            logs.index(f"1/5 & ({first}). Created 2025-01-01."),
            logs.index(f"Album photo list 1/2 for '&' ({first})."),
        )
        self.assertIn(f"Album photo list 2/2 for '&' ({first}).", logs)
        self.assertIn(
            "Reached the end. 5 albums in the backup table. Photo lists fetched 5.",
            logs,
        )
        saved = self.saved_albums()
        self.assertEqual(saved[first][0], 0)
        self.assertIn(b"<title>&#x26;</title>", saved[first][1])
        self.assertEqual(
            [
                int(photo.attrib["id"])
                for photo in ElementTree.fromstring(saved[first][2])
            ],
            self.album_photos[first],
        )
        self.assertEqual(saved[second][2], b"<photos></photos>")

        new, beyond = fifth + 1, fifth + 2
        self.album_list = [third, new, first, fifth, second, beyond]
        self.env["FAU_BACKUP_ALBUM_START_ID"] = (
            f"https://www.flickr.com/photos/me/albums/{new}/with/555/?share=1#photo"
        )
        with self.assertLogs("flickr_api_utils.backup.albums") as captured:
            result = self.run_albums()
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertIn(f"2/6 & ({new}). Created 2025-01-01.", "\n".join(captured.output))
        self.assertEqual(
            self.album_calls,
            [("getList", None, page) for page in range(1, 4)] + [("getPhotos", new, 1)],
        )
        saved = self.saved_albums()
        self.assertEqual(
            [saved[album_id][0] for album_id in self.album_list[:-1]], list(range(5))
        )
        self.assertNotIn(fourth, saved)
        self.assertNotIn(beyond, saved)

    def test_interrupted_album_list_keeps_saved_albums_and_positions(self) -> None:
        result = self.run_albums("--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        original = self.saved_albums()

        self.album_list.pop(0)
        self.failures = {2: KeyboardInterrupt()}
        result = self.run_albums("--no-photos")
        self.assertEqual(result.exit_code, 1, result.exception)
        self.assertEqual(self.album_calls, [("getList", None, 1), ("getList", None, 2)])
        self.assertEqual(self.saved_albums(), original)

    def test_empty_album_list_deletes_all_saved_albums(self) -> None:
        result = self.run_albums("--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(set(self.saved_albums()), set(self.album_list))

        self.album_list.clear()
        result = self.run_albums("--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(self.saved_albums(), {})

    def test_single_album_ignores_cutoff_and_fills_photos_with_fresh_count(
        self,
    ) -> None:
        self.env["FAU_BACKUP_ALBUM_START_ID"] = "invalid cutoff"
        self.album_videos[ALBUM_ID] = 2
        result = self.run_albums("--album", str(ALBUM_ID), "--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(self.album_calls, [("getInfo", ALBUM_ID, 1)])
        saved = self.saved_albums()
        self.assertEqual(set(saved), {ALBUM_ID})
        position, info, photos = saved[ALBUM_ID]
        self.assertIsNone(position)
        self.assertIn(b"<title>Detail</title>", info)
        self.assertEqual(photos, b"")
        self.assertEqual(self.saved_album_counts(), {ALBUM_ID: 3})

        result = self.run_albums("--album", str(ALBUM_ID))
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(self.album_calls, [])
        self.assertEqual(self.saved_albums(), saved)

        self.album_photos[ALBUM_ID].append(PHOTO_ID + 5)
        self.failures = {3: KeyboardInterrupt()}
        result = self.run_albums("--album", str(ALBUM_ID), "--with-photos")
        self.assertEqual(result.exit_code, 1, result.exception)
        self.assertEqual(self.saved_albums(), saved)
        self.assertEqual(self.saved_album_counts(), {ALBUM_ID: 3})

        result = self.run_albums("--album", str(ALBUM_ID), "--with-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(
            self.album_calls,
            [
                ("getInfo", ALBUM_ID, 1),
                ("getPhotos", ALBUM_ID, 1),
                ("getPhotos", ALBUM_ID, 2),
            ],
        )
        new_position, new_info, photos = self.saved_albums()[ALBUM_ID]
        self.assertEqual((new_position, new_info), (position, info))
        self.assertTrue(photos)
        self.assertEqual(self.saved_album_counts(), {ALBUM_ID: 4})

    def test_forced_single_album_refreshes_data_without_updating_positions(
        self,
    ) -> None:
        first, second, *_ = self.album_list
        self.env["FAU_BACKUP_ALBUM_START_ID"] = str(second)
        result = self.run_albums()
        self.assertEqual(result.exit_code, 0, result.exception)
        before = self.saved_albums()
        self.assertEqual(set(before), {first, second})

        self.album_list[:2] = [second, first]
        self.album_photos[second] = [PHOTO_ID]
        result = self.run_albums("--album", str(second), "--force", "--with-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(
            self.album_calls, [("getInfo", second, 1), ("getPhotos", second, 1)]
        )
        saved = self.saved_albums()
        self.assertEqual(saved[first], before[first])
        self.assertEqual(saved[second][0], 1)
        self.assertIn(b"<title>Detail</title>", saved[second][1])
        self.assertIn(f"id='{PHOTO_ID}'".encode(), saved[second][2])
        self.assertEqual(self.saved_album_counts(), {first: 5, second: 1})

        self.album_videos[first] = 3
        result = self.run_albums("--album", str(first), "--no-photos", "--force")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(self.album_calls, [("getInfo", first, 1)])
        position, info, photos = self.saved_albums()[first]
        self.assertEqual(position, 0)
        self.assertIn(b"<title>Detail</title>", info)
        self.assertEqual(photos, before[first][2])
        self.assertEqual(self.saved_album_counts(), {first: 2, second: 1})

    def test_album_photo_passes_match_a_normal_backup(self) -> None:
        self.album_list = self.album_list[:2]
        first, second = self.album_list
        result = self.run_albums()
        self.assertEqual(result.exit_code, 0, result.exception)
        expected = self.saved_albums()

        self.path = self.path.with_suffix(".staged.sqlite3")
        self.env["FAU_PHOTOS_DB"] = str(self.path)
        result = self.run_albums("--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(self.album_calls, [("getList", None, 1)])
        self.assertEqual(
            self.saved_albums(),
            {
                album_id: (index, info, b"")
                for album_id, (index, info, _) in expected.items()
            },
        )

        result = self.run_albums("--with-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(
            self.album_calls,
            [
                ("getList", None, 1),
                ("getPhotos", first, 1),
                ("getPhotos", first, 2),
                ("getPhotos", second, 1),
            ],
        )
        self.assertEqual(self.saved_albums(), expected)

        new = second + 1
        self.album_list.append(new)
        self.album_videos[first] = 1
        with self.assertLogs("flickr_api_utils.backup") as captured:
            result = self.run_albums("--with-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        logs = "\n".join(captured.output)
        self.assertEqual(logs.count("Count-only refreshes"), 1)
        self.assertLess(
            logs.index("Count-only refreshes 2."),
            logs.index(f"3/3 & ({new}). Created 2025-01-01."),
        )
        self.assertIn(
            "Reached the end. 3 albums in the backup table. Photo lists fetched 1.",
            logs,
        )
        self.assertEqual(
            self.album_calls,
            [("getList", None, 1), ("getList", None, 2), ("getPhotos", new, 1)],
        )
        saved = self.saved_albums()
        self.assertEqual(saved[new][2], b"<photos></photos>")
        self.assertEqual(saved[first], expected[first])
        self.assertEqual(saved[second], expected[second])
        self.assertEqual(self.saved_album_counts(), {first: 4, second: 0, new: 0})

        self.album_videos[first] = 2
        with self.assertLogs("flickr_api_utils.backup.albums") as captured:
            result = self.run_albums("--album", str(first), "--with-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertIn(
            "Count-only refreshes 1.\n"
            "INFO:flickr_api_utils.backup.albums:Reached the end.",
            "\n".join(captured.output),
        )
        self.assertEqual(self.album_calls, [("getInfo", first, 1)])
        self.assertEqual(self.saved_albums(), saved)
        self.assertEqual(self.saved_album_counts(), {first: 3, second: 0, new: 0})

    def test_backup_summary_exports_flickr_order_and_utc_upload_months(self) -> None:
        first, second = self.album_list[:2]
        self.album_list = [second, first]
        self.album_videos[first] = 2
        result = self.run_albums("--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)

        self.album_videos[first] = 1
        result = self.run_albums("--with-photos")
        self.assertEqual(result.exit_code, 0, result.exception)

        unpositioned = second + 1
        self.album_photos[unpositioned] = [PHOTO_ID]
        result = self.run_albums("--album", str(unpositioned), "--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)

        may = int(datetime(2026, 5, 1, tzinfo=UTC).timestamp())
        with open_backup(self.path) as db, db:
            db.executemany(
                "INSERT INTO photos VALUES (?, ?, ?)",
                [(1, may - 1, b""), (2, may, b""), (3, may + 1, b"")],
            )

        output = self.path.with_suffix(".toml")
        expected = {
            "albums": [
                {
                    "id": second,
                    "title": "&",
                    "photo_count": 0,
                    "photo_list_saved": True,
                },
                {"id": first, "title": "&", "photo_count": 4, "photo_list_saved": True},
                {
                    "id": unpositioned,
                    "title": "Detail",
                    "photo_count": 1,
                    "photo_list_saved": False,
                },
            ],
            "photos": {"total": 3, "by_month": {"2026-05": 2, "2026-04": 1}},
        }
        # Exercise both the persisted counts and the read-only fallback for old backups.
        for has_column in (True, False):
            if not has_column:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("ALTER TABLE albums DROP COLUMN photo_count")
                expected["albums"][1]["photo_count"] = 3
            original = self.path.read_bytes()
            with (
                patch("requests.adapters.HTTPAdapter.send") as send,
                self.assertLogs("flickr_api_utils.backup.summary") as logs,
            ):
                result = self.runner.invoke(
                    cli, ["backup", "summary", "-o", str(output)], env=self.env
                )
                send.assert_not_called()
            self.assertEqual(result.exit_code, 0, result.output)
            report = tomllib.loads(output.read_text())
            self.assertEqual(report, expected)
            self.assertEqual(list(report["photos"]["by_month"]), ["2026-05", "2026-04"])
            self.assertEqual(self.path.read_bytes(), original)
            self.assertIn(
                f"Reading SQLite backup at {self.path.resolve()}", logs.output[0]
            )
            self.assertIn(
                f"Writing backup summary to {output.resolve()}", logs.output[1]
            )

        result = self.run_albums("--album", str(first), "--force", "--no-photos")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(
            self.saved_album_counts(), {first: 4, second: None, unpositioned: None}
        )

    def test_backup_summary_handles_missing_and_empty_backups(self) -> None:
        output = self.path.with_suffix(".toml")
        args = ["backup", "summary", "--output", str(output)]
        result = self.runner.invoke(cli, args, env=self.env)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("No backup database", result.output)
        self.assertFalse(self.path.exists())
        self.assertFalse(output.exists())

        with open_backup(self.path):
            pass
        original = self.path.read_bytes()
        result = self.runner.invoke(
            cli, ["backup", "summary", "-o", str(self.path)], env=self.env
        )
        self.assertEqual(result.exit_code, 1)
        self.assertIn("must be separate from the backup database", result.output)
        self.assertEqual(self.path.read_bytes(), original)

        result = self.runner.invoke(cli, args, env=self.env)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(
            tomllib.loads(output.read_text()),
            {"albums": [], "photos": {"total": 0, "by_month": {}}},
        )

    def test_backup_export_preserves_the_saved_xml_bytes(self) -> None:
        photo = make_photo(PHOTO_ID, 42)
        info = f"<photoset id='{ALBUM_ID}'><title>&#x26;</title></photoset>".encode()
        members = b"<photos>\r\n" + photo + b"\r\n</photos>"
        metadata_only = (
            f"<photoset id='{ALBUM_ID + 1}'><title>Metadata only</title></photoset>"
        ).encode()
        with open_backup(self.path) as db, db:
            db.execute("INSERT INTO photos VALUES (?, ?, ?)", (PHOTO_ID, 42, photo))
            db.executemany(
                "INSERT INTO albums (album_id, info, photos) VALUES (?, ?, ?)",
                [(ALBUM_ID, info, members), (ALBUM_ID + 1, metadata_only, b"")],
            )
        before = self.path.read_bytes()
        output = self.path.with_suffix(".xml")
        for kind, record_id, expected in [
            ("photo", PHOTO_ID, photo),
            ("album", ALBUM_ID, info + b"\n======\n" + members),
            ("album", ALBUM_ID + 1, metadata_only + b"\n======\n"),
        ]:
            with (
                self.subTest(kind=kind, record_id=record_id),
                patch("requests.adapters.HTTPAdapter.send") as send,
            ):
                result = self.runner.invoke(
                    cli,
                    ["backup", "export", kind, str(record_id), "-o", str(output)],
                    env=self.env,
                )
                self.assertEqual(result.exit_code, 0, (result.output, result.exception))
                self.assertEqual(output.read_bytes(), expected)
                send.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_backup_export_requires_output_and_protects_existing_files(self) -> None:
        with open_backup(self.path):
            pass
        before = self.path.read_bytes()
        output = self.path.with_suffix(".xml")
        output.write_bytes(b"previous export")
        for kind, record_id in [("photo", PHOTO_ID), ("album", ALBUM_ID)]:
            with self.subTest(kind=kind):
                args = ["backup", "export", kind, str(record_id)]
                result = self.runner.invoke(cli, args, env=self.env)
                self.assertEqual(result.exit_code, 2)
                self.assertIn("Missing option '-o' / '--output'", result.output)
                result = self.runner.invoke(
                    cli, [*args, "--output", str(output)], env=self.env
                )
                self.assertEqual(result.exit_code, 1)
                self.assertIn(f"No {kind} with ID {record_id}", result.output)
                for protected in [self.path, Path(f"{self.path}-wal")]:
                    result = self.runner.invoke(
                        cli, [*args, "--output", str(protected)], env=self.env
                    )
                    self.assertEqual(result.exit_code, 1)
                    self.assertIn(
                        "must be separate from the backup database", result.output
                    )
        self.assertEqual(output.read_bytes(), b"previous export")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(Path(f"{self.path}-wal").exists())

    def test_album_cli_mode_overrides_environment(self) -> None:
        self.env.update(
            FAU_BACKUP_ALBUM_ID=str(ALBUM_ID),
            FAU_BACKUP_ALBUM_NO_PHOTOS="1",
        )
        result = self.run_albums("--with-photos")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(
            self.album_calls,
            [
                ("getInfo", ALBUM_ID, 1),
                ("getPhotos", ALBUM_ID, 1),
                ("getPhotos", ALBUM_ID, 2),
            ],
        )
        self.assertTrue(self.saved_albums()[ALBUM_ID][2])

    def test_album_photo_flags_are_mutually_exclusive(self) -> None:
        result = self.run_albums("--no-photos", "--with-photos")
        self.assertEqual(result.exit_code, 2, result.exception)
        self.assertIn(
            "Error: Use either --no-photos or --with-photos.",
            result.stderr,
        )
        self.assertEqual(self.album_calls, [])

    def test_exhausted_album_page_retries_report_one_error(self) -> None:
        send_album = self.send_album

        def send(request: PreparedRequest, **kwargs: object) -> Response:
            response = send_album(request, **kwargs)
            if self.album_calls[-1] == ("getPhotos", ALBUM_ID, 1):
                entry = f"<photo id='{PHOTO_ID}' title='&#x26;' />".encode()
                response._content = response.content.replace(entry, b"", 1)
            return response

        with (
            patch.object(self, "send_album", side_effect=send),
            self.assertLogs("flickr_api_utils.backup.flickr", "WARNING") as logs,
        ):
            result = self.run_albums("--album", str(ALBUM_ID))
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(sum("Retrying" in line for line in logs.output), 2)
        self.assertEqual(result.stderr.count("Error:"), 1)
        self.assertIn(
            f"Flickr request failed for album {ALBUM_ID} photos, page 1:",
            result.stderr,
        )

    def test_interrupted_force_keeps_full_album_then_replaces_it_on_retry(self) -> None:
        self.album_list = [ALBUM_ID]
        result = self.run_albums()
        self.assertEqual(result.exit_code, 0, result.exception)
        original = self.saved_albums()[ALBUM_ID]
        self.album_photos[ALBUM_ID] = [PHOTO_ID + offset for offset in [6, 4, 5, 3]]
        self.failures = {3: KeyboardInterrupt()}
        with self.assertLogs("flickr_api_utils.backup.albums") as logs:
            result = self.run_albums("--force")
        self.assertEqual(result.exit_code, 1, result.exception)
        self.assertEqual(self.saved_albums()[ALBUM_ID], original)
        self.assertIn(
            "Stopped. 1 albums in the backup table. Photo lists fetched 0.",
            "\n".join(logs.output),
        )

        result = self.run_albums("--force")
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertEqual(
            [
                int(photo.attrib["id"])
                for photo in ElementTree.fromstring(self.saved_albums()[ALBUM_ID][2])
            ],
            self.album_photos[ALBUM_ID],
        )

    def test_backup_calls_are_recorded_separately_even_on_failure(self) -> None:
        self.failures = {1: 429}
        result = self.run_albums()
        self.assertEqual(result.exit_code, 1, result.exception)
        with closing(sqlite3.connect(self.path)) as db:
            query = "SELECT backup_type, last_called_at FROM backup_runs"
            timestamps = dict(db.execute(query))
            self.assertIsInstance(timestamps["albums"], int)
            self.assertIsNone(timestamps["photos"])
            result, logs = self.run_backup()
            self.assertEqual(result.exit_code, 0, (result.exception, logs))
            self.assertIn("No uploads on this page.", logs)
            self.assertIn("Reached the end. 0 photos", logs)
            self.assertIn("Last processed upload none.", logs)
            updated = dict(db.execute(query))
        self.assertEqual(updated["albums"], timestamps["albums"])
        self.assertIsInstance(updated["photos"], int)

    def test_resume_skips_committed_dates_and_keeps_original_xml(self) -> None:
        self.env["FAU_BACKUP_PHOTO_LOG_TIME"] = "1"
        self.env["FAU_BACKUP_PHOTO_LOG_EVERY"] = "2"
        self.photos = [
            (PHOTO_ID + index, date)
            for index, date in enumerate([99, 98, 98, 97, 96, 95, 94])
        ]
        # Simulate Ctrl-C before response three and new uploads before restarting.
        with (
            patch(
                "requests.adapters.HTTPAdapter.send",
                side_effect=self.send_interruptible_search,
            ),
            patch("flickr_api_utils.backup.photos.time.time", return_value=101),
            self.assertLogs("flickr_api_utils.backup") as interrupted_logs,
        ):
            interrupted = self.runner.invoke(cli, ["backup", "photo"], env=self.env)
        self.assertEqual(interrupted.exit_code, 1, interrupted.exception)
        self.assertEqual(len(self.saved_photos()), 4)
        logs = "\n".join(interrupted_logs.output)
        self.assertIn(
            "Uploads [1970-01-01 00:01:39 - 1970-01-01 00:01:38].",
            logs,
        )
        self.assertNotIn("already saved", logs)
        self.assertIn(
            "Stopped. 4 photos in the backup table. "
            "Processed 6 records across 2 backup pages. Added 4 new photos. "
            "Last processed upload 1970-01-01 00:01:37.",
            logs,
        )

        self.photos.extend(
            [(PHOTO_ID + 10, 101), (PHOTO_ID + 11, 99), (PHOTO_ID + 12, 110)]
        )
        self.snapshot = 109
        self.calls.clear()
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(99, 109, 1), (0, 97, 1), (0, 95, 1)])
        self.assertIn("Startup recheck. Added 2 new photos so far.", logs)
        self.assertIn("Page 1. Added 4 new photos so far.", logs)
        self.assertEqual(
            self.saved_photos(),
            sorted(
                (photo_id, date, make_photo(photo_id, date))
                for photo_id, date in self.photos
                if date <= 109
            ),
        )

        self.calls.clear()
        self.snapshot = 111
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(101, 111, 1)])
        self.assertNotIn("Page 1", logs)
        self.assertIn("Startup recheck. Added 1 new photos so far.", logs)
        self.assertIn(
            "Skipped already backed-up range "
            "[1970-01-01 00:01:40 - 1970-01-01 00:00:00]. "
            "First saved upload in range 1970-01-01 00:01:39.",
            logs,
        )
        self.assertEqual(len(self.saved_photos()), len(self.photos))

        self.env["FAU_BACKUP_PHOTO_LOG_TIME"] = "0"
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertNotIn("Page 1", logs)
        self.assertIn("Skipped already backed-up range [1970-01-01].", logs)
        self.assertIn(
            "Processed 0 records across 0 backup pages. Added 0 new photos.", logs
        )
        self.assertNotIn("First skipped", logs)
        self.assertNotIn("First saved upload", logs)

    def test_first_backup_page_is_numbered_after_the_startup_recheck(self) -> None:
        self.photos = [(PHOTO_ID, 90), (PHOTO_ID + 1, 89)]
        with open_backup(self.path) as db, db:
            db.execute(
                "INSERT INTO photos VALUES (?, ?, ?)",
                (PHOTO_ID, 90, make_photo(PHOTO_ID, 90)),
            )

        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(90, 100, 1), (0, 89, 1)])
        self.assertIn(
            "Page 1. Added 1 new photos so far. Uploads [1970-01-01].",
            logs,
        )
        self.assertNotIn("Startup recheck", logs)
        self.assertNotIn("Skipped already backed-up range", logs)

    def test_force_refreshes_covered_photos_and_logs_processed_records(self) -> None:
        self.photos = [(PHOTO_ID, 90), (PHOTO_ID + 1, 80)]
        with open_backup(self.path) as db, db:
            db.execute("INSERT INTO photos VALUES (?, ?, ?)", (PHOTO_ID, 90, b"old"))
            db.execute("INSERT INTO covered_upload_dates VALUES (100, 0)")

        result, logs = self.run_backup("--force")
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(0, 100, 1)])
        self.assertIn("Page 1. Processed 2 records so far.", logs)
        self.assertIn(
            "Processed 2 records across 1 backup pages. Added 1 new photos.", logs
        )
        self.assertNotIn("Skipped already backed-up range", logs)
        self.assertEqual(
            self.saved_photos(),
            [
                (photo_id, date, make_photo(photo_id, date))
                for photo_id, date in self.photos
            ],
        )

    def test_photo_start_accepts_ids_and_urls_and_includes_the_whole_second(
        self,
    ) -> None:
        self.photos = [
            (PHOTO_ID + index, date)
            for index, date in enumerate([95, 90, 85, 85, 85, 84])
        ]
        cutoff_id = PHOTO_ID + 2
        for index, cutoff in enumerate(
            [
                cutoff_id,
                f"https://www.flickr.com/photos/me/{cutoff_id}/in/photostream/?share=1",
            ]
        ):
            with self.subTest(cutoff=cutoff):
                self.path = self.path.with_suffix(f".{index}.sqlite3")
                self.env["FAU_PHOTOS_DB"] = str(self.path)
                self.calls.clear()
                self.photo_info_calls.clear()
                result, logs = self.run_backup("--start-id", str(cutoff))
                self.assertEqual(result.exit_code, 0, (result.exception, logs))
                self.assertEqual(self.photo_info_calls, [cutoff_id])
                self.assertEqual(self.calls, [(85, 100, 1), (85, 85, 1)])
                self.assertEqual(
                    [(photo_id, date) for photo_id, date, _ in self.saved_photos()],
                    self.photos[:-1],
                )
                with open_backup(self.path) as db:
                    self.assertEqual(find_coverage(db, 85), (85, 100))
                    self.assertIsNone(find_coverage(db, 84))

    def test_rejects_flickr_short_links_for_photos_and_albums(self) -> None:
        photo_link = "https://flic.kr/p/7Afjsu"
        album_link = "https://flic.kr/s/aBcd"
        self.env["FAU_BACKUP_PHOTO_START_ID"] = photo_link
        with patch("requests.adapters.HTTPAdapter.send") as send:
            for args in [
                ["backup", "photo"],
                ["backup", "album", "--album", album_link],
            ]:
                with self.subTest(args=args):
                    result = self.runner.invoke(cli, args, env=self.env)
                    self.assertEqual(result.exit_code, 2, result.output)
            send.assert_not_called()

    def test_photo_start_limits_rechecks_coverage_skips_and_force(self) -> None:
        self.photos = [(PHOTO_ID, 80), (PHOTO_ID + 1, 85), (PHOTO_ID + 2, 95)]
        with open_backup(self.path) as db, db:
            db.execute("INSERT INTO photos VALUES (?, ?, ?)", (PHOTO_ID, 80, b"old"))
            db.execute("INSERT INTO covered_upload_dates VALUES (80, 0)")
        self.env["FAU_BACKUP_PHOTO_START_ID"] = str(PHOTO_ID + 1)
        self.env["FAU_BACKUP_PHOTO_LOG_TIME"] = "1"

        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(85, 100, 1)])
        self.assertEqual(len(self.saved_photos()), 3)

        self.calls.clear()
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(95, 100, 1)])
        self.assertIn(
            "Skipped already backed-up range "
            "[1970-01-01 00:01:34 - 1970-01-01 00:01:25].",
            logs,
        )

        self.calls.clear()
        self.env["FAU_BACKUP_PHOTO_START_ID"] = str(PHOTO_ID + 2)
        result, logs = self.run_backup("--force")
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(self.calls, [(95, 100, 1)])
        self.assertEqual(self.photo_info_calls, [PHOTO_ID + 1])
        self.assertEqual(self.saved_photos()[0], (PHOTO_ID, 80, b"old"))

    def send_interruptible_search(
        self, request: PreparedRequest, **kwargs: object
    ) -> Response:
        if len(self.calls) == 2:
            raise KeyboardInterrupt
        return self.send_search(request, **kwargs)

    def test_pages_through_a_shared_second(self) -> None:
        self.photos = [(PHOTO_ID + index, 90) for index in range(7)] + [
            (PHOTO_ID + 7, 80)
        ]
        self.env["FAU_BACKUP_PHOTO_LOG_EVERY"] = "2"
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(
            self.calls,
            [
                (0, 100, 1),
                (0, 90, 1),
                (90, 90, 1),
                (90, 90, 2),
                (90, 90, 3),
                (0, 89, 1),
            ],
        )
        self.assertEqual(len(self.saved_photos()), len(self.photos))
        self.assertEqual(logs.count("Page "), 4)
        self.assertNotIn("already saved", logs)
        self.assertIn("Page 1.", logs)
        self.assertIn("Page 2.", logs)
        self.assertIn("Page 4 (Flickr page 2).", logs)
        self.assertIn(
            "Page 6. Added 8 new photos so far. Uploads [1970-01-01].",
            logs,
        )
        self.assertIn(
            "Reached the end. 8 photos in the backup table. "
            "Processed 14 records across 6 backup pages. Added 8 new photos. "
            "Last processed upload 1970-01-01.",
            logs,
        )

    def test_walks_past_flickr_search_cap(self) -> None:
        self.photos = [
            (PHOTO_ID + index, index + 1) for index in range(SEARCH_LIMIT + 22)
        ]
        self.snapshot = len(self.photos) + 1
        self.env["FAU_BACKUP_PHOTO_PAGE_SIZE"] = "500"
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 0, (result.exception, logs))
        self.assertEqual(len(self.calls), 9)
        self.assertEqual(len(self.saved_photos()), len(self.photos))

    def test_reports_search_cap_if_every_result_shares_one_second(self) -> None:
        self.photos = [(PHOTO_ID + index, 90) for index in range(SEARCH_LIMIT + 1)]
        self.env["FAU_BACKUP_PHOTO_PAGE_SIZE"] = "500"
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 1)
        self.assertIn(
            "Upload second 90 reached Flickr's 4,000-result search cap",
            result.stderr,
        )
        self.assertEqual(len(self.saved_photos()), 500)
        with open_backup(self.path) as db:
            self.assertIsNone(find_coverage(db, 90))

    def test_retry_then_stop_on_rate_limit_preserves_commits(self) -> None:
        self.photos = [(PHOTO_ID + index, 90 - index) for index in range(5)]
        self.env["FAU_BACKUP_PHOTO_LOG_EVERY"] = "1"
        self.failures = {1: Timeout("temporary error"), 3: 429}
        result, logs = self.run_backup()
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Retrying", logs)
        self.assertIn("Flickr API rate limit reached (Retry-After: 60)", result.stderr)
        self.assertEqual(logs.count("Page "), 1)
        self.assertIn("Stopped. 3 photos in the backup table.", logs)
        self.assertEqual(self.calls, [(0, 100, 1), (0, 100, 1), (0, 88, 1)])
        self.assertEqual(len(self.saved_photos()), 3)

    def test_lock_rejects_second_runner_before_any_search(self) -> None:
        other_db_env = self.env | {
            "FAU_PHOTOS_DB": str(self.path.with_suffix(".other"))
        }
        with cli_lock(), patch("requests.adapters.HTTPAdapter.send") as send:
            for args in [
                ["backup", "photo"],
                ["backup", "album"],
            ]:
                result = self.runner.invoke(cli, args, env=other_db_env)
                self.assertEqual(result.exit_code, 1)
                self.assertIn("already running", result.output)
            send.assert_not_called()
        self.assertFalse(Path(other_db_env["FAU_PHOTOS_DB"]).exists())

    def test_preserves_backup_account_in_existing_database(self) -> None:
        with open_backup(self.path) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT name FROM sqlite_schema WHERE name = 'backup_account'"
                ).fetchone()
            )
            with db:
                db.execute(
                    "CREATE TABLE backup_account "
                    "(id INTEGER PRIMARY KEY, owner_id TEXT NOT NULL)"
                )
                db.execute("INSERT INTO backup_account VALUES (1, ?)", (OWNER_ID,))

        with open_backup(self.path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT owner_id FROM backup_account WHERE id = 1"
                ).fetchone(),
                (OWNER_ID,),
            )

    def test_page_and_coverage_roll_back_together(self) -> None:
        with open_backup(self.path) as db:
            db.executescript("""
                CREATE TRIGGER fail_coverage BEFORE INSERT ON covered_upload_dates
                BEGIN SELECT RAISE(ABORT, 'test failure'); END;
            """)
            db.commit()
            fragment = make_photo(PHOTO_ID, 5)
            page = parse_search_xml(
                b"<rsp stat='ok'><photos total='1' perpage='3' page='1'>"
                + fragment
                + b"</photos></rsp>"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                save_page(db, page.photos, (0, 10))
            self.assertIsNone(find_coverage(db, 10))
        self.assertEqual(self.saved_photos(), [])
