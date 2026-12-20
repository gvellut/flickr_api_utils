import logging

import click

from .albums import album
from .export import export
from .photos import photo
from .summary import summary


@click.group(context_settings={"auto_envvar_prefix": "FAU_BACKUP"})
@click.option(
    "--debug/--no-debug", default=None, show_envvar=True, help="Override DEBUG logging."
)
def backup(debug: bool | None) -> None:
    """Back up and inspect Flickr metadata in SQLite."""
    if debug is not None:
        logger = logging.getLogger(__package__)
        previous = logger.level
        click.get_current_context().call_on_close(lambda: logger.setLevel(previous))
        logger.setLevel(logging.DEBUG if debug else logging.INFO)


backup.add_command(photo)
backup.add_command(album)
backup.add_command(summary)
backup.add_command(export)
