import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SpecialsFlow(unittest.TestCase):
    def test_specials_modal_query_is_independent_and_load_clears_stale_offers(self):
        template = (ROOT / 'app/templates/specials.html').read_text()
        self.assertIn('x-model="query" @input.debounce.250ms="search()"', template)
        self.assertIn('x-model="productQuery" @input.debounce.200ms="searchProducts()"', template)
        self.assertIn("query:'',productQuery:'',newName:''", template)
        self.assertIn("this.productQuery='';", template)
        self.assertIn("encodeURIComponent(this.productQuery)", template)
        load = template.split('async load(){', 1)[1].split('},async selectStore', 1)[0]
        self.assertLess(load.index('this.offers=[];'), load.index('await api(u)'))

    def test_iga_location_is_shown_only_for_active_iga_source(self):
        template = (ROOT / 'app/templates/specials.html').read_text()
        self.assertIn("active==='iga'", template)
        self.assertIn("sources.iga?.location", template)
        self.assertIn("'IGA catalogue for '+sources.iga.location", template)

    def test_specials_list_and_confirmed_add_preserve_generic_identity(self):
        with tempfile.TemporaryDirectory(prefix='larder-specials-') as data:
            env = dict(os.environ, LARDER_DATA=data, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
            result = subprocess.run([sys.executable, '-c', r'''
import asyncio
from datetime import date, timedelta
from httpx import AsyncClient, ASGITransport
from app.main import app
from app import db

async def run():
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'X-Requested-With':'fetch'}) as c:
        assert (await c.get('/api/specials')).status_code == 401
        await c.post('/api/auth/setup', json={'username':'home','password':'temporary-test-password'})
        conn = db.connect()
        conn.execute("INSERT INTO iga_catalogue_store(id,store_id,location) VALUES(1,'configured-store','Distinctive Test Area')")
        conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(1,'Retailer title','1kg',2,3,datetime('now'))")
        conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(2,'No reduction','1kg',3,3,datetime('now'))")
        conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(3,'Old reduction','1kg',2,3,'2020-01-01 00:00:00')")
        for i in range(4, 70):
            conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(?,?,?,2,3,datetime('now'))", (i, f'Retailer item {i:02d}', '1kg'))
        today=date.today()
        conn.execute("INSERT INTO aldi_special_offers(offer_id,offer_date,category,item_id,name,price,source_url,fetched_at) VALUES(?,?,?,?,?,?,?,datetime('now'))",
            ('active:'+today.isoformat(),today.isoformat(),'Grocery Specials','aldi-sku-731','Upcoming food',1.5,'https://www.aldi.com.au/special-buys'))
        conn.execute("INSERT INTO aldi_special_offers(offer_id,offer_date,category,item_id,name,price,source_url,fetched_at) VALUES(?,?,?,?,?,?,?,datetime('now'))",
            ('expired:'+ (today-timedelta(days=1)).isoformat(),(today-timedelta(days=1)).isoformat(),'Grocery Specials','expired','Expired food',1.5,'https://www.aldi.com.au/special-buys'))
        unit=conn.execute("SELECT id FROM units WHERE name='piece' COLLATE NOCASE LIMIT 1").fetchone()[0]
        existing_product=conn.execute("INSERT INTO products(name,unit_id) VALUES('Existing generic oats',?)",(unit,)).lastrowid
        conn.execute("INSERT INTO woolworths_catalogue(stockcode,name,size,price,was_price,updated_at) VALUES(88,'Retailer oats','1kg',4,5,datetime('now'))")
        conn.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size) VALUES(?, 'woolworths','88','Retailer oats','1kg')",(existing_product,))
        conn.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size) VALUES(?, 'aldi','aldi-sku-731','Farmdale oats','1kg')",(existing_product,))
        order_list=conn.execute("SELECT id FROM shopping_lists WHERE kind='order'").fetchone()[0]
        existing_order_item=conn.execute("INSERT INTO shopping_list(product_id,amount,list_id) VALUES(?,1,?)",(existing_product,order_list)).lastrowid
        conn.commit(); conn.close()
        listing = await c.get('/api/specials')
        assert listing.status_code == 200, listing.text
        assert listing.json()['sources']['iga']['location'] == 'Distinctive Test Area'
        iga_page = await c.get('/api/specials?store=iga')
        assert iga_page.json()['sources']['iga']['location'] == 'Distinctive Test Area'
        conn = db.connect()
        conn.execute('DELETE FROM iga_catalogue_store')
        conn.commit(); conn.close()
        assert (await c.get('/api/specials')).json()['sources']['iga']['location'] is None
        assert (await c.get('/api/specials?store=iga')).json()['sources']['iga']['location'] is None
        # A store request is bounded and searched in SQL; legacy listing stays usable.
        paged = await c.get('/api/specials?store=coles&page=1&page_size=1&q=Retailer title')
        assert paged.status_code == 200, paged.text
        page_data = paged.json()
        assert [x['offer_id'] for x in page_data['offers']] == ['1']
        assert page_data['pagination'] == {'page':1,'page_size':1,'total':1,'pages':1,'has_previous':False,'has_next':False}
        assert page_data['sources']['coles']['refreshed_at']
        aldi_page = await c.get('/api/specials?store=aldi')
        aldi_offer = next(x for x in aldi_page.json()['offers'] if x['item_id']=='aldi-sku-731')
        assert aldi_offer['offer_id']=='active:'+date.today().isoformat()
        assert aldi_offer['product_id'] == existing_product
        bounded = await c.get('/api/specials?store=coles&page=1&page_size=1000')
        assert len(bounded.json()['offers']) == 60
        assert bounded.json()['pagination']['page_size'] == 60
        second = await c.get('/api/specials?store=coles&page=2&page_size=60')
        assert second.json()['pagination']['has_previous'] and not second.json()['pagination']['has_next']
        assert len(second.json()['offers']) == 7
        other_store = await c.get('/api/specials?store=woolworths&page_size=5')
        assert [x['offer_id'] for x in other_store.json()['offers']] == ['88']
        offer = next(x for x in listing.json()['offers'] if x['store']=='coles' and x['offer_id']=='1')
        oats = next(x for x in listing.json()['offers'] if x['store']=='woolworths')
        assert oats['product_id'] == existing_product
        assert {x['offer_id'] for x in listing.json()['offers'] if x['store']=='coles'} == {'1'} | {str(i) for i in range(4,70)}
        assert any(x['offer_id']=='active:'+date.today().isoformat() for x in listing.json()['offers'])
        assert not any(x['name']=='Expired food' for x in listing.json()['offers'])
        added = await c.post('/api/specials/add', json={'store':'coles','offer_id':offer['offer_id'],
            'product_name':'Generic flour','create_product':True})
        assert added.status_code == 200, added.text
        assert added.json()['outcome'] == 'added'
        reused=await c.post('/api/specials/add',json={'store':'woolworths','offer_id':'88'})
        assert reused.status_code==200 and reused.json()['product_id']==existing_product
        conn = db.connect()
        existing = conn.execute('SELECT store_snapshot FROM shopping_list WHERE id=?',(existing_order_item,)).fetchone()
        assert existing['store_snapshot'] and '"store": "woolworths"' in existing['store_snapshot'] and '"price": 4.0' in existing['store_snapshot']
        source = conn.execute('SELECT kind,source_ref,label,amount FROM shopping_sources WHERE item_id=?',(existing_order_item,)).fetchone()
        assert tuple(source) == ('special','88','woolworths',1)
        aldi_added = await c.post('/api/specials/add', json={'store':'aldi','offer_id':'active:'+date.today().isoformat()})
        assert aldi_added.status_code == 200 and aldi_added.json()['product_id'] == existing_product
        assert tuple(conn.execute("SELECT store_item_id FROM product_store_links WHERE product_id=? AND store='aldi'",(existing_product,)).fetchone()) == ('aldi-sku-731',)
        assert conn.execute('SELECT count(*) FROM shopping_list WHERE product_id=?',(existing_product,)).fetchone()[0] == 1
        p = conn.execute('SELECT name FROM products WHERE id=?',(added.json()['product_id'],)).fetchone()
        item = conn.execute('SELECT product_id,list_id,display_name FROM shopping_list WHERE product_id=?',(added.json()['product_id'],)).fetchone()
        link = conn.execute('SELECT store,store_item_id FROM product_store_links WHERE product_id=?',(added.json()['product_id'],)).fetchone()
        count = conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0]
        assert p['name']=='Generic flour' and item['product_id']==added.json()['product_id'] and item['display_name'] is None
        assert link['store']=='coles' and link['store_item_id']=='1' and count==2
        repeated = await c.post('/api/specials/add', json={'store':'coles','offer_id':offer['offer_id'],
            'product_id':added.json()['product_id']})
        assert repeated.status_code==200 and repeated.json()['outcome']=='already_on_order'
        assert conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0]==2
        from scripts.aldi_specials import refresh
        class BrokenSession:
            def get(self, *args, **kwargs): raise RuntimeError('offline')
        before = conn.execute('SELECT count(*) FROM aldi_special_offers').fetchone()[0]
        try: refresh(conn, session=BrokenSession(), today=today)
        except RuntimeError: pass
        else: raise AssertionError('failed fetch must be reported')
        assert conn.execute('SELECT count(*) FROM aldi_special_offers').fetchone()[0]==before
        conn.close()
asyncio.run(run())
'''], cwd=ROOT, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_aldi_page_parser_keeps_only_bounded_food_categories_and_real_cards(self):
        from datetime import date
        from scripts.aldi_specials import dated_pages, parse_offer_cards
        index = '''<a href="/special-buys/2026-10-28?theme=Grocery+Specials">Food</a>
        <a href="/special-buys/2026-10-28?theme=Limited+Time+Only+Meat">Meat</a>
        <a href="/special-buys/2026-10-28?theme=Kids+Toys+and+Books">Toys</a>
        <a href="/special-buys/2026-11-30?theme=Grocery+Specials">Too far</a>'''
        pages = dated_pages(index, date(2026, 10, 25))
        self.assertEqual([p[1] for p in pages], ['Grocery Specials', 'Limited Time Only Meat'])
        html = '''<div id="product-tile-123" class="product-teaser-item"><div class="product-tile" title="Bleach Tablets Lemon 40 Pack"></div>
        On Sale Wed 28 Oct WHITE KING Bleach Tablets Lemon 40 Pack 40 each ($0.10 per 1 each) $3.99</div>
        '''
        offers = parse_offer_cards(html, date(2026,10,28), 'Grocery Specials', 'https://www.aldi.com.au/special-buys/2026-10-28?theme=Grocery+Specials')
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]['item_id'], '123')
        self.assertEqual(offers[0]['name'], 'Bleach Tablets Lemon 40 Pack')
        self.assertEqual(offers[0]['brand'], 'WHITE KING')
        self.assertEqual(offers[0]['price'], 3.99)
        self.assertEqual(offers[0]['offer_date'], '2026-10-28')
