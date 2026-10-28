#!/usr/bin/env python3
"""Nightly copy of the Larder database, checked before it's kept.

Uses SQLite's online backup, so it's safe to run while the web service or a
catalogue crawl is writing, and it picks up everything still sitting in
larder.db-wal (a plain cp doesn't). The copy is opened again afterwards and
has to pass PRAGMA integrity_check and have the same number of products as the
database had at the moment it was copied, otherwise it's thrown away and this
exits non-zero.

Copies go to $LARDER_BACKUP_DIR, or $LARDER_DATA/backups if that isn't set, as
nightly-YYYY-MM-DD.db, with secret.key copied alongside as
nightly-YYYY-MM-DD.secret.key (you need both to restore and stay logged in).
The newest 14 copies are kept, plus the Sunday copy for each of the last 8
weeks. Everything else with the nightly- prefix is removed, but only after
tonight's copy has passed its checks. update.sh's own larder-*.db copies in
the same folder are left alone.

Example cron entry, if you'd rather not use the systemd timer (04:00 nightly):
0 4 * * * cd /opt/larder && LARDER_DATA=/var/lib/larder python3 scripts/backup_db.py >> /var/log/larder-backup.log 2>&1

update.sh also uses this for its pre-update copy, via --output.
"""
import argparse
import datetime
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "nightly-"
DAILY = 14
WEEKLY = 8
SUNDAY = 6


class BackupError(Exception):
    pass


def _private_file(path):
    # create it 0600 up front rather than chmod afterwards, so there's no
    # moment where it's readable by anyone else
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


def _read_only(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def verify(path, expected):
    """Open the copy fresh and make sure it's sound and complete."""
    copy = _read_only(path)
    try:
        check = [r[0] for r in copy.execute("PRAGMA integrity_check")]
        if check != ["ok"]:
            raise BackupError("integrity check failed on the copy: " + "; ".join(check[:5]))
        count = copy.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    finally:
        copy.close()
    if count != expected:
        raise BackupError(f"the copy has {count} products, the database had {expected}")
    return count


def snapshot(source, target):
    """Online backup of source into target, verified before it takes the
    target's name. Returns the number of products in the copy."""
    source, target = Path(source), Path(target)
    if not source.is_file():
        raise BackupError(f"no database at {source}")
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        _private_file(tmp)
        src = _read_only(source)
        try:
            src.execute("BEGIN")  # one snapshot for both the count and the copy
            expected = src.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode = DELETE")  # one self-contained file, no -wal beside it
            finally:
                dst.close()
        finally:
            src.close()
        os.chmod(tmp, 0o600)
        count = verify(tmp, expected)
        os.replace(tmp, target)
    except sqlite3.Error as e:
        raise BackupError(f"sqlite error: {e}") from e
    finally:
        for leftover in (tmp, tmp.with_name(tmp.name + "-journal")):
            leftover.unlink(missing_ok=True)
    return count


def copy_secret(source, target):
    """Copy secret.key next to the backup, 0600. Returns False if there isn't one."""
    source, target = Path(source), Path(target)
    if not source.is_file():
        return False
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        _private_file(tmp)
        tmp.write_bytes(source.read_bytes())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def prune(folder, daily=DAILY, weekly=WEEKLY):
    """Keep the newest `daily` nightly copies plus the newest `weekly` Sunday
    copies, delete the rest along with their secret.key. Returns (kept, removed)
    as lists of dates, newest first."""
    copies = {}
    for path in Path(folder).glob(PREFIX + "*.db"):
        try:
            copies[datetime.date.fromisoformat(path.name[len(PREFIX):-len(".db")])] = path
        except ValueError:
            continue  # not one of ours
    dates = sorted(copies, reverse=True)
    sundays = [d for d in dates if d.weekday() == SUNDAY]
    keep = set(dates[:daily]) | set(sundays[:weekly])
    removed = []
    for day in dates:
        if day in keep:
            continue
        path = copies[day]
        path.unlink(missing_ok=True)
        path.with_name(path.stem + ".secret.key").unlink(missing_ok=True)
        removed.append(day)
    return [d for d in dates if d in keep], removed


def nightly(data, folder, today=None):
    """Take tonight's copy and apply retention. Returns the summary line."""
    data, folder = Path(data), Path(folder)
    today = today or datetime.date.today()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # anything a killed run left behind
    for stale in folder.glob(f".{PREFIX}*.tmp-*"):
        stale.unlink(missing_ok=True)
    target = folder / f"{PREFIX}{today.isoformat()}.db"
    count = snapshot(data / "larder.db", target)
    key = copy_secret(data / "secret.key", target.with_name(target.stem + ".secret.key"))
    kept, removed = prune(folder)
    size = target.stat().st_size / 1024 / 1024
    return (f"backup ok: {target} ({size:.1f} MB, {count} products, integrity ok, "
            f"secret.key {'copied' if key else 'not found'}); "
            f"{len(kept)} copies kept, {len(removed)} removed")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Back up the Larder database and check the copy.")
    parser.add_argument("--output", type=Path,
                        help="write one checked copy to exactly this file and stop, no retention")
    args = parser.parse_args(argv)
    data = Path(os.environ.get("LARDER_DATA") or ROOT / "data")
    try:
        if args.output:
            count = snapshot(data / "larder.db", args.output)
            print(f"backed up the database to {args.output} ({count} products, integrity ok)")
        else:
            folder = Path(os.environ.get("LARDER_BACKUP_DIR") or data / "backups")
            print(nightly(data, folder))
    except (BackupError, OSError) as e:
        print(f"backup FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
