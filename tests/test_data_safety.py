"""What ends up on disk: leftover credentials and file permissions.
Scratch directories only."""
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db as database

ROOT = Path(__file__).resolve().parents[1]
OLD_KEY ='sk-test-' + 'x' * 43


class SuggestionTables(unittest.TestCase):
    def test_old_install_loses_the_key_and_both_tables(self):
        with tempfile.TemporaryDirectory(prefix='larder-suggest-') as d:
            root = Path(d)
            old = sqlite3.connect(root / 'larder.db')
            old.executescript(database.SCHEMA + """
                CREATE TABLE suggestion_settings (
                    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL DEFAULT '', api_key TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '', base_url TEXT NOT NULL DEFAULT '',
                    reuse_account INTEGER NOT NULL DEFAULT 0, shared INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE recent_suggestions (
                    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')));
                INSERT INTO users(id,username,password_hash) VALUES(1,'old','unused');
            """)
            old.execute("INSERT INTO suggestion_settings(user_id,provider,api_key) VALUES(1,'opencode-go',?)", (OLD_KEY,))
            old.execute("INSERT INTO recent_suggestions(user_id,name) VALUES(1,'Chilli con carne')")
            old.commit(); old.close()
            self.assertIn(OLD_KEY.encode(), (root / 'larder.db').read_bytes())

            with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
                database.init_db()
                database.init_db()
                db = database.connect()
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn('suggestion_settings', tables)
                self.assertNotIn('recent_suggestions', tables)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM schema_migrations WHERE name='drop_suggestion_tables_v1'").fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT username FROM users').fetchone()[0], 'old')
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                db.close()
            self.assertNotIn(OLD_KEY.encode(), (root / 'larder.db').read_bytes())

    def test_new_install_never_creates_them(self):
        self.assertNotIn('suggestion', database.SCHEMA)
        with tempfile.TemporaryDirectory(prefix='larder-suggest-') as d:
            root = Path(d)
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
                database.init_db()
                db = database.connect()
                names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
                db.close()
            self.assertFalse({n for n in names if 'suggestion' in n})


class FileModes(unittest.TestCase):
    def setUp(self):
        # what a normal login shell hands the service
        self.old_umask = os.umask(0o022)

    def tearDown(self):
        os.umask(self.old_umask)

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_fresh_database_is_private(self):
        with tempfile.TemporaryDirectory(prefix='larder-modes-') as d:
            root = Path(d) / 'data'
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
                database.init_db()
                db = database.connect()  # keeps -wal/-shm around while we look
                db.execute('SELECT 1').fetchone()
                self.assertEqual(self.mode(root), 0o700)
                for name in ('larder.db', 'larder.db-wal', 'larder.db-shm'):
                    self.assertTrue((root / name).exists(), name)
                    self.assertEqual(self.mode(root / name) & 0o077, 0, name)
                db.close()

    def test_existing_readable_database_is_tightened(self):
        with tempfile.TemporaryDirectory(prefix='larder-modes-') as d:
            root = Path(d)
            sqlite3.connect(root / 'larder.db').close()
            os.chmod(root / 'larder.db', 0o644)
            os.chmod(root, 0o755)
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
                database.init_db()
                db = database.connect()
                db.execute("INSERT INTO locations(name) VALUES('Shed')")
                db.commit()
                self.assertEqual(self.mode(root / 'larder.db'), 0o600)
                self.assertEqual(self.mode(root / 'larder.db-wal'), 0o600)
                self.assertEqual(self.mode(root), 0o700)
                db.close()

    def test_someone_elses_file_is_left_alone(self):
        with tempfile.TemporaryDirectory(prefix='larder-modes-') as d:
            path = Path(d) / 'larder.db'
            path.touch(mode=0o644)
            with patch('os.getuid', return_value=os.getuid() + 1):
                database._make_private(path, 0o600)
            self.assertEqual(self.mode(path), 0o644)
            database._make_private(Path(d) / 'missing.db', 0o600)  # no error for a file that isn't there

    def test_scripts_set_a_private_umask(self):
        for script in ('run.sh', 'update.sh'):
            lines = (ROOT / script).read_text().splitlines()
            self.assertIn('umask 077', lines, script)
            # before anything that could create a file
            self.assertLess(lines.index('umask 077'), lines.index('cd "$(dirname "$0")"'), script)


if __name__ == '__main__':
    unittest.main()
