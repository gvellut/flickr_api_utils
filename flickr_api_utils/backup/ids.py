"""Validate numeric IDs and full Flickr links before opening the backup."""

import re
from urllib.parse import urlsplit

import click

ALBUM_PATH = re.compile(
    r"/photos/[^/]+/(?:albums/|sets/|[0-9]+/in/(?:album|set)-)"
    r"(?P<id>[0-9]+)(?:/|$)"
)
PHOTO_PATH = re.compile(r"/photos/[^/]+/(?P<id>[0-9]+)(?:/|$)")


def parse_id(value: str, kind: str, option: str) -> int:
    path = PHOTO_PATH if kind == "photo" else ALBUM_PATH
    value = value.strip()
    if not re.fullmatch(r"[0-9]+", value):
        if "://" not in value and not value.startswith("//"):
            value = f"//{value}"
        try:
            url = urlsplit(value)
        except ValueError as exc:
            raise click.BadParameter(
                f"Invalid Flickr {kind} URL.", param_hint=option
            ) from exc
        host = url.hostname or ""
        match = path.match(url.path)
        if (
            url.scheme not in ("", "https", "http")
            or not (host == "flickr.com" or host.endswith(".flickr.com"))
            or not match
        ):
            raise click.BadParameter(
                f"Expected a {kind} ID or Flickr {kind} URL.", param_hint=option
            )
        value = match["id"]

    if len(value) > 19 or not 0 < int(value) < 2**63:
        raise click.BadParameter(
            f"{kind.title()} ID is out of range.", param_hint=option
        )
    return int(value)
