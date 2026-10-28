"""Database backups: update.sh's copy before pulling. Everything runs
against scratch directories with a stand-in git, never the real data folder."""
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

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


if __name__ == '__main__':
    unittest.main()
