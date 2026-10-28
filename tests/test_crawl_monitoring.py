"""Whether a catalogue crawl really worked, and what happens when it didn't."""
import configparser
import contextlib
import io
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import db as database
from scripts import catalogue_crawl
from scripts.coles_catalogue_crawl import crawl as coles_crawl

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_SERVICES = ('larder-coles-catalogue.service', 'larder-woolworths-catalogue.service',
                      'larder-aldi-catalogue.service', 'larder-iga-catalogue.service')


def product(coles_id, price=1.0):
    return {"coles_id": coles_id, "name": f"Item {coles_id}", "brand": "", "size": "1kg",
            "price": price, "was_price": None, "unit_price": None, "unit_measure": ""}


def unit(name):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read(ROOT / 'scripts' / name)
    return parser


class CrawlDatabase(unittest.TestCase):
    """A real database file, since main() closes the connection it's given."""

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.path = Path(folder) / 'larder.db'
        conn = sqlite3.connect(self.path)
        conn.executescript(database.SCHEMA)
        conn.close()

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def run_main(self, fetch, categories=('drinks',), store='coles', page_size=2, **kwargs):
        def crawl(db):
            return coles_crawl(db, categories=list(categories), fetch=fetch, delay=0, page_size=page_size,
                               sleep=lambda _: None, log=lambda *_: None, max_retries=1)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = catalogue_crawl.main(store, crawl, connect=self.connect, **kwargs)
        return status, out.getvalue()


class ExitStatus(CrawlDatabase):
    def test_a_blocked_crawl_exits_non_zero(self):
        def fetch(category, page):
            raise ValueError('blocked')
        status, out = self.run_main(fetch)
        self.assertEqual(status, 1)
        self.assertIn('hit a block', out)

    def test_a_block_part_way_through_still_exits_non_zero(self):
        def fetch(category, page):
            if page == 2:
                raise ValueError('blocked')
            return [product(page * 100 + i) for i in range(10)], 30
        self.assertEqual(self.run_main(fetch, page_size=10)[0], 1)

    def test_a_completed_pass_exits_zero(self):
        def fetch(category, page):
            return [product(1)], 1
        status, out = self.run_main(fetch)
        self.assertEqual(status, 0)
        self.assertIn('finished a full pass', out)

    def test_every_store_script_returns_the_status(self):
        from unittest.mock import patch
        from scripts import (aldi_catalogue_crawl, coles_catalogue_crawl, iga_catalogue_crawl,
                             woolworths_catalogue_crawl)
        for module, store in ((coles_catalogue_crawl, 'coles'), (woolworths_catalogue_crawl, 'woolworths'),
                              (aldi_catalogue_crawl, 'aldi'), (iga_catalogue_crawl, 'iga')):
            with patch.object(module, 'run_main', return_value=1) as run:
                self.assertEqual(module.main(), 1, store)
            self.assertEqual(run.call_args.args[:2], (store, module.crawl))


class EmptyAndShortPages(CrawlDatabase):
    def crawl(self, fetch, categories=('drinks',), page_size=10, max_retries=1):
        with contextlib.closing(self.connect()) as db:
            return coles_crawl(db, categories=list(categories), fetch=fetch, delay=0, page_size=page_size,
                               sleep=lambda _: None, log=lambda *_: None, max_retries=max_retries)

    def progress(self, category='drinks'):
        with contextlib.closing(self.connect()) as db:
            return dict(db.execute("SELECT * FROM coles_crawl_progress WHERE category=?", (category,)).fetchone())

    def test_running_out_after_some_pages_still_marks_the_category_done(self):
        # The store doesn't say how many there are, so only the empty page
        # after a full one shows the end -- even for a category that had
        # products last time.
        self.crawl(lambda c, page: ([product(page * 100 + i) for i in range(10)], 0) if page == 1 else ([], 0))
        calls = []

        def fetch(category, page):
            calls.append(page)
            return ([product(page * 100 + i) for i in range(10)], 0) if page <= 2 else ([], 0)
        result = self.crawl(fetch)
        self.assertEqual(calls, [1, 2, 3])
        self.assertTrue(result['complete'])
        self.assertEqual(result['suspect'], [])
        progress = self.progress()
        self.assertEqual((progress['done'], progress['last_products']), (1, 20))

    def test_an_empty_first_page_where_there_were_products_is_not_a_finish(self):
        def pantry_only(category, page):
            calls.append((category, page))
            return ([product(100 + i) for i in range(20)], 20) if category == 'pantry' else ([], 0)
        self.crawl(lambda c, page: ([product(i if c == 'drinks' else 100 + i) for i in range(2 if c == 'drinks' else 20)], 0),
                   categories=('drinks', 'pantry'), page_size=50)
        self.assertEqual(self.progress()['last_products'], 2)
        calls = []
        result = self.crawl(pantry_only, categories=('drinks', 'pantry'), page_size=50, max_retries=2)
        # Asked twice, then left unfinished; the rest of the pass goes on.
        self.assertEqual(calls, [('drinks', 1), ('drinks', 1), ('pantry', 1)])
        self.assertEqual(result['suspect'], ['drinks'])
        self.assertFalse(result['complete'])
        self.assertEqual(self.progress()['done'], 0)
        self.assertEqual(self.progress('pantry')['done'], 1)
        status, out = self.run_main(pantry_only, categories=('drinks', 'pantry'), page_size=50)
        self.assertEqual(status, 0, 'the next run takes a second empty answer at its word')
        self.assertEqual(self.progress()['done'], 1)

    def test_an_unexpectedly_empty_category_makes_the_run_fail(self):
        self.crawl(lambda c, page: ([product(i) for i in range(5)], 5))
        status, out = self.run_main(lambda c, page: ([], 0))
        self.assertEqual(status, 1)
        self.assertIn('came back empty for drinks', out)

    def test_an_empty_first_page_of_a_new_category_is_just_empty(self):
        result = self.crawl(lambda c, page: ([], 0))
        self.assertEqual(result['suspect'], [])
        self.assertEqual(self.progress()['done'], 1)

    def test_a_short_page_is_the_last_one_whatever_the_total_says(self):
        for total in (25, 100):
            with self.subTest(total=total):
                calls = []

                def fetch(category, page):
                    calls.append(page)
                    return [product(page * 100 + i) for i in range(10 if page < 3 else 5)], total
                result = self.crawl(fetch, categories=(f'drinks-{total}',))
                self.assertEqual(calls, [1, 2, 3])
                self.assertEqual(result['products'], 25)
                self.assertEqual(self.progress(f'drinks-{total}')['done'], 1)

    def test_larger_pages_than_expected_run_until_the_total(self):
        # The store now sends 20 at a time; page x 10 reaching the total
        # would have stopped after page 2 of 4.
        calls = []

        def fetch(category, page):
            calls.append(page)
            return [product(page * 100 + i) for i in range(20)], 80
        self.crawl(fetch)
        self.assertEqual(calls, [1, 2, 3, 4])


class CollapsedPass(CrawlDatabase):
    def pass_of(self, count):
        def fetch(category, page):
            return ([product(page * 1000 + i) for i in range(count if page == 1 else 0)], 0)
        return self.run_main(fetch, page_size=10_000)

    def test_a_pass_that_finds_far_fewer_products_is_flagged(self):
        self.assertEqual(self.pass_of(100)[0], 0)
        status, out = self.pass_of(69)
        self.assertEqual(status, 1)
        self.assertIn('saw only 69 products against 100', out)
        with contextlib.closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT last_products FROM crawl_passes WHERE store='coles'").fetchone()[0], 100)
        # Still judged against the last good pass, not the collapsed one.
        self.assertEqual(self.pass_of(75)[0], 0)
        self.assertEqual(self.pass_of(53)[0], 0)
        self.assertEqual(self.pass_of(37)[0], 1)

    def test_a_smaller_but_normal_pass_is_accepted(self):
        self.pass_of(100)
        self.assertEqual(self.pass_of(70)[0], 0)

    def test_a_pass_resumed_after_a_block_counts_both_runs(self):
        self.pass_of(100)

        def blocked(category, page):
            if category == 'pantry':
                raise ValueError('blocked')
            return [product(i) for i in range(50)], 0
        self.assertEqual(self.run_main(blocked, categories=('drinks', 'pantry'), page_size=10_000)[0], 1)
        resumed = lambda category, page: ([product(500 + i) for i in range(30)], 0)
        self.assertEqual(self.run_main(resumed, categories=('drinks', 'pantry'), page_size=10_000)[0], 0)
        with contextlib.closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT last_products FROM crawl_passes WHERE store='coles'").fetchone()[0], 80)

    def test_a_pass_resumed_from_before_passes_were_dated_is_not_judged(self):
        with contextlib.closing(self.connect()) as db:
            db.execute("INSERT INTO coles_crawl_progress(category,next_page,done) VALUES('drinks',2,0)")
            db.execute("INSERT INTO coles_crawl_progress(category,next_page,done) VALUES('pantry',1,1)")
            db.commit()
        status, _ = self.run_main(lambda c, page: ([], 0), categories=('drinks', 'pantry'))
        self.assertEqual(status, 0)
        with contextlib.closing(self.connect()) as db:
            row = db.execute("SELECT started_at,last_products FROM crawl_passes WHERE store='coles'").fetchone()
        self.assertEqual(tuple(row), (None, None))


class ProgressCountsMigration(unittest.TestCase):
    def test_an_existing_database_learns_each_category_count(self):
        from unittest.mock import patch
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        old = sqlite3.connect(root / 'larder.db')
        old.executescript("""
            CREATE TABLE coles_crawl_progress (category TEXT PRIMARY KEY, next_page INTEGER NOT NULL DEFAULT 1,
                done INTEGER NOT NULL DEFAULT 0);
            INSERT INTO coles_crawl_progress VALUES('drinks', 3, 1), ('pantry', 1, 0);
            CREATE TABLE coles_catalogue (coles_id INTEGER PRIMARY KEY, name TEXT NOT NULL, brand TEXT NOT NULL DEFAULT '',
                size TEXT NOT NULL DEFAULT '', price REAL, was_price REAL, unit_price REAL,
                unit_measure TEXT NOT NULL DEFAULT '', price_basis TEXT NOT NULL DEFAULT '{}',
                category TEXT NOT NULL DEFAULT '', classification TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL DEFAULT (datetime('now')));
            INSERT INTO coles_catalogue(coles_id,name,category) VALUES(1,'a','drinks'),(2,'b','drinks');
        """)
        old.commit()
        old.close()
        with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
            database.init_db()
            database.init_db()
        db = sqlite3.connect(root / 'larder.db')
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT category,next_page,done,products,last_products FROM coles_crawl_progress "
                                    "ORDER BY category").fetchall(), [('drinks', 3, 1, 0, 2), ('pantry', 1, 0, 0, None)])


class UnbufferedLogs(unittest.TestCase):
    def test_every_scheduled_python_service_is_unbuffered(self):
        for name in CATALOGUE_SERVICES + ('larder-price-refresh.service', 'larder-backup.service'):
            self.assertEqual(unit(name)['Service']['Environment'], 'PYTHONUNBUFFERED=1', name)


if __name__ == '__main__':
    unittest.main()
