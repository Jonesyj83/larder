"""Ticking off an Order list item records what it cost, in the item's own unit."""
import asyncio
import sqlite3
import unittest

from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport

from test_hardening import USER, prepare, product, unit_ids
from app.auth import current_user
from app.db import get_db
from app.routes import shopping, stock, pricing

MINCE_BASIS = '{"per_kg": 13.0, "quantity_kg": 0.5, "rate_price": false, "estimated": false}'


class BoughtPrice(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def tick():
            while True:
                await asyncio.sleep(.01)
        self.timer = asyncio.create_task(tick())
        self.db = prepare(sqlite3.connect(':memory:', check_same_thread=False))
        self.db.execute("INSERT INTO store_settings(store,enabled) VALUES('woolworths',1)")
        # As the weekly crawl stores them: no WasPrice unless it is a real saving.
        self.db.executemany("""INSERT INTO woolworths_catalogue(stockcode,name,brand,size,price,was_price,unit_price,
            unit_measure,price_basis,updated_at) VALUES(?,?,?,?,?,?,?,?,?,datetime('now','-3 days'))""", [
            (888137, 'Woolworths Full Cream Milk 2L', 'Woolworths', '2L', 3.1, None, 1.55, '1L', '{}'),
            (207588, 'Woolworths Beef Mince 3 Star 500g', 'Woolworths', '500g', 6.5, None, 13.0, '1KG', MINCE_BASIS),
            (743291, 'Woolworths Free Range Eggs 12 Pack', 'Woolworths', '12 Pack', 6.6, None, 0.55, '1EA', '{}'),
        ])
        self.db.commit()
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

    async def link(self, pid, stockcode, name, **prices):
        response = await self.client.post(f'/api/pricing/products/{pid}/link', json=dict(
            store='woolworths', store_item_id=str(stockcode), store_name=name, **prices))
        self.assertEqual(response.status_code, 200, response.text)

    async def order(self, pid, amount=1, unit=None):
        item = shopping.add(shopping.ItemIn(product_id=pid, amount=amount,
                                            unit_id=unit_ids()[unit] if unit else None), self.db, USER)
        return item['id']

    async def bought(self, item_id, list_id=None, **body):
        params = {'list_id': list_id} if list_id else {}
        response = await self.client.post(f'/api/shopping/{item_id}/bought', json=body, params=params)
        self.assertEqual(response.status_code, 200, response.text)

    def recorded(self):
        entry = self.db.execute('SELECT price,store_snapshot FROM stock').fetchone()
        logged = self.db.execute("SELECT price FROM stock_log WHERE kind='purchase'").fetchone()
        return entry['price'], logged['price'], entry['store_snapshot']

    async def test_a_linked_item_records_the_stores_price_on_stock_and_the_log(self):
        pid = product(self.db, 'milk', 'piece')
        await self.link(pid, 888137, 'Woolworths Full Cream Milk 2L', price=3.1, unit_price=1.55, unit_measure='1L')
        item_id = await self.order(pid, 2)
        moved = (await self.client.post(f'/api/shopping/{item_id}/move', json={'store': 'woolworths'})).json()
        await self.bought(item_id, moved['list_id'])
        price, logged, snapshot = self.recorded()
        self.assertEqual((price, logged), (6.2, 6.2))
        self.assertIn('"store": "woolworths"', snapshot)

    async def test_bought_from_the_order_list_with_a_store_records_it_too(self):
        pid = product(self.db, 'eggs', 'pack')
        await self.link(pid, 743291, 'Woolworths Free Range Eggs 12 Pack', price=6.6)
        await self.bought(await self.order(pid), store='woolworths')
        price, logged, snapshot = self.recorded()
        self.assertEqual((price, logged), (6.6, 6.6))
        self.assertIn('"store_item_id": "743291"', snapshot)

    async def test_an_unlinked_item_records_no_price(self):
        pid = product(self.db, 'milk', 'piece')
        await self.bought(await self.order(pid))
        self.assertEqual(self.recorded(), (None, None, None))

    async def test_an_item_with_a_store_but_no_price_records_no_price(self):
        pid = product(self.db, 'milk', 'piece')
        await self.link(pid, 'not-crawled', 'Woolworths Lactose Free Milk 2L')
        await self.bought(await self.order(pid), store='woolworths')
        self.assertEqual(self.recorded()[:2], (None, None))

    async def test_a_price_given_when_ticking_it_off_wins(self):
        pid = product(self.db, 'milk', 'piece')
        await self.link(pid, 888137, 'Woolworths Full Cream Milk 2L', price=3.1)
        await self.bought(await self.order(pid), store='woolworths', price=2.75)
        self.assertEqual(self.recorded()[:2], (2.75, 2.75))

    async def test_a_weighed_amount_is_priced_by_the_kilo(self):
        pid = product(self.db, 'beef mince', 'g')
        await self.link(pid, 207588, 'Woolworths Beef Mince 3 Star 500g', price=6.5, unit_price=13.0,
                        unit_measure='1KG', price_basis=dict(per_kg=13.0, quantity_kg=0.5, rate_price=False, estimated=False))
        await self.bought(await self.order(pid, 750, 'g'), store='woolworths')
        self.assertEqual(self.recorded()[:2], (9.75, 9.75))

    async def test_a_weighed_amount_without_a_kilo_rate_records_no_price(self):
        pid = product(self.db, 'milk', 'ml')
        await self.link(pid, 888137, 'Woolworths Full Cream Milk 2L', price=3.1, unit_price=1.55, unit_measure='1L')
        await self.bought(await self.order(pid, 500, 'ml'), store='woolworths')
        self.assertEqual(self.recorded()[:2], (None, None))

    async def test_a_product_the_store_no_longer_lists_records_no_price(self):
        pid = product(self.db, 'milk', 'piece')
        await self.link(pid, 888137, 'Woolworths Full Cream Milk 2L', price=3.1)
        self.db.execute("UPDATE woolworths_catalogue SET updated_at=datetime('now','-20 days')")
        self.db.commit()
        await self.bought(await self.order(pid), store='woolworths')
        self.assertEqual(self.recorded()[:2], (None, None))

    async def test_the_picked_product_is_priced_even_after_the_link_moves_on(self):
        pid = product(self.db, 'milk', 'piece')
        await self.link(pid, 888137, 'Woolworths Full Cream Milk 2L', price=3.1)
        item_id = await self.order(pid)
        moved = (await self.client.post(f'/api/shopping/{item_id}/move', json={'store': 'woolworths'})).json()
        await self.link(pid, 743291, 'Woolworths Free Range Eggs 12 Pack', price=6.6)
        await self.bought(item_id, moved['list_id'])
        self.assertEqual(self.recorded()[:2], (3.1, 3.1))


class MakeProductUnits(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = prepare(sqlite3.connect(':memory:', check_same_thread=False))
        self.db.execute("INSERT INTO shopping_lists(id,name,kind) VALUES(2,'Groceries','plain')")
        self.db.commit()
        app = FastAPI()
        app.include_router(shopping.router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[current_user] = lambda: USER
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.db.close()

    async def make(self, name, amount, unit):
        item = (await self.client.post('/api/shopping', params={'list_id': 2}, json={
            'name': name, 'amount': amount, 'unit_id': unit_ids()[unit] if unit else None})).json()
        return item['id'], await self.client.post(f"/api/shopping/{item['id']}/make-product", json={}, params={'list_id': 2})

    def stocked(self):
        return [tuple(r) for r in self.db.execute("""SELECT p.name,s.amount,u.name FROM stock s
            JOIN products p ON p.id=s.product_id JOIN units u ON u.id=p.unit_id""")]

    async def test_a_new_product_takes_the_items_unit(self):
        _, response = await self.make('Flour', 2, 'kg')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.stocked(), [('Flour', 2, 'kg')])

    async def test_a_new_product_without_a_unit_is_counted(self):
        _, response = await self.make('Bin bags', 3, None)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.stocked(), [('Bin bags', 3, 'piece')])

    async def test_an_existing_product_converts_the_items_unit(self):
        product(self.db, 'Flour', 'g')
        _, response = await self.make('Flour', 2, 'kg')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.stocked(), [('Flour', 2000, 'g')])

    async def test_a_unit_that_cannot_convert_is_refused_and_nothing_changes(self):
        product(self.db, 'Flour', 'piece')
        item_id, response = await self.make('Flour', 2, 'kg')
        self.assertEqual(response.status_code, 400)
        self.assertIn("Don't know how to convert kg", response.json()['detail'])
        self.assertEqual(self.stocked(), [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM stock_log').fetchone()[0], 0)
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM shopping_list WHERE id=?', (item_id,)).fetchone())


if __name__ == '__main__':
    unittest.main()
