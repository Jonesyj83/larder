"""Products the store stops listing stop being matched or priced as current."""
import sqlite3
import unittest

from app import db as database, pricing
from app.routes import pricing as pricing_routes
from app.routes.shopping import MoveIn, move
from app.routes.specials import specials_page


class DelistedProducts(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript(database.SCHEMA)
        self.db.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused')")
        self.db.execute("INSERT INTO units(id,name) VALUES(1,'piece')")
        self.db.execute("INSERT INTO products(id,name,unit_id) VALUES(1,'Smooth Peanut Butter 375g',1)")
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        self.db.execute("INSERT INTO shopping_lists(id,name,kind) VALUES(1,'Order','order')")
        database.ensure_store_lists(self.db)
        self.db.commit()
        self.addCleanup(self.db.close)

    def catalogue(self, stockcode, name, price, days_ago, was_price=None):
        self.db.execute("""INSERT INTO woolworths_catalogue(stockcode,name,brand,size,price,was_price,updated_at)
            VALUES(?,?,'Kraft','375g',?,?,datetime('now',?))""", (stockcode, name, price, was_price, f'-{days_ago} days'))
        self.db.commit()

    def test_a_product_last_seen_twenty_days_ago_is_not_matched(self):
        self.catalogue(1, 'Kraft Smooth Peanut Butter 375g', 4.5, 20)
        self.assertEqual(pricing.search('woolworths', 'Smooth Peanut Butter 375g', conn=self.db), [])
        # The misspelling fallback skips it as well.
        self.assertEqual(pricing.search('woolworths', 'Smoth Peenut Buter', conn=self.db), [])
        self.assertEqual(pricing.auto_match(self.db, 1, 'Smooth Peanut Butter 375g'), [])
        self.assertIsNone(self.db.execute('SELECT 1 FROM product_store_links').fetchone())

    def test_a_fresh_product_is_matched_as_before(self):
        self.catalogue(1, 'Kraft Smooth Peanut Butter 375g', 4.5, 20)
        self.catalogue(2, 'Kraft Smooth Peanut Butter 375g', 4.8, 6)
        found = pricing.search('woolworths', 'Smooth Peanut Butter 375g', conn=self.db)
        self.assertEqual([c['store_item_id'] for c in found], ['2'])
        self.assertEqual([c['store_item_id'] for c in pricing.search('woolworths', 'Smoth Peenut Buter', conn=self.db)], ['2'])
        pricing.auto_match(self.db, 1, 'Smooth Peanut Butter 375g')
        link = self.db.execute('SELECT * FROM product_store_links').fetchone()
        self.assertEqual(link['store_item_id'], '2')
        current = pricing_routes.product_prices(1, db=self.db)[0]
        self.assertFalse(current['stale'])
        self.assertEqual(current['latest_check']['price'], 4.8)

    def test_a_remembered_product_that_was_dropped_is_not_reused(self):
        self.catalogue(1, 'Kraft Smooth Peanut Butter 375g', 4.5, 20)
        self.catalogue(2, 'Kraft Smooth Peanut Butter 375g', 4.8, 1)
        self.db.execute("""INSERT INTO order_history(product_id,amount,unit_id,store,store_item_id,store_name,store_brand)
            VALUES(1,1,1,'woolworths','1','Kraft Smooth Peanut Butter 375g','Kraft')""")
        self.db.commit()
        candidates = pricing.search('woolworths', 'Smooth Peanut Butter 375g', conn=self.db)
        picked = pricing.household_match(self.db, 1, 'Smooth Peanut Butter 375g', 'woolworths', candidates)
        self.assertEqual(picked['store_item_id'], '2')

    def test_a_link_whose_product_went_stale_reports_when_it_was_last_seen(self):
        self.catalogue(1, 'Kraft Smooth Peanut Butter 375g', 4.5, 1)
        pricing.auto_match(self.db, 1, 'Smooth Peanut Butter 375g')
        self.db.execute("UPDATE woolworths_catalogue SET updated_at=datetime('now','-20 days')")
        self.db.commit()
        last_seen = self.db.execute('SELECT updated_at FROM woolworths_catalogue').fetchone()[0]
        current = pricing_routes.product_prices(1, db=self.db)[0]
        self.assertTrue(current['stale'])
        self.assertEqual(current['last_seen_at'], last_seen)
        item_id = self.db.execute("INSERT INTO shopping_list(list_id,product_id,amount,unit_id) VALUES(1,1,1,1)").lastrowid
        self.db.commit()
        moved = move(item_id, MoveIn(store='woolworths'), db=self.db, user={'id': 1})
        self.assertIn(f'not seen since {last_seen[:10]}', moved['note'])
        self.assertNotIn('$4.50', moved['note'])

    def test_a_fresh_link_keeps_its_price_on_move(self):
        self.catalogue(1, 'Kraft Smooth Peanut Butter 375g', 4.5, 1)
        pricing.auto_match(self.db, 1, 'Smooth Peanut Butter 375g')
        item_id = self.db.execute("INSERT INTO shopping_list(list_id,product_id,amount,unit_id) VALUES(1,1,1,1)").lastrowid
        self.db.commit()
        moved = move(item_id, MoveIn(store='woolworths'), db=self.db, user={'id': 1})
        self.assertEqual(moved['note'], 'Woolworths · $4.50')

    def test_specials_use_the_same_two_crawl_rule(self):
        self.catalogue(1, 'Kraft Smooth Peanut Butter 375g', 3.5, 20, was_price=5)
        self.catalogue(2, 'Kraft Crunchy Peanut Butter 375g', 3.5, 12, was_price=5)
        self.catalogue(3, 'Kraft Extra Crunchy Peanut Butter 375g', 3.5, 0, was_price=5)
        page = specials_page(self.db, 'woolworths', deals='all')
        self.assertEqual(sorted(offer['item_id'] for offer in page['offers']), [2, 3])


if __name__ == '__main__':
    unittest.main()


class DelistedProductsOnTheOrderList(unittest.TestCase):
    def test_a_stale_link_shows_when_it_was_last_seen_and_is_never_cheapest(self):
        import re
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        source = (root / 'app/templates/shopping.html').read_text()
        # The whole shared script, so date formatting is the real one.
        script = 'var window = {}; var document = {addEventListener() {}};\n'
        script += (root / 'app/static/app.js').read_text()
        script += re.findall(r'<script>(.*?)</script>', source, re.S)[0]
        program = r'''
const assert = require('node:assert/strict');
const page = shoppingPage();
page.stores = [{store:'coles',enabled:1},{store:'woolworths',enabled:1}];
const item = {label:'peanut butter', product_id:10, amount:1, links:[
  {store:'woolworths', store_name:'Kraft Smooth Peanut Butter 375g', size:'375g', stale:true,
   last_seen_at:'2026-10-01 03:05:00', latest_check:{price:2, was_price:2}},
  {store:'coles', store_name:'Kraft Smooth Peanut Butter 375g', size:'375g', stale:false,
   last_seen_at:'2026-10-27 09:00:00', latest_check:{price:4.5, was_price:5}}]};
assert.equal(page.offerPrice(item.links[0]), 'not seen since 01/10/2026');
assert.equal(page.badgePrice(item, 'woolworths'), 'not seen since 01/10/2026 · 375g');
assert.equal(page.offerCost(item, item.links[0]), null);
assert.ok(page.cheapest(item, item.links[1]));
assert.ok(!page.cheapest(item, item.links[0]));
assert.equal(page.hasDiscount(item.links[0]), false);
assert.equal(page.hasDiscount(item.links[1]), true);
assert.equal(page.hasDiscount({latest_check:{price:3.1, was_price:3.1}}), false);
'''
        result = subprocess.run(['node'], input=script + program, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
