import json
import logging
from pathlib import Path
import sqlite3

import click

from .common import db_option
from .flickr import BackupError, album_photo_count, read_photoset_xml
from .storage import has_album_photo_count, open_backup_for_output

logger = logging.getLogger(__name__)


def render_summary(db: sqlite3.Connection) -> tuple[str, int, int]:
    # Before the count column was added, Flickr's count was stored only in the XML.
    count_column = "photo_count" if has_album_photo_count(db) else "NULL"
    albums = db.execute(
        f"""
        SELECT album_id, info, {count_column}, length(photos) > 0
        FROM albums
        ORDER BY "order" NULLS LAST, album_id
        """
    )
    lines = []
    album_count = 0
    for album_id, raw, photo_count, photo_list_saved in albums:
        info = read_photoset_xml(raw, album_id)
        if photo_count is None:
            photo_count = album_photo_count(info, album_id)
        title = info.findtext("title")
        if title is None:
            raise BackupError(f"Missing title for album {album_id}.")
        # TOML uses the same basic string escapes as JSON and also forbids literal DEL.
        title = json.dumps(title, ensure_ascii=False).replace("\x7f", "\\u007f")
        lines.extend(
            [
                "[[albums]]",
                f"id = {album_id}",
                f"title = {title}",
                f"photo_count = {photo_count}",
                f"photo_list_saved = {'true' if photo_list_saved else 'false'}",
                "",
            ]
        )
        album_count += 1
    if not lines:
        lines.extend(["albums = []", ""])

    months = db.execute(
        """
        SELECT strftime('%Y-%m', upload_date, 'unixepoch') AS month, count(*)
        FROM photos
        GROUP BY month
        ORDER BY month DESC
        """
    ).fetchall()
    total = sum(count for _, count in months)
    lines.extend(["[photos]", f"total = {total}", "", "[photos.by_month]"])
    lines.extend(f"{month} = {count}" for month, count in months)
    return "\n".join(lines) + "\n", album_count, total


@click.command()
@click.option(
    "-o",
    "--output",
    required=True,
    show_envvar=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the summary to a .toml file.",
)
@db_option
def summary(db: Path, output: Path) -> None:
    """Report saved album counts and photo totals by UTC upload month."""
    try:
        path = db.expanduser().resolve()
        output = output.expanduser().resolve()
        with open_backup_for_output(path, output, "summary") as connection:
            logger.info("Reading SQLite backup at %s", path)
            report, albums, photos = render_summary(connection)
        logger.info("Writing backup summary to %s", output)
        with click.open_file(output, "w", encoding="utf-8", atomic=True) as stream:
            stream.write(report)
        logger.info(
            "Backup summary complete. Reported %d albums and %d photos.", albums, photos
        )
    except KeyboardInterrupt:
        logger.info("Backup summary interrupted.")
        raise
    except (BackupError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
