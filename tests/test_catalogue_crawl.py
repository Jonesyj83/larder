import sqlite3
import unittest

from app import db as database
from scripts.coles_catalogue_crawl import crawl as coles_crawl
from scripts.woolworths_catalogue_crawl import crawl as woolworths_crawl
from scripts.aldi_catalogue_crawl import crawl as aldi_crawl
from scripts.iga_catalogue_crawl import crawl as iga_crawl


class CatalogueCrawlRecurrence(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(database.SCHEMA)

    def test_completed_pass_restarts_and_appends_changed_price(self):
        wrappers = [
            (coles_crawl, 'coles', 'coles_catalogue_history', 'coles_id', 1),
            (woolworths_crawl, 'woolworths', 'woolworths_catalogue_history', 'stockcode', 2),
            (aldi_crawl, 'aldi', 'aldi_catalogue_history', 'item_id', 'a1'),
            (iga_crawl, 'iga', 'iga_catalogue_history', 'item_id', 'i1'),
        ]
        self.db.execute("INSERT INTO store_settings(store,postcode) VALUES('iga','test')")
        for wrapper, store, history, id_field, item_id in wrappers:
            prices = iter((2.0, 3.0))
            calls = []

            def fetch(category, page):
                calls.append((category, page))
                return [dict(**{id_field: item_id}, name='Milk', brand='', size='1L', price=next(prices),
                             was_price=None, unit_price=None, unit_measure='', price_basis={})], 1

            for _ in range(2):
                result = wrapper(self.db, categories=['dairy'], fetch=fetch, delay=0,
                                 sleep=lambda _: None, log=lambda *_: None)
                self.assertFalse(result['blocked'], store)

            self.assertEqual(calls, [('dairy', 1), ('dairy', 1)], store)
            self.assertEqual([r[0] for r in self.db.execute(
                f"SELECT price FROM {history} WHERE {id_field}=? ORDER BY id", (item_id,))], [2.0, 3.0], store)

    def test_completed_pass_with_new_category_restarts_known_categories(self):
        self.db.executemany(
            "INSERT INTO coles_crawl_progress(category,next_page,done) VALUES(?,?,1)",
            [('first', 7), ('second', 3)],
        )
        calls = []

        def fetch(category, page):
            calls.append((category, page))
            return [], 0

        coles_crawl(self.db, categories=['first', 'second', 'new'], fetch=fetch, delay=0,
                    sleep=lambda _: None, log=lambda *_: None)

        self.assertEqual(calls, [('first', 1), ('second', 1), ('new', 1)])

    def test_interrupted_pass_resumes_at_saved_category_and_page(self):
        calls = []

        def interrupted(category, page):
            calls.append((category, page))
            if category == 'second' and page == 2:
                raise ValueError('blocked')
            return [dict(coles_id=page, name='Milk', brand='', size='1L', price=2,
                         was_price=None, unit_price=None, unit_measure='', price_basis={})] * 10, 30

        first = coles_crawl(self.db, categories=['first', 'second'], fetch=interrupted, delay=0,
                      page_size=10, sleep=lambda _: None, log=lambda *_: None, max_retries=1)
        self.assertTrue(first['blocked'])
        calls.clear()

        def resumed(category, page):
            calls.append((category, page))
            return [], 0

        coles_crawl(self.db, categories=['first', 'second'], fetch=resumed, delay=0, page_size=10,
              sleep=lambda _: None, log=lambda *_: None)
        self.assertEqual(calls, [('second', 2)])


if __name__ == '__main__':
    unittest.main()
