# Flickr API Utilities

Command-line utilities for managing photos and albums on Flickr.

## Installation

This project uses [uv](https://github.com/astral-sh/uv) for dependency management.

```bash
uv sync
```

## API Key

You need a JSON file named `api_key.json` in your working directory with your Flickr API key and secret:

```json
{
    "key": "your_api_key_here",
    "secret": "your_api_secret_here"
}
```

To get API credentials, visit: https://www.flickr.com/services/api/misc.api_keys.html

When the Flickr authorization opens in the browser and you accept, the page will communicate with the script to transmit the token. It will be cached for later in the `.flickr` folder in the project (listed in `.gitignore`). That folder can be deleted to clear the cache and force a relogin.

## Usage

The utilities are organized into command groups:

```bash
# Run as a module
python -m flickr_api_utils --help

# Or if installed
flickr-api-utils --help
```

### Command Groups

- **backup** downloads photo and album metadata to SQLite and reads it back
- **photo**: Photo management (download, replace, search, correct dates, cache Flickr EXIF)
- **album**: Album management (list, create, delete, reorder)
- **upload**: Upload photos to Flickr (complete workflow, resume, diff)
- **local**: Local file operations (crop images, copy from SD card)


### Examples

```bash
# List all albums
python -m flickr_api_utils album list

# Download photos from an album
python -m flickr_api_utils photo download \
  --album https://www.flickr.com/photos/user/albums/72177720318026202 \
  --output ./downloads

# Upload photos
python -m flickr_api_utils upload complete \
  --folder ./photos \
  --album 72157720209505213 \
  --public

# Crop images to 4:3 aspect ratio
python -m flickr_api_utils local crop43 ./input ./output
```

### Back up Flickr metadata

Use one SQLite database per Flickr account. Set `FAU_PHOTOS_DB` to the database
path in `.env`. An existing `flickr_maps` backup works in place. To choose a
different file for one command, pass `--db PATH` after the subcommand.

```bash
uv run --env-file .env flickr-api-utils backup photo
uv run --env-file .env flickr-api-utils backup album
uv run --env-file .env flickr-api-utils backup summary -o summary.toml
uv run --env-file .env flickr-api-utils backup export photo 55894425 -o photo.xml
uv run --env-file .env flickr-api-utils backup export album 72177720336330019 -o album.txt
```

The two download commands use the same `api_key.json` and `.flickr` token cache
as the other commands. They create the database if needed and share a process
lock with `flickr_maps`. HTTP 429 stops the download. Rerun after the limit
resets to continue from committed data.

#### Photos

`backup photo` saves original search XML, working from newest to oldest.
It rechecks the newest saved upload second, then skips completed ranges.
Use `--force` to refresh saved metadata. `--start-id` accepts a photo ID or
Flickr URL and includes the entire second in which that photo was uploaded.
The command looks up the timestamp locally first and asks Flickr if needed.

#### Albums

`backup album` saves album metadata and ordered photo lists. A list-based run
reads the whole index to update positions and remove albums missing from
Flickr. `--start-id` limits the download through the specified album in Flickr
order, inclusive. `--album ID_OR_URL` selects one album, ignores the cutoff
and skips the index update. New single albums get a position on the next
list-based run.

| Options | Effect |
| --- | --- |
| None | Download new albums with their photo lists. |
| `--no-photos` | Download new album metadata and counts only. |
| `--with-photos` | Refresh counts and fetch missing photo lists. |
| `--force` | Refresh metadata, counts and photo lists even for saved albums. |
| `--force --no-photos` | Refresh metadata and counts while keeping saved lists. |

#### Summary and export

These commands read a snapshot without contacting Flickr. They require
`-o` or `--output` and protect the database and SQLite sidecar files.

- `backup summary` writes TOML with albums in Flickr order, counts,
  and photo totals by UTC upload month. `photo_list_saved` is true even for a
  fetched empty list.
- `backup export photo ID` copies the saved photo XML byte for byte.
- `backup export album ID` writes the album XML, a line containing `======`,
  then the photo list XML if available. Both export commands take numeric IDs.

#### Backup settings

Command-line values override environment variables. Use `--help` on a
subcommand to see its settings. For downloads, replace `<KIND>` below with
`PHOTO` or `ALBUM`. Omit a cutoff to process the full range.

| Option | Environment variable | Default |
| --- | --- | --- |
| `--db` | `FAU_PHOTOS_DB` | Required |
| `--start-id` | `FAU_BACKUP_<KIND>_START_ID` | No cutoff |
| `--force` | `FAU_BACKUP_<KIND>_FORCE` | Off |
| `--log-every` | `FAU_BACKUP_<KIND>_LOG_EVERY` | 1 page |
| `--request-timeout` | `FAU_BACKUP_<KIND>_REQUEST_TIMEOUT` | 60 seconds |
| `--max-retries` | `FAU_BACKUP_<KIND>_MAX_RETRIES` | 3 |
| `--retry-delay` | `FAU_BACKUP_<KIND>_RETRY_DELAY` | 5 seconds |
| `--page-size` | `FAU_BACKUP_PHOTO_PAGE_SIZE` | 500 |
| `--log-time` | `FAU_BACKUP_PHOTO_LOG_TIME` | Off |
| `--album` | `FAU_BACKUP_ALBUM_ID` | Full index |
| `--list-page-size` | `FAU_BACKUP_ALBUM_LIST_PAGE_SIZE` | 500 |
| `--photos-page-size` | `FAU_BACKUP_ALBUM_PHOTOS_PAGE_SIZE` | 500 |
| `--no-photos` | `FAU_BACKUP_ALBUM_NO_PHOTOS` | Off |
| `--with-photos` | `FAU_BACKUP_ALBUM_WITH_PHOTOS` | Off |

Use `backup --debug` or `FAU_BACKUP_DEBUG=1` for detailed logging.
For summary output use `FAU_BACKUP_SUMMARY_OUTPUT`. Export commands accept
`FAU_BACKUP_EXPORT_<KIND>_ID` and `FAU_BACKUP_EXPORT_<KIND>_OUTPUT`.

### Cache Flickr EXIF

`photo exif` reads `photos.photo_id` from the SQLite backup in read-only mode.
It saves the original XML in `flickr_exif(image_id, raw_xml)`, the same
format as `flickr-img exif`. Each successful response is committed immediately.
Rerunning skips existing IDs.

```bash
python -m flickr_api_utils photo exif \
  --input-db ./flickr.sqlite3 --output-db ./flickr-exif.sqlite
```

The options override `FAU_PHOTOS_DB` and `FAU_EXIF_DB`, respectively. To use
both paths from the project `.env`, launch **photo exif** in VS Code or run
`uv run --env-file .env python -m flickr_api_utils photo exif`.

Requests start at least 1.1 seconds apart. Missing or inaccessible photos are
skipped. Transient errors get up to three retries with a five-second delay.
HTTP 429 stops the run and preserves previously saved responses.

### Accepting Flickr URLs

Most commands that accept album or photo IDs also accept Flickr URLs. For example:

```bash
# These are equivalent:
python -m flickr_api_utils album delete 72157720209505213
python -m flickr_api_utils photo download --album https://www.flickr.com/photos/o_0/albums/72157720209505213

# Photo URLs work too (with or without the /in/... suffix):
python -m flickr_api_utils photo download --start-id https://www.flickr.com/photos/o_0/54828191514/in/dateposted/
python -m flickr_api_utils photo download --start-id 54828191514
```

## Launch Upload with VSCode

Added to launch config:

```json
"envFile": "${workspaceFolder}/upload_params/plate_sixtfac.env"
```

In `<params>.env`:

```sh
FAU_FOLDER="/Volumes/CrucialX8/photos/20250807_plate_sixtfac/xs20"
FAU_CREATE_ALBUM=1
FAU_ALBUM_NAME="Randonnée des Grandes Platières à Sixt par les Gorges de Sales"
# FAU_ALBUM_ID="https://www.flickr.com/photos/o_0/albums/72177720329227813"
FAU_ARCHIVE=1
```

Switch as needed.

## Other Resources

Find NSID by URL: https://www.flickr.com/services/api/flickr.urls.lookupUser.html
