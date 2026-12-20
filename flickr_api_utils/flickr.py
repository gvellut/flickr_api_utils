"""Download signed Flickr originals for a subset of backup photo IDs."""

from json import JSONDecodeError
import logging
from pathlib import Path
import ssl
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.parse import urlsplit

import click
from flickrapi import FlickrAPI, FlickrError
import requests

from .api_auth import auth_flickr, flickr_error_code
from .backup.subset import read_subset
from .base import CatchAllExceptionsCommand

logger = logging.getLogger(__name__)

ORIGINAL_EXTENSIONS = {".png", ".jpg", ".jpeg"}
MAX_ATTEMPTS = 3


# Use a default SSL context for original images to avoid CloudFront 429 responses.
class SSLContextAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        kwargs["ssl_context"] = ssl.create_default_context()
        return super().init_poolmanager(connections, maxsize, block=block, **kwargs)


def _original_url(client: FlickrAPI, photo_id: str) -> str:
    sizes = client.photos.getSizes(photo_id=photo_id)["sizes"]["size"]
    for size in sizes:
        if size["label"] == "Original":
            return size["source"]
    raise ValueError(f"No Original size for Flickr photo {photo_id}")


def _fetch(session: requests.Session, url: str, destination: Path) -> None:
    with session.get(url, timeout=(10, 60), stream=True) as response:
        response.raise_for_status()
        # Never mistake an interrupted transfer for a cached original.
        with NamedTemporaryFile(dir=destination.parent, delete_on_close=False) as file:
            for chunk in response.iter_content(chunk_size=128 * 1024):
                file.write(chunk)
            file.close()
            Path(file.name).replace(destination)


def _download_original(
    client: FlickrAPI, session: requests.Session, photo_id: str, folder: Path
) -> bool:
    url = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if url is None:
                url = _original_url(client, photo_id)
            # Only the local filename drops the signature. Send the full source URL.
            suffix = Path(urlsplit(url).path).suffix
            if suffix.lower() not in ORIGINAL_EXTENSIONS:
                raise ValueError(f"Unsupported original extension {suffix!r}")
            destination = folder / (photo_id + suffix)
            logger.info("Downloading %s", destination.name)
            _fetch(session, url, destination)
            return True
        except (requests.RequestException, FlickrError, ValueError, KeyError) as exc:
            code = flickr_error_code(exc)
            if code == 429:
                raise click.ClickException(
                    f"Stopping downloads after HTTP 429 for photo {photo_id}."
                ) from exc
            # Retry transport errors, timeouts and temporary Flickr failures.
            if code is None:
                transient = isinstance(
                    exc, (requests.RequestException, JSONDecodeError)
                )
            else:
                transient = code in (105, 106, 408, 425) or 500 <= code < 600
            if not transient or attempt == MAX_ATTEMPTS:
                logger.error("Could not download photo %s: %s", photo_id, exc)
                break
            logger.warning("Photo %s: %s. Retrying in 5s", photo_id, exc)
            sleep(5)
    return False


@click.group("flickr")
def flickr():
    """Work with Flickr originals."""


@flickr.command("download", cls=CatchAllExceptionsCommand)
@click.option(
    "--input",
    "-i",
    "input_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="CSV with a photo_id column from photo backup subset.",
)
@click.option(
    "--output-dir",
    "--output",
    "-o",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("downloads"),
    show_default=True,
    help="Directory for the original files, named by photo ID.",
)
def download(input_path: Path, output_dir: Path) -> None:
    """Download signed Flickr originals for a subset, skipping cached files."""
    ids = read_subset(input_path)
    if not ids:
        raise click.ClickException(f"No photos in {input_path}.")
    output_dir.mkdir(parents=True, exist_ok=True)
    # Skip authentication, getSizes and image requests on a fully cached run.
    cached = {
        path.stem
        for path in output_dir.iterdir()
        if path.suffix.lower() in ORIGINAL_EXTENSIONS and path.is_file()
    }
    pending = [photo_id for photo_id in ids if photo_id not in cached]
    if pending:
        client = auth_flickr(use_cached_token=True)
        failed = 0
        with requests.Session() as session:
            session.mount("https://live.staticflickr.com/", SSLContextAdapter())
            for photo_id in pending:
                if not _download_original(client, session, photo_id, output_dir):
                    failed += 1
        if failed:
            raise click.ClickException(
                f"Could not download {failed} of {len(ids)} photos."
            )
    logger.info("%d originals available in %s", len(ids), output_dir)
