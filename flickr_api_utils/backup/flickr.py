from collections.abc import Callable, Generator
from functools import partial
from itertools import count
import logging
import re
import time
from xml.etree.ElementTree import Element, ParseError, fromstring
from xml.parsers import expat

from attrs import define
from flickrapi import FlickrAPI
from flickrapi.exceptions import FlickrError
from requests import Response
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)

SEARCH_LIMIT = 4000
# Include the published search extras and fields observed in live search responses.
SEARCH_EXTRAS = (
    "description,license,date_upload,date_taken,owner_name,icon_server,original_format,"
    "last_update,geo,tags,machine_tags,o_dims,views,media,path_alias,"
    "can_addmeta,can_comment,can_download,can_share,contact,content_type,"
    "count_comments,count_faves,count_views,icon_urls,icon_urls_deep,isfavorite,ispro,"
    "needs_interstitial,owner_datecreate,publiceditability,realname,rotation,"
    "safety_level,"
    "secret_h,secret_k,sizes,"
    "url_sq,url_t,url_s,url_q,url_m,url_n,url_w,url_z,url_c,url_l,url_h,url_k,"
    "url_3k,url_4k,url_f,url_5k,url_6k,url_o"
)
RATE_LIMIT_MESSAGE = re.compile(
    r"rate[ -]?limit|too many requests|request limit|call limit|throttl", re.IGNORECASE
)


class BackupError(Exception):
    pass


class InvalidResponse(BackupError):
    pass


class RateLimited(BackupError):
    pass


@define(frozen=True)
class XMLFragment:
    attributes: dict[str, str]
    raw_xml: bytes


@define(frozen=True)
class Photo:
    photo_id: int
    upload_date: int
    raw_xml: bytes


@define(frozen=True)
class SearchPage:
    photos: list[Photo]
    total: int
    page_size: int
    number: int


def parse_flickr_xml(
    raw: bytes, item_path: list[str]
) -> tuple[dict[str, str], list[XMLFragment]]:
    parser = expat.ParserCreate()
    path = []
    parent_path = item_path[:-1]
    end_tag = re.compile(rb"</" + item_path[-1].encode("ascii") + rb"\s*>")
    status = None
    parent_attributes = None
    item_attributes = {}
    item_start = 0
    items = []

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal status, parent_attributes, item_attributes, item_start
        path.append(name)
        if path == ["rsp"]:
            status = attributes.get("stat")
        elif path == ["rsp", "err"] and status == "fail":
            raise FlickrError(
                attributes.get("msg", "Flickr request failed"), attributes.get("code")
            )
        if path == parent_path:
            if parent_attributes is not None:
                raise InvalidResponse("Flickr XML contains multiple result containers.")
            parent_attributes = attributes
        elif path == item_path:
            item_attributes = attributes
            item_start = parser.CurrentByteIndex

    def end(_name: str) -> None:
        if path == item_path:
            # Expat points past a self-closing tag or at a separate closing tag.
            # Slice the original bytes to preserve entities, whitespace and nested XML.
            end_index = parser.CurrentByteIndex
            closing_tag = end_tag.match(raw, end_index)
            if closing_tag:
                end_index = closing_tag.end()
            items.append(XMLFragment(item_attributes, raw[item_start:end_index]))
        path.pop()

    def reject_doctype(*_args: object) -> None:
        raise InvalidResponse("Unexpected document type in Flickr XML.")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as exc:
        raise InvalidResponse("Invalid XML in Flickr response.") from exc
    if status != "ok" or parent_attributes is None:
        raise InvalidResponse("Flickr response did not contain the expected results.")
    return parent_attributes, items


def parse_search_xml(raw: bytes) -> SearchPage:
    attributes, items = parse_flickr_xml(raw, ["rsp", "photos", "photo"])
    try:
        return SearchPage(
            [
                Photo(
                    int(item.attributes["id"]),
                    int(item.attributes["dateupload"]),
                    item.raw_xml,
                )
                for item in items
            ],
            int(attributes["total"]),
            int(attributes["perpage"]),
            int(attributes["page"]),
        )
    except (KeyError, ValueError) as exc:
        raise InvalidResponse(
            "Invalid photo metadata in Flickr search response."
        ) from exc


def raise_rate_limit(error: FlickrError | RequestException | InvalidResponse) -> None:
    if (
        isinstance(error, RequestException)
        and error.response is not None
        and error.response.status_code == 429
    ):
        retry_after = error.response.headers.get("Retry-After")
        detail = f" (Retry-After: {retry_after})" if retry_after else ""
        raise RateLimited(f"Flickr API rate limit reached{detail}.") from error
    if isinstance(error, FlickrError) and (
        error.code == 429 or RATE_LIMIT_MESSAGE.search(str(error))
    ):
        raise RateLimited(f"Flickr API rate limit reached: {error}") from error


def check_http_status(response: Response, **kwargs: object) -> None:
    # flickrapi otherwise turns HTTP errors into exceptions without a status or headers.
    response.raise_for_status()


def read_photoset_xml(raw: bytes, album_id: int) -> Element:
    try:
        info = fromstring(raw)
    except ParseError as exc:
        raise BackupError(f"Invalid metadata XML for album {album_id}.") from exc
    if info.tag != "photoset" or info.get("id") != str(album_id):
        raise BackupError(f"Unexpected metadata XML for album {album_id}.")
    return info


def album_photo_count(info: Element, album_id: int) -> int:
    # getInfo's photos includes videos, while getList's photos counts only photos.
    value = info.get("count_photos", info.get("photos", ""))
    try:
        photo_count = int(value)
    except ValueError as exc:
        raise BackupError(f"Invalid photo count for album {album_id}.") from exc
    if not 0 <= photo_count < 2**63:
        raise BackupError(f"Invalid photo count for album {album_id}.")
    return photo_count


def fetch_with_retries[T](
    fetch: Callable[[], T], description: str, max_retries: int, retry_delay: int
) -> T:
    for attempt in count():
        try:
            logger.debug("Fetching %s", description)
            return fetch()
        except (FlickrError, RequestException, InvalidResponse) as exc:
            raise_rate_limit(exc)
            if attempt >= max_retries:
                raise BackupError(
                    f"Flickr request failed for {description}: {exc}"
                ) from exc
            logger.warning(
                "Retrying %s in %d seconds (%d/%d). %s",
                description,
                retry_delay,
                attempt + 1,
                max_retries,
                exc,
            )
            time.sleep(retry_delay)


@define(frozen=True)
class FlickrSearch:
    client: FlickrAPI
    page_size: int
    max_retries: int
    retry_delay: int

    def upload_date(self, photo_id: int, account_id: str) -> int:
        def fetch_date() -> int:
            raw = self.client.photos.getInfo(photo_id=photo_id, format="rest")
            _, items = parse_flickr_xml(raw, ["rsp", "photo"])
            if len(items) != 1 or items[0].attributes.get("id") != str(photo_id):
                raise InvalidResponse(
                    f"Flickr did not return info for photo {photo_id}."
                )

            try:
                photo = fromstring(items[0].raw_xml)
            except ParseError as exc:
                raise InvalidResponse(
                    f"Invalid metadata XML for photo {photo_id}."
                ) from exc
            owner = photo.find("owner")
            if owner is None or not owner.get("nsid"):
                raise InvalidResponse(
                    f"Flickr did not return the owner of photo {photo_id}."
                )
            if owner.get("nsid") != account_id:
                raise BackupError(
                    f"Photo {photo_id} belongs to a different Flickr account."
                )

            dates = photo.find("dates")
            try:
                timestamp = int(dates.get("posted", "")) if dates is not None else -1
            except ValueError as exc:
                raise InvalidResponse(
                    f"Invalid upload date for photo {photo_id}."
                ) from exc
            if timestamp < 0:
                raise InvalidResponse(f"Invalid upload date for photo {photo_id}.")
            return timestamp

        return fetch_with_retries(
            fetch_date,
            f"photo {photo_id} upload date",
            self.max_retries,
            self.retry_delay,
        )

    def fetch(self, lower: int, upper: int, number: int = 1) -> SearchPage:
        def fetch_page() -> SearchPage:
            raw = self.client.photos.search(
                user_id="me",
                min_upload_date=lower,
                max_upload_date=upper,
                sort="date-posted-desc",
                safe_search=3,
                content_types="0,1,2,3",
                video_content_types="0,1,2,3",
                extras=SEARCH_EXTRAS,
                per_page=self.page_size,
                page=number,
                format="rest",
            )
            page = parse_search_xml(raw)
            self._validate_page(page, lower, upper, number)
            return page

        return fetch_with_retries(
            fetch_page,
            f"upload dates {lower}–{upper}, page {number}",
            self.max_retries,
            self.retry_delay,
        )

    def _validate_page(
        self, page: SearchPage, lower: int, upper: int, number: int
    ) -> None:
        if page.number != number or page.page_size != self.page_size or page.total < 0:
            raise InvalidResponse("Unexpected Flickr search pagination information.")
        offset = (number - 1) * page.page_size
        expected = max(0, min(page.page_size, min(page.total, SEARCH_LIMIT) - offset))
        if len(page.photos) != expected:
            raise InvalidResponse(
                "Flickr returned a different number of photos "
                "than its page count indicated."
            )

        previous_date = upper
        ids = set()
        for photo in page.photos:
            if not lower <= photo.upload_date <= previous_date:
                raise InvalidResponse(
                    "Flickr returned a photo outside the requested date range "
                    "or sort order."
                )
            if not 0 < photo.photo_id < 2**63 or photo.photo_id in ids:
                raise InvalidResponse(
                    "Flickr returned an invalid or repeated photo ID within a page."
                )
            ids.add(photo.photo_id)
            previous_date = photo.upload_date


@define(frozen=True)
class PhotosetPage:
    items: list[tuple[int, bytes]]
    total: int
    page_size: int
    pages: int


def parse_photoset_page(
    raw: bytes, item_path: list[str], number: int, album_id: int | None, page_size: int
) -> PhotosetPage:
    attributes, fragments = parse_flickr_xml(raw, item_path)
    try:
        if album_id is not None and int(attributes["id"]) != album_id:
            raise InvalidResponse(
                f"Flickr returned photos for the wrong album ({album_id})."
            )
        items = [(int(item.attributes["id"]), item.raw_xml) for item in fragments]
    except (KeyError, ValueError) as exc:
        raise InvalidResponse("Invalid album or photo ID in Flickr XML.") from exc

    pagination = {}
    for field in ("page", "perpage", "pages", "total"):
        try:
            pagination[field] = int(attributes[field])
        except (KeyError, ValueError) as exc:
            raise InvalidResponse(
                f"Flickr pagination field {field} must be an integer. "
                f"Received {attributes.get(field)!r}."
            ) from exc
    returned_page = pagination["page"]
    returned_size = pagination["perpage"]
    pages = pagination["pages"]
    total = pagination["total"]
    item_count = len(items)

    if returned_page != number:
        raise InvalidResponse(
            f"Flickr returned page={returned_page}. Requested page={number}."
        )
    if total < 0:
        raise InvalidResponse(
            f"Flickr reported total={total}. Expected a nonnegative total."
        )
    if not 0 <= returned_size <= page_size:
        raise InvalidResponse(
            f"Flickr reported perpage={returned_size}. Expected 0 to {page_size}."
        )
    if total == 0:
        if number != 1:
            raise InvalidResponse(
                f"Flickr returned page={number} for total=0. Expected page=1."
            )
        if pages not in (0, 1):
            raise InvalidResponse(
                f"Flickr reported pages={pages} for total=0. Expected 0 or 1."
            )
        expected_items = 0
    else:
        if returned_size == 0:
            raise InvalidResponse(
                f"Flickr reported perpage=0 for total={total}. "
                "Expected a positive page size."
            )
        expected_pages = (total + returned_size - 1) // returned_size
        if pages != expected_pages:
            raise InvalidResponse(
                f"Flickr reported pages={pages}. Expected {expected_pages} "
                f"from total={total} and perpage={returned_size}."
            )
        if number > pages:
            raise InvalidResponse(
                f"Requested page={number} exceeds Flickr's reported pages={pages}."
            )
        expected_items = min(returned_size, total - (number - 1) * returned_size)
    if item_count != expected_items:
        if pages <= 1:
            raise InvalidResponse(
                f"Flickr returned {item_count} entries and reported a total of {total}."
            )
        raise InvalidResponse(
            f"The count on page {number} of {pages} was {item_count}. "
            f"Flickr's reported total of {total} puts the expected count "
            f"at {expected_items}."
        )
    if any(not 0 < item_id < 2**63 for item_id, _ in items):
        raise InvalidResponse("Flickr returned an invalid album or photo ID.")
    return PhotosetPage(items, total, returned_size, pages)


@define(frozen=True)
class FlickrAlbums:
    client: FlickrAPI
    account_id: str
    list_page_size: int
    photos_page_size: int
    max_retries: int
    retry_delay: int
    log_every: int

    def info(self, album_id: int) -> bytes:
        return fetch_with_retries(
            partial(self._info_once, album_id),
            f"album {album_id} info",
            self.max_retries,
            self.retry_delay,
        )

    def _info_once(self, album_id: int) -> bytes:
        raw = self.client.photosets.getInfo(
            user_id=self.account_id, photoset_id=album_id, format="rest"
        )
        _, items = parse_flickr_xml(raw, ["rsp", "photoset"])
        if len(items) != 1 or items[0].attributes.get("id") != str(album_id):
            raise InvalidResponse(f"Flickr did not return info for album {album_id}.")
        if items[0].attributes.get("owner", self.account_id) != self.account_id:
            raise InvalidResponse(
                f"Album {album_id} belongs to a different Flickr account."
            )
        return items[0].raw_xml

    def albums(self) -> Generator[tuple[int, bytes]]:
        return self._items(
            self.client.photosets.getList,
            ["rsp", "photosets", "photoset"],
            self.list_page_size,
            "album list",
        )

    def photos(self, album_id: int, title: str) -> bytes:
        items = self._items(
            partial(self.client.photosets.getPhotos, photoset_id=album_id),
            ["rsp", "photoset", "photo"],
            self.photos_page_size,
            f"album {album_id} photos",
            album_id,
            title,
        )
        # Preserve the raw fragments and Flickr page order in one XML document.
        return b"<photos>" + b"".join(raw for _, raw in items) + b"</photos>"

    def _items(
        self,
        request: Callable[..., bytes],
        item_path: list[str],
        page_size: int,
        description: str,
        album_id: int | None = None,
        title: str = "",
    ) -> Generator[tuple[int, bytes]]:
        def fetch_page(number: int) -> PhotosetPage:
            raw = request(
                user_id=self.account_id, page=number, per_page=page_size, format="rest"
            )
            return parse_photoset_page(raw, item_path, number, album_id, page_size)

        previous_pagination = None
        seen_ids = set()
        for number in count(1):
            page = fetch_with_retries(
                partial(fetch_page, number),
                f"{description}, page {number}",
                self.max_retries,
                self.retry_delay,
            )
            pagination = (page.total, page.page_size, page.pages)
            page_ids = {item_id for item_id, _ in page.items}
            if previous_pagination is not None and pagination != previous_pagination:
                raise BackupError(
                    f"Flickr pagination changed for {description}. Page {number} "
                    f"reported (total, perpage, pages)={pagination}. The previous page "
                    f"reported {previous_pagination}. Run the command again."
                )
            if len(page_ids) != len(page.items) or not seen_ids.isdisjoint(page_ids):
                raise BackupError(
                    f"Flickr results changed while reading {description}. "
                    "Run the command again."
                )
            seen_ids.update(page_ids)
            previous_pagination = pagination
            if number == 1 and album_id is None:
                logger.info("Albums found %d.", page.total)
            pages = max(1, page.pages)
            if number == 1 or number % self.log_every == 0 or number == pages:
                if album_id is None:
                    logger.info("Page %d/%d.", number, pages)
                else:
                    logger.info(
                        "Album photo list %d/%d for %r (%d).",
                        number,
                        pages,
                        title if title.strip() else "Untitled album",
                        album_id,
                    )
            yield from page.items
            if number >= page.pages:
                return
