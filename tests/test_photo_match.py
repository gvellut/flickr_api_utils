from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import unittest

from click.testing import CliRunner

from flickr_api_utils.photo import photo


def flickr_xml(date, make="", document_id=""):
    return (
        '<rsp stat="ok"><photo>'
        '<exif tagspace="XMP" tag="CreateDate"><raw>2020:03:04 01:02:03</raw></exif>'
        f'<exif tagspace="ExifIFD" tag="CreateDate"><raw>{date}</raw></exif>'
        f'<exif tagspace="IFD0" tag="Make"><raw>{make}</raw></exif>'
        f'<exif tagspace="XMP-xmpMM" tag="DocumentID"><raw>{document_id}</raw></exif>'
        "</photo></rsp>"
    )


class PhotoMatchTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.enterContext(self.runner.isolated_filesystem())
        self.output = Path("results/matches.sqlite")
        self.csv = Path("sample.csv")
        self.env = {
            "FAU_PHOTOS_DB": "backup.sqlite",
            "FAU_EXIF_DB": "flickr.sqlite",
            "FAU_LOCAL_EXIF_DB": "local.sqlite",
            "FAU_MATCH_EXIF_DB": str(self.output),
        }
        with closing(sqlite3.connect("flickr.sqlite", autocommit=True)) as db:
            db.execute(
                "CREATE TABLE flickr_exif (image_id TEXT PRIMARY KEY, raw_xml TEXT)"
            )
            db.executemany(
                "INSERT INTO flickr_exif VALUES (?, ?)",
                [
                    ("11", flickr_xml("2020:03:04 01:02:03.123+02:00")),
                    ("12", flickr_xml("2020:03:04 01:02:04", "SONY", "ABC")),
                    ("13", flickr_xml("2020:03:04 01:02:03", "Nikon")),
                    ("14", flickr_xml("2022:01:02 03:04:05")),
                    ("15", flickr_xml("2021:05:06 07:08:09")),
                    ("16", flickr_xml("0000:00:00 00:00:00")),
                    ("17", "<truncated"),
                ],
            )
        with closing(sqlite3.connect("local.sqlite", autocommit=True)) as db:
            db.execute(
                "CREATE TABLE local_exif (relative_path TEXT PRIMARY KEY, "
                "create_date TEXT, metadata TEXT)"
            )
            db.executemany(
                "INSERT INTO local_exif VALUES (?, ?, ?)",
                [
                    ("trip/a.jpg", "2020-03-04 01:02:03", "{}"),
                    (
                        "trip/b.jpg",
                        "2020-03-04 01:02:04",
                        json.dumps(
                            {
                                "IFD0:Make": {"val": " sony "},
                                "XMP-xmpMM:DocumentID": {"val": "abc"},
                            }
                        ),
                    ),
                    (
                        "other/b.jpg",
                        "2020-03-04 01:02:04",
                        json.dumps({"IFD0:Make": "SONY"}),
                    ),
                    ("undated.jpg", None, "{}"),
                ],
            )

    def invoke(self, *args, success=True):
        result = self.runner.invoke(photo, args, env=self.env, standalone_mode=False)
        self.assertEqual(result.exit_code == 0, success, result.exception)
        return result.output if success else str(result.exception)

    def rows(self, query, path=None):
        with closing(sqlite3.connect(path or self.output)) as db:
            return db.execute(query).fetchall()

    def test_counts_by_flickr_id_and_unmatched_create_year(self):
        counts = self.invoke("match-exif", "--only-date", "--summary")
        self.assertFalse(self.output.exists())
        self.assertEqual(
            counts,
            "Single matches: 2/7\nMultiple matches: 1\nNo match: 4\n"
            "  2021: 1\n  2022: 1\n  Unknown year: 2\n",
        )
        self.assertEqual(self.invoke("match-exif"), counts)
        self.assertEqual(
            self.rows("SELECT flickr_id, path FROM single_match ORDER BY flickr_id"),
            [("11", "trip/a.jpg"), ("13", "trip/a.jpg")],
        )
        self.assertEqual(
            self.rows("SELECT flickr_id, path FROM multiple_match ORDER BY path"),
            [("12", "other/b.jpg"), ("12", "trip/b.jpg")],
        )
        self.assertEqual(
            self.rows("SELECT * FROM no_match ORDER BY flickr_id"),
            [("14",), ("15",), ("16",), ("17",)],
        )

    def test_confirm_checks_make_and_document_id_even_for_single_candidates(self):
        self.invoke("match-exif", "--confirm")
        self.assertEqual(
            self.rows("SELECT * FROM single_match ORDER BY flickr_id"),
            [("11", "trip/a.jpg"), ("12", "trip/b.jpg")],
        )
        self.assertEqual(self.rows("SELECT * FROM multiple_match"), [])
        self.assertIn(("13",), self.rows("SELECT * FROM no_match"))

    def test_existing_database_create_and_overwrite(self):
        self.output.parent.mkdir()
        with closing(sqlite3.connect(self.output, autocommit=True)) as db:
            db.execute("CREATE TABLE previous (id INTEGER)")
        before = self.output.read_bytes()
        error = self.invoke("match-exif", success=False)
        self.assertIn("--create", error)
        self.assertIn("--overwrite", error)
        self.invoke("match-exif", "--create", "--overwrite", success=False)
        self.invoke("match-exif", "--create")
        (new,) = self.output.parent.glob("matches_*.sqlite")
        self.assertEqual(self.rows("SELECT count(*) FROM no_match", new), [(4,)])
        self.assertEqual(self.output.read_bytes(), before)
        self.invoke("match-exif", "--overwrite")
        self.assertCountEqual(
            self.rows("SELECT name FROM sqlite_master WHERE type='table'"),
            [("single_match",), ("multiple_match",), ("no_match",)],
        )

    def test_failed_match_preserves_output_and_protects_inputs(self):
        self.invoke("match-exif")
        before = self.output.read_bytes()
        self.csv.write_text("photo_id\n11\ninvalid\n")
        args = ("match-exif", "--overwrite", "-i", str(self.csv))
        self.assertIn("photo_id", self.invoke(*args, success=False))
        self.assertEqual(self.output.read_bytes(), before)
        for path in ("flickr.sqlite", "local.sqlite", str(self.csv)):
            self.assertIn("separate", self.invoke(*args, "-o", path, success=False))

    def test_sample_deduplicates_ids_and_includes_missing_cache_entries(self):
        self.csv.write_text("photo_id\n")
        args = ("match-exif", "--sample-csv", str(self.csv))
        self.assertIn("0/0", self.invoke(*args, "--summary"))
        self.csv.write_text("photo_id\n11\n11\n99\n")
        self.assertEqual(
            self.invoke(*args),
            "Single matches: 1/2\nMultiple matches: 0\n"
            "No match: 1\n  Unknown year: 1\n",
        )
        self.assertEqual(self.rows("SELECT * FROM no_match"), [("99",)])
        self.assertEqual(
            self.rows("SELECT * FROM single_match"), [("11", "trip/a.jpg")]
        )

    def test_subset_samples_each_utc_upload_year_without_replacement(self):
        with closing(sqlite3.connect("backup.sqlite", autocommit=True)) as db:
            # One photo in 2020, then three starting at midnight UTC in 2021.
            db.executescript(
                """CREATE TABLE photos (
                       photo_id INTEGER PRIMARY KEY, upload_date INTEGER
                   );
                   INSERT INTO photos VALUES
                     (11, 1609459199), (12, 1609459200),
                     (13, 1619459200), (14, 1629459200);"""
            )
        args = ("backup", "subset", "-n", "2", "-o")
        self.invoke(*args, str(self.csv))
        with self.csv.open(newline="") as stream:
            ids = [row["photo_id"] for row in csv.DictReader(stream)]
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)
        self.assertIn("11", ids)
        self.assertLessEqual(set(ids), {"11", "12", "13", "14"})
        self.invoke("match-exif", "-i", str(self.csv))
        matched = self.rows(
            "SELECT flickr_id FROM single_match UNION SELECT flickr_id "
            "FROM multiple_match UNION SELECT flickr_id FROM no_match"
        )
        self.assertCountEqual(ids, [image_id for (image_id,) in matched])
        self.invoke("backup", "subset", "-n", "0", "-o", str(self.csv), success=False)
        self.assertIn("separate", self.invoke(*args, "backup.sqlite", success=False))
