#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
# uv run python  ./sqlite_dump.py .flickr/oauth-tokens.sqlite

from __future__ import annotations

import argparse
from collections.abc import Iterable
import json
import os
import sqlite3
import sys


def quote_ident(name: str) -> str:
    # SQLite identifier quoting with double-quotes
    return f'"{name.replace(chr(34), chr(34) * 2)}"'


def to_jsonable(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        b = bytes(value)
        return {"__type__": "bytes", "len": len(b), "hex": b.hex()}
    return value


def iter_tables(conn: sqlite3.Connection, include_system: bool) -> Iterable[str]:
    sql = "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    for (name,) in conn.execute(sql):
        if not include_system and name.startswith("sqlite_"):
            continue
        yield name


def get_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    cols: list[str] = []
    for row in conn.execute(f"PRAGMA table_info({quote_ident(table)})"):
        cols.append(row[1])  # name
    return cols


def dump_table(conn: sqlite3.Connection, table: str) -> None:
    cols = get_columns(conn, table)

    print()
    print(f"== TABLE: {table} ==")
    print(f"columns({len(cols)}): {', '.join(cols) if cols else '(none)'}")

    try:
        (rowcount,) = conn.execute(
            f"SELECT COUNT(*) FROM {quote_ident(table)}"
        ).fetchone()
        print(f"rows: {rowcount}")
    except sqlite3.Error as e:
        print(f"rows: (count failed: {e})")

    cursor = conn.execute(f"SELECT * FROM {quote_ident(table)}")
    for row in cursor:
        # row is a tuple; map to columns for stable output
        obj = {
            cols[i] if i < len(cols) else str(i): to_jsonable(row[i])
            for i in range(len(row))
        }
        print(json.dumps(obj, ensure_ascii=False, default=repr))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="List all tables in a SQLite DB and print all rows (JSONL)."
    )
    parser.add_argument("db_path", help="Path to the .sqlite/.db file")
    parser.add_argument(
        "--include-system",
        action="store_true",
        help="Include SQLite internal tables (sqlite_*)",
    )
    args = parser.parse_args(argv)

    db_path = os.path.expanduser(args.db_path)
    if not os.path.exists(db_path):
        print(f"Error: file not found: {db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = list(iter_tables(conn, include_system=args.include_system))
        print(f"DB: {db_path}")
        print(f"tables({len(tables)}): {', '.join(tables) if tables else '(none)'}")

        for table in tables:
            dump_table(conn, table)

        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
