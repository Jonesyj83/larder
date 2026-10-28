"""Deletes, seeds and shared counts that must not quietly lose or bring back data."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app import db as database
from app.db import SCHEMA
from app.routes.core import LocationIn, add_location, delete_location
from app.routes.mealplan import MealIn, add_meal, needs, plan_to_shopping, review_cook_recipe
from app.routes.recipes import RecipeIn, add_recipe, cook, delete_recipe

USER = {'id': 1}


def memory_db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(SCHEMA)
    db.execute("INSERT INTO shopping_lists(id,name,kind) VALUES(1,'Shopping','order')")
    db.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused')")
    db.executemany('INSERT INTO units(id,name) VALUES(?,?)', [(1, 'slice'), (2, 'piece')])
    db.commit()
    return db


class RecipeDelete(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def tearDown(self):
        self.db.close()

    def test_planned_meals_outlive_the_recipe(self):
        recipe = add_recipe(RecipeIn(name='Lasagne', servings=4,
                                     ingredients=[{'name': 'Pasta', 'amount': 1, 'unit_id': 2}]), self.db, USER)
        past = add_meal(MealIn(day='2020-03-02', slot='dinner', recipe_id=recipe['id']), self.db, USER)
        future = add_meal(MealIn(day='2099-03-02', slot='lunch', recipe_id=recipe['id'], note='Leftover lasagne'),
                          self.db, USER)
        other = add_recipe(RecipeIn(name='Toast', servings=1), self.db, USER)
        untouched = add_meal(MealIn(day='2099-03-03', slot='breakfast', recipe_id=other['id']), self.db, USER)

        result = delete_recipe(recipe['id'], self.db, USER)

        self.assertEqual(result, {'ok': True, 'detached_meals': 2})
        self.assertIsNone(self.db.execute('SELECT 1 FROM recipes WHERE id=?', (recipe['id'],)).fetchone())
        kept = {r['id']: dict(r) for r in self.db.execute('SELECT * FROM meal_plan')}
        self.assertEqual(set(kept), {past['id'], future['id'], untouched['id']})
        for meal_id in (past['id'], future['id']):
            self.assertIsNone(kept[meal_id]['recipe_id'])
            self.assertEqual(kept[meal_id]['simple_meal'], 0)
            self.assertIn('asagne', kept[meal_id]['note'])
        self.assertEqual(kept[past['id']]['note'], 'Lasagne')
        self.assertEqual(kept[future['id']]['note'], 'Leftover lasagne')
        self.assertEqual(kept[untouched['id']]['recipe_id'], other['id'])
        # the ingredient product stays too
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products WHERE name='Pasta'").fetchone()[0], 1)

    def test_unplanned_recipe_reports_nothing_detached(self):
        recipe = add_recipe(RecipeIn(name='Soup', servings=2), self.db, USER)
        self.assertEqual(delete_recipe(recipe['id'], self.db, USER), {'ok': True, 'detached_meals': 0})
        self.assertEqual(delete_recipe(recipe['id'], self.db, USER), {'ok': True, 'detached_meals': 0})


class LocationDelete(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def tearDown(self):
        self.db.close()

    def test_location_with_stored_meals_says_so(self):
        shed = add_location(LocationIn(name='Chest freezer', is_freezer=True), self.db)
        recipe = add_recipe(RecipeIn(name='Curry', servings=4), self.db, USER)
        for _ in range(2):
            cook(recipe['id'], 4, 3, shed['id'], self.db, USER)

        with self.assertRaises(HTTPException) as caught:
            delete_location(shed['id'], self.db)

        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn('2 stored meal', caught.exception.detail)
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM locations WHERE id=?', (shed['id'],)).fetchone())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM cooked_batches WHERE location_id=?',
                                         (shed['id'],)).fetchone()[0], 2)

    def test_empty_location_still_deletes(self):
        spare = add_location(LocationIn(name='Garage'), self.db)
        self.assertEqual(delete_location(spare['id'], self.db), {'ok': True})
        self.assertIsNone(self.db.execute('SELECT 1 FROM locations WHERE id=?', (spare['id'],)).fetchone())


class DefaultSeeding(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix='larder-seed-')
        root = Path(self.dir.name)
        self.paths = patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads')
        self.paths.start()

    def tearDown(self):
        self.paths.stop()
        self.dir.cleanup()

    def names(self, db, table):
        return {r[0] for r in db.execute(f'SELECT name FROM {table}')}

    def conversions(self, db):
        return {(r[0], r[1]) for r in db.execute('''SELECT f.name, t.name FROM unit_conversions c
            JOIN units f ON f.id=c.from_unit_id JOIN units t ON t.id=c.to_unit_id''')}

    def test_fresh_install_gets_every_default(self):
        database.init_db()
        db = database.connect()
        self.assertEqual(self.names(db, 'locations'), {'Fridge', 'Pantry', 'Freezer', 'Work'})
        self.assertEqual(self.names(db, 'units'),
                         {u for u, _ in database.DEFAULT_UNITS} | {'oz', 'lb', 'fl oz (US)'})
        self.assertEqual(self.conversions(db), {(f, t) for f, t, _ in database.BUILTIN_CONVERSIONS})
        db.close()

    def test_deleted_and_renamed_defaults_stay_gone(self):
        database.init_db()
        db = database.connect()
        db.execute("DELETE FROM locations WHERE name='Work'")
        db.execute("DELETE FROM units WHERE name='tin'")
        db.execute("UPDATE units SET name='btl', name_plural='btls' WHERE name='bottle'")
        db.execute('''DELETE FROM unit_conversions WHERE from_unit_id=(SELECT id FROM units WHERE name='oz')''')
        db.commit()
        db.close()

        database.init_db()
        database.init_db()

        db = database.connect()
        self.assertEqual(self.names(db, 'locations'), {'Fridge', 'Pantry', 'Freezer'})
        units = self.names(db, 'units')
        self.assertNotIn('tin', units)
        self.assertNotIn('bottle', units)
        self.assertIn('btl', units)
        self.assertNotIn(('oz', 'g'), self.conversions(db))
        self.assertIn(('kg', 'g'), self.conversions(db))
        db.close()

    def test_install_from_before_the_markers_is_topped_up_once(self):
        old = sqlite3.connect(database.DB_PATH)
        old.executescript(SCHEMA)
        old.execute("INSERT INTO locations(name) VALUES('Fridge')")
        old.execute("INSERT INTO units(name) VALUES('g')")
        old.commit()
        old.close()

        database.init_db()
        db = database.connect()
        self.assertEqual(self.names(db, 'locations'), {'Fridge', 'Work'})
        self.assertIn('kg', self.names(db, 'units'))
        self.assertIn(('kg', 'g'), self.conversions(db))
        db.execute("DELETE FROM locations WHERE name='Work'")
        db.commit()
        db.close()

        database.init_db()
        db = database.connect()
        self.assertEqual(self.names(db, 'locations'), {'Fridge'})
        db.close()


def unit_ids(db):
    return {r['name']: r['id'] for r in db.execute('SELECT id, name FROM units')}


class CountUnits(unittest.TestCase):
    """'each' and 'piece' both counted things, with no conversion between them."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix='larder-count-')
        root = Path(self.dir.name)
        self.paths = patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads')
        self.paths.start()

    def tearDown(self):
        self.paths.stop()
        self.dir.cleanup()

    def old_install(self, extra=''):
        """Laid out like a household that has been quick-adding into 'each'."""
        old = sqlite3.connect(database.DB_PATH)
        old.row_factory = sqlite3.Row
        old.execute('PRAGMA foreign_keys=ON')
        old.executescript(SCHEMA + """
            INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused');
            INSERT INTO shopping_lists(id,name,kind) VALUES(1,'Order','order');
            INSERT INTO units(id,name,name_plural) VALUES(1,'piece','pieces'),(2,'pack','packs'),(3,'g','g'),
                (4,'kg','kg'),(13,'each','');
            INSERT INTO unit_conversions(from_unit_id,to_unit_id,factor) VALUES(4,3,1000),(2,13,6);
            INSERT INTO products(id,name,unit_id) VALUES(1,'Apples',13),(2,'Bananas',1),(3,'Flour',3);
            INSERT INTO products(id,name,unit_id,purchase_unit_id,purchase_factor) VALUES(4,'Eggs',13,2,12),
                (5,'Lemons',1,13,1);
            INSERT INTO product_nutrition(product_id,basis_amount,basis_unit,source,nutrients)
                VALUES(1,1,'each','label','{}');
            INSERT INTO recipes(id,name,servings) VALUES(1,'Fruit salad',2);
            INSERT INTO recipe_ingredients(recipe_id,product_id,amount,unit_id) VALUES
                (1,1,2,1),(1,2,3,13),(1,3,200,3),(1,4,1,13);
            INSERT INTO meal_plan(day,slot,recipe_id,servings) VALUES('2026-11-02','dinner',1,2);
            INSERT INTO shopping_list(list_id,product_id,amount,unit_id) VALUES(1,1,4,13),(1,3,500,3);
            INSERT INTO order_history(product_id,amount,unit_id) VALUES(1,4,13),(3,1,4);
        """ + extra)
        old.commit()
        old.close()

    def test_old_each_rows_move_onto_piece(self):
        self.old_install()
        database.init_db()
        db = database.connect()
        units = unit_ids(db)
        piece = units['piece']
        self.assertNotIn('each', units)
        self.assertEqual((piece, units['g'], units['pack']), (1, 3, 2))
        products = {r['name']: dict(r) for r in db.execute('SELECT * FROM products')}
        self.assertEqual({n: p['unit_id'] for n, p in products.items()},
                         {'Apples': 1, 'Bananas': 1, 'Flour': 3, 'Eggs': 1, 'Lemons': 1})
        self.assertEqual((products['Eggs']['purchase_unit_id'], products['Eggs']['purchase_factor']), (2, 12))
        self.assertEqual((products['Lemons']['purchase_unit_id'], products['Lemons']['purchase_factor']), (None, 1))
        self.assertEqual(sorted(tuple(r) for r in db.execute('SELECT product_id, unit_id FROM recipe_ingredients')),
                         [(1, 1), (2, 1), (3, 3), (4, 1)])
        self.assertEqual(sorted(tuple(r) for r in db.execute('SELECT product_id, unit_id FROM shopping_list')),
                         [(1, 1), (3, 3)])
        self.assertEqual(sorted(tuple(r) for r in db.execute('SELECT product_id, unit_id FROM order_history')),
                         [(1, 1), (3, 4)])
        self.assertEqual(db.execute('SELECT basis_unit FROM product_nutrition').fetchone()[0], 'piece')
        self.assertIn((2, 1, 6), {tuple(r) for r in db.execute('SELECT from_unit_id, to_unit_id, factor FROM unit_conversions')})
        self.assertEqual(db.execute('SELECT COUNT(*) FROM products').fetchone()[0], 5)

        plan = needs('2026-11-02', '2026-11-08', db, USER)
        self.assertEqual(plan['problems'], [])
        self.assertEqual({i['name']: i['need'] for i in plan['items']},
                         {'Apples': 2, 'Bananas': 3, 'Flour': 200, 'Eggs': 1})
        self.assertEqual(plan_to_shopping('2026-11-02', '2026-11-08', db, USER)['problems'], [])
        db.close()

        database.init_db()
        db = database.connect()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM schema_migrations WHERE name='count_unit_piece_v1'").fetchone()[0], 1)
        db.close()

    def test_each_alone_is_renamed_to_piece(self):
        # piece seeded once, then deleted by the household
        old = sqlite3.connect(database.DB_PATH)
        old.executescript(SCHEMA + """
            INSERT INTO schema_migrations(name) VALUES('seed_units_v1');
            INSERT INTO units(id,name) VALUES(7,'each');
            INSERT INTO products(id,name,unit_id) VALUES(1,'Apples',7);
        """)
        old.commit()
        old.close()
        database.init_db()
        db = database.connect()
        self.assertEqual(unit_ids(db)['piece'], 7)
        self.assertNotIn('each', unit_ids(db))
        self.assertEqual(db.execute('SELECT unit_id FROM products').fetchone()[0], 7)
        db.close()

    def test_each_kept_with_a_conversion_when_something_still_uses_it(self):
        self.old_install("""
            CREATE TRIGGER keep_history BEFORE UPDATE ON order_history BEGIN SELECT RAISE(IGNORE); END;
        """)
        database.init_db()
        db = database.connect()
        units = unit_ids(db)
        self.assertEqual(units['each'], 13)
        self.assertEqual(db.execute('SELECT factor FROM unit_conversions WHERE from_unit_id=13 AND to_unit_id=1').fetchone()[0], 1)
        self.assertEqual(db.execute('SELECT unit_id FROM products WHERE id=1').fetchone()[0], 1)
        db.close()


class QuickAddsCountInPieces(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_new_products_from_the_list_use_piece(self):
        from app.routes import shopping as shop
        from app.routes.pricing import LinkIn
        plain = shop.add(shop.ItemIn(name='Mangoes', amount=2), self.db, USER)
        matched = shop.add(shop.ItemIn(name='Limes', amount=3, store_match=LinkIn(
            store='woolworths', store_item_id='77', store_name='Limes', price=0.5)), self.db, USER)
        loose_list = shop.create_list(shop.ListIn(name='Market'), self.db, USER)['id']
        loose = shop.add(shop.ItemIn(name='Peaches', amount=4), self.db, USER, list_id=loose_list)
        made = shop.make_product(loose['id'], None, self.db, USER, list_id=loose_list)['product']
        piece = unit_ids(self.db)['piece']
        for product_id in (plain['product_id'], matched['product_id'], made['id']):
            self.assertEqual(self.db.execute('SELECT unit_id FROM products WHERE id=?', (product_id,)).fetchone()[0], piece)
        self.assertNotIn('each', unit_ids(self.db))

        recipe = add_recipe(RecipeIn(name='Fruit', servings=1, ingredients=[
            {'product_id': pid, 'amount': 1, 'unit_id': piece}
            for pid in (plain['product_id'], matched['product_id'], made['id'])]), self.db, USER)
        add_meal(MealIn(day='2026-11-02', slot='lunch', recipe_id=recipe['id']), self.db, USER)
        plan = needs('2026-11-02', '2026-11-02', self.db, USER)
        self.assertEqual(plan['problems'], [])
        self.assertEqual(len(plan['items']), 3)

    def test_piece_is_made_if_it_was_deleted(self):
        from app.stock import default_count_unit
        self.db.execute("DELETE FROM units WHERE name='piece'")
        made = default_count_unit(self.db)
        self.assertEqual(default_count_unit(self.db), made)
        self.assertEqual(self.db.execute('SELECT name, name_plural FROM units WHERE id=?', (made,)).fetchone()[:],
                         ('piece', 'pieces'))

    def test_a_recipe_written_in_each_reads_as_pieces(self):
        self.db.execute('INSERT INTO products(id,name,unit_id) VALUES(1,?,2)', ('Lemons',))
        reviewed = review_cook_recipe(self.db, {'name': 'Lemonade', 'servings': 2,
                                                'ingredients': [{'name': 'Lemons', 'amount': 3, 'unit': 'each'}]})
        lemon = reviewed['ingredients'][0]
        self.assertEqual((lemon['unit_id'], lemon['short'], lemon['note']), (2, 3, ''))


class BatchPortions(unittest.TestCase):
    """Two tabs taking from the same stored batch at once, each on its own connection."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix='larder-batch-')
        self.path = Path(self.dir.name) / 'larder.db'
        db = self.connect()
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(SCHEMA)
        db.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused')")
        db.execute("INSERT INTO locations(id,name,is_freezer) VALUES(1,'Freezer',1)")
        db.commit()
        db.close()

    def tearDown(self):
        self.dir.cleanup()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def batch(self, portions):
        db = self.connect()
        batch_id = db.execute("""INSERT INTO cooked_batches(code,name,location_id,portions_total,portions_left)
            VALUES('B1','Bolognese',1,?,?)""", (max(portions, 1), portions)).lastrowid
        db.commit()
        db.close()
        return batch_id

    def left(self, batch_id):
        db = self.connect()
        found = db.execute('SELECT portions_left FROM cooked_batches WHERE id=?', (batch_id,)).fetchone()
        db.close()
        return found[0] if found else None

    def twice(self, fn):
        barrier = threading.Barrier(2)
        results = []

        def run():
            db = self.connect()
            try:
                barrier.wait()
                results.append(('ok', fn(db)))
            except Exception as e:
                results.append(('error', e))
            finally:
                db.close()
        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return results

    def use(self, batch_id, amount=1):
        from app.routes.batches import UseIn, use_batch
        return lambda db: use_batch(batch_id, UseIn(amount=amount), db, USER)

    def test_two_tabs_each_take_a_portion(self):
        batch_id = self.batch(3)
        results = self.twice(self.use(batch_id))
        self.assertEqual([r[0] for r in results], ['ok', 'ok'], results)
        self.assertEqual(self.left(batch_id), 1)

    def test_only_one_tab_gets_the_last_portion(self):
        batch_id = self.batch(1.5)
        results = self.twice(self.use(batch_id))
        self.assertEqual(sorted(r[0] for r in results), ['error', 'ok'], results)
        error = next(r[1] for r in results if r[0] == 'error')
        self.assertEqual((error.status_code, error.detail), (400, 'Only 0.5 portion(s) left'))
        self.assertEqual(self.left(batch_id), 0.5)

    def test_the_guard_refuses_more_than_is_left(self):
        from app.routes.batches import take_portions
        batch_id = self.batch(3)
        first, second = self.connect(), self.connect()
        # both read 3 before either writes; the update itself still counts down from the real number
        self.assertEqual([db.execute('SELECT portions_left FROM cooked_batches').fetchone()[0] for db in (first, second)], [3, 3])
        self.assertEqual(take_portions(first, batch_id, 2), 1)
        first.commit()
        with self.assertRaises(HTTPException) as caught:
            take_portions(second, batch_id, 2)
        self.assertEqual(caught.exception.status_code, 400)
        second.rollback()
        self.assertEqual(take_portions(second, batch_id, 1), 0)
        second.commit()
        self.assertIsNone(self.left(batch_id))
        with self.assertRaises(HTTPException) as caught:
            take_portions(first, batch_id, 1)
        self.assertEqual(caught.exception.status_code, 404)
        first.close()
        second.close()

    def test_deleting_a_meal_from_a_batch_puts_the_portion_back(self):
        from app.routes.mealplan import FromBatchIn, delete_meal, meal_from_batch
        batch_id = self.batch(3)
        db = self.connect()
        first = meal_from_batch(FromBatchIn(day='2026-11-02', slot='dinner', batch_id=batch_id), db, USER)
        meal_from_batch(FromBatchIn(day='2026-11-03', slot='dinner', batch_id=batch_id), db, USER)
        self.assertEqual(self.left(batch_id), 1)
        self.assertEqual(delete_meal(first['meal']['id'], db, USER), {'ok': True})
        self.assertEqual(self.left(batch_id), 2)
        delete_meal(first['meal']['id'], db, USER)
        self.assertEqual(self.left(batch_id), 2)
        # a plain meal leaves the batch alone
        plain = add_meal(MealIn(day='2026-11-04', slot='lunch', note='Sandwich'), db, USER)
        delete_meal(plain['id'], db, USER)
        self.assertEqual(self.left(batch_id), 2)
        db.close()

    def test_a_cleared_batch_gets_nothing_back(self):
        from app.routes.mealplan import FromBatchIn, delete_meal, meal_from_batch
        batch_id = self.batch(0.5)
        db = self.connect()
        last = meal_from_batch(FromBatchIn(day='2026-11-02', slot='dinner', batch_id=batch_id), db, USER)
        self.assertEqual(last['portions_left'], 0)
        self.assertIsNone(last['meal']['batch_id'])
        self.assertIsNone(self.left(batch_id))
        delete_meal(last['meal']['id'], db, USER)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM cooked_batches').fetchone()[0], 0)
        db.close()


class StoredMealsInNeeds(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.db.execute("INSERT INTO locations(id,name,is_freezer) VALUES(1,'Freezer',1)")
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def batch(self, portions):
        batch_id = self.db.execute("""INSERT INTO cooked_batches(code,name,location_id,portions_total,portions_left)
            VALUES(?,?,1,?,?)""", (f'S{portions}', f'Stew {portions}', portions, portions)).lastrowid
        self.db.commit()
        return batch_id

    def test_meals_from_the_freezer_need_nothing_bought(self):
        from app.routes.mealplan import FromBatchIn, meal_from_batch
        meal_from_batch(FromBatchIn(day='2026-11-02', slot='dinner', batch_id=self.batch(3)), self.db, USER)
        # the last portion clears the batch, and the meal still came from it
        last = meal_from_batch(FromBatchIn(day='2026-11-03', slot='dinner', batch_id=self.batch(1)), self.db, USER)
        self.assertIsNone(last['meal']['batch_id'])
        note_only = add_meal(MealIn(day='2026-11-04', slot='dinner', note='Takeaway'), self.db, USER)

        plan = needs('2026-11-02', '2026-11-08', self.db, USER)

        self.assertEqual(plan['items'], [])
        self.assertEqual([m['id'] for m in plan['unmapped']], [note_only['id']])
        self.assertEqual(plan_to_shopping('2026-11-02', '2026-11-08', self.db, USER)['added'], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shopping_list').fetchone()[0], 0)

    def test_older_installs_mark_their_batch_meals(self):
        with tempfile.TemporaryDirectory(prefix='larder-batchflag-') as d:
            root = Path(d)
            old = sqlite3.connect(root / 'larder.db')
            old.executescript(SCHEMA.replace(',\n    -- stays set after the batch itself is used up and batch_id clears\n'
                                             '    from_batch INTEGER NOT NULL DEFAULT 0', '') + """
                INSERT INTO locations(id,name) VALUES(1,'Freezer');
                INSERT INTO cooked_batches(id,code,name,location_id,portions_total,portions_left) VALUES(1,'B1','Soup',1,4,2);
                INSERT INTO meal_plan(day,slot,note,batch_id) VALUES('2026-11-02','dinner','Soup',1);
                INSERT INTO meal_plan(day,slot,note) VALUES('2026-11-03','dinner','Pizza night');
            """)
            self.assertNotIn('from_batch', {r[1] for r in old.execute('PRAGMA table_info(meal_plan)')})
            old.commit()
            old.close()
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads'):
                database.init_db()
                db = database.connect()
                self.assertEqual([tuple(r) for r in db.execute('SELECT note, from_batch FROM meal_plan ORDER BY id')],
                                 [('Soup', 1), ('Pizza night', 0)])
                self.assertEqual([m['note'] for m in needs('2026-11-02', '2026-11-08', db, USER)['unmapped']],
                                 ['Pizza night'])
                db.close()


class SpecialPriceHistory(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def tearDown(self):
        self.db.close()

    def checks(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM store_price_checks ORDER BY id')]

    def test_adding_a_special_again_appends_a_new_price(self):
        import json
        from app.routes.specials import AddSpecial, add_special
        self.db.execute("""INSERT INTO woolworths_catalogue(stockcode,name,size,price,was_price,unit_price,unit_measure,price_basis,updated_at)
            VALUES(88,'Rump Steak','per kg',24,30,24,'1KG','{"per_kg": 24, "rate_price": true}',datetime('now'))""")
        self.db.commit()
        first = add_special(AddSpecial(store='woolworths', offer_id='88'), self.db, USER)
        self.assertEqual(first['outcome'], 'added')

        # next week's crawl drops it further
        self.db.execute("""UPDATE woolworths_catalogue SET price=21, unit_price=21,
            price_basis='{"per_kg": 21, "rate_price": true}' WHERE stockcode=88""")
        self.db.commit()
        again = add_special(AddSpecial(store='woolworths', offer_id='88'), self.db, USER)
        self.assertEqual(again['outcome'], 'already_on_order')
        # picked again at the same price adds nothing new
        add_special(AddSpecial(store='woolworths', offer_id='88'), self.db, USER)

        checks = self.checks()
        self.assertEqual([(c['price'], c['was_price'], c['on_special']) for c in checks], [(24, 30, 1), (21, 30, 1)])
        self.assertEqual([json.loads(c['price_basis']) for c in checks],
                         [{'per_kg': 24, 'rate_price': True}, {'per_kg': 21, 'rate_price': True}])
        self.assertEqual({c['link_id'] for c in checks}, {self.db.execute('SELECT id FROM product_store_links').fetchone()[0]})

    def test_aldi_offers_record_an_empty_basis(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from app.routes.specials import AddSpecial, add_special
        today = datetime.now(ZoneInfo('Australia/Perth')).date().isoformat()
        self.db.execute("""INSERT INTO aldi_special_offers(offer_id,offer_date,category,item_id,name,price,source_url,fetched_at)
            VALUES('o1',?,'Grocery','sku-1','Oats',2.5,'https://example.test',datetime('now'))""", (today,))
        self.db.execute("INSERT INTO products(id,name,unit_id) VALUES(1,'Oats',2)")
        self.db.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name) VALUES(1,'aldi','sku-1','Oats')")
        self.db.commit()
        add_special(AddSpecial(store='aldi', offer_id='o1'), self.db, USER)
        self.assertEqual([(c['price'], c['price_basis'], c['on_special']) for c in self.checks()], [(2.5, '{}', 0)])


class ApiKeyUse(unittest.TestCase):
    def setUp(self):
        from app.auth import hash_key
        self.db = memory_db()
        self.db.execute("INSERT INTO api_keys(id,user_id,key_hash,prefix) VALUES(1,1,?,'lk_')", (hash_key('lk_test'),))
        self.db.commit()
        self.writes = []
        self.db.set_trace_callback(lambda sql: self.writes.append(sql) if sql.lstrip().upper().startswith('UPDATE') else None)

    def tearDown(self):
        self.db.close()

    def call(self):
        from types import SimpleNamespace
        from app.auth import user_from_request
        return user_from_request(SimpleNamespace(session={}, headers={'x-api-key': 'lk_test'}), self.db)

    def last_used(self):
        return self.db.execute('SELECT last_used FROM api_keys WHERE id=1').fetchone()[0]

    def test_reads_in_the_same_hour_write_once(self):
        self.assertEqual(self.call()['id'], 1)
        first = self.last_used()
        self.assertIsNotNone(first)
        for _ in range(3):
            self.assertEqual(self.call()['id'], 1)
            self.assertFalse(self.db.in_transaction)
        self.assertEqual(len(self.writes), 1, self.writes)
        self.assertEqual(self.last_used(), first)

    def test_an_hour_later_it_is_refreshed(self):
        self.db.execute("UPDATE api_keys SET last_used=datetime('now','-2 hours') WHERE id=1")
        self.db.commit()
        stale = self.last_used()
        self.writes.clear()
        self.call()
        self.assertEqual(len(self.writes), 1)
        self.assertGreater(self.last_used(), stale)

    def test_connections_wait_for_a_busy_database(self):
        with tempfile.TemporaryDirectory(prefix='larder-timeout-') as d, \
                patch.multiple(database, DATA_DIR=Path(d), DB_PATH=Path(d) / 'larder.db'), \
                patch.object(database.sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            db = database.connect()
            self.assertEqual(connect.call_args.kwargs['timeout'], 15)
            self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 15000)
            db.close()


class OverHttp(unittest.IsolatedAsyncioTestCase):
    """A throwaway database behind the real routers, so an unhandled error
    shows up as the 500 a browser would get."""
    routers = ()

    async def asyncSetUp(self):
        from app.auth import current_user
        self.dir = tempfile.TemporaryDirectory(prefix='larder-http-')
        root = Path(self.dir.name)
        self.paths = patch.multiple(database, DATA_DIR=root, DB_PATH=root / 'larder.db', UPLOAD_DIR=root / 'uploads')
        self.paths.start()
        database.init_db()
        db = database.connect()
        db.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'test','unused')")
        db.commit()
        db.close()
        app = FastAPI()
        for router in self.routers:
            app.include_router(router)
        app.dependency_overrides[current_user] = lambda: {'id': 1}
        self.client = AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                                  base_url='http://test')

    async def asyncTearDown(self):
        await self.client.aclose()
        self.paths.stop()
        self.dir.cleanup()

    def query(self, sql, args=()):
        db = database.connect()
        try:
            return [tuple(r) for r in db.execute(sql, args)]
        finally:
            db.close()


class StoreMatchProduct(OverHttp):
    from app.routes.shopping import router as shopping_router
    routers = (shopping_router,)

    async def test_unknown_product_is_a_bad_request(self):
        before = self.query('SELECT COUNT(*) FROM products')
        r = await self.client.post('/api/shopping', json={
            'name': 'Milk', 'product_id': 9999,
            'store_match': {'store': 'woolworths', 'store_item_id': '123', 'store_name': 'Milk 2L', 'price': 3.1}})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()['detail'], 'Product not found')
        self.assertEqual(self.query('SELECT COUNT(*) FROM shopping_list'), [(0,)])
        self.assertEqual(self.query('SELECT COUNT(*) FROM product_store_links'), [(0,)])
        self.assertEqual(self.query('SELECT COUNT(*) FROM products'), before)

    async def test_known_product_still_adds(self):
        piece = self.query("SELECT id FROM units WHERE name='piece'")[0][0]
        db = database.connect()
        pid = db.execute("INSERT INTO products(name,unit_id) VALUES('Milk',?)", (piece,)).lastrowid
        db.commit()
        db.close()
        r = await self.client.post('/api/shopping', json={
            'name': 'Milk', 'product_id': pid,
            'store_match': {'store': 'woolworths', 'store_item_id': '123', 'store_name': 'Milk 2L', 'price': 3.1}})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(self.query('SELECT product_id FROM shopping_list'), [(pid,)])


class PictureUpload(OverHttp):
    from app.routes.products import router as products_router
    routers = (products_router,)
    PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32

    async def asyncSetUp(self):
        from app import pictures
        await super().asyncSetUp()
        self.uploads = patch.object(pictures, 'UPLOAD_DIR', database.UPLOAD_DIR)
        self.uploads.start()
        self.addCleanup(self.uploads.stop)

    def test_handler_runs_in_the_thread_pool(self):
        import inspect
        from app.routes.products import upload_picture
        self.assertFalse(inspect.iscoroutinefunction(upload_picture))

    async def test_upload_and_size_limit(self):
        from app.pictures import MAX_SIZE
        db = database.connect()
        pid = db.execute("INSERT INTO products(name,unit_id) VALUES('Jam',(SELECT id FROM units WHERE name='tin'))").lastrowid
        db.commit()
        db.close()
        r = await self.client.post(f'/api/products/{pid}/picture', files={'file': ('jam.png', self.PNG, 'image/png')})
        self.assertEqual(r.status_code, 200, r.text)
        saved = r.json()['picture']
        self.assertTrue((database.UPLOAD_DIR / saved).exists())
        r = await self.client.post(f'/api/products/{pid}/picture',
                                   files={'file': ('big.png', self.PNG + b'\x00' * MAX_SIZE, 'image/png')})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.query('SELECT picture FROM products WHERE id=?', (pid,)), [(saved,)])


class CookReview(OverHttp):
    from app.routes.mealplan import router as mealplan_router
    routers = (mealplan_router,)

    def test_bad_amounts_are_the_callers_fault(self):
        db = database.connect()
        try:
            for amount in (0, -1, float('nan'), float('inf'), 'two', True, 2_000_000):
                for recipe in ({'name': 'Soup', 'servings': amount, 'ingredients': [{'name': 'Leek', 'amount': 1, 'unit': 'g'}]},
                               {'name': 'Soup', 'servings': 2, 'ingredients': [{'name': 'Leek', 'amount': amount, 'unit': 'g'}]}):
                    with self.subTest(amount=amount), self.assertRaises(HTTPException) as caught:
                        review_cook_recipe(db, recipe)
                    self.assertEqual(caught.exception.status_code, 400)
            for recipe in ('soup', {'name': 'Soup', 'servings': 2, 'ingredients': []},
                           {'name': 'Soup', 'servings': 2, 'ingredients': [{'name': 'Leek', 'amount': 1, 'unit': 5}]}):
                with self.assertRaises(HTTPException) as caught:
                    review_cook_recipe(db, recipe)
                self.assertEqual(caught.exception.status_code, 400)
        finally:
            db.close()

    async def test_blank_ingredient_over_http_is_a_bad_request(self):
        r = await self.client.post('/api/mealplan/from-cook-event', json={
            'name': 'Soup', 'servings': 2, 'ingredients': [{'name': '   ', 'amount': 1, 'unit': 'g'}],
            'uses': [{'day': '2026-11-02', 'slot': 'dinner', 'portions': 2}]})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.query('SELECT COUNT(*) FROM meal_plan'), [(0,)])
        self.assertEqual(self.query('SELECT COUNT(*) FROM recipes'), [(0,)])


class LiteralSearch(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.db.executemany('INSERT INTO products(name,unit_id) VALUES(?,2)', [
            ('Milk 100% Australian',), ('Milk 2L',), ('Rice_Basmati',), ('Rice Jasmine',), ('Back\\slash',), ('Backslash',)])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_product_search_takes_wildcards_literally(self):
        from app.routes.products import list_products
        found = lambda q: [p['name'] for p in list_products(q, None, self.db)]
        self.assertEqual(found('%'), ['Milk 100% Australian'])
        self.assertEqual(found('_'), ['Rice_Basmati'])
        self.assertEqual(found('Rice_'), ['Rice_Basmati'])
        self.assertEqual(found('\\'), ['Back\\slash'])
        self.assertEqual(found('milk'), ['Milk 100% Australian', 'Milk 2L'])

    def test_scan_name_lookup_takes_wildcards_literally(self):
        from app.routes.scan import scan
        found = lambda code: [p['name'] for p in scan(code, self.db)['matches']]
        self.assertEqual(found('%'), ['Milk 100% Australian'])
        self.assertEqual(found('e_B'), ['Rice_Basmati'])
        self.assertEqual(found('Rice'), ['Rice Jasmine', 'Rice_Basmati'])


if __name__ == '__main__':
    unittest.main()
