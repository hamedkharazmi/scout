"""Create a private, consistent SQLite snapshot without pausing Scout."""

import argparse
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from scout.local import ScoutError, private_directory, private_file

DAILY_NAME = re.compile(r"scout-\d{8}T\d{6}Z\.sqlite3\Z")


def snapshot(source: Path, destination: Path):
    private_file(source)
    private_directory(destination.parent)
    fd, temporary_name = tempfile.mkstemp(prefix=".scout-snapshot-", dir=destination.parent)
    temporary = Path(temporary_name)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)) as source_db, closing(
            sqlite3.connect(temporary)
        ) as target_db:
            source_db.backup(target_db, pages=128)
            if target_db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ScoutError("Scout backup could not produce a standalone SQLite snapshot.")
            transient_tables = {row[0] for row in target_db.execute("""
                SELECT name FROM sqlite_schema WHERE type='table'
                    AND name IN ('x_timeline_posts','x_discovery_leads','x_lead_reviews','x_discovery_metrics','youtube_discovery_items','monid_discovery_items')
            """)}
            with target_db:
                if "x_timeline_posts" in transient_tables:
                    target_db.execute("DELETE FROM x_timeline_posts")
                if "x_discovery_leads" in transient_tables:
                    target_db.execute("""UPDATE x_discovery_leads SET post_id=NULL,project_url=NULL,rank=0,state='expired'
                        WHERE state<>'expired' OR rank<>0""")
                if "x_discovery_metrics" in transient_tables:
                    target_db.execute("DELETE FROM x_discovery_metrics")
                if "youtube_discovery_items" in transient_tables:
                    target_db.execute("DELETE FROM youtube_discovery_items")
                if "monid_discovery_items" in transient_tables:
                    target_db.execute("DELETE FROM monid_discovery_items")
                if "x_lead_reviews" in transient_tables:
                    target_db.execute("DELETE FROM x_lead_reviews")
            if transient_tables:
                # Remove the deleted payloads and freelist pages from the snapshot file.
                target_db.execute("VACUUM")
            if target_db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ScoutError("Scout backup failed the SQLite integrity check.")
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        # Publish only a closed and checked snapshot. A collision must never replace a backup.
        os.link(temporary, destination)
        temporary.unlink()
        handle = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("directory", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--keep", type=int, help="retain this many scheduled snapshots")
    group.add_argument("--name", help="create a named snapshot outside scheduled retention")
    args = parser.parse_args()
    if args.keep is not None and args.keep < 1:
        parser.error("--keep must be positive")
    if args.name and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.sqlite3", args.name)
                      or DAILY_NAME.fullmatch(args.name)):
        parser.error("--name must be a SQLite filename outside the scheduled naming pattern")
    name = args.name or datetime.now(UTC).strftime("scout-%Y%m%dT%H%M%SZ.sqlite3")
    os.umask(0o077)
    try:
        snapshot(args.source, args.directory / name)
        if args.keep:
            daily = sorted(
                (entry for entry in args.directory.iterdir()
                 if DAILY_NAME.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink()),
                reverse=True,
            )
            for old in daily[args.keep:]:
                old.unlink()
    except ScoutError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, "Scout backup failed. Check database access, space, and snapshot name.\n")
    print(f"Private SQLite snapshot verified: {name}")


if __name__ == "__main__":
    main()
