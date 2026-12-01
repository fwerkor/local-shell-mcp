#!/usr/bin/env python3
"""Create a verified compact copy of a stopped Controller's SQLite database."""

from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def compact(source: Path, destination: Path) -> None:
    source = source.resolve(strict=True)
    destination = destination.resolve()
    # Reserve an empty private destination without overwriting an existing
    # backup or database. VACUUM INTO accepts an existing empty file.
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True)) as db:
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("Database has active readers or writers; stop the Controller first")
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("VACUUM INTO ?", (str(destination),))
        with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Compact copy failed SQLite quick_check")
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                raise RuntimeError("Compact copy did not enable incremental vacuum")
        with destination.open("r+b") as output:
            os.fsync(output.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--offline", action="store_true", required=True,
                        help="Confirm every process using the source database is stopped")
    args = parser.parse_args()
    compact(args.source, args.destination)
    print(f"Verified compact copy: {args.destination} ({args.destination.stat().st_size:,} bytes)")
    print("Original database retained. Replace it only while all Controllers are stopped.")


if __name__ == "__main__":
    main()
