"""Match each cached Flickr photo to local candidates by indexed EXIF date."""

from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import click

from .backup.subset import read_subset
from .local_exif import normalize_create_date

logger = logging.getLogger(__name__)

CREATE_DATE = "ExifIFD:CreateDate"
MAKE = "IFD0:Make"
DOCUMENT_ID = "XMP-xmpMM:DocumentID"
# Keep time comparisons at CreateDate precision, even during confirmation.
CONFIRM_FIELDS = (MAKE, DOCUMENT_ID)

SCHEMA = """
CREATE TABLE single_match (
    flickr_id TEXT PRIMARY KEY NOT NULL,
    path TEXT NOT NULL
);
CREATE TABLE multiple_match (
    flickr_id TEXT NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY (flickr_id, path)
);
CREATE TABLE no_match (flickr_id TEXT PRIMARY KEY NOT NULL);
"""


@contextmanager
def _results_db(
    output: Path | None,
    inputs: list[Path],
    *,
    create: bool,
    overwrite: bool,
) -> Iterator[sqlite3.Connection | None]:
    if output is None:
        yield None
        return

    if output.exists() and create:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        output = output.with_name(f"{output.stem}_{stamp}{output.suffix}")
    if output.is_symlink() or (output.exists() and not output.is_file()):
        raise click.ClickException(f"Expected a regular output file at {output}.")
    if output.exists() and not overwrite:
        raise click.ClickException(
            f"{output} exists. Use --create for a new file or --overwrite to replace."
        )
    if output.exists() and any(output.samefile(path) for path in inputs):
        raise click.ClickException(
            "The match database must be separate from its inputs."
        )

    # Never replace an active SQLite journal or inherit one from an earlier run.
    for suffix in ("-journal", "-wal", "-shm"):
        if Path(f"{output}{suffix}").exists() or any(
            output.resolve() == Path(f"{path.resolve()}{suffix}") for path in inputs
        ):
            raise click.ClickException(f"SQLite sidecar conflict at {output}.")

    # Build a fresh database beside the destination. A failed match must leave
    # the previous output intact, even when replacing all of its tables.
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        path = Path(temp) / "matches.sqlite"
        with closing(sqlite3.connect(path, autocommit=False)) as db, db:
            db.executescript(SCHEMA)
            yield db
        if not overwrite:
            # Reserve the name exclusively in case another run just finished.
            output.touch(exist_ok=False)
        path.replace(output)
    logger.info("Saved matches to %s", output)


def _flickr_rows(
    db: sqlite3.Connection, sample_csv: Path | None
) -> Iterator[tuple[str, str | None]]:
    if sample_csv is None:
        yield from db.execute("SELECT image_id, raw_xml FROM flickr_exif")
        return

    # Look up only the requested IDs, including any missing from the cache.
    for image_id in read_subset(sample_csv):
        row = db.execute(
            "SELECT raw_xml FROM flickr_exif WHERE image_id = ?", (image_id,)
        ).fetchone()
        yield image_id, row[0] if row else None


def _flickr_tags(xml: str | None) -> dict[str, str]:
    if xml is None:
        return {}
    try:
        response = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return {}
    tags = {}
    for tag in response.iterfind("./photo/exif"):
        key = f"{tag.get('tagspace')}:{tag.get('tag')}"
        if key == CREATE_DATE or key in CONFIRM_FIELDS:
            tags[key] = (tag.findtext("raw") or "").strip()
    return tags


def _value(tags: dict, key: str) -> str:
    value = tags.get(key)
    # ExifTool -l wraps the value in an object. Flickr supplies raw text.
    if isinstance(value, dict):
        value = value.get("val")
    if value is None:
        return ""
    return str(value).strip().casefold()


def _candidate_paths(
    db: sqlite3.Connection,
    created: str,
    tags: dict[str, str],
    *,
    confirm: bool,
) -> list[str]:
    if not confirm:
        # Use the indexed date lookup without fetching large metadata blobs.
        return sorted(
            path
            for (path,) in db.execute(
                "SELECT relative_path FROM local_exif WHERE create_date = ?",
                (created,),
            )
        )

    # Check every candidate, even a unique date match. Missing fields agree
    # only when absent on both sides.
    expected = {key: _value(tags, key) for key in CONFIRM_FIELDS}
    paths = []
    for path, raw in db.execute(
        "SELECT relative_path, metadata FROM local_exif WHERE create_date = ?",
        (created,),
    ):
        metadata = json.loads(raw)
        if all(_value(metadata, key) == value for key, value in expected.items()):
            paths.append(path)
    return sorted(paths)


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True, autocommit=False
    )


def match_exif_by_date(
    flickr_db: Path,
    local_db: Path,
    sample_csv: Path | None,
    *,
    confirm: bool,
    output: Path | None,
    create: bool,
    overwrite: bool,
) -> str:
    """Classify each Flickr ID once, retaining paths relative to the photo root."""
    inputs = [flickr_db, local_db]
    if sample_csv is not None:
        inputs.append(sample_csv)
    single = multiple = 0
    missing = Counter()
    with (
        _results_db(output, inputs, create=create, overwrite=overwrite) as results,
        closing(_read_only(flickr_db)) as flickr,
        closing(_read_only(local_db)) as local,
    ):
        for image_id, xml in _flickr_rows(flickr, sample_csv):
            tags = _flickr_tags(xml)
            created = normalize_create_date(tags.get(CREATE_DATE))
            paths = []
            if created:
                paths = _candidate_paths(local, created, tags, confirm=confirm)

            if len(paths) == 1:
                single += 1
                if results is not None:
                    results.execute(
                        "INSERT INTO single_match VALUES (?, ?)", (image_id, paths[0])
                    )
            elif paths:
                # Count the Flickr photo once, regardless of how many paths it has.
                multiple += 1
                if results is not None:
                    results.executemany(
                        "INSERT INTO multiple_match VALUES (?, ?)",
                        [(image_id, path) for path in paths],
                    )
            else:
                missing[created[:4] if created else "Unknown year"] += 1
                if results is not None:
                    results.execute("INSERT INTO no_match VALUES (?)", (image_id,))

    total = single + multiple + missing.total()
    lines = [
        f"Single matches: {single}/{total}",
        f"Multiple matches: {multiple}",
        f"No match: {missing.total()}",
    ]
    lines.extend(f"  {year}: {count}" for year, count in sorted(missing.items()))
    return "\n".join(lines)
