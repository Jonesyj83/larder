import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from test_hardening import MemoryDB, USER, product
from app import db as database
from app.routes import shopping as shop
from app.routes.pricing import LinkIn


class FixedStoreLists(MemoryDB):
    def test_all_stores_route_without_destination_and_keep_order_workflow(self):
        custom = shop.create_list(shop.ListIn(name='Camping'), self.db, USER)['id']
        loose = shop.add(shop.ItemIn(name='Matches'), self.db, USER, list_id=custom)
        for store, title in [('aldi', 'Aldi'), ('coles', 'Coles'), ('iga', 'IGA'), ('woolworths', 'Woolworths')]:
            with self.subTest(store=store):
                self.db.execute('INSERT INTO store_settings(store,enabled) VALUES(?,1)', (store,))
                self.db.commit()
                pid = product(self.db, store + ' rice', 'piece')
                order = shop.add(shop.ItemIn(product_id=pid), self.db, USER)
                from app import pricing
                pricing.link_product(self.db, pid, store, '42', 'Rice 500g', USER['id'], size='500g')
                self.db.commit()
                moved = shop.move(order['id'], shop.MoveIn(store=store), self.db, USER)
                target = next(l for l in shop.lists(self.db, USER) if l.get('store') == store)
                self.assertEqual(target['name'], title)
                self.assertEqual(moved['list_id'], target['id'])
                added = shop.add(shop.ItemIn(name='Other rice', store_match=LinkIn(store=store, store_item_id='43', store_name='Other rice 1kg')), self.db, USER)
                self.assertEqual(added['list_id'], target['id'])
                self.assertEqual(added['label'], 'Other rice 1kg')
                for action in (lambda: shop.rename_list(target['id'], shop.ListIn(name='Changed'), self.db, USER),
                               lambda: shop.delete_list(target['id'], self.db, USER)):
                    with self.assertRaises(HTTPException) as error:
                        action()
                    self.assertEqual(error.exception.status_code, 409)
                    self.db.rollback()
        self.assertEqual(shop.list_items(self.db, USER), [])
        self.assertEqual(shop.list_items(self.db, USER, custom)[0]['id'], loose['id'])
        unmatched = shop.add(shop.ItemIn(name='Something unmatched'), self.db, USER)
        self.assertEqual(unmatched['list_id'], shop.resolve_list(self.db))

    def test_migration_reuses_legacy_lists_without_losing_items(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = sqlite3.connect(root/'larder.db')
            db.executescript(database.SCHEMA.replace("    store TEXT,\n    kind", "    kind").replace("    display_name TEXT,\n", "").replace("    store_snapshot TEXT,\n", ""))
            db.executemany('INSERT INTO shopping_lists(id,name,kind) VALUES(?,?,?)',
                           [(1,'Order','order'), (2,'Woolies','plain'), (3,'IGA','plain'), (4,'Camping','plain')])
            db.executemany('INSERT INTO shopping_list(list_id,name) VALUES(?,?)', [(2,'Milk'),(3,'Tea'),(4,'Tent')])
            db.executescript("""
                INSERT INTO units(id,name) VALUES(1,'piece');
                INSERT INTO products(id,name,unit_id) VALUES(1,'Rice',1);
                INSERT INTO product_store_links(product_id,store,store_item_id,store_name) VALUES(1,'iga','42','Rice 500g');
                INSERT INTO stock(product_id,amount) VALUES(1,3);
                INSERT INTO stock_log(product_id,kind,amount,price) VALUES(1,'purchase',3,5);
                INSERT INTO recipes(id,name,servings,instructions) VALUES(1,'Old dinner',7,'Keep method');
                INSERT INTO recipe_ingredients(recipe_id,product_id,amount) VALUES(1,1,2);
                INSERT INTO order_history(product_id,amount,store) VALUES(1,3,'iga');
            """)
            preserved = {table: db.execute(f'SELECT * FROM {table}').fetchall() for table in
                         ('products','product_store_links','stock_log','recipe_ingredients','order_history')}
            old_stock = db.execute('SELECT id,product_id,amount FROM stock').fetchall()
            before = db.execute('SELECT id,list_id,name FROM shopping_list').fetchall()
            db.commit()
            db.close()
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root/'larder.db', UPLOAD_DIR=root/'uploads'):
                database.init_db()
                database.init_db()
                db = database.connect()
                fixed = [dict(r) for r in db.execute('SELECT * FROM shopping_lists WHERE store IS NOT NULL')]
                self.assertEqual(len(fixed), 4)
                self.assertEqual({r['store'] for r in fixed}, {'aldi','coles','iga','woolworths'})
                self.assertEqual(next(r['id'] for r in fixed if r['store']=='woolworths'), 2)
                self.assertEqual(next(r['id'] for r in fixed if r['store']=='iga'), 3)
                self.assertEqual([tuple(r) for r in db.execute('SELECT id,list_id,name FROM shopping_list')], before)
                self.assertEqual(db.execute('SELECT name FROM shopping_lists WHERE id=4').fetchone()[0], 'Camping')
                for table, expected in preserved.items():
                    self.assertEqual([tuple(r) for r in db.execute(f'SELECT * FROM {table}')], expected, table)
                self.assertEqual([tuple(r) for r in db.execute('SELECT id,product_id,amount FROM stock')], old_stock)
                self.assertIsNone(db.execute('SELECT display_name FROM stock').fetchone()[0])
                self.assertIsNone(db.execute('SELECT store_snapshot FROM stock').fetchone()[0])
                self.assertTrue(all(r[0] is None for r in db.execute('SELECT store_snapshot FROM shopping_list')))
                self.assertEqual(db.execute('SELECT instructions FROM recipes WHERE id=1').fetchone()[0], 'Keep method')
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
                db.close()

    def test_store_choice_moves_directly_and_fixed_lists_remain_selectable(self):
        root = Path(__file__).resolve().parents[1]
        order = (root/'app/templates/shopping.html').read_text()
        plain = (root/'app/templates/shopping_lists.html').read_text()
        self.assertIn('moveItem(i, {store: link.store})', order)
        self.assertNotIn('New shopping list name', order)
        self.assertIn('@click="list_id = list.id; selectList()"', plain)
        self.assertIn('selectedList()?.store', plain)

    def test_legacy_retailer_list_is_not_promoted_to_order(self):
        for names in (['Order', 'Woolies', 'IGA'], ['IGA']):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                db = sqlite3.connect(root/'larder.db')
                db.executescript('CREATE TABLE shopping_lists(id INTEGER PRIMARY KEY,name TEXT NOT NULL,created_by INTEGER,created_at TEXT);')
                db.executemany('INSERT INTO shopping_lists(name) VALUES(?)', [(name,) for name in names])
                db.executescript(database.SCHEMA)
                retailer_id = len(names)
                db.executemany('INSERT INTO shopping_list(list_id,name) VALUES(?,?)', [(retailer_id, 'Tea'),(retailer_id, 'Milk')])
                db.commit()
                db.close()
                with patch.multiple(database, DATA_DIR=root, DB_PATH=root/'larder.db', UPLOAD_DIR=root/'uploads'):
                    database.init_db()
                    database.init_db()
                    db = database.connect()
                    retailer = dict(db.execute('SELECT * FROM shopping_lists WHERE id=?', (retailer_id,)).fetchone())
                    self.assertEqual(retailer['store'], 'iga')
                    self.assertEqual(retailer['kind'], 'plain')
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM shopping_lists WHERE kind='order'").fetchone()[0], 1)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM shopping_list WHERE list_id=?', (retailer_id,)).fetchone()[0], 2)
                    db.close()

    def test_selected_sizes_do_not_merge_or_change_earlier_selection(self):
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('coles',1)")
        self.db.commit()
        pid = product(self.db, 'Rice', 'piece')
        selections = []
        for code, title in [('1','Rice 500g'), ('2','Rice 1kg'), ('1','Rice 500g')]:
            selections.append(shop.add(shop.ItemIn(product_id=pid, name='Rice', store_match=LinkIn(
                store='coles', store_item_id=code, store_name=title)), self.db, USER))
        self.assertNotEqual(selections[0]['id'], selections[1]['id'])
        self.assertEqual(selections[0]['id'], selections[2]['id'])
        items = shop.list_items(self.db, USER, selections[0]['list_id'])
        self.assertEqual({i['label']:i['amount'] for i in items}, {'Rice 500g':2, 'Rice 1kg':1})
