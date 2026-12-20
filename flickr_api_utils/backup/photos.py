"""Back up photos by descending upload time, resuming from saved ranges."""

from datetime import UTC, datetime
import logging
from pathlib import Path
import sqlite3
import time

from attrs import define, field
import click

from .common import backup_session, download_options
from .flickr import SEARCH_LIMIT, BackupError, FlickrSearch, SearchPage
from .ids import parse_id
from .storage import (
    BackupKind,
    find_coverage,
    newest_photo_date,
    save_page,
    saved_photo_ids,
    saved_photo_upload_date,
)

logger = logging.getLogger(__name__)

EARLIEST_UPLOAD_DATE = 0


def format_upload_range(newest: str, oldest: str) -> str:
    return f"[{newest}]" if newest == oldest else f"[{newest} - {oldest}]"


@define
class PhotoBackupProgress:
    db: sqlite3.Connection
    log_every: int
    show_time: bool
    force: bool
    rechecking: bool = field(default=False, init=False)
    recheck_pages: int = field(default=0, init=False)
    pages: int = field(default=0, init=False)
    processed: int = field(default=0, init=False)
    added: int = field(default=0, init=False)
    last_upload_date: int | None = field(default=None, init=False)
    boundary_photo_ids: set[int] = field(factory=set, init=False)

    def format_upload_date(self, timestamp: int | None) -> str:
        if timestamp is None:
            return "none"
        date_format = "%Y-%m-%d %H:%M:%S" if self.show_time else "%Y-%m-%d"
        return datetime.fromtimestamp(timestamp, UTC).strftime(date_format)

    def save(self, page: SearchPage, covered: tuple[int, int] | None = None) -> None:
        page_number = (self.recheck_pages if self.rechecking else self.pages) + 1
        log_page = page_number == 1 or page_number % self.log_every == 0
        previously_saved = (
            saved_photo_ids(self.db, page.photos) - self.boundary_photo_ids
            if log_page and not self.rechecking and not self.force
            else set()
        )

        # Only count pages after both their photos and any proven coverage commit.
        added = save_page(self.db, page.photos, covered, force=self.force)
        self.added += added
        if self.rechecking:
            self.recheck_pages = page_number
        else:
            self.pages = page_number
            self.processed += len(page.photos)
        if page.photos:
            oldest_upload = page.photos[-1].upload_date
            # The inclusive cursor can revisit only the oldest second seen so far.
            if oldest_upload != self.last_upload_date:
                self.boundary_photo_ids.clear()
            self.boundary_photo_ids.update(
                photo.photo_id
                for photo in page.photos
                if photo.upload_date == oldest_upload
            )
            self.last_upload_date = oldest_upload
        if not log_page or (self.rechecking and added == 0):
            return

        flickr_page = f" (Flickr page {page.number})" if page.number > 1 else ""
        label = (
            "Startup recheck" if self.rechecking else f"Page {self.pages}{flickr_page}"
        )
        count = (
            f"Processed {self.processed} records so far."
            if self.force
            else f"Added {self.added} new photos so far."
        )
        if page.photos:
            # Flickr search pages are validated in descending upload order.
            oldest = self.format_upload_date(page.photos[-1].upload_date)
            newest = self.format_upload_date(page.photos[0].upload_date)
            uploads = f"Uploads {format_upload_range(newest, oldest)}."
            if previously_saved:
                first_seen = next(
                    photo.upload_date
                    for photo in page.photos
                    if photo.photo_id in previously_saved
                )
                first_date = self.format_upload_date(first_seen)
                uploads += f" Skipped {len(previously_saved)} already saved."
                if first_date != newest:
                    if first_date == oldest:
                        uploads += " First skipped at the end of the range."
                    else:
                        uploads += f" First skipped upload {first_date}."
        else:
            uploads = "No uploads on this page."
        logger.info(
            "%s. %s %s",
            label,
            count,
            uploads,
        )

    def skip_coverage(self, oldest: int, upper: int) -> None:
        first_seen = newest_photo_date(self.db, upper)
        if first_seen is not None and first_seen < oldest:
            first_seen = None
        newest_date = self.format_upload_date(upper)
        oldest_date = self.format_upload_date(oldest)
        first_date = self.format_upload_date(first_seen)
        detail = ""
        if first_date != newest_date:
            if first_date == oldest_date:
                detail = " First saved upload at the end of the range."
            else:
                detail = f" First saved upload in range {first_date}."
        logger.info(
            "Skipped already backed-up range %s.%s",
            format_upload_range(newest_date, oldest_date),
            detail,
        )

    def report(self, completed: bool) -> None:
        try:
            (count,) = self.db.execute("SELECT count(*) FROM photos").fetchone()
            total = f"{count} photos in the backup table"
        except sqlite3.Error:
            logger.exception("Could not read the total photo count")
            total = "Total photo count unavailable"
        logger.info(
            "%s. %s. Processed %d records across %d backup pages. Added %d new photos. "
            "Last processed upload %s.",
            "Reached the end" if completed else "Stopped",
            total,
            self.processed,
            self.pages,
            self.added,
            self.format_upload_date(self.last_upload_date),
        )


def backup_timestamp(
    progress: PhotoBackupProgress,
    search: FlickrSearch,
    timestamp: int,
    first: SearchPage,
) -> None:
    # A date cursor cannot advance when all rows share the same timestamp.
    total = first.total
    if total >= SEARCH_LIMIT:
        progress.save(first)
        raise BackupError(
            f"Upload second {timestamp} reached Flickr's "
            f"{SEARCH_LIMIT:,}-result search cap."
        )

    page = first
    seen_ids = set()
    while True:
        page_ids = {photo.photo_id for photo in page.photos}
        if page.total != total or not seen_ids.isdisjoint(page_ids):
            raise BackupError(
                "Flickr search results changed while reading upload second "
                f"{timestamp}. Run the backup again to resume."
            )
        seen_ids.update(page_ids)
        finished = len(seen_ids) == total
        progress.save(page, (timestamp, timestamp) if finished else None)
        if finished:
            return
        page = search.fetch(timestamp, timestamp, page.number + 1)


def backup_page(
    progress: PhotoBackupProgress,
    search: FlickrSearch,
    lower: int,
    upper: int,
) -> int:
    page = search.fetch(lower, upper)
    if page.total == len(page.photos):
        progress.save(page, (lower, upper))
        return lower - 1

    boundary = page.photos[-1].upload_date
    if boundary < upper:
        # Flickr's upper bound is inclusive. Revisit the last second to catch photos
        # with the same timestamp that did not fit on this page.
        progress.save(page, (boundary + 1, upper))
        return boundary

    if lower == upper:
        first = page
    else:
        progress.save(page)
        first = search.fetch(upper, upper)
    backup_timestamp(progress, search, upper, first)
    return upper - 1


def back_up_photos(
    progress: PhotoBackupProgress, search: FlickrSearch, upper: int, cutoff: int
) -> None:
    newest = None if progress.force else newest_photo_date(progress.db, upper)
    if newest is not None and newest >= cutoff:
        # Recheck through the newest saved upload second before skipping coverage.
        progress.rechecking = True
        while upper >= newest:
            upper = backup_page(progress, search, newest, upper)
        progress.rechecking = False

    while upper >= cutoff:
        coverage = None if progress.force else find_coverage(progress.db, upper)
        lower = cutoff
        if coverage is not None:
            oldest, newest = coverage
            if upper <= newest:
                oldest = max(oldest, cutoff)
                progress.skip_coverage(oldest, upper)
                upper = oldest - 1
                continue
            lower = max(cutoff, newest + 1)
        upper = backup_page(progress, search, lower, upper)


@click.command()
@download_options
@click.option(
    "--start-id",
    show_envvar=True,
    help="Stop at this photo ID or URL, including its whole upload second.",
)
@click.option("--page-size", type=click.IntRange(1, 500), default=500, show_envvar=True)
@click.option(
    "--log-time/--no-log-time",
    default=False,
    show_envvar=True,
    help="Include UTC times in progress logs.",
)
@click.option(
    "--force/--no-force",
    default=False,
    show_envvar=True,
    help="Refresh metadata in the selected upload range.",
)
def photo(
    db: Path,
    start_id: str | None,
    page_size: int,
    log_every: int,
    log_time: bool,
    max_retries: int,
    retry_delay: int,
    request_timeout: int,
    force: bool,
) -> None:
    """Back up raw Flickr photo metadata."""
    cutoff_photo = (
        parse_id(start_id, "photo", "--start-id") if start_id is not None else None
    )
    with backup_session(db, BackupKind.PHOTOS, request_timeout) as (
        connection,
        client,
        account_id,
    ):
        progress = PhotoBackupProgress(connection, log_every, log_time, force)
        completed = False
        try:
            logger.info("Photo backup. Reading from Flickr.")
            search = FlickrSearch(client, page_size, max_retries, retry_delay)
            # Exclude the current second so new uploads cannot shift the pages.
            snapshot_upper = int(time.time()) - 1
            cutoff = EARLIEST_UPLOAD_DATE
            if cutoff_photo is not None:
                cutoff = saved_photo_upload_date(connection, cutoff_photo)
                if cutoff is None:
                    cutoff = search.upload_date(cutoff_photo, account_id)
                if cutoff > snapshot_upper:
                    raise BackupError(
                        f"Photo {cutoff_photo} was uploaded after this run's "
                        "upper bound. Run the backup again."
                    )
                logger.info(
                    "Backing up through photo %d, uploaded %s (inclusive)",
                    cutoff_photo,
                    progress.format_upload_date(cutoff),
                )
            back_up_photos(progress, search, snapshot_upper, cutoff)
            completed = True
        finally:
            progress.report(completed)
