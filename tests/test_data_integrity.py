"""Deletes, seeds and shared counts that must not quietly lose or bring back data."""
import sqlite3
import unittest

from fastapi import HTTPException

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


if __name__ == '__main__':
    unittest.main()
