import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from test_hardening import prepare, USER
from app import db as database
from app.auth import current_user
from app.routes import recipes


VALUES = dict(calories_kcal=420, protein_g=35, carbohydrate_g=32, sugars_g=4,
              fat_g=15, saturated_fat_g=3, fibre_g=5, sodium_mg=650,
              serving_note='One bowl')


class RecipeNutrition(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def tick():
            while True:
                await asyncio.sleep(.01)
        self.timer = asyncio.create_task(tick())
        self.db = prepare(sqlite3.connect(':memory:', check_same_thread=False))
        app = FastAPI()
        app.include_router(recipes.router)
        app.dependency_overrides[database.get_db] = lambda: self.db
        app.dependency_overrides[current_user] = lambda: USER
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url='http://test')

    async def asyncTearDown(self):
        self.timer.cancel()
        await self.client.aclose()
        self.db.close()

    async def test_create_read_update_clear_and_batch_totals(self):
        body = dict(name='Test dinner', servings=7, instructions='Cook', nutrition=VALUES)
        response = await self.client.post('/api/recipes', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        saved = response.json()
        self.assertEqual(saved['nutrition'], VALUES)
        self.assertEqual(saved['nutrition_batch']['protein_g'], 245)
        detail = (await self.client.get(f"/api/recipes/{saved['id']}?servings=2")).json()
        self.assertEqual(detail['nutrition'], VALUES)
        self.assertEqual(detail['nutrition_batch']['calories_kcal'], 2940)
        self.assertEqual((await self.client.get('/api/recipes')).json()[0]['nutrition'], VALUES)
        url = f"/api/recipes/{saved['id']}"
        body.pop('nutrition')
        self.assertEqual((await self.client.put(url, json=body)).json()['nutrition'], VALUES)
        body['nutrition'] = {'protein_g': 0, 'serving_note': 'Small bowl'}
        self.assertEqual((await self.client.put(url, json=body)).json()['nutrition']['protein_g'], 0)
        body['nutrition'] = None
        self.assertIsNone((await self.client.put(url, json=body)).json()['nutrition'])

    async def test_nutrition_note_round_trip_validation_and_preservation(self):
        body = dict(name='Estimate', nutrition={'protein_g':12}, nutrition_note='Estimated from drained weights.')
        response = await self.client.post('/api/recipes', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        saved = response.json()
        self.assertEqual(saved['nutrition_note'], body['nutrition_note'])
        url = f"/api/recipes/{saved['id']}"
        self.assertEqual((await self.client.get(url)).json()['nutrition_note'], body['nutrition_note'])
        self.assertEqual((await self.client.get('/api/recipes')).json()[0]['nutrition_note'], body['nutrition_note'])
        self.assertEqual((await self.client.put(url, json={'name':'Estimate'})).json()['nutrition_note'], body['nutrition_note'])
        for note in ('x'*1000, ''):
            body['nutrition_note'] = note
            self.assertEqual((await self.client.put(url, json=body)).json()['nutrition_note'], note)
        body['nutrition_note'] = 'x'*1001
        self.assertEqual((await self.client.put(url, json=body)).status_code, 422)

    async def test_optional_values_and_validation(self):
        saved = (await self.client.post('/api/recipes', json={'name':'Plain'})).json()
        self.assertIsNone(saved['nutrition'])
        for field in VALUES.keys() - {'serving_note'}:
            for bad in (-1, 'NaN', 'Infinity'):
                response = await self.client.post('/api/recipes', json={'name':'Invalid', 'nutrition':{field:bad}})
                self.assertEqual(response.status_code, 422, (field, bad, response.text))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recipes').fetchone()[0], 1)

    async def test_schema_and_editor_detail_wiring(self):
        self.assertIn('nutrition_note', recipes.RecipeIn.model_fields)
        page = (Path(__file__).resolve().parents[1]/'app/templates/recipes.html').read_text()
        for text in ('Nutrition per serving', 'Nutrition not entered', 'nutritionFields', 'form.nutrition', 'nutrition:'):
            self.assertIn(text, page)
        self.assertIn('x-text="current.nutrition_note"', page)
        self.assertIn('x-model="form.nutrition_note" maxlength="1000"', page)
        for field in VALUES:
            self.assertIn(field, page)


class NutritionMigration(unittest.TestCase):
    def test_additive_repeatable_migration_preserves_existing_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = sqlite3.connect(root/'larder.db')
            db.executescript("CREATE TABLE recipes(id INTEGER PRIMARY KEY,name TEXT,servings REAL,instructions TEXT,picture TEXT,rating INTEGER,created_by INTEGER,created_at TEXT); INSERT INTO recipes VALUES(9,'Old dinner',7,'Keep method',NULL,4,NULL,'2020-01-01');")
            before = db.execute('SELECT * FROM recipes').fetchone()
            db.commit()
            db.close()
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root/'larder.db', UPLOAD_DIR=root/'uploads'):
                database.init_db()
                database.init_db()
                db = database.connect()
                after = dict(db.execute('SELECT * FROM recipes').fetchone())
                self.assertIsNone(after.pop('nutrition'))
                self.assertEqual(after.pop('nutrition_note'), '')
                self.assertEqual(tuple(after.values()), before)
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
                db.close()


class NutritionEditor(unittest.TestCase):
    def test_editor_load_save_zero_blank_and_clear(self):
        import subprocess
        root = Path(__file__).resolve().parents[1]
        helper = 'function selectIngredient' + (root/'app/static/app.js').read_text().split('function selectIngredient')[1]
        page = (root/'app/templates/recipes.html').read_text().split('<script>')[1].split('</script>')[0]
        script = """
const assert = require('node:assert/strict'), window = {}, calls = [];
const today = () => '2026-10-25', oops = e => {throw e;}, toast = () => {};
async function api(path, options={}) { calls.push({path,...options}); return options.method ? {id:1} : []; }
""" + helper + page + """
(async () => {
 const r = recipesPage(); r.open = async () => {}; r.load = () => {};
 r.edit(null);
 assert.equal(r.form.nutrition.protein_g, '');
 assert.equal(r.form.nutrition_note, '');
 r.form.nutrition_note = 'Estimated from labels';
 r.form.name = 'Dinner'; r.form.ingredients = [];
 r.form.nutrition.protein_g = '0'; r.form.nutrition.calories_kcal = '400';
 r.form.nutrition.serving_note = 'One bowl';
 await r.save();
 const body = calls[0].body;
 assert.equal(body.nutrition_note, 'Estimated from labels');
 assert.equal(body.nutrition.protein_g, 0);
 assert.equal(body.nutrition.calories_kcal, 400);
 assert.equal(body.nutrition.sodium_mg, null);
 assert.equal(body.nutrition.serving_note, 'One bowl');
 r.edit({id:1,name:'Dinner',servings:7,instructions:'Cook',ingredients:[],nutrition:body.nutrition,nutrition_note:body.nutrition_note});
 assert.equal(r.form.nutrition_note, 'Estimated from labels');
 r.form.nutrition_note = '';
 assert.equal(r.form.nutrition.protein_g, 0);
 assert.equal(r.form.nutrition.calories_kcal, 400);
 r.form.nutrition.calories_kcal = ''; r.form.nutrition.protein_g = ''; r.form.nutrition.serving_note = '';
 calls.length = 0; await r.save();
 assert.equal(calls[0].method, 'PUT');
 assert.equal(calls[0].body.nutrition_note, '');
 assert.ok(Object.entries(calls[0].body.nutrition).every(([k,v]) => k === 'serving_note' ? v === '' : v === null));
})().catch(e => {console.error(e); process.exit(1);});
"""
        result = subprocess.run(['node'], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
