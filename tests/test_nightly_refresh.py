"""The nightly job works from the weekly catalogues and records only changes."""
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db as database, pricing
from app.routes import pricing as pricing_routes
from scripts import refresh_prices as nightly
from scripts.refresh_prices import refresh_prices


class NightlyRefresh(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript(database.SCHEMA)
        self.db.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused')")
        self.db.execute("INSERT INTO units(id,name) VALUES(1,'piece')")
        self.db.execute("INSERT INTO products(id,name,unit_id) VALUES(1,'Woolworths Full Cream Milk 2L',1)")
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        # Seen by last Wednesday's crawl, with the shelf price repeated as WasPrice.
        self.db.execute("""INSERT INTO woolworths_catalogue(stockcode,name,brand,size,price,was_price,unit_price,unit_measure,updated_at)
            VALUES(888137,'Woolworths Full Cream Milk 2L','Woolworths','2L',3.1,NULL,1.55,'1L',datetime('now','-5 days'))""")
        self.db.commit()
        self.addCleanup(self.db.close)

    def crawl_seen(self, days_ago, **changes):
        """What the next weekly crawl writes for the product."""
        assignments = ''.join(f',{column}=?' for column in changes)
        self.db.execute(f"UPDATE woolworths_catalogue SET updated_at=datetime('now',?){assignments}",
                        (f'-{days_ago} days', *changes.values()))
        self.db.commit()
        return self.db.execute('SELECT updated_at FROM woolworths_catalogue').fetchone()[0]

    def checks(self):
        return [dict(r) for r in self.db.execute('SELECT price,was_price,unit_price,checked_at FROM store_price_checks ORDER BY id')]

    def test_matching_records_the_price_as_of_the_crawl(self):
        seen = self.db.execute('SELECT updated_at FROM woolworths_catalogue').fetchone()[0]
        refresh_prices(self.db)
        self.assertEqual(self.checks(), [dict(price=3.1, was_price=None, unit_price=1.55, checked_at=seen)])

    def test_nothing_is_recorded_when_nothing_changed(self):
        refresh_prices(self.db)
        for _ in range(7):
            result = refresh_prices(self.db)
        self.assertEqual(len(self.checks()), 1)
        self.assertEqual((result['links_checked'], result['prices_recorded'], result['unchanged']), (1, 0, 1))
        # A new crawl seeing the same price adds nothing either.
        self.crawl_seen(0)
        refresh_prices(self.db)
        self.assertEqual(len(self.checks()), 1)

    def test_a_moved_price_is_recorded_once_dated_by_its_crawl(self):
        refresh_prices(self.db)
        seen = self.crawl_seen(0, price=2.8, was_price=3.1, unit_price=1.4)
        result = refresh_prices(self.db)
        refresh_prices(self.db)
        self.assertEqual(result['prices_recorded'], 1)
        self.assertEqual(self.checks()[1:], [dict(price=2.8, was_price=3.1, unit_price=1.4, checked_at=seen)])
        self.assertEqual(self.db.execute('SELECT on_special FROM store_price_checks ORDER BY id DESC').fetchone()[0], 1)

    def test_a_changed_unit_basis_is_a_new_observation(self):
        refresh_prices(self.db)
        self.crawl_seen(0, price_basis='{"per_kg": 3.1, "quantity_kg": 1, "rate_price": true, "estimated": false}')
        refresh_prices(self.db)
        self.assertEqual(len(self.checks()), 2)

    def test_old_nightly_copies_do_not_cause_another_copy(self):
        refresh_prices(self.db)
        # How the job used to stamp a copy of the same price every night.
        pricing.record_price(self.db, 1, dict(price=3.1, unit_price=1.55, unit_measure='1L'))
        self.db.commit()
        refresh_prices(self.db)
        self.assertEqual(len(self.checks()), 2)

    def test_a_newer_manual_choice_does_not_get_the_crawl_copied_every_night(self):
        refresh_prices(self.db)
        seen = self.crawl_seen(0, price=2.8)
        pricing.record_price(self.db, 1, dict(price=2.5))
        self.db.commit()
        for _ in range(3):
            refresh_prices(self.db)
        self.assertEqual([c['price'] for c in self.checks()], [3.1, 2.5, 2.8])
        self.assertEqual(self.checks()[2]['checked_at'], seen)

    def test_a_product_no_longer_listed_records_nothing(self):
        refresh_prices(self.db)
        self.crawl_seen(20, price=9.9)
        result = refresh_prices(self.db)
        self.assertEqual(result['not_listed'], 1)
        self.assertEqual(len(self.checks()), 1)

    def test_no_pacing_for_catalogue_stores(self):
        for number in range(2, 40):
            self.db.execute("INSERT INTO products(id,name,unit_id) VALUES(?,?,1)", (number, f'Milk {number}'))
            pricing.link_product(self.db, number, 'woolworths', '888137', 'Woolworths Full Cream Milk 2L')
        self.db.commit()
        started = time.monotonic()
        with patch('time.sleep') as sleep:
            result = refresh_prices(self.db)
        sleep.assert_not_called()
        self.assertEqual((result['links_checked'], result['matches_added']), (38, 1))
        self.assertLess(time.monotonic() - started, 5)

    def test_the_price_is_shown_as_of_the_crawl_not_when_it_was_saved(self):
        seen = self.db.execute('SELECT updated_at FROM woolworths_catalogue').fetchone()[0]
        # Picked by hand from search today: saved now, but it's the crawl's price.
        pricing_routes.set_link(1, pricing_routes.LinkIn(store='woolworths', store_item_id='888137',
                                store_name='Woolworths Full Cream Milk 2L', price=3.1, unit_price=1.55, unit_measure='1L'),
                                db=self.db, user={'id': 1})
        link = pricing_routes.product_prices(1, db=self.db)[0]
        self.assertNotEqual(link['latest_check']['checked_at'], seen)
        self.assertEqual(link['price_as_of'], seen)
        # A newer crawl showing the same price moves the date on.
        later = self.crawl_seen(0)
        self.assertEqual(pricing_routes.product_prices(1, db=self.db)[0]['price_as_of'], later)
        # Once the catalogue disagrees, the date is the recorded observation's own.
        self.crawl_seen(0, price=2.9)
        link = pricing_routes.product_prices(1, db=self.db)[0]
        self.assertEqual(link['price_as_of'], link['latest_check']['checked_at'])

    def test_the_nightly_job_still_refreshes_aldi_specials_and_survives_their_failure(self):
        calls = []

        class Connection:
            def close(self):
                calls.append('closed')

        with patch.object(nightly.database, 'init_db'), \
             patch.object(nightly.database, 'connect', return_value=Connection()), \
             patch.object(nightly, 'refresh_prices', side_effect=lambda db: calls.append('prices')), \
             patch('scripts.aldi_specials.refresh', side_effect=RuntimeError('aldi blocked')) as aldi, \
             self.assertLogs(nightly.log, level='WARNING'):
            nightly.main()
        aldi.assert_called_once()
        self.assertEqual(calls, ['prices', 'closed'])


class BusyDatabase(unittest.TestCase):
    """Another connection holding the write lock while the refresh runs."""

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        path = Path(folder) / 'larder.db'
        db = sqlite3.connect(path)
        db.executescript(database.SCHEMA)
        db.execute("INSERT INTO units(id,name) VALUES(1,'piece')")
        db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        for n in (1, 2, 3):
            db.execute("INSERT INTO products(id,name,unit_id) VALUES(?,?,1)", (n, f'Item {n}'))
            db.execute("INSERT INTO woolworths_catalogue(stockcode,name,price) VALUES(?,?,?)", (n, f'Item {n}', n + .5))
            db.execute("INSERT INTO product_store_links(id,product_id,store,store_item_id,store_name) "
                       "VALUES(?,?,'woolworths',?,?)", (n, n, str(n), f'Item {n}'))
        db.commit()
        db.close()
        # No waiting for the lock, so a held lock fails straight away.
        self.db = sqlite3.connect(path, timeout=0)
        self.db.row_factory = sqlite3.Row
        self.blocker = sqlite3.connect(path, timeout=0)
        self.addCleanup(self.db.close)
        self.addCleanup(self.blocker.close)

    def recorded(self):
        return [r[0] for r in self.db.execute("SELECT link_id FROM store_price_checks ORDER BY link_id")]

    def test_a_locked_write_skips_that_link_and_the_run_carries_on(self):
        real = nightly.refresh_link_price
        seen = []

        def locked_for_the_second(db, link):
            seen.append(link['id'])
            if link['id'] != 2:
                return real(db, link)
            self.blocker.execute('BEGIN IMMEDIATE')
            try:
                return real(db, link)
            finally:
                self.blocker.rollback()
        with patch.object(nightly, 'refresh_link_price', side_effect=locked_for_the_second), \
             patch.object(nightly, 'auto_match_all', return_value={'matched': []}) as matching, \
             self.assertLogs(nightly.log, level='WARNING') as logs:
            result = refresh_prices(self.db)
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual(self.recorded(), [1, 3])
        self.assertEqual((result['prices_recorded'], result['skipped_busy']), (2, 1))
        matching.assert_called_once()
        self.assertIn('woolworths link 2', logs.output[0])
        self.assertIn('database was busy', logs.output[0])
        # Tomorrow night, with the lock gone, it is picked up.
        self.assertEqual(refresh_prices(self.db, match=False)['prices_recorded'], 1)
        self.assertEqual(self.recorded(), [1, 2, 3])

    def test_any_other_database_error_still_stops_the_run(self):
        with patch.object(nightly, 'refresh_link_price', side_effect=sqlite3.OperationalError('no such table: x')):
            with self.assertRaises(sqlite3.OperationalError):
                refresh_prices(self.db)
        with patch.object(nightly, 'refresh_link_price', side_effect=RuntimeError('bug')):
            with self.assertRaises(RuntimeError):
                refresh_prices(self.db)


class NightlyRefreshUI(unittest.TestCase):
    def test_order_list_says_as_of_the_crawl(self):
        import re
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        for template, var in (('shopping.html', 'i'), ('stock.html', 's')):
            source = (root / 'app/templates' / template).read_text()
            self.assertIn(f'x-text="asOfText(storeLink({var}, store.store))"', source)
            self.assertNotIn('checkedText', source)
        source = (root / 'app/templates/shopping.html').read_text()
        script = 'var window = {}; var document = {addEventListener() {}};\n'
        script += (root / 'app/static/app.js').read_text()
        script += re.findall(r'<script>(.*?)</script>', source, re.S)[0]
        program = r'''
const assert = require('node:assert/strict');
const page = shoppingPage();
assert.equal(page.asOfText({price_as_of:'2026-10-22 09:30:00', latest_check:{price:3.1, checked_at:'2026-10-28 03:15:00'}}),
             'Price as of 22/10/2026');
assert.equal(page.asOfText({price_as_of:null, latest_check:null}), 'No price yet');
assert.equal(page.asOfText({stale:true, last_seen_at:'2026-10-01 03:05:00', latest_check:{price:3.1}}),
             "No longer in the store's catalogue; last seen 01/10/2026");
'''
        result = subprocess.run(['node'], input=script + program, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
