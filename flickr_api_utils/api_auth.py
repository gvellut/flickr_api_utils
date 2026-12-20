import json
from pathlib import Path
import random
import re
import string

from addict import Dict as Addict
import flickrapi
from requests import HTTPError, Session


def generate_random_string(length):
    letters = string.ascii_letters + string.digits
    result_str = "".join(random.choice(letters) for i in range(length))
    return result_str


def flickr_error_code(error: Exception) -> int | None:
    if isinstance(error, HTTPError) and error.response is not None:
        return error.response.status_code
    if isinstance(error, flickrapi.FlickrError):
        # flickrapi reports HTTP errors in the message, API errors in .code.
        if error.code is not None:
            return error.code
        match = re.search(r"Status code (\d+)", str(error))
        if match:
            return int(match[1])
    return None


def auth_flickr(
    *,
    use_cached_token: bool = False,
    session: Session | None = None,
    timeout: int | None = None,
) -> flickrapi.FlickrAPI:
    with open("api_key.json") as f:
        flickr_key = Addict(json.load(f))

    api_key = flickr_key.key
    api_secret = flickr_key.secret

    flickr = flickrapi.FlickrAPI(
        api_key,
        api_secret,
        format="parsed-json",
        timeout=timeout,
        token_cache_location=Path("./.flickr").resolve(),
    )

    if session is not None:
        # Keep caller-specific response hooks off flickrapi's shared session.
        flickr.flickr_oauth.session = session

    v = generate_random_string(5)
    flickr.flickr_oauth.session.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit"
            f"/537.36 (KHTML, like Gecko) Chrome/120.0.0.0v{v} Safari/537.3"
        }
    )

    # FlickrAPI already signs requests with the cached token. For paced calls,
    # avoid an extra checkToken request, which also clears the token on HTTP 429.
    if use_cached_token and flickr.token_cache.token is not None:
        return flickr

    if not flickr.token_valid(perms="write"):
        flickr.authenticate_via_browser(perms="write")

    return flickr
