"""Options and authenticated SQLite sessions for metadata backups."""

from collections.abc import Generator
from contextlib import contextmanager
import logging
from pathlib import Path
import sqlite3

import click
from flickrapi import FlickrAPI
from flickrapi.exceptions import FlickrError
from requests import Session
from requests.exceptions import RequestException

from flickr_api_utils.api_auth import auth_flickr

from .flickr import BackupError, RateLimited, check_http_status, raise_rate_limit
from .storage import BackupKind, cli_lock, open_backup, record_backup_call

logger = logging.getLogger(__name__)

db_option = click.option(
    "--db",
    type=click.Path(dir_okay=False, path_type=Path),
    envvar="FAU_PHOTOS_DB",
    allow_from_autoenv=False,
    show_envvar=True,
    required=True,
    help="SQLite photo and album backup.",
)


def download_options(command):
    """Apply the same limits and retry policy to both download commands."""
    command = click.option(
        "--log-every",
        type=click.IntRange(min=1),
        default=1,
        show_envvar=True,
        help="Log progress every N pages.",
    )(command)
    command = click.option(
        "--request-timeout",
        type=click.IntRange(min=1),
        default=60,
        show_envvar=True,
        help="Request timeout in seconds.",
    )(command)
    command = click.option(
        "--retry-delay",
        type=click.IntRange(min=0),
        default=5,
        show_envvar=True,
        help="Seconds to wait between retries.",
    )(command)
    command = click.option(
        "--max-retries",
        type=click.IntRange(min=0),
        default=3,
        show_envvar=True,
        help="Retries per failed request.",
    )(command)
    return db_option(command)


@contextmanager
def backup_session(
    path: Path, kind: BackupKind, timeout: int
) -> Generator[tuple[sqlite3.Connection, FlickrAPI, str]]:
    try:
        path = path.expanduser().resolve()
        with cli_lock(), open_backup(path) as db, Session() as session:
            record_backup_call(db, kind)
            session.hooks["response"].append(check_http_status)
            try:
                client = auth_flickr(
                    use_cached_token=True, session=session, timeout=timeout
                )
            except (FlickrError, RequestException) as exc:
                raise_rate_limit(exc)
                raise BackupError(f"Flickr authorization failed: {exc}") from exc
            token = client.token_cache.token
            if token is None or not token.user_nsid:
                raise BackupError("Flickr authorization did not identify an account.")
            yield db, client, token.user_nsid
    except RateLimited as exc:
        raise click.ClickException(
            f"{exc} Backup stopped. Run it again after the limit resets."
        ) from exc
    except (BackupError, FlickrError, RequestException, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt:
        logger.info(
            "Backup interrupted. Changes already committed to SQLite are saved."
        )
        raise
