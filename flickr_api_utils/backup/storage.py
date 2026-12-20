from collections.abc import Generator
from contextlib import closing, contextmanager
from enum import Enum, auto
from fcntl import LOCK_EX, LOCK_NB, flock
import logging
from os import O_CREAT, O_NOFOLLOW, O_WRONLY, getuid, open as open_file
from pathlib import Path
import sqlite3

from .flickr import BackupError, Photo

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    photo_id INTEGER PRIMARY KEY,
    upload_date INTEGER NOT NULL,
    raw_xml BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS photos_upload_date ON photos (upload_date);

-- Each row is a fully backed-up range of upload timestamps with inclusive bounds.
-- An interrupted run can save newer uploads without reaching the previous range,
-- leaving separate rows. A later run fills the gap and merges the ranges.
CREATE TABLE IF NOT EXISTS covered_upload_dates (
    newest INTEGER PRIMARY KEY,
    oldest INTEGER NOT NULL CHECK (oldest <= newest)
);

CREATE TABLE IF NOT EXISTS albums (
    album_id INTEGER PRIMARY KEY,
    "order" INTEGER,
    info BLOB NOT NULL,
    photos BLOB NOT NULL,
    photo_count INTEGER CHECK (photo_count >= 0)
);

CREATE TABLE IF NOT EXISTS backup_runs (
    backup_type TEXT PRIMARY KEY NOT NULL,
    last_called_at INTEGER
);
INSERT INTO backup_runs (backup_type) VALUES ('photos'), ('albums')
ON CONFLICT (backup_type) DO NOTHING;
"""


class BackupKind(Enum):
    PHOTOS = auto()
    ALBUMS = auto()


# Coordinate writers with the remaining flickr_maps commands for this user.
CLI_LOCK_PATH = Path("/tmp") / f"flickr-maps-{getuid()}.lock"


@contextmanager
def cli_lock() -> Generator[None]:
    # Use a per-user path independent of DB_PATH, the working directory, and TMPDIR.
    # Keep the file in place so competing processes always lock the same inode.
    fd = open_file(CLI_LOCK_PATH, O_WRONLY | O_CREAT | O_NOFOLLOW, 0o600)
    with open(fd, "wb") as lock_file:
        try:
            flock(lock_file, LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("Another Flickr command is already running.") from exc
        yield


@contextmanager
def open_backup(path: Path) -> Generator[sqlite3.Connection]:
    logger.info(
        "%s SQLite backup for reading and writing at %s",
        "Opening" if path.exists() else "Creating",
        path,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, autocommit=False)) as db:
        with db:
            db.executescript(SCHEMA)
            if not has_album_photo_count(db):
                # Older rows retain their count in the saved info XML until refreshed.
                db.execute(
                    "ALTER TABLE albums ADD COLUMN photo_count INTEGER "
                    "CHECK (photo_count >= 0)"
                )
        yield db


@contextmanager
def open_backup_for_output(
    path: Path, output: Path, operation: str
) -> Generator[sqlite3.Connection]:
    """Open a read-only snapshot and keep the output separate from SQLite files."""
    if not path.is_file():
        raise BackupError(f"No backup database at {path}.")
    database_files = [
        path,
        *(Path(f"{path}{suffix}") for suffix in ("-journal", "-wal", "-shm")),
    ]
    if output in database_files or (
        output.exists()
        and any(file.exists() and output.samefile(file) for file in database_files)
    ):
        raise BackupError(
            f"The {operation} output path must be separate from the backup database."
        )
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, autocommit=False)
    ) as db:
        yield db


def has_album_photo_count(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_info('albums') WHERE name = 'photo_count'"
        ).fetchone()
        is not None
    )


def record_backup_call(db: sqlite3.Connection, kind: BackupKind) -> None:
    with db:
        db.execute(
            "UPDATE backup_runs SET last_called_at = unixepoch() WHERE backup_type = ?",
            (kind.name.lower(),),
        )


def saved_album_photo_status(
    db: sqlite3.Connection, album: int | None
) -> dict[int, bool]:
    query = "SELECT album_id, length(photos) > 0 FROM albums"
    with db:
        if album is None:
            rows = db.execute(query)
        else:
            rows = db.execute(query + " WHERE album_id = ?", (album,))
        return {album_id: bool(saved) for album_id, saved in rows}


def reconcile_album_index(
    db: sqlite3.Connection, positions: dict[int, int], saved: list[int]
) -> None:
    with db:
        # Apply deletions and position updates from the same complete Flickr list.
        deleted = db.executemany(
            "DELETE FROM albums WHERE album_id = ?",
            ((album_id,) for album_id in saved if album_id not in positions),
        ).rowcount
        db.executemany(
            'UPDATE albums SET "order" = ?1 WHERE album_id = ?2 AND "order" IS NOT ?1',
            (
                (positions[album_id], album_id)
                for album_id in saved
                if album_id in positions
            ),
        )
    if deleted:
        logger.info("Removed %d albums missing from Flickr's album list", deleted)


def save_album(
    db: sqlite3.Connection,
    album_id: int,
    position: int | None,
    info: bytes,
    photos: bytes | None,
    photo_count: int,
) -> None:
    with db:
        # An empty BLOB marks photos that have yet to be fetched.
        db.execute(
            """
            INSERT INTO albums (album_id, "order", info, photos, photo_count)
            VALUES (?1, ?2, ?3, coalesce(?4, X''), ?5)
            ON CONFLICT (album_id) DO UPDATE SET
                info = excluded.info,
                photos = coalesce(?4, albums.photos),
                photo_count = excluded.photo_count
            """,
            (album_id, position, info, photos, photo_count),
        )


def refresh_album_photo_count(
    db: sqlite3.Connection, album_id: int, photo_count: int, photos: bytes | None
) -> None:
    with db:
        db.execute(
            """
            UPDATE albums SET
                photo_count = ?,
                photos = CASE WHEN photos = X'' THEN coalesce(?, photos) ELSE photos END
            WHERE album_id = ?
            """,
            (photo_count, photos, album_id),
        )


def saved_photo_upload_date(db: sqlite3.Connection, photo_id: int) -> int | None:
    with db:
        row = db.execute(
            "SELECT upload_date FROM photos WHERE photo_id = ?", (photo_id,)
        ).fetchone()
    return row[0] if row is not None else None


def newest_photo_date(db: sqlite3.Connection, upper: int) -> int | None:
    with db:
        (date,) = db.execute(
            "SELECT max(upload_date) FROM photos WHERE upload_date <= ?", (upper,)
        ).fetchone()
    return date


def find_coverage(db: sqlite3.Connection, upper: int) -> tuple[int, int] | None:
    with db:
        return db.execute(
            "SELECT oldest, newest FROM covered_upload_dates "
            "WHERE oldest <= ? ORDER BY newest DESC LIMIT 1",
            (upper,),
        ).fetchone()


def saved_photo_ids(db: sqlite3.Connection, photos: list[Photo]) -> set[int]:
    if not photos:
        return set()
    placeholders = ", ".join("?" for _ in photos)
    return {
        photo_id
        for (photo_id,) in db.execute(
            f"SELECT photo_id FROM photos WHERE photo_id IN ({placeholders})",
            [photo.photo_id for photo in photos],
        )
    }


def save_page(
    db: sqlite3.Connection,
    photos: list[Photo],
    covered: tuple[int, int] | None = None,
    *,
    force: bool = False,
) -> int:
    with db:
        insert = "INSERT INTO photos VALUES (?, ?, ?) ON CONFLICT (photo_id)"
        if force:
            # An upsert's row count includes updates, so check which IDs are new first.
            added = len(photos) - len(saved_photo_ids(db, photos))
            insert += (
                " DO UPDATE SET upload_date = excluded.upload_date, "
                "raw_xml = excluded.raw_xml"
            )
        else:
            insert += " DO NOTHING"
        cursor = db.executemany(
            insert,
            ((photo.photo_id, photo.upload_date, photo.raw_xml) for photo in photos),
        )
        if covered is not None:
            oldest, newest = covered
            # Advance coverage in the same transaction as the photos which prove it.
            merge_oldest, merge_newest = db.execute(
                "SELECT min(oldest), max(newest) FROM covered_upload_dates "
                "WHERE newest >= ? AND oldest <= ?",
                (oldest - 1, newest + 1),
            ).fetchone()
            if merge_oldest is not None:
                db.execute(
                    "DELETE FROM covered_upload_dates WHERE newest BETWEEN ? AND ?",
                    (merge_oldest, merge_newest),
                )
                oldest = min(oldest, merge_oldest)
                newest = max(newest, merge_newest)
            db.execute(
                "INSERT INTO covered_upload_dates VALUES (?, ?)", (newest, oldest)
            )
        return added if force else cursor.rowcount
