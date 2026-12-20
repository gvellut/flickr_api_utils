"""Index local photo metadata with one persistent ExifTool process."""

from collections.abc import Iterator
from contextlib import ExitStack, closing
from datetime import datetime
from itertools import batched
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from exiftool import ExifToolHelper

logger = logging.getLogger(__name__)

# Include camera originals as well as rendered images.
PHOTO_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".jpe",
    ".jxl",
    ".tif",
    ".tiff",
    ".arw",
    ".cr2",
    ".cr3",
    ".crw",
    ".dng",
    ".nef",
    ".nrw",
    ".orf",
    ".pef",
    ".raf",
    ".raw",
    ".rw2",
    ".srw",
)


def _photos(folder: Path) -> Iterator[Path]:
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _photos(Path(entry.path))
            elif entry.name.lower().endswith(PHOTO_EXTENSIONS) and entry.is_file():
                yield Path(entry.path)


def _cached_paths(db: sqlite3.Connection, paths: tuple[str, ...]) -> set[str]:
    # The ExifTool batch size can exceed SQLite's bound parameter limit.
    limit = min(len(paths), db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
    cached = set()
    for chunk in batched(paths, limit, strict=False):
        placeholders = ",".join("?" for _ in chunk)
        rows = db.execute(
            "SELECT relative_path FROM local_exif "
            f"WHERE relative_path IN ({placeholders})",
            chunk,
        )
        cached.update(path for (path,) in rows)
    return cached


def _create_date(metadata: dict) -> str | None:
    tag = metadata.get("ExifIFD:CreateDate")
    value = tag.get("val") if isinstance(tag, dict) else tag
    return normalize_create_date(value)


def normalize_create_date(value: object) -> str | None:
    """Use the same second-precision CreateDate key for ExifTool and Flickr."""
    if not isinstance(value, str):
        return None
    try:
        # Preserve the camera's wall time even if a suffix specifies an offset.
        date = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    return date.isoformat(" ")


def _metadata_rows(
    helper: "ExifToolHelper", folder: Path, paths: list[str]
) -> Iterator[tuple[str, str, str | None]]:
    from exiftool.exceptions import ExifToolOutputEmptyError

    sources = {}
    for path in paths:
        source = str(folder / path)
        # ExifTool's stay-open protocol reads one argument per line.
        if "\n" in source or "\r" in source:
            logger.error("Cannot send a path containing a line break: %r", source)
            continue
        sources[source] = path
    if not sources:
        return

    try:
        # get_metadata supplies -j. A failed file can be absent from the result.
        records = helper.get_metadata(list(sources), params=["-l", "-G1", "-H"])
    except ExifToolOutputEmptyError as exc:
        logger.error("ExifTool returned no metadata: %s", exc.stderr)
        records = []

    for record in records:
        path = sources.pop(record.get("SourceFile"), None)
        if path is None:
            logger.warning("Unexpected ExifTool source: %s", record.get("SourceFile"))
            continue
        error = record.get("ExifTool:Error") or record.get("Error")
        if error:
            logger.error("ExifTool failed for %s: %s", path, error)
            continue
        metadata = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        yield path, metadata, _create_date(record)
    for path in sources.values():
        logger.error("ExifTool returned no record for %s", path)


def cache_local_exif(
    folder: Path, db_path: Path, *, batch_size: int, force: bool
) -> None:
    """Commit each batch independently so interrupted scans can resume."""
    from exiftool import ExifToolHelper

    folder = folder.absolute()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, ExitStack() as stack:
        db.execute(
            """CREATE TABLE IF NOT EXISTS local_exif (
                relative_path TEXT PRIMARY KEY NOT NULL,
                metadata TEXT NOT NULL,
                create_date TEXT
            )"""
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS local_exif_create_date "
            "ON local_exif(create_date)"
        )

        logger.info("Indexing photos under %s into %s", folder, db_path)
        helper = None
        scanned = skipped = saved = 0
        paths = (path.relative_to(folder).as_posix() for path in _photos(folder))
        for batch in batched(paths, batch_size, strict=False):
            cached = set() if force else _cached_paths(db, batch)
            pending = [path for path in batch if path not in cached]
            skipped += len(cached)
            scanned += len(batch)
            if pending:
                if helper is None:
                    # Disable the default -G -n and keep good results in mixed batches.
                    helper = stack.enter_context(
                        ExifToolHelper(common_args=[], check_execute=False)
                    )
                with db:
                    saved += db.executemany(
                        """INSERT INTO local_exif (relative_path, metadata, create_date)
                           VALUES (?, ?, ?)
                           ON CONFLICT(relative_path) DO UPDATE SET
                               metadata = excluded.metadata,
                               create_date = excluded.create_date""",
                        _metadata_rows(helper, folder, pending),
                    ).rowcount
            if scanned % 1000 < len(batch):
                logger.info(
                    "Scanned %d photos, %d skipped, %d saved", scanned, skipped, saved
                )

        failed = scanned - skipped - saved
        logger.info(
            "Scanned %d photos, %d skipped, %d saved, %d failed",
            scanned,
            skipped,
            saved,
            failed,
        )
        if failed:
            raise click.ClickException(
                f"Could not read EXIF for {failed} of {scanned} photos."
            )
