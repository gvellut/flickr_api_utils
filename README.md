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
- **photo** manages photos, samples backup IDs, downloads originals and matches Flickr EXIF
- **album** lists, downloads, creates, deletes and reorders albums
- **upload**: Upload photos to Flickr (complete workflow, resume, diff)
- **local** indexes EXIF, crops images and copies photos from an SD card


### Examples

```bash
# List all albums
python -m flickr_api_utils album list

# Download photos from an album
python -m flickr_api_utils album download \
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
It saves each result in `flickr_exif(image_id, raw_xml, status_code)` and
commits it immediately. For existing caches, including those from `flickr-img exif`,
the command adds `status_code` automatically without rebuilding the table.

| Flickr result | `raw_xml` | `status_code` |
| --- | --- | --- |
| Success, including previously cached photos | Original EXIF XML | `NULL` |
| Photo not found (Flickr error `1`) | Empty string | `3` |

Rerunning skips all cached IDs, including photos marked as missing.
Permission errors and other failures leave the ID uncached.

```bash
python -m flickr_api_utils photo exif \
  --input-db ./flickr.sqlite3 --output-db ./flickr-exif.sqlite
```

The options override `FAU_PHOTOS_DB` and `FAU_EXIF_DB`, respectively. To use
both paths from the project `.env`, launch **photo exif** in VS Code or run
`uv run --env-file .env python -m flickr_api_utils photo exif`.

Requests start at least 1.1 seconds apart. The command detects an outage from
Flickr API error `201` or the message “Flickr API service is not currently
available” with any code, including `0`. It retries the same photo after waits
of 5, 10, 20, 40 and 60 minutes, even if the error code changes. If the service
is still unavailable on the last retry, the run stops after 2 hours and 15
minutes of waiting. Saved rows are preserved and the affected photo remains
uncached for the next run.

Other transient errors get up to three retries with a five-second delay.
HTTP 429 stops the run immediately.

### Match Flickr photos to local files

These commands work offline. To index a photo library, make sure the
`exiftool` executable is on your `PATH`.

```bash
flickr-api-utils local exif --local-photo-folder /path/to/photos --db local-exif.sqlite
flickr-api-utils photo backup subset --input-db flickr.sqlite3 -n 10 -o sample.csv
flickr-api-utils photo match-exif --sample-csv sample.csv --confirm --summary
flickr-api-utils photo match-exif --flickr-db flickr-exif.sqlite \
  --local-db local-exif.sqlite --confirm -o match-exif.sqlite
```

`local exif` recursively indexes photos in `local_exif(relative_path, metadata,
create_date)`. Paths are relative to the scanned folder. Use one index per
folder. Existing indexes from `flickr-img local-exif` work in place. The command
commits every batch (100 files by default, configurable with `--batch-size`).
Rerunning skips indexed paths unless you pass `--force`. You can set
`FAU_LOCAL_PHOTO_FOLDER` and `FAU_LOCAL_EXIF_DB` for the folder and index.

`photo backup subset` draws up to `-n` distinct photos at random per UTC upload
year from the backup (`--input-db` or `FAU_PHOTOS_DB`). The CSV has one
`photo_id` column. Pass it to `photo match-exif` with `-i` or `--sample-csv`
to check each listed ID once. IDs missing from the Flickr EXIF cache count as
unmatched. Without a CSV, the matcher checks every ID in that cache.

The matcher compares `ExifIFD:CreateDate` to the second, ignoring offsets
and subseconds. This is the default and can also be selected with `--only-date`.
`--confirm` checks `IFD0:Make` and `XMP-xmpMM:DocumentID` on every candidate,
including a single match. Each value must agree after trimming and ignoring
case, or be missing on both sides.

| Match option | Environment variable | Default |
| --- | --- | --- |
| `--flickr-db` | `FAU_EXIF_DB` | `flickr-exif.sqlite` |
| `--local-db` | `FAU_LOCAL_EXIF_DB` | `local-exif.sqlite` |
| `-o`, `--output` | `FAU_MATCH_EXIF_DB` | `match-exif.sqlite` |

The result database contains three tables. Both path columns retain the
relative paths from the local index.

| Table | Contents |
| --- | --- |
| `single_match(flickr_id, path)` | One row per Flickr photo with one candidate |
| `multiple_match(flickr_id, path)` | One row per candidate for a Flickr photo with several matches |
| `no_match(flickr_id)` | One row per Flickr photo without a candidate |

If the output already exists, matching stops unless you use `--create` to
append a timestamp before the extension or `--overwrite` to replace the entire
database. The summary counts Flickr IDs in each category and groups unmatched
IDs by Flickr EXIF creation year, using `Unknown year` for missing or invalid
dates. Use `--summary` to print the counts without writing a database.

### Download originals from a backup subset

Use the same `photo_id` CSV for downloading originals and testing EXIF matches.

```bash
flickr-api-utils photo backup subset --input-db flickr.sqlite3 -n 10 -o sample.csv
flickr-api-utils photo download -i sample.csv -o ./downloads
```

`photo download` reads each ID once from `--input` and requests the signed
Original URL from Flickr. It saves the original bytes and extension under
`--output-dir` (default `./downloads`), for example `54828191514.JPG`.
Rerunning skips existing JPEG and PNG originals by ID. Transient errors get
up to three attempts. HTTP 429 stops the download so you can resume later.

### Accepting Flickr URLs

Most commands that accept album or photo IDs also accept Flickr URLs. For example:

```bash
# These are equivalent:
python -m flickr_api_utils album download --album 72157720209505213 --output ./downloads
python -m flickr_api_utils album download --album https://www.flickr.com/photos/o_0/albums/72157720209505213 --output ./downloads

# Photo URLs work too (with or without the /in/... suffix):
python -m flickr_api_utils album download --album 72157720209505213 --output ./downloads \
  --start-id https://www.flickr.com/photos/o_0/54828191514/in/dateposted/
python -m flickr_api_utils album download --album 72157720209505213 --output ./downloads \
  --start-id 54828191514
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
