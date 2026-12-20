"""Random yearly samples of Flickr IDs from a local photo backup."""

import csv
from pathlib import Path

import click

from .storage import open_backup_for_output


def export_subset(input_db: Path, output: Path, num_per_year: int) -> None:
    """Sample without replacement within each UTC upload year."""
    output = output.expanduser().resolve()
    with open_backup_for_output(
        input_db.expanduser().resolve(), output, "subset"
    ) as db:
        rows = db.execute(
            """
            WITH ranked AS (
                SELECT photo_id, row_number() OVER (
                    PARTITION BY strftime('%Y', upload_date, 'unixepoch')
                    ORDER BY random()
                ) AS position
                FROM photos
            )
            SELECT photo_id FROM ranked WHERE position <= ?
            """,
            (num_per_year,),
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        with click.open_file(output, "w", encoding="utf-8", atomic=True) as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(["photo_id"])
            writer.writerows(rows)


def read_subset(path: Path) -> list[str]:
    """Read each requested ID once, including IDs absent from the EXIF cache."""
    ids = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or "photo_id" not in reader.fieldnames:
            raise click.ClickException(f"{path} needs a photo_id column.")
        for row in reader:
            photo_id = (row["photo_id"] or "").strip()
            if not photo_id.isascii() or not photo_id.isdecimal():
                raise click.ClickException(
                    f"Invalid photo_id in {path} at line {reader.line_num}."
                )
            ids[photo_id] = None
    return list(ids)
