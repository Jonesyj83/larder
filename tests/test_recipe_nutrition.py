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

    async def test_consumed_oil_override_preserves_recipe_stock_and_shopping(self):
        from test_hardening import product, unit_ids
        from app import stock
        pid = product(self.db, 'Frying oil', 'ml')
        values = {key: 0 for key in VALUES if key != 'serving_note'}
        values.update(calories_kcal=900, fat_g=100)
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values=values, basis_unit='g', source='Oil label'))
        ingredient = dict(product_id=pid, amount=250, unit_id=unit_ids()['ml'],
                          nutrition_amount=14, nutrition_unit_id=unit_ids()['g'])
        body = dict(name='Fried dinner', servings=1, ingredients=[ingredient])
        response = await self.client.post('/api/recipes', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        saved = response.json()
        self.assertAlmostEqual(saved['nutrition']['fat_g'], 14)
        self.assertAlmostEqual(saved['nutrition']['calories_kcal'], 126)
        self.assertTrue(saved['nutrition_status']['complete'])
        item = saved['ingredients'][0]
        self.assertEqual((item['amount'], item['need'], item['nutrition_amount'], item['nutrition_unit_id']),
                         (250, 250, 14, unit_ids()['g']))
        url = f"/api/recipes/{saved['id']}"
        await self.client.post(url + '/shopping')
        self.assertEqual(self.db.execute('SELECT amount FROM shopping_list WHERE product_id=?', (pid,)).fetchone()[0], 250)
        stock.purchase(self.db, pid, 500, location_id=1)
        await self.client.post(url + '/cook')
        self.assertEqual(stock.in_stock(self.db, pid), 250)
        body['nutrition'] = {'fat_g': 99}
        await self.client.put(url, json=body)
        body.pop('nutrition')
        ingredient['nutrition_amount_unknown'] = True
        updated = (await self.client.put(url, json=body)).json()
        self.assertEqual(updated['nutrition']['fat_g'], 99)
        self.assertEqual(updated['nutrition_status']['mode'], 'manual')

    async def test_unknown_consumed_oil_is_excluded_and_incomplete(self):
        from test_hardening import product
        pid = product(self.db, 'Frying oil', 'ml')
        values = {key: 0 for key in VALUES if key != 'serving_note'}
        values['fat_g'] = 100
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values=values, basis_unit='ml', source='Oil label'))
        body = dict(name='Fried dinner', servings=1, ingredients=[dict(
            product_id=pid, amount=250, nutrition_amount_unknown=True, nutrition_amount=14)])
        saved = (await self.client.post('/api/recipes', json=body)).json()
        self.assertFalse(saved['nutrition_status']['complete'])
        self.assertIsNone(saved['nutrition'])
        self.assertIn('Frying oil: consumed amount is unknown', saved['nutrition_status']['unresolved'])
        self.assertEqual(saved['ingredients'][0]['need'], 250)
        self.assertTrue(saved['ingredients'][0]['nutrition_amount_unknown'])
        body['ingredients'][0] = dict(product_id=pid, amount=250)
        saved = (await self.client.put(f"/api/recipes/{saved['id']}", json=body)).json()
        self.assertEqual(saved['nutrition']['fat_g'], 250)
        self.assertFalse(saved['ingredients'][0]['nutrition_amount_unknown'])
        self.assertIsNone(saved['ingredients'][0]['nutrition_amount'])

    async def test_consumption_override_validation_and_zero(self):
        from test_hardening import product
        pid = product(self.db, 'Oil', 'ml')
        for fields, status in (({'nutrition_amount': -1}, 422),
                               ({'nutrition_amount': 'NaN'}, 422),
                               ({'nutrition_amount': 'Infinity'}, 422),
                               ({'nutrition_unit_id': 999}, 400)):
            response = await self.client.post('/api/recipes', json=dict(name='Invalid',
                ingredients=[dict(product_id=pid, amount=250, **fields)]))
            self.assertEqual(response.status_code, status, response.text)
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={key: 10 for key in VALUES if key != 'serving_note'}, basis_unit='ml', source='Label'))
        saved = (await self.client.post('/api/recipes', json=dict(name='None consumed', ingredients=[
            dict(product_id=pid, amount=250, nutrition_amount=0)]))).json()
        self.assertEqual(saved['nutrition']['fat_g'], 0)

    async def test_off_exact_barcode_mapping_and_provenance(self):
        import io, json
        from test_hardening import product
        pid = product(self.db, 'Milk', 'ml')
        code = '0123456789012'
        self.db.execute('INSERT INTO barcodes(product_id,code) VALUES(?,?)', (pid, code))
        payload = {'status': 1, 'code': code, 'product': {'code': code,
            'product_name': 'Test milk', 'nutrition_data_per': '100ml',
            'product_quantity_unit': 'g', 'nutriments': {'energy_100g': 418.4,
            'proteins_100g': 3, 'sodium_100g': .04, 'fat_100g': 0,
            'fiber_100g': -1, 'sugars_serving': 8, 'carbohydrates_100g': 'NaN'}}}
        with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(payload).encode())) as request:
            response = await self.client.put(f'/api/recipes/nutrition/products/{pid}/off')
        self.assertEqual(response.status_code, 200, response.text)
        profile = response.json()
        self.assertEqual(profile['basis_unit'], 'ml')
        self.assertEqual(profile['basis_amount'], 100)
        self.assertAlmostEqual(profile['values']['calories_kcal'], 100)
        self.assertEqual(profile['values']['sodium_mg'], 40)
        self.assertEqual(profile['values']['fat_g'], 0)
        for key in ('fibre_g', 'sugars_g', 'carbohydrate_g'):
            self.assertIsNone(profile['values'][key])
        self.assertIn(code, profile['source'])
        self.assertIn('Test milk', profile['source'])
        self.assertTrue(profile['updated_at'])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[0].full_url.split('?')[0],
                         'https://world.openfoodfacts.org/api/v2/product/' + code + '.json')
        self.assertEqual((await self.client.get(f'/api/recipes/nutrition/products/{pid}')).json(), profile)

    async def test_off_uses_nutrition_basis_not_package_quantity_unit(self):
        import io, json
        from test_hardening import product
        pid = product(self.db, 'Sauce', 'g')
        code = '87654321'
        self.db.execute('INSERT INTO barcodes(product_id,code) VALUES(?,?)', (pid, code))
        payload = {'status': 1, 'product': {'code': code, 'product_name': 'Sauce',
            'nutrition_data_per': '100g', 'product_quantity_unit': 'ml', 'nutriments': {'proteins_100g': 2}}}
        with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(payload).encode())):
            response = await self.client.put(f'/api/recipes/nutrition/products/{pid}/off')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['basis_unit'], 'g')

    async def test_off_rejects_barcode_ambiguity_without_network(self):
        from test_hardening import product
        pid = product(self.db, 'Rice', 'g')
        with patch('urllib.request.urlopen') as request:
            for codes in ([], ['123', '456'], ['invalid/path']):
                self.db.execute('DELETE FROM barcodes WHERE product_id=?', (pid,))
                self.db.executemany('INSERT INTO barcodes(product_id,code) VALUES(?,?)', [(pid,c) for c in codes])
                response = await self.client.put(f'/api/recipes/nutrition/products/{pid}/off')
                self.assertEqual(response.status_code, 400, response.text)
            request.assert_not_called()

    async def test_off_failures_preserve_profile_and_kcal_takes_precedence(self):
        import io, json
        from test_hardening import product
        pid = product(self.db, 'Rice', 'g')
        self.db.execute("INSERT INTO barcodes(product_id,code) VALUES(?,'12345678')", (pid,))
        url = f'/api/recipes/nutrition/products/{pid}'
        before = (await self.client.put(url, json=dict(values={'protein_g': 7}, basis_unit='g', source='Label'))).json()
        for payload in ({'status':0}, {'status':1,'product':{'code':'999'}}, {'status':1,'product':{'code':'12345678'}}):
            with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(payload).encode())):
                self.assertEqual((await self.client.put(url+'/off')).status_code, 400)
            self.assertEqual((await self.client.get(url)).json(), before)
        with patch('urllib.request.urlopen', side_effect=OSError('offline')):
            self.assertEqual((await self.client.put(url+'/off')).status_code, 503)
        payload = {'status':1, 'product':{'code':'12345678','nutrition_data_per':'100g',
                   'nutriments':{'energy-kcal_100g':12,'energy_100g':418.4,'proteins_100g':True}}}
        with patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(payload).encode())):
            result = (await self.client.put(url+'/off')).json()
        self.assertEqual(result['values']['calories_kcal'], 12)
        self.assertIsNone(result['values']['protein_g'])

    async def test_profile_calculates_in_any_saved_product_unit(self):
        unit_id = self.db.execute("INSERT INTO units(id,name) VALUES(99,'bottle')").lastrowid
        pid = self.db.execute("INSERT INTO products(name,unit_id) VALUES('Sauce',?)", (unit_id,)).lastrowid
        self.db.commit()
        response = await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={'protein_g': 8}, basis_amount=1, basis_unit='bottle', source='Bottle label'))
        self.assertEqual(response.status_code, 200, response.text)
        saved = (await self.client.post('/api/recipes', json=dict(name='Sauce', servings=2,
            ingredients=[dict(product_id=pid, amount=0.25)]))).json()
        self.assertEqual(saved['nutrition']['protein_g'], 1)
        self.assertFalse(saved['nutrition_status']['complete'])

    async def test_unused_nutrition_unit_does_not_change_full_recipe_amount(self):
        from test_hardening import product, unit_ids
        pid = product(self.db, 'Rice', 'g')
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={'protein_g': 10}, basis_amount=100, basis_unit='g', source='Rice label'))
        saved = (await self.client.post('/api/recipes', json=dict(name='Rice', servings=1,
            ingredients=[dict(product_id=pid, amount=200, nutrition_unit_id=unit_ids()['kg'])]))).json()
        self.assertEqual(saved['nutrition']['protein_g'], 20)

    async def test_profile_calculates_and_recalculates_without_overwriting_manual(self):
        from test_hardening import product
        pid = product(self.db, 'Rice', 'g')
        values = {k: 10 for k in VALUES if k != 'serving_note'}
        response = await self.client.put(f'/api/recipes/nutrition/products/{pid}', json={
            'values': values, 'basis_amount': 100, 'basis_unit': 'g', 'source': 'Rice label'})
        self.assertEqual(response.status_code, 200, response.text)
        body = dict(name='Rice', servings=2, ingredients=[dict(product_id=pid, amount=200)])
        saved = (await self.client.post('/api/recipes', json=body)).json()
        self.assertEqual(saved['nutrition']['protein_g'], 10)
        self.assertEqual(saved['nutrition_batch']['protein_g'], 20)
        self.assertTrue(saved['nutrition_status']['complete'])
        body['servings'] = 4
        url = f"/api/recipes/{saved['id']}"
        self.assertEqual((await self.client.put(url, json=body)).json()['nutrition']['protein_g'], 5)
        body['nutrition'] = {'protein_g': 99}
        await self.client.put(url, json=body)
        body.pop('nutrition')
        body['ingredients'][0]['amount'] = 400
        self.assertEqual((await self.client.put(url, json=body)).json()['nutrition']['protein_g'], 99)

    async def test_missing_profile_unit_and_nutrients_are_incomplete(self):
        from test_hardening import product
        pid = product(self.db, 'Milk', 'ml')
        body = dict(name='Milk', ingredients=[dict(product_id=pid, amount=100)])
        saved = (await self.client.post('/api/recipes', json=body)).json()
        self.assertFalse(saved['nutrition_status']['complete'])
        self.assertIn('Milk', saved['nutrition_status']['unresolved'][0])
        self.assertIsNone(saved['nutrition'])
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={'protein_g': 3}, basis_unit='g', source='Milk label'))
        saved = (await self.client.get(f"/api/recipes/{saved['id']}")).json()
        self.assertIsNone(saved['nutrition'])
        self.assertIn('cannot convert', saved['nutrition_status']['unresolved'][0])
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={'protein_g': 3}, basis_unit='ml', source='Milk label'))
        saved = (await self.client.get(f"/api/recipes/{saved['id']}")).json()
        self.assertEqual(saved['nutrition']['protein_g'], 1.5)
        self.assertFalse(saved['nutrition_status']['complete'])
        self.assertNotIn('fat_g', saved['nutrition'])

    async def test_usda_zip_import_search_and_explicit_selection(self):
        import io, zipfile
        from test_hardening import product
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('USDA/food.csv', 'fdc_id,data_type,description\n123,sr_legacy_food,"Rice, raw"\n456,branded_food,Brand\n')
            z.writestr('USDA/food_nutrient.csv', 'id,fdc_id,nutrient_id,amount\n1,123,1003,7\n2,123,1008,360\n3,456,1003,99\n')
        response = await self.client.post('/api/recipes/nutrition/import',
            files={'file': ('USDA.zip', archive.getvalue(), 'application/zip')})
        self.assertEqual(response.status_code, 200, response.text)
        foods = (await self.client.get('/api/recipes/nutrition/foods?q=rice')).json()
        self.assertEqual(len(foods), 1)
        self.assertEqual(foods[0]['fdc_id'], 123)
        pid = product(self.db, 'Rice', 'g')
        response = await self.client.put(f'/api/recipes/nutrition/products/{pid}/usda/123')
        self.assertEqual(response.status_code, 200, response.text)
        profile = (await self.client.get(f'/api/recipes/nutrition/products/{pid}')).json()
        self.assertEqual(profile['values']['protein_g'], 7)
        self.assertIn('USDA SR Legacy', profile['source'])
        self.assertEqual(profile['basis_unit'], 'g')

    async def test_official_import_loads_free_archives_without_upload(self):
        import io, zipfile
        def archive(fid, kind, name, protein):
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, 'w') as z:
                z.writestr('food.csv', chr(10).join(('fdc_id,data_type,description', f'{fid},{kind},{name}')) + chr(10))
                z.writestr('food_nutrient.csv', chr(10).join(('fdc_id,nutrient_id,amount', f'{fid},1003,{protein}')) + chr(10))
            return payload.getvalue()
        responses = [io.BytesIO(archive(700, 'foundation_food', 'Chicken', 20)),
                     io.BytesIO(archive(701, 'sr_legacy_food', 'Rice', 7))]
        with patch('urllib.request.urlopen', side_effect=responses) as request:
            response = await self.client.post('/api/recipes/nutrition/import-official')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'imported': 2})
        self.assertEqual(request.call_count, 2)
        urls = [call.args[0].full_url for call in request.call_args_list]
        self.assertTrue(all(url.startswith('https://fdc.nal.usda.gov/fdc-datasets/') for url in urls))
        self.assertEqual([call.kwargs['timeout'] for call in request.call_args_list], [30, 30])
        self.assertEqual(self.db.execute('SELECT count(*) FROM nutrient_foods').fetchone()[0], 2)

    async def test_import_rejects_bad_archive_without_changing_profiles(self):
        import io, zipfile
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('food.csv', 'fdc_id,data_type,description\n123,foundation_food,Rice\n')
            z.writestr('food_nutrient.csv', 'fdc_id,nutrient_id,amount\n123,1003,NaN\n')
        response = await self.client.post('/api/recipes/nutrition/import',
            files={'file': ('bad.zip', archive.getvalue())})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.execute('SELECT count(*) FROM nutrient_foods').fetchone()[0], 0)

    async def test_import_skips_negative_difference_nutrient(self):
        import io, zipfile
        from test_hardening import product
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('food.csv', 'fdc_id,data_type,description\n654,foundation_food,Oats\n')
            z.writestr('food_nutrient.csv', 'fdc_id,nutrient_id,amount\n654,1003,12\n654,1005,-0.4\n')
        response = await self.client.post('/api/recipes/nutrition/import',
            files={'file': ('foundation.zip', archive.getvalue())})
        self.assertEqual(response.status_code, 200, response.text)
        pid = product(self.db, 'Oats', 'g')
        response = await self.client.put(f'/api/recipes/nutrition/products/{pid}/usda/654')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['values']['protein_g'], 12)
        self.assertIsNone(response.json()['values']['carbohydrate_g'])

    async def test_unit_conversion_duplicate_ingredients_and_optional_values(self):
        from test_hardening import product, unit_ids
        pid = product(self.db, 'Flour', 'g')
        response = await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={'protein_g': 10, 'fat_g': 0}, basis_unit='g', source='Flour label'))
        self.assertEqual(response.status_code, 200)
        saved = (await self.client.post('/api/recipes', json=dict(name='Flour', servings=4,
            ingredients=[dict(product_id=pid, amount=1, unit_id=unit_ids()['kg']),
                         dict(product_id=pid, amount=200, unit_id=unit_ids()['g'])]))).json()
        self.assertEqual(saved['nutrition']['protein_g'], 30)
        self.assertEqual(saved['nutrition']['fat_g'], 0)
        self.assertEqual(saved['nutrition_batch']['protein_g'], 120)
        self.assertFalse(saved['nutrition_status']['complete'])

    async def test_overflow_is_reported_as_unresolved(self):
        from test_hardening import product
        pid = product(self.db, 'Rice', 'g')
        await self.client.put(f'/api/recipes/nutrition/products/{pid}', json=dict(
            values={'protein_g': 100}, basis_amount=1e-300, basis_unit='g', source='Label'))
        response = await self.client.post('/api/recipes', json=dict(name='Rice',
            ingredients=[dict(product_id=pid, amount=1e9)]))
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()['nutrition_status']['complete'])
        self.assertIsNone(response.json()['nutrition'])

    async def test_foundation_energy_uses_reported_atwater_value(self):
        import io, zipfile
        from test_hardening import product
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('food.csv', 'fdc_id,data_type,description\n321,foundation_food,Oats\n')
            z.writestr('food_nutrient.csv', 'fdc_id,nutrient_id,amount\n321,1008,420\n321,2047,390\n321,2048,380\n')
        response = await self.client.post('/api/recipes/nutrition/import',
            files={'file': ('foundation.zip', archive.getvalue())})
        self.assertEqual(response.status_code, 200, response.text)
        pid = product(self.db, 'Oats', 'g')
        response = await self.client.put(f'/api/recipes/nutrition/products/{pid}/usda/321')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['values']['calories_kcal'], 380)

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
        for text in ('Nutrition per serving', 'No usable total yet', 'nutritionFields', 'form.nutrition', 'nutrition:'):
            self.assertIn(text, page)
        for text in ('importBarcodeProfile()', 'profile?.source', 'profile?.updated_at', '/off'):
            self.assertIn(text, page)
        self.assertIn('x-text="current.nutrition_note"', page)
        self.assertIn('x-model="form.nutrition_note" maxlength="1000"', page)
        for control in ('i.nutrition_amount', 'i.nutrition_unit_id', 'i.nutrition_amount_unknown'):
            self.assertIn(control, page)
        self.assertIn('x-for="u in units"', page)
        for field in VALUES:
            self.assertIn(field, page)


class NutritionMigration(unittest.TestCase):
    def test_additive_repeatable_migration_preserves_existing_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = sqlite3.connect(root/'larder.db')
            db.executescript("CREATE TABLE recipes(id INTEGER PRIMARY KEY,name TEXT,servings REAL,instructions TEXT,picture TEXT,rating INTEGER,created_by INTEGER,created_at TEXT); INSERT INTO recipes VALUES(9,'Old dinner',7,'Keep method',NULL,4,NULL,'2020-01-01');")
            db.execute("CREATE TABLE product_nutrition(product_id INTEGER PRIMARY KEY,basis_amount REAL,basis_unit TEXT,source TEXT,nutrients TEXT)")
            db.execute("INSERT INTO product_nutrition VALUES(99,100,'g','Old label','{}')")
            db.execute('CREATE TABLE recipe_ingredients(id INTEGER PRIMARY KEY, recipe_id INTEGER, product_id INTEGER, amount REAL, unit_id INTEGER, note TEXT)')
            db.execute("INSERT INTO recipe_ingredients VALUES(1,9,99,250,NULL,'Keep oil')")
            before = db.execute('SELECT * FROM recipes').fetchone()
            db.commit()
            db.close()
            with patch.multiple(database, DATA_DIR=root, DB_PATH=root/'larder.db', UPLOAD_DIR=root/'uploads'):
                database.init_db()
                database.init_db()
                db = database.connect()
                after = dict(db.execute('SELECT * FROM recipes').fetchone())
                old_profile = dict(db.execute('SELECT * FROM product_nutrition WHERE product_id=99').fetchone())
                ingredient = dict(db.execute('SELECT * FROM recipe_ingredients WHERE id=1').fetchone())
                self.assertEqual(ingredient['amount'], 250)
                self.assertEqual(ingredient['note'], 'Keep oil')
                self.assertIsNone(ingredient['nutrition_amount'])
                self.assertIsNone(ingredient['nutrition_unit_id'])
                self.assertEqual(ingredient['nutrition_amount_unknown'], 0)
                self.assertIsNone(old_profile['updated_at'])
                self.assertEqual(old_profile['source'], 'Old label')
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
 const r = recipesPage();
 r.edit({id:2, name:'Oil', servings:1, ingredients:[{product_id:12, amount:250, unit_id:7,
   nutrition_amount:14, nutrition_unit_id:3, nutrition_amount_unknown:false}]});
 assert.equal(r.form.ingredients[0].nutrition_amount, 14);
 assert.equal(r.form.ingredients[0].nutrition_unit_id, 3);
 assert.deepEqual(ingredientBody(r.form.ingredients[0]), {product_id:12, amount:250, unit_id:7,
   nutrition_amount:14, nutrition_unit_id:3, nutrition_amount_unknown:false});
 r.form.ingredients[0].nutrition_amount = 0;
 assert.equal(ingredientBody(r.form.ingredients[0]).nutrition_amount, 0);
 r.form.ingredients[0].nutrition_amount = '';
 r.form.ingredients[0].nutrition_unit_id = '';
 r.form.ingredients[0].nutrition_amount_unknown = true;
 assert.equal(ingredientBody(r.form.ingredients[0]).nutrition_amount, null);
 assert.equal(ingredientBody(r.form.ingredients[0]).nutrition_unit_id, null);
 assert.equal(ingredientBody(r.form.ingredients[0]).nutrition_amount_unknown, true);
 r.open = async () => {}; r.load = () => {};
 r.profile = {product_id:12, basis_amount:100, basis_unit:'g', source:'Packet label', values:{protein_g:'3', fat_g:''}};
 await r.saveProfile();
 assert.equal(calls[0].path, '/api/recipes/nutrition/products/12');
 assert.equal(calls[0].body.values.protein_g, 3);
 assert.equal(calls[0].body.values.fat_g, null);
 calls.length = 0;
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
 r.edit({id:1,name:'Auto',servings:2,ingredients:[],nutrition:{protein_g:10},nutrition_manual:null,nutrition_status:{mode:'automatic'}});
 assert.equal(r.form.nutrition.protein_g, '');
 r.edit({id:1,name:'Dinner',servings:7,instructions:'Cook',ingredients:[],nutrition:body.nutrition,nutrition_note:body.nutrition_note});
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
