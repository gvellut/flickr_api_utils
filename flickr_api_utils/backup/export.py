"""Export the original XML fragments from the Flickr backup."""

import logging
from pathlib import Path
import sqlite3

import click

from .common import db_option
from .flickr import BackupError
from .storage import BackupKind, open_backup_for_output

logger = logging.getLogger(__name__)

XML_SEPARATOR = b"\n======\n"
flickr_id_type = click.IntRange(1, 2**63 - 1)
output_option = click.option(
    "-o",
    "--output",
    required=True,
    show_envvar=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the saved XML to this file.",
)


def export_xml(db: Path, output: Path, kind: BackupKind, record_id: int) -> None:
    if kind is BackupKind.ALBUMS:
        record_name = "album"
        query = "SELECT info, photos FROM albums WHERE album_id = ?"
    else:
        record_name = "photo"
        query = "SELECT raw_xml FROM photos WHERE photo_id = ?"
    try:
        path = db.expanduser().resolve()
        output = output.expanduser().resolve()
        with open_backup_for_output(path, output, "export") as connection:
            logger.info("Reading SQLite backup at %s", path)
            row = connection.execute(query, (record_id,)).fetchone()
        if row is None:
            raise BackupError(f"No {record_name} with ID {record_id} in the backup.")
        logger.info("Writing %s %d XML to %s", record_name, record_id, output)
        with click.open_file(output, "wb", atomic=True) as stream:
            stream.write(XML_SEPARATOR.join(row))
    except KeyboardInterrupt:
        logger.info("Backup export interrupted.")
        raise
    except (BackupError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc


@click.group()
def export() -> None:
    """Export XML from the local backup."""


@click.command()
@click.argument(
    "album_id",
    metavar="ID",
    type=flickr_id_type,
    envvar="FAU_BACKUP_EXPORT_ALBUM_ID",
)
@output_option
@db_option
def album(db: Path, album_id: int, output: Path) -> None:
    """Write the album info and photo list XML with a ====== separator."""
    export_xml(db, output, BackupKind.ALBUMS, album_id)


@click.command()
@click.argument(
    "photo_id",
    metavar="ID",
    type=flickr_id_type,
    envvar="FAU_BACKUP_EXPORT_PHOTO_ID",
)
@output_option
@db_option
def photo(db: Path, photo_id: int, output: Path) -> None:
    """Write the saved XML for a photo."""
    export_xml(db, output, BackupKind.PHOTOS, photo_id)


export.add_command(album)
export.add_command(photo)
