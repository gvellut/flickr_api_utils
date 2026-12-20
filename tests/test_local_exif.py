from contextlib import closing
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from flickr_api_utils.local import local


class LocalExifTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.enterContext(self.runner.isolated_filesystem())
        self.folder = Path("photos").absolute()
        self.folder.mkdir()
        self.db = Path("cache/local.sqlite")
        self.helper = self.enterContext(patch("exiftool.ExifToolHelper"))
        self.read = self.helper.return_value.__enter__.return_value.get_metadata
        self.read.side_effect = self.metadata

    def invoke(self, *args, success=True):
        result = self.runner.invoke(
            local,
            ["exif", *args],
            env={
                "FAU_LOCAL_PHOTO_FOLDER": "photos",
                "FAU_LOCAL_EXIF_DB": str(self.db),
            },
            standalone_mode=False,
        )
        self.assertEqual(result.exit_code == 0, success, result.exception)
        return str(result.exception)

    def metadata(self, files, params):
        self.assertEqual(params, ["-l", "-G1", "-H"])
        return [
            {
                "SourceFile": file,
                "ExifIFD:CreateDate": {
                    "desc": "Create Date",
                    "id": "0x9004",
                    "val": "2021:05:06 07:08:09+03:00",
                },
            }
            for file in reversed(files)
        ]

    def records(self, db_path=None):
        with closing(sqlite3.connect(db_path or self.db)) as db:
            return {
                path: (json.loads(metadata), date)
                for path, metadata, date in db.execute(
                    "SELECT relative_path, metadata, create_date FROM local_exif"
                )
            }

    def test_recursive_batches_and_resume(self):
        (self.folder / "trip").mkdir()
        paths = ["A.JPG", "trip/A.JPG", "trip/B.raf"]
        for path in [*paths, "trip/B.xmp"]:
            (self.folder / path).touch()
        self.invoke("--batch-size", "2")
        self.helper.assert_called_once_with(common_args=[], check_execute=False)
        self.assertEqual([len(c.args[0]) for c in self.read.call_args_list], [2, 1])
        rows = self.records()
        self.assertCountEqual(rows, paths)
        for path in paths:
            record, date = rows[path]
            self.assertEqual(record["SourceFile"], str(self.folder / path))
            self.assertEqual(record["ExifIFD:CreateDate"]["id"], "0x9004")
            self.assertEqual(date, "2021-05-06 07:08:09")

        self.invoke()
        self.assertEqual(self.helper.call_count, 1)
        (self.folder / "new.png").touch()
        self.invoke()
        self.assertEqual(self.read.call_count, 3)
        self.assertEqual(self.read.call_args.args[0], [str(self.folder / "new.png")])

    def test_explicit_paths_and_missing_or_invalid_dates(self):
        Path("other").mkdir()
        for name in ("a.jpg", "b.jpg"):
            (Path("other") / name).touch()
        self.read.side_effect = None
        self.read.return_value = [
            {"SourceFile": str(Path("other/a.jpg").absolute())},
            {
                "SourceFile": str(Path("other/b.jpg").absolute()),
                "ExifIFD:CreateDate": {"val": "0000:00:00 00:00:00"},
            },
        ]
        self.invoke("--local-photo-folder", "other", "--db", "other.sqlite")
        self.assertFalse(self.db.exists())
        rows = self.records("other.sqlite")
        self.assertEqual(
            {key: row[1] for key, row in rows.items()}, {"a.jpg": None, "b.jpg": None}
        )

    def test_force_updates_successes_and_keeps_failed_rows(self):
        for name in ("a.jpg", "b.jpg"):
            (self.folder / name).touch()
        self.invoke()
        old = self.records()
        (self.folder / "missing.jpg").touch()
        self.read.side_effect = None
        updated = {"SourceFile": str(self.folder / "a.jpg")}
        self.read.return_value = [
            updated,
            {
                "SourceFile": str(self.folder / "b.jpg"),
                "ExifTool:Error": {"val": "Read error"},
            },
        ]
        with self.assertLogs("flickr_api_utils.local_exif", "ERROR"):
            self.assertIn("2 of 3", self.invoke("--force", success=False))
        self.assertEqual(
            self.records(), {"a.jpg": (updated, None), "b.jpg": old["b.jpg"]}
        )

    def test_interruption_preserves_completed_batches(self):
        for name in ("a.jpg", "b.jpg"):
            (self.folder / name).touch()

        def interrupt(files, params):
            if self.read.call_count == 2:
                raise RuntimeError("interrupted")
            return self.metadata(files, params)

        self.read.side_effect = interrupt
        self.assertIn("interrupted", self.invoke("--batch-size", "1", success=False))
        self.assertEqual(len(self.records()), 1)
        self.read.side_effect = self.metadata
        self.invoke()
        self.assertEqual(len(self.read.call_args.args[0]), 1)
        self.assertEqual(len(self.records()), 2)
