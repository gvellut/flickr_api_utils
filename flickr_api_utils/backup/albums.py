"""Back up the Flickr album index and individual album photo lists."""

from datetime import UTC, datetime
from enum import Enum, auto
import logging
from pathlib import Path
import sqlite3
from xml.etree.ElementTree import Element

from attrs import define, field
import click
from click.core import ParameterSource

from .common import backup_session, download_options
from .flickr import BackupError, FlickrAlbums, album_photo_count, read_photoset_xml
from .ids import parse_id
from .storage import (
    BackupKind,
    reconcile_album_index,
    refresh_album_photo_count,
    save_album,
    saved_album_photo_status,
)

logger = logging.getLogger(__name__)


class PhotoMode(Enum):
    DEFAULT = auto()
    SKIP = auto()
    FILL = auto()


@define
class AlbumBackupProgress:
    photo_lists_fetched: int = field(default=0, init=False)
    pending_count_refreshes: int = field(default=0, init=False)

    def log_count_refreshes(self) -> None:
        if self.pending_count_refreshes:
            logger.info(
                "Count-only refreshes %d.",
                self.pending_count_refreshes,
            )
            self.pending_count_refreshes = 0

    def report(self, db: sqlite3.Connection, completed: bool) -> None:
        self.log_count_refreshes()
        try:
            (count,) = db.execute("SELECT count(*) FROM albums").fetchone()
            total = f"{count} albums in the backup table"
        except sqlite3.Error:
            logger.exception("Could not read the total album count")
            total = "Total album count unavailable"
        logger.info(
            "%s. %s. Photo lists fetched %d.",
            "Reached the end" if completed else "Stopped",
            total,
            self.photo_lists_fetched,
        )


def log_album(info: Element, album_id: int, position: int | None, total: int) -> None:
    title = " ".join(info.findtext("title", "").split()) or "Untitled album"
    created = ""
    if timestamp := info.get("date_create"):
        try:
            date = datetime.fromtimestamp(int(timestamp), UTC).date()
            created = f". Created {date.isoformat()}."
        except (OSError, OverflowError, ValueError):
            # A malformed creation date should not block an otherwise valid backup.
            logger.debug("Invalid creation date for album %d", album_id)
    order = f"{position + 1}/{total} " if position is not None else ""
    logger.info("%s%s (%d)%s", order, title, album_id, created)


def back_up_albums(
    db: sqlite3.Connection,
    flickr: FlickrAlbums,
    album: int | None,
    album_start: int | None,
    force: bool,
    photo_mode: PhotoMode,
    progress: AlbumBackupProgress,
) -> None:
    saved = saved_album_photo_status(db, album)
    selected: list[tuple[int | None, int, bytes | None]] = []
    positions: dict[int, int] = {}
    if album is not None:
        selected.append((None, album, None))
    else:
        cutoff_found = False
        # Include the cutoff album and keep reading for the full index reconciliation.
        for position, (album_id, info) in enumerate(flickr.albums()):
            positions[album_id] = position
            if not cutoff_found:
                selected.append((position, album_id, info))
                cutoff_found = album_id == album_start

        reconcile_album_index(db, positions, list(saved))
        if album_start is not None and not cutoff_found:
            raise BackupError(
                f"Album {album_start} specified by --start-id was not found "
                "in your Flickr album list."
            )

    for position, album_id, info in selected:
        refresh_info = force or album_id not in saved
        if not refresh_info and photo_mode is not PhotoMode.FILL:
            continue

        count_only = not refresh_info and bool(saved[album_id])
        if not count_only:
            progress.log_count_refreshes()

        if info is None:
            info = flickr.info(album_id)
        album_info = read_photoset_xml(info, album_id)
        photo_count = album_photo_count(album_info, album_id)
        if count_only:
            refresh_album_photo_count(db, album_id, photo_count, None)
            progress.pending_count_refreshes += 1
            continue

        log_album(album_info, album_id, position, len(positions))
        photos = (
            None
            if photo_mode is PhotoMode.SKIP
            else flickr.photos(album_id, album_info.findtext("title", ""))
        )
        if refresh_info:
            save_album(db, album_id, position, info, photos, photo_count)
        else:
            refresh_album_photo_count(db, album_id, photo_count, photos)
        progress.photo_lists_fetched += int(photos is not None)


@click.command()
@download_options
@click.option(
    "--album",
    envvar="FAU_BACKUP_ALBUM_ID",
    allow_from_autoenv=False,
    show_envvar=True,
    help="Back up one album by ID or URL.",
)
@click.option(
    "--start-id",
    show_envvar=True,
    help="Stop at this album ID or URL (inclusive). Ignored with --album.",
)
@click.option(
    "--list-page-size", type=click.IntRange(1, 500), default=500, show_envvar=True
)
@click.option(
    "--photos-page-size", type=click.IntRange(1, 500), default=500, show_envvar=True
)
@click.option(
    "--no-photos",
    is_flag=True,
    show_envvar=True,
    help="Save album metadata without fetching photos.",
)
@click.option(
    "--with-photos",
    is_flag=True,
    show_envvar=True,
    help="Refresh photo counts and fill missing photo lists for saved albums.",
)
@click.option(
    "--force/--no-force",
    default=False,
    show_envvar=True,
    help="Refresh metadata and requested photos for saved albums.",
)
def album(
    db: Path,
    album: str | None,
    start_id: str | None,
    list_page_size: int,
    photos_page_size: int,
    log_every: int,
    max_retries: int,
    retry_delay: int,
    request_timeout: int,
    no_photos: bool,
    with_photos: bool,
    force: bool,
) -> None:
    """Back up raw Flickr album metadata and album photo lists."""
    if no_photos and with_photos:
        # An explicit mode overrides the other mode inherited from the environment.
        ctx = click.get_current_context()
        skip_source = ctx.get_parameter_source("no_photos")
        fill_source = ctx.get_parameter_source("with_photos")
        if skip_source == fill_source:
            raise click.UsageError("Use either --no-photos or --with-photos.")
        no_photos = skip_source is ParameterSource.COMMANDLINE
        with_photos = fill_source is ParameterSource.COMMANDLINE

    photo_mode = PhotoMode.DEFAULT
    if no_photos:
        photo_mode = PhotoMode.SKIP
    elif with_photos:
        photo_mode = PhotoMode.FILL

    album_id = parse_id(album, "album", "--album") if album is not None else None
    album_start = None
    if album_id is None and start_id is not None:
        album_start = parse_id(start_id, "album", "--start-id")

    with backup_session(db, BackupKind.ALBUMS, request_timeout) as (
        connection,
        client,
        account_id,
    ):
        progress = AlbumBackupProgress()
        completed = False
        try:
            logger.info("Album backup. Reading from Flickr.")
            # Photoset methods use the authorized account's NSID as their user_id.
            flickr = FlickrAlbums(
                client,
                account_id,
                list_page_size,
                photos_page_size,
                max_retries,
                retry_delay,
                log_every,
            )
            back_up_albums(
                connection, flickr, album_id, album_start, force, photo_mode, progress
            )
            completed = True
        finally:
            progress.report(connection, completed)
