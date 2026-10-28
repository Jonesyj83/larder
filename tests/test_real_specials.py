"""A was price only means a special when it is above the price.

Woolworths sends WasPrice on every product and repeats the shelf price there
when nothing is discounted, so these fixtures use that shape on purpose."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db as database, pricing
from app.pricing import stores
from app.routes import pricing as pricing_routes
from app.routes.specials import specials_page
from scripts.woolworths_catalogue_crawl import crawl as woolworths_crawl


def woolworths_api_product(stockcode, name, price, was_price):
    # Trimmed from a real browse/category response.
    return {"Stockcode": stockcode, "Name": name, "Brand": "Woolworths", "PackageSize": "2L",
            "Price": price, "WasPrice": was_price, "CupPrice": round(price / 2, 2),
            "CupMeasure": "1L", "IsOnSpecial": False, "Unit": "Each",
            "AdditionalAttributes": {"sapcategoryname": "Dairy", "sapsubcategoryname": "Milk"}}


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeSession:
    def __init__(self, data):
        self.data = data

    def get(self, *args, **kwargs):
        return FakeResponse(self.data)


def prepare():
    db = sqlite3.connect(':memory:', check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(database.SCHEMA)
    db.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused')")
    db.execute("INSERT INTO units(id,name) VALUES(1,'piece')")
    db.execute("INSERT INTO products(id,name,unit_id) VALUES(1,'Full Cream Milk 2L',1)")
    db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
    db.commit()
    return db


class WoolworthsWasPrice(unittest.TestCase):
    def setUp(self):
        self.db = prepare()
        self.addCleanup(self.db.close)

    def add_catalogue(self, stockcode, name, price, was_price):
        self.db.execute("""INSERT INTO woolworths_catalogue(stockcode,name,brand,size,price,was_price,unit_price,unit_measure)
            VALUES(?,?,'Woolworths','2L',?,?,?,'1L')""", (stockcode, name, price, was_price, price / 2))
        self.db.commit()

    def test_rule(self):
        self.assertFalse(stores.is_on_special(3.1, 3.1))
        self.assertFalse(stores.is_on_special(3.1, 2.9))
        self.assertFalse(stores.is_on_special(None, 3.1))
        self.assertFalse(stores.is_on_special(3.1, None))
        self.assertTrue(stores.is_on_special(3.1, 4.5))
        self.assertIsNone(stores.discount_was_price(3.1, 3.1))
        self.assertEqual(stores.discount_was_price(3.1, 4.5), 4.5)

    def test_browse_drops_a_was_price_equal_to_the_price(self):
        data = {"Bundles": [{"Products": [woolworths_api_product(1, "Full Cream Milk 2L", 3.1, 3.1),
                                          woolworths_api_product(2, "Lite Milk 2L", 3.0, 4.5)]}],
                "TotalRecordCount": 2}
        products, _ = stores.browse_woolworths_category("1_6E4F4E4", session=FakeSession(data))
        self.assertEqual([p["was_price"] for p in products], [None, 4.5])

    def test_search_marks_only_a_real_discount_as_special(self):
        data = {"Products": [{"Products": [woolworths_api_product(1, "Full Cream Milk 2L", 3.1, 3.1),
                                           woolworths_api_product(2, "Lite Milk 2L", 3.0, 4.5)]}]}
        session = FakeSession(data)
        session.post = lambda *args, **kwargs: FakeResponse(data)
        with patch.object(stores, 'client') as client:
            client.return_value.__enter__.return_value = session
            found = stores.search_woolworths('milk')
        self.assertEqual([(p["was_price"], p["on_special"]) for p in found], [(None, False), (4.5, True)])

    def test_crawl_stores_no_was_price_without_a_discount(self):
        rows = [{"stockcode": 1, "name": "Full Cream Milk 2L", "brand": "Woolworths", "size": "2L",
                 "price": 3.1, "was_price": 3.1, "unit_price": 1.55, "unit_measure": "1L"},
                {"stockcode": 2, "name": "Lite Milk 2L", "brand": "Woolworths", "size": "2L",
                 "price": 3.0, "was_price": 4.5, "unit_price": 1.5, "unit_measure": "1L"}]
        woolworths_crawl(self.db, categories=["1_6E4F4E4"], page_size=36, sleep=lambda s: None,
                         fetch=lambda category, page: (rows, 2) if page == 1 else ([], 2), log=lambda *a: None)
        for table in ('woolworths_catalogue', 'woolworths_catalogue_history'):
            self.assertEqual([tuple(r) for r in self.db.execute(f"SELECT stockcode,was_price FROM {table} ORDER BY stockcode")],
                             [(1, None), (2, 4.5)])

    def test_matching_and_order_list_price_are_not_special_when_was_equals_price(self):
        self.add_catalogue(1, 'Full Cream Milk 2L', 3.1, 3.1)
        found = pricing.search('woolworths', 'Full Cream Milk 2L', conn=self.db)
        self.assertEqual(found[0]['was_price'], None)
        self.assertFalse(found[0]['on_special'])
        pricing.auto_match(self.db, 1, 'Full Cream Milk 2L')
        check = self.db.execute('SELECT * FROM store_price_checks').fetchone()
        self.assertEqual((check['price'], check['was_price'], check['on_special']), (3.1, None, 0))
        links = pricing_routes.product_prices(1, db=self.db)
        self.assertFalse(links[0]['latest_check']['on_special'])
        self.assertIsNone(links[0]['latest_check']['was_price'])
        history = pricing_routes.product_history(1, db=self.db)
        self.assertFalse(any(item['on_special'] for item in history['stores'][0]['history']))

    def test_matching_and_order_list_price_are_special_with_a_real_discount(self):
        self.add_catalogue(2, 'Full Cream Milk 2L', 3.0, 4.5)
        found = pricing.search('woolworths', 'Full Cream Milk 2L', conn=self.db)
        self.assertTrue(found[0]['on_special'])
        pricing.auto_match(self.db, 1, 'Full Cream Milk 2L')
        links = pricing_routes.product_prices(1, db=self.db)
        self.assertEqual((links[0]['latest_check']['was_price'], links[0]['latest_check']['on_special']), (4.5, 1))

    def test_a_caller_claiming_special_without_a_discount_is_not_believed(self):
        link = pricing.link_product(self.db, 1, 'woolworths', '1', 'Full Cream Milk 2L')
        pricing.record_price(self.db, link, dict(price=3.1, was_price=3.1, on_special=True))
        pricing.record_price(self.db, link, dict(price=3.0, was_price=4.5, on_special=False))
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT was_price,on_special FROM store_price_checks ORDER BY id')],
                         [(None, 0), (4.5, 1)])

    def test_specials_page_lists_only_real_discounts(self):
        self.add_catalogue(1, 'Full Cream Milk 2L', 3.1, 3.1)
        self.add_catalogue(2, 'Lite Milk 2L', 3.0, 4.5)
        page = specials_page(self.db, 'woolworths', deals='all')
        self.assertEqual([offer['item_id'] for offer in page['offers']], [2])


class RepairMigration(unittest.TestCase):
    def test_existing_rows_are_repaired_once_and_nothing_is_lost(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
                database.init_db()
                db = database.connect()
                db.execute("DELETE FROM schema_migrations WHERE name='real_was_price_v1'")
                db.executescript("""
                    INSERT INTO products(id,name,unit_id) VALUES(1,'Milk',1);
                    INSERT INTO woolworths_catalogue(stockcode,name,price,was_price) VALUES
                        (1,'Full Cream Milk 2L',3.1,3.1),(2,'Lite Milk 2L',3.0,4.5),(3,'Skim Milk 2L',2.9,2.5),(4,'Gone',NULL,3.0);
                    INSERT INTO woolworths_catalogue_history(stockcode,price,was_price) VALUES
                        (1,3.1,3.1),(1,3.1,3.1),(2,3.0,4.5),(3,2.9,2.5);
                    INSERT INTO coles_catalogue(coles_id,name,price,was_price) VALUES(1,'Milk',3.0,4.0);
                    INSERT INTO product_store_links(id,product_id,store,store_item_id) VALUES(1,1,'woolworths','1');
                    INSERT INTO store_price_checks(link_id,price,was_price,on_special) VALUES
                        (1,3.1,3.1,1),(1,3.0,4.5,1),(1,NULL,4.5,1),(1,3.1,NULL,1),(1,3.1,NULL,0);
                """)
                db.commit()
                counts = {t: db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                          for t in ('woolworths_catalogue', 'woolworths_catalogue_history', 'store_price_checks')}
                db.close()
                database.init_db()
                db = database.connect()
                self.assertEqual([tuple(r) for r in db.execute('SELECT stockcode,was_price FROM woolworths_catalogue ORDER BY stockcode')],
                                 [(1, None), (2, 4.5), (3, None), (4, None)])
                self.assertEqual([r[0] for r in db.execute('SELECT was_price FROM woolworths_catalogue_history ORDER BY id')],
                                 [None, None, 4.5, None])
                self.assertEqual(db.execute('SELECT was_price FROM coles_catalogue').fetchone()[0], 4.0)
                self.assertEqual([r[0] for r in db.execute('SELECT on_special FROM store_price_checks ORDER BY id')],
                                 [0, 1, 0, 0, 0])
                for table, count in counts.items():
                    self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], count)
                # The search index is still maintained after the repair.
                self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='woolworths_catalogue_search_update'").fetchone())
                db.execute("UPDATE woolworths_catalogue SET name='Organic Milk 2L' WHERE stockcode=1")
                self.assertEqual(db.execute("SELECT rowid FROM woolworths_catalogue_fts WHERE woolworths_catalogue_fts MATCH 'organic'").fetchall()[0][0],
                                 db.execute('SELECT rowid FROM woolworths_catalogue WHERE stockcode=1').fetchone()[0])
                # Runs once: a later row is left for the crawl rule to handle.
                db.execute("UPDATE woolworths_catalogue SET was_price=3.1 WHERE stockcode=1")
                db.commit()
                db.close()
                database.init_db()
                db = database.connect()
                self.assertEqual(db.execute('SELECT was_price FROM woolworths_catalogue WHERE stockcode=1').fetchone()[0], 3.1)
                db.close()


if __name__ == '__main__':
    unittest.main()
