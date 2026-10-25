import asyncio
import json
import sqlite3
import unittest

from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from test_hardening import prepare, USER, product
from app import db as database, pricing
from app.auth import current_user
from app.routes import shopping


class PurchaseConfirmation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def tick():
            while True:
                await asyncio.sleep(.01)
        self.timer = asyncio.create_task(tick())
        self.db = prepare(sqlite3.connect(':memory:', check_same_thread=False))
        self.pid = product(self.db, 'Rice', 'piece')
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('coles',1)")
        pricing.link_product(self.db, self.pid, 'coles', '42', 'Selected Rice', size='500g')
        self.db.execute("UPDATE product_store_links SET is_substitute=1 WHERE product_id=?", (self.pid,))
        self.db.commit()
        app = FastAPI()
        app.include_router(shopping.router)
        app.dependency_overrides[database.get_db] = lambda: self.db
        app.dependency_overrides[current_user] = lambda: USER
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url='http://test')

    async def asyncTearDown(self):
        self.timer.cancel()
        await self.client.aclose()
        self.db.close()

    async def add(self, matched=False):
        body = dict(product_id=self.pid, name='Rice')
        if matched:
            body['store_match'] = dict(store='coles', store_item_id='42', store_name='Selected Rice', size='500g')
        response = await self.client.post('/api/shopping', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def history(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM order_history')]

    async def test_move_does_not_record_history(self):
        item = await self.add()
        response = await self.client.post(f"/api/shopping/{item['id']}/move", json={'store':'coles'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.history(), [])

    async def test_checkbox_does_not_record_history(self):
        item = await self.add()
        response = await self.client.put(f"/api/shopping/{item['id']}", json={'done':True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.history(), [])

    async def test_confirm_uses_selected_snapshot_after_rematch(self):
        for matched in (False, True):
            with self.subTest(direct_add=matched):
                item = await self.add(matched)
                if not matched:
                    item = (await self.client.post(f"/api/shopping/{item['id']}/move", json={'store':'coles'})).json()
                selected_substitute = self.db.execute('SELECT is_substitute FROM product_store_links WHERE product_id=?', (self.pid,)).fetchone()[0]
                pricing.link_product(self.db, self.pid, 'coles', '99', 'Different Rice', size='1kg')
                self.db.commit()
                before = self.history()
                response = await self.client.post(f"/api/shopping/{item['id']}/bought?list_id={item['list_id']}", json={'store':'iga'})
                self.assertEqual(response.status_code, 200, response.text)
                history = self.history()
                self.assertEqual(history[:-1], before)
                self.assertEqual(len(history), len(before)+1)
                saved = history[-1]
                self.assertEqual((saved['product_id'], saved['store'], saved['store_item_id'], saved['store_name'], saved['size'], saved['is_substitute']),
                                 (self.pid, 'coles', '42', 'Selected Rice', '500g', selected_substitute))
                stock = dict(self.db.execute('SELECT * FROM stock WHERE id=?', (response.json()['stock']['stock_id'],)).fetchone())
                self.assertEqual(stock['display_name'], 'Selected Rice 500g')
                self.assertEqual(json.loads(stock['store_snapshot'])['store_item_id'], '42')
                again = await self.client.post(f"/api/shopping/{item['id']}/bought?list_id={item['list_id']}")
                self.assertEqual(again.status_code, 404)
                self.assertEqual(self.history(), history)
                pricing.link_product(self.db, self.pid, 'coles', '42', 'Selected Rice', size='500g')
                self.db.commit()

    async def test_same_title_different_item_ids_keep_separate_snapshots(self):
        first = await self.add(True)
        response = await self.client.post('/api/shopping', json=dict(product_id=self.pid, name='Rice',
            store_match=dict(store='coles', store_item_id='43', store_name='Selected Rice', size='500g')))
        self.assertEqual(response.status_code, 201, response.text)
        second = response.json()
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(self.history(), [])
        for item, code in ((first, '42'), (second, '43')):
            response = await self.client.post(f"/api/shopping/{item['id']}/bought?list_id={item['list_id']}")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.history()[-1]['store_item_id'], code)

    async def test_move_by_fixed_list_id_captures_match(self):
        database.ensure_store_lists(self.db)
        self.db.commit()
        target = self.db.execute("SELECT id FROM shopping_lists WHERE store='coles'").fetchone()[0]
        item = await self.add()
        response = await self.client.post(f"/api/shopping/{item['id']}/move", json={'list_id':target})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['label'], 'Selected Rice 500g')
        self.assertEqual(json.loads(response.json()['store_snapshot'])['store_item_id'], '42')
        self.assertEqual(self.history(), [])

    async def test_legacy_fixed_list_purchase_uses_store_without_current_link(self):
        database.ensure_store_lists(self.db)
        target = self.db.execute("SELECT id FROM shopping_lists WHERE store='coles'").fetchone()[0]
        item_id = self.db.execute("INSERT INTO shopping_list(list_id,product_id,name) VALUES(?,?,'Older selected title')", (target,self.pid)).lastrowid
        self.db.commit()
        response = await self.client.post(f"/api/shopping/{item_id}/bought?list_id={target}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.history()[0]['store'], 'coles')
        self.assertEqual(self.history()[0]['store_name'], 'Older selected title')
        self.assertEqual(self.history()[0]['store_item_id'], '')

    async def test_order_purchase_records_once_without_store(self):
        item = await self.add()
        response = await self.client.post(f"/api/shopping/{item['id']}/bought")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.history()), 1)
        self.assertIsNone(self.history()[0]['store'])
