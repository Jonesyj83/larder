"""What ends up on disk: leftover credentials and file permissions.
Scratch directories only."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db as database

OLD_KEY = 'sk-test-' + 'x' * 43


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
            old.execute("INSERT INTO suggestion_settings(user_id,provider,api_key) VALUES(1,'openai',?)", (OLD_KEY,))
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


if __name__ == '__main__':
    unittest.main()
