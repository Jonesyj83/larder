"""Whether a catalogue crawl really worked, and what happens when it didn't."""
import configparser
import contextlib
import io
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from app import db as database, pricing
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
        patcher = patch.object(database, 'DATA_DIR', Path(folder))
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def run_main(self, fetch, categories=('drinks',), store='coles', page_size=2, **kwargs):
        def crawl(db, **options):
            return coles_crawl(db, categories=list(categories), fetch=fetch, delay=0, page_size=page_size,
                               sleep=lambda _: None, log=lambda *_: None, max_retries=1, **options)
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
        from scripts import (aldi_catalogue_crawl, coles_catalogue_crawl, iga_catalogue_crawl,
                             woolworths_catalogue_crawl)
        for module, store in ((coles_catalogue_crawl, 'coles'), (woolworths_catalogue_crawl, 'woolworths'),
                              (aldi_catalogue_crawl, 'aldi'), (iga_catalogue_crawl, 'iga')):
            with patch.object(module, 'run_main', return_value=1) as run:
                self.assertEqual(module.main(), 1, store)
            self.assertEqual(run.call_args.args[:2], (store, module.crawl))
            with patch.object(module, 'run_main', return_value=0) as run, \
                    patch.object(module.sys, 'argv', ['script', '--resume-only']):
                module.main()
            self.assertEqual(run.call_args.kwargs['argv'], ['--resume-only'], store)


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


class CrawlRuns(CrawlDatabase):
    def runs(self):
        with contextlib.closing(self.connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM crawl_runs ORDER BY id")]

    def test_a_run_is_recorded_when_it_starts_and_filled_in_when_it_ends(self):
        during = []

        def fetch(category, page):
            during.extend(self.runs())
            return [product(1), product(2)], 2
        self.assertEqual(self.run_main(fetch, page_size=10)[0], 0)
        self.assertEqual(len(during), 1)
        self.assertEqual(during[0]['store'], 'coles')
        self.assertIsNotNone(during[0]['started_at'])
        self.assertIsNone(during[0]['finished_at'])
        run, = self.runs()
        self.assertIsNotNone(run['finished_at'])
        self.assertEqual((run['products_seen'], run['blocked'], run['completed_pass'], run['collapsed'], run['error']),
                         (2, 0, 1, 0, None))

    def test_a_blocked_run_is_recorded_as_blocked(self):
        def fetch(category, page):
            raise ValueError('blocked')
        self.run_main(fetch)
        run, = self.runs()
        self.assertEqual((run['blocked'], run['completed_pass']), (1, 0))
        self.assertIn('hit a block', run['error'])
        self.assertIsNotNone(run['finished_at'])

    def test_a_collapsed_pass_is_recorded_as_collapsed(self):
        for count in (100, 50):
            self.run_main(lambda c, page, count=count: ([product(i) for i in range(count if page == 1 else 0)], 0),
                          page_size=10_000)
        good, collapsed = self.runs()
        self.assertEqual((good['collapsed'], good['error']), (0, None))
        self.assertEqual((collapsed['completed_pass'], collapsed['collapsed']), (1, 1))
        self.assertIn('saw only 50 products', collapsed['error'])

    def test_a_run_that_crashes_is_recorded_with_its_error(self):
        def crawl(db):
            raise RuntimeError('parser exploded')
        with self.assertRaises(RuntimeError):
            catalogue_crawl.main('coles', crawl, connect=self.connect)
        run, = self.runs()
        self.assertEqual(run['error'], 'RuntimeError: parser exploded')
        self.assertIsNotNone(run['finished_at'])
        self.assertIsNone(run['completed_pass'])


class LastFullPass(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(database.SCHEMA)
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 10, 29, 6, 0, tzinfo=timezone.utc)

    def run_finished(self, store, at, **fields):
        row = dict(blocked=0, completed_pass=1, collapsed=0, error=None) | fields
        self.db.execute("""INSERT INTO crawl_runs(store, started_at, finished_at, products_seen, blocked, completed_pass,
            collapsed, error) VALUES(?,?,?,10,?,?,?,?)""",
            (store, at, at, row['blocked'], row['completed_pass'], row['collapsed'], row['error']))

    def test_fresh_within_nine_days_and_stale_after(self):
        self.run_finished('coles', '2026-10-21 06:00:00')
        self.run_finished('woolworths', '2026-10-20 05:59:00')
        passes = pricing.last_full_passes(self.db, now=self.now)
        self.assertEqual(passes['coles'], {'last_full_pass': '2026-10-21 06:00:00', 'catalogue_stale': False})
        self.assertEqual(passes['woolworths'], {'last_full_pass': '2026-10-20 05:59:00', 'catalogue_stale': True})

    def test_a_store_with_no_pass_on_record_is_stale(self):
        passes = pricing.last_full_passes(self.db, now=self.now)
        self.assertEqual(set(passes), {'coles', 'woolworths', 'aldi', 'iga'})
        self.assertEqual(passes['aldi'], {'last_full_pass': None, 'catalogue_stale': True})

    def test_only_good_full_passes_count(self):
        self.run_finished('aldi', '2026-10-14 06:00:00')
        self.run_finished('aldi', '2026-10-28 06:00:00', blocked=1, completed_pass=0, error='hit a block')
        self.run_finished('aldi', '2026-10-28 07:00:00', collapsed=1, error='saw only 5')
        self.run_finished('aldi', '2026-10-28 08:00:00', completed_pass=0, error='came back empty')
        self.run_finished('aldi', '2026-10-28 09:00:00', completed_pass=None, blocked=None, collapsed=None,
                          error='RuntimeError: boom')
        self.db.execute("INSERT INTO crawl_runs(store, started_at) VALUES('aldi', '2026-10-29 05:00:00')")
        passes = pricing.last_full_passes(self.db, now=self.now)
        self.assertEqual(passes['aldi'], {'last_full_pass': '2026-10-14 06:00:00', 'catalogue_stale': True})

    def test_settings_store_list_carries_it(self):
        from app.routes import pricing as routes
        self.db.executemany('INSERT INTO store_settings(store) VALUES(?)', [(s,) for s in ('coles', 'aldi')])
        self.run_finished('coles', datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
        listed = {s['store']: s for s in routes.list_stores(db=self.db)}
        self.assertFalse(listed['coles']['catalogue_stale'])
        self.assertIsNotNone(listed['coles']['last_full_pass'])
        self.assertEqual((listed['aldi']['last_full_pass'], listed['aldi']['catalogue_stale']), (None, True))

    def test_settings_page_shows_it(self):
        page = (ROOT / 'app' / 'templates' / 'settings.html').read_text()
        self.assertIn("store.catalogue_stale ? 'pill bad'", page)
        self.assertIn('catalogueText(store)', page)


class FailureAlerts(unittest.TestCase):
    def test_every_scheduled_job_reports_its_failure(self):
        for name in CATALOGUE_SERVICES + ('larder-price-refresh.service', 'larder-backup.service'):
            self.assertEqual(unit(name)['Unit']['OnFailure'], 'larder-failure@%n.service', name)

    def test_the_failure_unit_runs_the_alert_script(self):
        service = unit('larder-failure@.service')['Service']
        self.assertTrue(service['ExecStart'].endswith('scripts/failure_alert.py %i'))
        self.assertEqual(service['Type'], 'oneshot')

    def test_a_failure_is_appended_to_the_log(self):
        from scripts import failure_alert
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        environ = {'MONITOR_SERVICE_RESULT': 'exit-code', 'MONITOR_EXIT_CODE': 'exited', 'MONITOR_EXIT_STATUS': '1'}
        with patch.object(database, 'DATA_DIR', root), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(failure_alert.main(['larder-coles-catalogue.service'], environ), 0)
            self.assertEqual(failure_alert.main(['larder-backup.service'], {}), 0)
        lines = (root / 'failures.log').read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith('larder-coles-catalogue.service failed (exit-code, exited 1)'), lines[0])
        self.assertTrue(lines[1].endswith('larder-backup.service failed'), lines[1])
        self.assertIn('larder-coles-catalogue.service failed', err.getvalue())
        self.assertEqual((root / 'failures.log').stat().st_mode & 0o777, 0o600)

    def test_the_unit_name_is_required(self):
        from scripts import failure_alert
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(failure_alert.main([], {}), 2)


class ResumeOnly(CrawlDatabase):
    def progress_rows(self):
        with contextlib.closing(self.connect()) as db:
            return [tuple(r) for r in db.execute(
                "SELECT category, next_page, done, products, last_products FROM coles_crawl_progress ORDER BY category")]

    def save(self, *rows):
        with contextlib.closing(self.connect()) as db:
            db.executemany("INSERT INTO coles_crawl_progress(category,next_page,done,products,last_products) "
                           "VALUES(?,?,?,?,?)", rows)
            db.execute("INSERT INTO crawl_passes(store, started_at, products) VALUES('coles', datetime('now'), 0)")
            db.commit()

    def runs(self):
        with contextlib.closing(self.connect()) as db:
            return db.execute("SELECT COUNT(*) FROM crawl_runs").fetchone()[0]

    def test_a_finished_pass_is_left_alone(self):
        # done=1 on every category: the last pass got all the way through.
        self.save(('drinks', 3, 1, 20, 20), ('pantry', 2, 1, 5, 5))
        before = self.progress_rows()
        calls = []

        def fetch(category, page):
            calls.append((category, page))
            return [product(1)], 1
        status, out = self.run_main(fetch, categories=('drinks', 'pantry'), argv=['--resume-only'])
        self.assertEqual(status, 0)
        self.assertIn('nothing to resume', out)
        self.assertEqual(calls, [])
        self.assertEqual(self.progress_rows(), before)
        self.assertEqual(self.runs(), 0)

    def test_nothing_saved_is_nothing_to_resume(self):
        calls = []
        status, _ = self.run_main(lambda c, p: calls.append(p) or ([product(1)], 1), argv=['--resume-only'])
        self.assertEqual((status, calls, self.progress_rows()), (0, [], []))

    def test_an_unfinished_pass_carries_on_from_the_saved_page(self):
        # done=0 on drinks: a block stopped it at page 3.
        self.save(('drinks', 3, 0, 20, 30), ('pantry', 2, 1, 5, 5))
        calls = []

        def fetch(category, page):
            calls.append((category, page))
            return [product(page * 100 + i) for i in range(10 if page == 3 else 4)], 34
        status, out = self.run_main(fetch, categories=('drinks', 'pantry'), page_size=10, argv=['--resume-only'])
        self.assertEqual(status, 0)
        self.assertEqual(calls, [('drinks', 3), ('drinks', 4)])
        self.assertEqual(self.progress_rows(), [('drinks', 5, 1, 34, 34), ('pantry', 2, 1, 5, 5)])
        self.assertEqual(self.runs(), 1)

    def test_a_category_the_store_dropped_does_not_restart_the_pass(self):
        # Left unfinished by a pass that listed it; the store no longer does.
        self.save(('drinks', 2, 1, 20, 20), ('old-aisle', 2, 0, 10, 10))
        calls = []
        status, out = self.run_main(lambda c, p: calls.append(p) or ([product(1)], 1), argv=['--resume-only'])
        self.assertEqual((status, calls), (0, []))
        self.assertIn('nothing to resume', out)
        self.assertEqual(self.progress_rows(), [('drinks', 2, 1, 20, 20), ('old-aisle', 2, 0, 10, 10)])
        self.assertEqual(self.runs(), 0)
        # The weekly run's next pass forgets it, so it stops looking unfinished.
        self.run_main(lambda c, p: ([product(1)], 1))
        self.assertEqual([row[0] for row in self.progress_rows()], ['drinks'])

    def test_without_the_flag_a_finished_pass_starts_again(self):
        self.save(('drinks', 3, 1, 20, 20))
        calls = []
        self.run_main(lambda c, p: calls.append(p) or ([product(1)], 1))
        self.assertEqual(calls, [1])

    def test_a_resume_leaves_a_crawl_already_running_to_it(self):
        import fcntl
        import os
        self.save(('drinks', 3, 0, 20, 30))
        held = os.open(database.DATA_DIR / 'coles-catalogue.lock', os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        calls = []
        status, out = self.run_main(lambda c, p: calls.append(p) or ([product(1)], 1), argv=['--resume-only'])
        self.assertEqual((status, calls), (0, []))
        self.assertIn('already running', out)
        fcntl.flock(held, fcntl.LOCK_UN)
        self.assertEqual(self.run_main(lambda c, p: calls.append(p) or ([product(1)], 1), argv=['--resume-only'])[0], 0)
        self.assertEqual(calls, [3])


class ResumeUnits(unittest.TestCase):
    def test_each_store_has_a_daily_catch_up_with_the_flag(self):
        for store in ('coles', 'woolworths', 'aldi', 'iga'):
            service = unit(f'larder-{store}-catalogue-resume.service')
            weekly = unit(f'larder-{store}-catalogue.service')
            self.assertEqual(service['Service']['ExecStart'], weekly['Service']['ExecStart'] + ' --resume-only')
            self.assertEqual(service['Service']['StandardOutput'], weekly['Service']['StandardOutput'])
            self.assertEqual(service['Unit']['OnFailure'], 'larder-failure@%n.service')
            timer = unit(f'larder-{store}-catalogue-resume.timer')['Timer']
            self.assertTrue(timer['OnCalendar'].startswith('Mon,Tue,Thu..Sun '), store)


class ProgressCountsMigration(unittest.TestCase):
    def test_an_existing_database_learns_each_category_count(self):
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
