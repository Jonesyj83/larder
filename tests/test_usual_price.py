"""Whether a special is really cheaper is judged on weekly catalogue history."""
import sqlite3
import unittest

from app import db as database, pricing
from app.routes import pricing as pricing_routes


class UsualPrice(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript(database.SCHEMA)
        self.db.execute("INSERT INTO units(id,name) VALUES(1,'piece')")
        self.db.execute("INSERT INTO products(id,name,unit_id) VALUES(1,'Coffee Beans 1kg',1)")
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        self.db.execute("""INSERT INTO woolworths_catalogue(stockcode,name,brand,size,price,was_price)
            VALUES(555,'Coffee Beans 1kg','Vittoria','1kg',38,60)""")
        self.link = pricing.link_product(self.db, 1, 'woolworths', '555', 'Coffee Beans 1kg')
        self.db.commit()

    def weekly(self, *observations):
        # Wednesday crawls from the end of October onwards.
        for week, (price, was_price) in enumerate(observations):
            self.db.execute("""INSERT INTO woolworths_catalogue_history(stockcode,price,was_price,checked_at)
                VALUES(555,?,?,datetime('2026-10-23 03:05:00',?))""", (price, was_price, f'+{7 * week} days'))
        self.db.commit()

    def nightly(self, price, was_price, nights):
        for night in range(nights):
            pricing.record_price(self.db, self.link, dict(price=price, was_price=was_price))
            self.db.execute("UPDATE store_price_checks SET checked_at=datetime('2026-10-23 19:15:00',?) WHERE id=(SELECT MAX(id) FROM store_price_checks)",
                            (f'+{night} days',))
        self.db.commit()

    def store(self):
        return pricing_routes.product_history(1, db=self.db)['stores'][0]

    def test_a_permanent_special_over_five_weeks_is_not_really_cheaper(self):
        self.weekly(*[(38, 60)] * 5)
        store = self.store()
        self.assertEqual(store['typical_price'], 38)
        self.assertTrue(store['enough_history'])
        self.assertTrue(all(item['fake_special'] for item in store['history']))
        self.assertEqual({item['special_verdict'] for item in store['history']}, {'not_cheaper'})

    def test_two_weeks_on_special_is_not_enough_history_to_judge(self):
        self.weekly((38, 60), (38, 60))
        store = self.store()
        self.assertIsNone(store['typical_price'])
        self.assertFalse(store['enough_history'])
        self.assertEqual(store['history_dates'], 2)
        self.assertFalse(any(item['fake_special'] for item in store['history']))
        self.assertEqual({item['special_verdict'] for item in store['history']}, {'not_enough_history'})

    def test_nightly_copies_do_not_count_towards_history_or_the_median(self):
        self.weekly((38, 60), (38, 60))
        # A week of nightly copies of the same weekly price.
        self.nightly(38, 60, 7)
        store = self.store()
        self.assertIsNone(store['typical_price'])
        self.assertEqual(store['history_dates'], 2)
        self.assertFalse(any(item['fake_special'] for item in store['history']))

    def test_nightly_copies_do_not_move_the_usual_price(self):
        # Usually $60, genuinely $38 this week.
        self.weekly((60, None), (60, None), (60, None), (60, None), (38, 60))
        before = self.store()
        self.nightly(38, 60, 7)
        after = self.store()
        self.assertEqual(before['typical_price'], 60)
        self.assertEqual(after['typical_price'], 60)
        specials = [item for item in after['history'] if item['on_special']]
        self.assertEqual(len(specials), 8)
        self.assertEqual({item['special_verdict'] for item in specials}, {'cheaper'})

    def test_one_crawl_writing_an_item_twice_is_one_observation(self):
        self.weekly((38, 60), (38, 60), (38, 60))
        self.db.execute("""INSERT INTO woolworths_catalogue_history(stockcode,price,was_price,checked_at)
            VALUES(555,38,60,'2026-11-06 03:09:00')""")
        self.db.commit()
        self.assertEqual(self.store()['history_dates'], 3)
        self.assertIsNone(self.store()['typical_price'])


if __name__ == '__main__':
    unittest.main()
