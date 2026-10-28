"""Deletes, seeds and shared counts that must not quietly lose or bring back data."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import db as database
from app.db import SCHEMA
from app.routes.core import LocationIn, add_location, delete_location
from app.routes.mealplan import MealIn, add_meal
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


if __name__ == '__main__':
    unittest.main()
