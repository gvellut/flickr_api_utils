"""Cache raw Flickr getExif responses for photos in the SQLite photo backup."""

from contextlib import closing
import logging
from pathlib import Path
import re
import sqlite3
from time import monotonic, sleep
from xml.etree import ElementTree

import click
from flickrapi import FlickrError
import requests

from .api_auth import auth_flickr

logger = logging.getLogger(__name__)

CALL_INTERVAL = 1.1
MAX_RETRIES = 3
RETRY_DELAY = 5


def _exif_text(raw: bytes, image_id: str) -> str:
    # format="rest" bypasses flickrapi's error handling. Validate the response
    # without reserializing it, so even whitespace and XML entities survive.
    text = raw.decode("utf-8")
    response = ElementTree.fromstring(text)
    error = response.find("err")
    if error is not None:
        raise FlickrError(error.get("msg", "getExif failed"), code=error.get("code"))
    photo = response.find("photo")
    if (
        response.tag != "rsp"
        or response.get("stat") != "ok"
        or photo is None
        or photo.get("id") != image_id
    ):
        raise ValueError(f"Unexpected getExif response for photo {image_id}")
    return text


def _error_code(error: Exception) -> int | None:
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return error.response.status_code
    if isinstance(error, FlickrError):
        # flickrapi reports HTTP errors in the message, API errors in .code.
        if error.code is not None:
            return error.code
        match = re.search(r"Status code (\d+)", str(error))
        if match:
            return int(match[1])
    return None


class ExifFetcher:
    def __init__(self):
        self.flickr = auth_flickr(use_cached_token=True)
        self.next_call = monotonic()
        self.calls = 0
        self.skipped = 0
        self.failed = 0

    def fetch(self, image_id: str) -> str | None:
        for attempt in range(MAX_RETRIES + 1):
            # Space request starts across photos and retries, including failures.
            delay = self.next_call - monotonic()
            if delay > 0:
                sleep(delay)
            self.next_call = monotonic() + CALL_INTERVAL
            self.calls += 1
            try:
                raw = self.flickr.photos.getExif(
                    photo_id=image_id, format="rest", timeout=60
                )
                return _exif_text(raw, image_id)
            except (
                FlickrError,
                requests.RequestException,
                ElementTree.ParseError,
                ValueError,
            ) as exc:
                code = _error_code(exc)
                # Missing photos and denied EXIF access are specific to this ID.
                if code in (1, 2, 404, 410):
                    self.skipped += 1
                    logger.warning("Skipping photo %s (%s): %s", image_id, code, exc)
                    return None
                # Stop the batch immediately if Flickr limits further requests.
                if code == 429:
                    raise click.ClickException(
                        f"Flickr rate limit (429) after {self.calls} API calls."
                    ) from exc
                # Retry transport and XML errors, temporary Flickr failures,
                # HTTP timeouts and server errors.
                transient = (
                    code is None or code in (105, 106, 408, 425) or 500 <= code < 600
                )
                if not transient:
                    raise click.ClickException(
                        f"Flickr getExif failed for {image_id} ({code}): {exc}"
                    ) from exc
                if attempt == MAX_RETRIES:
                    self.failed += 1
                    logger.error("getExif failed for %s: %s", image_id, exc)
                    return None
                logger.warning(
                    "getExif failed for %s: %s. Retrying in %ds",
                    image_id,
                    exc,
                    RETRY_DELAY,
                )
                sleep(RETRY_DELAY)


def cache_flickr_exif(input_db: Path, output_db: Path) -> None:
    if output_db.exists() and output_db.samefile(input_db):
        raise click.ClickException("The photo backup and EXIF cache must be separate.")

    # Release the backup before the potentially long download. Flickr IDs are
    # integers in the backup and text in the flickr-img EXIF cache.
    uri = f"{input_db.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as backup:
        rows = backup.execute("SELECT photo_id FROM photos")
        pending = dict.fromkeys(str(photo_id) for (photo_id,) in rows)

    output_db.parent.mkdir(parents=True, exist_ok=True)
    # Commit each response immediately so an interrupted run can resume.
    with closing(sqlite3.connect(output_db, autocommit=True)) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS flickr_exif (
                image_id TEXT PRIMARY KEY NOT NULL,
                raw_xml TEXT NOT NULL
            )"""
        )
        for (image_id,) in db.execute("SELECT image_id FROM flickr_exif"):
            pending.pop(image_id, None)

        logger.info("Fetching EXIF for %d photos into %s", len(pending), output_db)
        if not pending:
            return

        logger.info("Authenticating with Flickr")
        fetcher = ExifFetcher()
        for index, image_id in enumerate(pending, start=1):
            if index == 1:
                logger.info(
                    "Requesting EXIF for photo %s (0/%d processed)",
                    image_id,
                    len(pending),
                )
            text = fetcher.fetch(image_id)
            if text is not None:
                db.execute(
                    """INSERT INTO flickr_exif (image_id, raw_xml) VALUES (?, ?)
                       ON CONFLICT(image_id) DO NOTHING""",
                    (image_id, text),
                )
            if index % 100 == 0 or index == len(pending):
                logger.info(
                    "Processed %d/%d photos, %d skipped, %d failed, %d API calls",
                    index,
                    len(pending),
                    fetcher.skipped,
                    fetcher.failed,
                    fetcher.calls,
                )
        if fetcher.failed:
            raise click.ClickException(
                f"Could not fetch EXIF for {fetcher.failed} of {len(pending)} photos."
            )
