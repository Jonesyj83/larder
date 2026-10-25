import sqlite3
import asyncio
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport

from test_hardening import USER, prepare, product
from app.auth import current_user
from app.db import get_db
from app.routes import shopping, stock, pricing


class RetailerStockIdentity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def tick():
            while True:
                await asyncio.sleep(.01)
        self.timer = asyncio.create_task(tick())
        self.db = prepare(sqlite3.connect(':memory:', check_same_thread=False))
        app = FastAPI()
        app.include_router(shopping.router)
        app.include_router(stock.router)
        app.include_router(pricing.router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[current_user] = lambda: USER
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        self.timer.cancel()
        await self.client.aclose()
        self.db.close()

    async def test_bought_keeps_selected_title_and_canonical_product(self):
        pid = product(self.db, 'sausages', 'piece')
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        self.db.commit()
        title = 'Woolworths 6 Pack Beef Sausages'
        display_title = 'Woolworths 6 Pack Beef Sausages 505g'
        item = shopping.add(shopping.ItemIn(product_id=pid), self.db, USER)
        linked = await self.client.post(f'/api/pricing/products/{pid}/link', json={
            'store':'woolworths', 'store_item_id':'42', 'store_name':title, 'size':'505g'})
        self.assertEqual(linked.status_code, 200, linked.text)
        response = await self.client.post(f"/api/shopping/{item['id']}/move", json={'store':'woolworths'})
        self.assertEqual(response.status_code, 200, response.text)
        moved = response.json()
        changed = await self.client.post(f'/api/pricing/products/{pid}/link', json={
            'store':'woolworths', 'store_item_id':'99', 'store_name':'Different sausages 1kg', 'size':'1kg'})
        self.assertEqual(changed.status_code, 200, changed.text)
        response = await self.client.post(f"/api/shopping/{item['id']}/bought?list_id={moved['list_id']}", json={})
        self.assertEqual(response.status_code, 200, response.text)
        overview = (await self.client.get('/api/stock')).json()
        self.assertEqual(overview[0]['name'], display_title)
        self.assertEqual(overview[0]['product_id'], pid)
        entry = dict(self.db.execute('SELECT * FROM stock').fetchone())
        self.assertEqual(entry['display_name'], display_title)
        self.assertEqual(entry['product_id'], pid)
        self.assertEqual(self.db.execute('SELECT name FROM products WHERE id=?', (pid,)).fetchone()[0], 'sausages')
        self.assertEqual((await self.client.post(f"/api/shopping/{item['id']}/bought?list_id={moved['list_id']}", json={})).status_code, 404)

    async def test_generic_order_requires_match_before_retailer_title(self):
        pid = product(self.db, 'Household rice', 'g')
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('coles',1)")
        self.db.commit()
        with patch.object(shopping, '_match_in_background'):
            item = (await self.client.post('/api/shopping', json={'product_id':pid, 'name':'Household rice'})).json()
        self.assertEqual(item['label'], 'Household rice')
        response = await self.client.post(f"/api/shopping/{item['id']}/move", json={'store':'coles'})
        self.assertEqual(response.status_code, 400)
        linked = await self.client.post(f'/api/pricing/products/{pid}/link', json={
            'store':'coles', 'store_item_id':'42', 'store_name':'Coles Long Grain Rice', 'size':'1kg'})
        self.assertEqual(linked.status_code, 200, linked.text)
        order = (await self.client.get('/api/shopping')).json()
        self.assertEqual(next(i for i in order if i['id'] == item['id'])['label'], 'Household rice')
        moved = (await self.client.post(f"/api/shopping/{item['id']}/move", json={'store':'coles'})).json()
        self.assertEqual(moved['label'], 'Coles Long Grain Rice 1kg')
        response = await self.client.post(f"/api/shopping/{item['id']}/bought?list_id={moved['list_id']}", json={})
        self.assertEqual(response.status_code, 200, response.text)
        stock = (await self.client.get('/api/stock')).json()[0]
        self.assertEqual(stock['name'], moved['label'])
        self.assertEqual(stock['product_id'], pid)

    async def test_ordinary_stock_keeps_product_name(self):
        from app import stock as st
        pid = product(self.db, 'Rice', 'g')
        st.purchase(self.db, pid, 500)
        self.assertEqual((await self.client.get('/api/stock')).json()[0]['name'], 'Rice')

    async def test_existing_moved_item_keeps_its_list_title_when_bought(self):
        pid = product(self.db, 'sausages', 'piece')
        target = shopping.create_list(shopping.ListIn(name='Woolies'), self.db, USER)['id']
        title = 'Woolworths 6 Pack Beef Sausages 505g'
        cur = self.db.execute('INSERT INTO shopping_list(list_id,product_id,name) VALUES(?,?,?)', (target,pid,title))
        self.db.commit()
        response = await self.client.post(f'/api/shopping/{cur.lastrowid}/bought?list_id={target}', json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get('/api/stock')).json()[0]['name'], title)
