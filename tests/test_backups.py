"""Database backups: the nightly scripts/backup_db.py and update.sh's copy
before pulling. Everything runs against scratch directories (and a stand-in
git for update.sh), never the real data folder."""
import configparser
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import sys
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import backup_db

ROOT = Path(__file__).resolve().parents[1]


def make_db(path, products=3):
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode = WAL')
    db.execute('CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL)')
    db.executemany('INSERT INTO products(name) VALUES(?)', [(f'item {i}',) for i in range(products)])
    db.commit()
    return db


def corrupt_index(path):
    """A database that still opens and reads, but fails PRAGMA integrity_check:
    two of its pages swapped, so an index no longer matches its table."""
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL)')
    db.execute('CREATE INDEX products_name ON products(name)')
    db.executemany('INSERT INTO products(name) VALUES(?)', [(str(i) * 3,) for i in range(5000)])
    db.commit(); db.close()
    size = 4096
    with open(path, 'r+b') as f:
        f.seek(size * 20); first = f.read(size)
        f.seek(size * 40); second = f.read(size)
        f.seek(size * 20); f.write(second)
        f.seek(size * 40); f.write(first)
    db = sqlite3.connect(path)
    assert db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok'
    db.close()


class UpdateScriptBackup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='larder-update-')
        base = Path(self.temp.name)
        self.checkout = base / 'checkout'
        self.data = base / 'data'
        self.bin = base / 'bin'
        for d in (self.checkout, self.data, self.bin):
            d.mkdir()
        shutil.copy(ROOT / 'update.sh', self.checkout / 'update.sh')
        (self.checkout / 'scripts').mkdir()
        shutil.copy(ROOT / 'scripts' / 'backup_db.py', self.checkout / 'scripts' / 'backup_db.py')
        # stands in for git: records the call, then stops the script before it restarts anything
        self.git_log = base / 'git.log'
        git = self.bin / 'git'
        git.write_text(f'#!/bin/sh\necho "$@" >> "{self.git_log}"\nexit 1\n')
        git.chmod(0o755)

    def tearDown(self):
        self.temp.cleanup()

    def run_update(self):
        env = dict(os.environ, LARDER_DATA=str(self.data), PATH=f'{self.bin}:{os.environ["PATH"]}')
        env.pop('LARDER_SERVICE', None)
        return subprocess.run(['sh', str(self.checkout / 'update.sh')], env=env,
                              capture_output=True, text=True, timeout=60)

    def backups(self):
        return sorted((self.data / 'backups').glob('larder-*.db')) if (self.data / 'backups').exists() else []

    def test_copy_includes_uncheckpointed_wal_and_is_private(self):
        live = make_db(self.data / 'larder.db')
        live.execute('PRAGMA wal_autocheckpoint = 0')
        live.execute("INSERT INTO products(name) VALUES('only in the wal')")
        live.commit()
        self.assertGreater((self.data / 'larder.db-wal').stat().st_size, 0)
        try:
            result = self.run_update()
        finally:
            live.close()
        self.assertIn('pull --ff-only', self.git_log.read_text())
        [backup] = self.backups()
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertIn('4 products, integrity ok', result.stdout)
        copy = sqlite3.connect(backup)
        self.assertEqual(copy.execute('SELECT COUNT(*) FROM products').fetchone()[0], 4)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM products WHERE name='only in the wal'").fetchone()[0], 1)
        self.assertEqual(copy.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        copy.close()

    def test_bad_database_stops_before_pulling(self):
        (self.data / 'larder.db').write_bytes(b'SQLite format 3\x00' + os.urandom(8192))
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('BACKUP FAILED', result.stderr)
        self.assertFalse(self.git_log.exists())
        self.assertEqual(self.backups(), [])

    def test_failed_integrity_check_stops_before_pulling(self):
        corrupt_index(self.data / 'larder.db')
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('integrity check failed', result.stderr)
        self.assertIn('BACKUP FAILED', result.stderr)
        self.assertFalse(self.git_log.exists())
        self.assertEqual(self.backups(), [])

    def test_missing_products_table_stops_before_pulling(self):
        db = sqlite3.connect(self.data / 'larder.db')
        db.execute('CREATE TABLE something_else (id INTEGER PRIMARY KEY)')
        db.commit(); db.close()
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('BACKUP FAILED', result.stderr)
        self.assertFalse(self.git_log.exists())

    def test_keeps_the_last_twenty(self):
        make_db(self.data / 'larder.db').close()
        folder = self.data / 'backups'
        folder.mkdir()
        now = time.time()
        for i in range(25):
            path = folder / f'larder-20260101-0000{i:02d}.db'
            path.write_bytes(b'')
            os.utime(path, (now - 1000 + i, now - 1000 + i))
        self.run_update()
        kept = self.backups()
        self.assertEqual(len(kept), 20)
        # the oldest six went, the new one stayed
        self.assertNotIn(folder / 'larder-20260101-000005.db', kept)
        self.assertIn(folder / 'larder-20260101-000006.db', kept)
        self.assertEqual(len([p for p in kept if not p.name.startswith('larder-20260101-')]), 1)


class NightlyBackup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='larder-backup-')
        base = Path(self.temp.name)
        self.data = base / 'data'
        self.folder = base / 'elsewhere'
        self.data.mkdir()
        self.old_umask = os.umask(0o022)

    def tearDown(self):
        os.umask(self.old_umask)
        self.temp.cleanup()

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_copy_is_valid_complete_and_private(self):
        live = make_db(self.data / 'larder.db', products=7)
        live.execute('PRAGMA wal_autocheckpoint = 0')
        live.execute("INSERT INTO products(name) VALUES('only in the wal')")
        live.commit()
        (self.data / 'secret.key').write_text('not really secret')
        os.chmod(self.data / 'secret.key', 0o600)
        try:
            summary = backup_db.nightly(self.data, self.folder, today=date(2026, 10, 28))
        finally:
            live.close()
        copy_path = self.folder / 'nightly-2026-10-28.db'
        key_path = self.folder / 'nightly-2026-10-28.secret.key'
        self.assertIn('backup ok', summary)
        self.assertIn('8 products, integrity ok', summary)
        self.assertIn('secret.key copied', summary)
        self.assertEqual(self.mode(copy_path), 0o600)
        self.assertEqual(self.mode(key_path), 0o600)
        self.assertEqual(self.mode(self.folder), 0o700)
        self.assertEqual(key_path.read_text(), 'not really secret')
        copy = sqlite3.connect(f'file:{copy_path}?mode=ro', uri=True)
        self.assertEqual(copy.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(copy.execute('SELECT COUNT(*) FROM products').fetchone()[0], 8)
        copy.close()
        # nothing half-written or stray left beside it
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()),
                         ['nightly-2026-10-28.db', 'nightly-2026-10-28.secret.key'])

    def test_source_is_only_read(self):
        make_db(self.data / 'larder.db').close()
        os.chmod(self.data / 'larder.db', 0o400)
        before = (self.data / 'larder.db').read_bytes()
        backup_db.nightly(self.data, self.folder, today=date(2026, 10, 28))
        self.assertEqual((self.data / 'larder.db').read_bytes(), before)

    def test_without_a_secret_key(self):
        make_db(self.data / 'larder.db').close()
        summary = backup_db.nightly(self.data, self.folder, today=date(2026, 10, 28))
        self.assertIn('secret.key not found', summary)
        self.assertFalse((self.folder / 'nightly-2026-10-28.secret.key').exists())

    def test_bad_copy_is_not_kept_and_old_ones_survive(self):
        corrupt_index(self.data / 'larder.db')
        self.folder.mkdir()
        old = [self.folder / f'nightly-2026-09-{d:02d}.db' for d in range(1, 21)]
        for path in old:
            path.write_bytes(b'old')
        with self.assertRaisesRegex(backup_db.BackupError, 'integrity check failed'):
            backup_db.nightly(self.data, self.folder, today=date(2026, 10, 28))
        self.assertFalse((self.folder / 'nightly-2026-10-28.db').exists())
        self.assertEqual(sorted(self.folder.iterdir()), old)

    def test_missing_database_fails(self):
        with self.assertRaisesRegex(backup_db.BackupError, 'no database'):
            backup_db.nightly(self.data, self.folder, today=date(2026, 10, 28))

    def test_retention_keeps_fourteen_daily_and_eight_sundays(self):
        self.folder.mkdir()
        today = date(2026, 10, 28)  # a Wednesday
        days = [today - timedelta(days=n) for n in range(120)]
        for day in days:
            (self.folder / f'nightly-{day.isoformat()}.db').write_bytes(b'')
            (self.folder / f'nightly-{day.isoformat()}.secret.key').write_bytes(b'')
        others = ['larder-20260101-000000.db', 'notes.txt', 'nightly-latest.db']
        for name in others:
            (self.folder / name).write_bytes(b'')

        kept, removed = backup_db.prune(self.folder)

        daily = days[:14]
        sundays = [d for d in days if d.weekday() == 6][:8]
        self.assertEqual(sorted(kept), sorted(set(daily) | set(sundays)))
        self.assertEqual(len(kept) + len(removed), 120)
        # the last 14 days hold two Sundays, so six more weekly copies reach back past them
        self.assertEqual(min(kept), date(2026, 9, 6))
        self.assertEqual(min(kept).weekday(), 6)
        for day in days:
            exists = (self.folder / f'nightly-{day.isoformat()}.db').exists()
            self.assertEqual(exists, day in kept, day)
            self.assertEqual((self.folder / f'nightly-{day.isoformat()}.secret.key').exists(), exists, day)
        for name in others:  # never touches anything that isn't a dated nightly copy
            self.assertTrue((self.folder / name).exists(), name)

    def test_retention_counts_copies_not_calendar_days(self):
        # a fortnight with no backups (machine off) must not wipe the older copies
        self.folder.mkdir()
        days = [date(2026, 9, 1) + timedelta(days=n) for n in range(10)]
        for day in days:
            (self.folder / f'nightly-{day.isoformat()}.db').write_bytes(b'')
        kept, removed = backup_db.prune(self.folder)
        self.assertEqual(removed, [])
        self.assertEqual(len(kept), 10)

    def test_nightly_run_applies_retention(self):
        make_db(self.data / 'larder.db').close()
        self.folder.mkdir()
        today = date(2026, 10, 28)
        for n in range(1, 20):  # weekdays only, no Sundays to hold on to
            day = today - timedelta(days=n)
            if day.weekday() != 6:
                (self.folder / f'nightly-{day.isoformat()}.db').write_bytes(b'')
        (self.folder / '.nightly-2026-10-27.db.tmp-123').write_bytes(b'')
        summary = backup_db.nightly(self.data, self.folder, today=today)
        names = sorted(p.name for p in self.folder.glob('nightly-*.db'))
        self.assertEqual(len(names), 14)
        self.assertEqual(names[-1], 'nightly-2026-10-28.db')
        self.assertIn('14 copies kept', summary)
        self.assertFalse((self.folder / '.nightly-2026-10-27.db.tmp-123').exists())

    def test_command_line(self):
        make_db(self.data / 'larder.db').close()
        env = dict(os.environ, LARDER_DATA=str(self.data), LARDER_BACKUP_DIR=str(self.folder))
        script = ROOT / 'scripts' / 'backup_db.py'
        ok = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(len(ok.stdout.strip().splitlines()), 1)
        self.assertTrue(ok.stdout.startswith('backup ok: ' + str(self.folder)))
        self.assertEqual(len(list(self.folder.glob('nightly-*.db'))), 1)

        default = dict(env)
        del default['LARDER_BACKUP_DIR']
        subprocess.run([sys.executable, str(script)], env=default, check=True, capture_output=True, timeout=60)
        self.assertEqual(len(list((self.data / 'backups').glob('nightly-*.db'))), 1)

        (self.data / 'larder.db').write_bytes(b'not a database at all')
        bad = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('backup FAILED', bad.stderr)

    def test_main_reports_failure(self):
        with patch.dict(os.environ, {'LARDER_DATA': str(self.data), 'LARDER_BACKUP_DIR': str(self.folder)}), \
                patch('sys.stderr') as err:
            self.assertEqual(backup_db.main([]), 1)
        self.assertIn('backup FAILED', ''.join(c.args[0] for c in err.write.call_args_list))


class BackupUnits(unittest.TestCase):
    def unit(self, name):
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.optionxform = str
        parser.read(ROOT / 'scripts' / name)
        return parser

    def test_matches_the_other_user_units(self):
        service, timer = self.unit('larder-backup.service'), self.unit('larder-backup.timer')
        refresh = self.unit('larder-price-refresh.service')
        self.assertEqual(service['Service']['Type'], 'oneshot')
        self.assertEqual(service['Service']['WorkingDirectory'], refresh['Service']['WorkingDirectory'])
        self.assertTrue(service['Service']['ExecStart'].endswith(' scripts/backup_db.py'))
        self.assertEqual(service['Service']['Environment'], 'PYTHONUNBUFFERED=1')
        self.assertIn('larder-price-refresh.service', service['Unit']['After'])
        self.assertEqual(timer['Timer']['OnCalendar'], '*-*-* 04:00:00 Australia/Perth')
        self.assertEqual(timer['Timer']['Persistent'], 'true')
        self.assertIn('RandomizedDelaySec', timer['Timer'])
        self.assertEqual(timer['Install']['WantedBy'], 'timers.target')
        # after the nightly refresh, including its own random delay
        refresh_timer = self.unit('larder-price-refresh.timer')['Timer']['OnCalendar']
        self.assertLess(refresh_timer.split()[-1], '03:50:00')


if __name__ == '__main__':
    unittest.main()
