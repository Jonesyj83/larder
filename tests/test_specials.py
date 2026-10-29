import os
import subprocess
import sys
import tempfile
import unittest
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SpecialsFlow(unittest.TestCase):
    def test_productless_special_add_upgrades_order_row_and_queues_matching(self):
        with tempfile.TemporaryDirectory(prefix='larder-specials-upgrade-') as data:
            env = dict(os.environ, LARDER_DATA=data, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
            result = subprocess.run([sys.executable, '-c', r'''
from datetime import date
from fastapi import BackgroundTasks
from app.main import app
from app import db
from app.routes.specials import AddSpecial, add_special
from app.routes.shopping import _match_in_background

conn=db.connect()
conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,unit_price,unit_measure,updated_at) VALUES(3580166,'Frozen Raw Prawns Tail Off','500g',12,16,2.4,'100g',datetime('now'))")
conn.execute("UPDATE store_settings SET enabled=1 WHERE store IN ('coles','woolworths')")
order=conn.execute("SELECT id FROM shopping_lists WHERE kind='order'").fetchone()['id']
item=conn.execute("INSERT INTO shopping_list(name,amount,list_id,display_name,store_snapshot) VALUES('Frozen Raw Prawns Tail Off',1,?,'Frozen Raw Prawns Tail Off 500g','{}')",(order,)).lastrowid
conn.execute("INSERT INTO shopping_sources(item_id,kind,source_ref,label,amount) VALUES(?,'special','3580166','coles',1)",(item,))
conn.commit()
tasks=BackgroundTasks()
result=add_special(AddSpecial(store='coles',offer_id='3580166'), db=conn, user={'id':None}, background_tasks=tasks)
assert result['product_id'] is not None, result
assert result['item_id']==item, result
assert len(tasks.tasks)==1 and tasks.tasks[0].func is _match_in_background, tasks.tasks
row=conn.execute('SELECT product_id,display_name FROM shopping_list WHERE id=?',(item,)).fetchone()
assert row['product_id']==result['product_id'] and row['display_name']=='Frozen Raw Prawns Tail Off 500g', dict(row)
link=conn.execute("SELECT * FROM product_store_links WHERE product_id=? AND store='coles'",(result['product_id'],)).fetchone()
assert link and link['store_item_id']=='3580166' and link['store_name']=='Frozen Raw Prawns Tail Off' and link['size']=='500g', dict(link) if link else None
price=conn.execute('SELECT price,was_price,unit_price,unit_measure,on_special FROM store_price_checks WHERE link_id=?',(link['id'],)).fetchone()
assert tuple(price)==(12.0,16.0,2.4,'100g',1), tuple(price)
'''], cwd=ROOT, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_woolworths_category_labels_match_the_live_source_tree(self):
        from app.pricing.stores import WOOLWORTHS_CATALOGUE_CATEGORIES
        from app.routes.specials import WOOLWORTHS_CATEGORY_LABELS

        expected = {
            '1-E5BEE36E': 'Fruit & Veg', '1_D5A2236': 'Poultry, Meat & Seafood',
            '1_3151F6F': 'Deli', '1_6E4F4E4': 'Dairy, Eggs & Fridge',
            '1_DEB537E': 'Bakery', '1_ACA2FC2': 'Freezer',
            '1_717445A': 'Snacks & Confectionery', '1_39FD49C': 'Pantry',
            '1_F229FBE': 'International Foods', '1_5AF3A0A': 'Drinks',
            '1_8E4DA6F': 'Beer, Wine & Spirits', '1_8D61DD6': 'Beauty',
            '1_894D0A8': 'Personal Care', '1_9851658': 'Health & Wellness',
            '1_2432B58': 'Cleaning & Maintenance', '1_717A94B': 'Baby',
            '1_61D6FEB': 'Pet', '1_DEA3ED5': 'Home & Lifestyle',
        }
        self.assertEqual(set(WOOLWORTHS_CATALOGUE_CATEGORIES), set(expected))
        self.assertEqual(WOOLWORTHS_CATEGORY_LABELS, expected)

    def test_native_category_labels_are_readable_and_not_identifiers(self):
        from app.routes.specials import _native_category_label

        expected = [
            ('health-beauty', 'coles', 'Health & beauty'),
            ('chips-chocolates-snacks', 'coles', 'Chips, chocolate & snacks'),
            ('Dairy_Eggs_and_Fridge', 'iga', 'Dairy, eggs & fridge'),
            ('Fruit_and_Vegetable', 'iga', 'Fruit & vegetables'),
            ('1_8E4DA6F', 'woolworths', 'Beer, Wine & Spirits'),
            ('1_NEWID', 'woolworths', 'Other'),
        ]
        for value, store, label in expected:
            with self.subTest(store=store, value=value):
                self.assertEqual(_native_category_label(value, store), label)

    def test_retailer_category_and_alcohol_filters_use_catalogue_metadata(self):
        with tempfile.TemporaryDirectory(prefix='larder-specials-taxonomy-') as data:
            env = dict(os.environ, LARDER_DATA=data, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
            result = subprocess.run([sys.executable, '-c', r'''
import asyncio
from httpx import AsyncClient, ASGITransport
from app.main import app
from app import db
async def run():
 async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test',headers={'X-Requested-With':'fetch'}) as c:
  await c.post('/api/auth/setup',json={'username':'home','password':'temporary-test-password'})
  x=db.connect()
  rows=[('coles_catalogue','coles_id',1,'Coles wine','{}','liquorland'),
        ('coles_catalogue','coles_id',2,'Coles oats','{"primary":[["Pantry","Breakfast"]]}','pantry'),
        ('coles_catalogue','coles_id',6,'Coles oats family pack','{"primary":[["Pantry","Breakfast"]]}','pantry'),
        ('coles_catalogue','coles_id',5,'Wine gums','{}',''),
        ('iga_catalogue','item_id','i1','IGA wine','{}','Liquor_Food'),
        ('iga_catalogue','item_id','i2','IGA oats','{"primary":[["Grocery","Pantry","Breakfast"]]}','pantry'),
        ('iga_catalogue','item_id','i6','IGA oats family pack','{"primary":[["Grocery","Pantry","Breakfast"]]}','pantry'),
        ('iga_catalogue','item_id','i5','Wine gums','{}',''),
        ('woolworths_catalogue','stockcode',3,'Woolworths vodka','{}','1_8E4DA6F'),
        ('woolworths_catalogue','stockcode',4,'Woolworths oats','{"primary":[["Pantry","Breakfast"]]}','1_39FD49C'),
        ('woolworths_catalogue','stockcode',6,'Woolworths oats family pack','{"primary":[["Pantry","Breakfast"]]}','1_39FD49C'),
        ('woolworths_catalogue','stockcode',5,'Wine gums','{}','')]
  for table,key,i,name,classification,native_category in rows:
   x.execute(f"INSERT INTO {table}({key},name,price,was_price,category,classification,updated_at) VALUES(?,?,2,4,?,?,datetime('now'))",(i,name,native_category,classification))
  x.commit();x.close()
  for store in ('coles','iga','woolworths'):
   d=(await c.get('/api/specials',params={'store':store})).json()
   assert len(d['offers'])==3 and any(o['name']=='Wine gums' for o in d['offers']),d
   all_deals=(await c.get('/api/specials',params={'store':store,'deals':'all'})).json()
   assert len(all_deals['offers'])==4,all_deals
   alc=(await c.get('/api/specials',params={'store':store,'deals':'alcohol'})).json()
   assert len(alc['offers'])==1,alc
   native_label={'coles':'Liquorland','iga':'Liquor','woolworths':'Beer, Wine & Spirits'}[store]
   assert native_label not in [item['label'] for item in d['categories']] and alc['categories']==[{'value': {'coles':'liquorland','iga':'Liquor_Food','woolworths':'1_8E4DA6F'}[store], 'label':native_label}],(d['categories'],alc['categories'])
   assert any(o['category'] for o in all_deals['offers'])
   assert alc['offers'][0]['is_alcohol'] is True
   assert all_deals['categories']
   assert len(all_deals['categories'])==2 and all(isinstance(item,dict) and set(item)=={'value','label'} for item in all_deals['categories']),all_deals['categories']
   category_labels=[item['label'] for item in all_deals['categories']]
   assert category_labels==sorted(category_labels,key=str.casefold),all_deals['categories']
   pantry_value={'coles':'pantry','iga':'pantry','woolworths':'1_39FD49C'}[store]
   alcohol_value={'coles':'liquorland','iga':'Liquor_Food','woolworths':'1_8E4DA6F'}[store]
   assert {item['value'] for item in d['categories']}=={pantry_value},d['categories']
   assert {item['value'] for item in alc['categories']}=={alcohol_value},alc['categories']
   if store=='woolworths':
    assert {'value':'1_8E4DA6F','label':'Beer, Wine & Spirits'} in all_deals['categories'] and all(not c['value'].startswith('1') or c['label'] for c in all_deals['categories']),all_deals['categories']
   choice={'coles':'liquorland','iga':'Liquor_Food','woolworths':'1_8E4DA6F'}[store]
   category=(await c.get('/api/specials',params={'store':store,'deals':'all','category':choice})).json()
   assert len(category['offers'])==1 and category['offers'][0]['is_alcohol'],category
   assert category['offers'][0]['category']==native_label
   composed=(await c.get('/api/specials',params={'store':store,'deals':'all','category':choice,'q':'wine','page_size':1})).json()
   expected=1 if store!='woolworths' else 0
   assert composed['pagination']['total']==expected,composed
   assert len(composed['offers'])==expected
   searched=(await c.get('/api/specials',params={'store':store,'deals':'all','q':'oats'})).json()
   assert searched['categories']==[{'value':{'coles':'pantry','iga':'pantry','woolworths':'1_39FD49C'}[store],'label':'Pantry'}],searched['categories']
   first=(await c.get('/api/specials',params={'store':store,'category':{'coles':'pantry','iga':'pantry','woolworths':'1_39FD49C'}[store],'q':'oats','page_size':1})).json()
   second=(await c.get('/api/specials',params={'store':store,'category':{'coles':'pantry','iga':'pantry','woolworths':'1_39FD49C'}[store],'q':'oats','page_size':1,'page':2})).json()
   assert first['pagination']['total']==2 and first['pagination']['has_next'],first
   assert second['pagination']['has_previous'] and len(second['offers'])==1,second
asyncio.run(run())
'''], cwd=ROOT, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_specials_direct_add_has_no_product_chooser(self):
        template = (ROOT / 'app/templates/specials.html').read_text()
        for label in ('Everyday deals', 'Alcohol', 'All deals', 'All categories'):
            self.assertIn(label, template)
        self.assertIn("'&category='+encodeURIComponent(this.category)+'&deals='+this.dealMode", template)
        self.assertIn(':value="item.value" x-text="item.label"', template)
        self.assertIn('x-model="query" @input.debounce.250ms="search()"', template)
        self.assertNotIn('specials-review', template)
        self.assertNotIn('productQuery', template)
        self.assertNotIn('/products\'', template)
        self.assertIn("@click=\"startAdd(offer)\"", template)
        self.assertIn(':disabled="offer.adding"', template)
        self.assertIn('x-text="offer.addError"', template)
        # once per page, not on every card
        self.assertEqual(template.count('Catalogue refreshed'), 1)
        self.assertLess(template.index('class="specials-page"'), template.index('class="page-head"'))
        prices = template.split('class="special-prices"')[1].split('</p>')[0]
        self.assertLess(prices.index('class="saving"'), prices.index('<strong'))
        self.assertIn("'/api/specials/add'", template)
        self.assertIn('SPECIAL_ADD_TIMEOUT_MS=15000', template)
        self.assertIn('Request timed out. Check Order before retrying.', template)
        load = template.split('async load(){', 1)[1].split('},async selectStore', 1)[0]
        self.assertLess(load.index('this.offers=[];'), load.index('await api(u)'))

    def test_specials_add_recovers_from_api_error_and_never_settling_request(self):
        template = (ROOT / 'app/templates/specials.html').read_text()
        script = re.search(r'<script>(.*?)</script>', template, re.S).group(1)
        script = script.replace('SPECIAL_ADD_TIMEOUT_MS=15000', 'SPECIAL_ADD_TIMEOUT_MS=10')
        harness = script + r'''
global.toast=()=>{};
const page=specialsPage(), offer={store:'coles',offer_id:'42'}, other={store:'coles',offer_id:'43'};
global.api=async()=>{throw new Error('Server unavailable')};
await page.startAdd(offer);
// the error sits on the card that was tapped, not at the foot of the page
if(offer.addError!=='Server unavailable') throw new Error('API failure did not show an error');
if(other.addError) throw new Error('error shown on the wrong card');
global.api=()=>new Promise(()=>{});
await page.startAdd(offer);
if(offer.addError!=='Request timed out. Check Order before retrying.') throw new Error('timeout did not explain how to retry');
if(offer.adding) throw new Error('card stayed busy after a timeout');
let calls=0, pending=[];
global.api=()=>{calls++;return new Promise(resolve=>pending.push(resolve));};
const first=page.startAdd(offer), again=page.startAdd(offer), second=page.startAdd(other);
// a second tap on a card that is still adding does nothing; other cards still work
if(calls!==2) throw new Error('expected one request per card, got '+calls);
if(!offer.adding) throw new Error('card not marked busy while adding');
pending.forEach(resolve=>resolve({outcome:'added'}));
await Promise.all([first,again,second]);
if(offer.adding||offer.addError) throw new Error('card not reset after adding');
'''
        result = subprocess.run(['node', '--input-type=module', '-e', harness], cwd=ROOT,
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_iga_location_is_shown_only_for_active_iga_source(self):
        template = (ROOT / 'app/templates/specials.html').read_text()
        self.assertIn("active==='iga'", template)
        self.assertIn("sources.iga?.location", template)
        self.assertIn("'IGA catalogue for '+sources.iga.location", template)

    def test_specials_list_and_direct_add_preserve_order_identity(self):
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
        assert (await c.get('/api/specials?store=coles')).status_code == 401
        await c.post('/api/auth/setup', json={'username':'home','password':'temporary-test-password'})
        # every page asks for one store; there's no all-stores listing
        assert (await c.get('/api/specials')).status_code == 422
        conn = db.connect()
        plan = ' '.join(r[-1] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT product_id FROM product_store_links WHERE store=? AND store_item_id=?", ('coles', '1')))
        assert 'product_store_links_item' in plan, plan
        conn.execute("INSERT INTO iga_catalogue_store(id,store_id,location) VALUES(1,'configured-store','Distinctive Test Area')")
        conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(1,'Woolworths 6 Pack Beef Sausages 505g','505g',2,3,datetime('now'))")
        conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(2,'No reduction','1kg',3,3,datetime('now'))")
        conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(3,'Old reduction','1kg',2,3,'2020-01-01 00:00:00')")
        for i in range(4, 70):
            item_name = ' exact reusable product ' if i == 6 else ('Conflicting household product' if i == 7 else f'Retailer item {i:02d}')
            conn.execute("INSERT INTO coles_catalogue(coles_id,name,size,price,was_price,updated_at) VALUES(?,?,?,2,3,datetime('now'))", (i, item_name, '1kg'))
        today=date.today()
        conn.execute("INSERT INTO aldi_special_offers(offer_id,offer_date,category,item_id,name,price,source_url,fetched_at) VALUES(?,?,?,?,?,?,?,datetime('now'))",
            ('active:'+today.isoformat(),today.isoformat(),'Grocery Specials','aldi-sku-731','Upcoming food',1.5,'https://www.aldi.com.au/special-buys'))
        conn.execute("INSERT INTO aldi_special_offers(offer_id,offer_date,category,item_id,name,price,source_url,fetched_at) VALUES(?,?,?,?,?,?,?,datetime('now'))",
            ('expired:'+ (today-timedelta(days=1)).isoformat(),(today-timedelta(days=1)).isoformat(),'Grocery Specials','expired','Expired food',1.5,'https://www.aldi.com.au/special-buys'))
        unit=conn.execute("SELECT id FROM units WHERE name='piece' COLLATE NOCASE LIMIT 1").fetchone()[0]
        existing_product=conn.execute("INSERT INTO products(name,unit_id) VALUES('Existing generic oats',?)",(unit,)).lastrowid
        exact_product=conn.execute("INSERT INTO products(name,unit_id) VALUES('Exact reusable product',?)",(unit,)).lastrowid
        conn.execute("INSERT INTO woolworths_catalogue(stockcode,name,size,price,was_price,updated_at) VALUES(88,'Retailer oats','1kg',4,5,datetime('now'))")
        conn.execute("INSERT INTO woolworths_catalogue(stockcode,name,size,price,was_price,updated_at) VALUES(89,'Woolworths Special Sausages 505g','505g',5,7,datetime('now'))")
        sausage_product=conn.execute("INSERT INTO products(name,unit_id) VALUES('sausages',?)",(unit,)).lastrowid
        conflict_product=conn.execute("INSERT INTO products(name,unit_id) VALUES('Conflicting household product',?)",(unit,)).lastrowid
        conn.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size) VALUES(?, 'woolworths','88','Retailer oats','1kg')",(existing_product,))
        conn.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size) VALUES(?, 'aldi','aldi-sku-731','Farmdale oats','1kg')",(existing_product,))
        conn.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size) VALUES(?, 'coles','4','Retailer item 04','1kg')",(sausage_product,))
        conflict_link=conn.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size) VALUES(?, 'coles','5','Retailer item 05','1kg')",(conflict_product,)).lastrowid
        order_list=conn.execute("SELECT id FROM shopping_lists WHERE kind='order'").fetchone()[0]
        existing_order_item=conn.execute("INSERT INTO shopping_list(product_id,amount,list_id) VALUES(?,1,?)",(existing_product,order_list)).lastrowid
        products_before_specials=conn.execute('SELECT count(*) FROM products').fetchone()[0]
        conn.commit(); conn.close()
        iga_page = await c.get('/api/specials?store=iga')
        assert iga_page.status_code == 200, iga_page.text
        assert iga_page.json()['sources']['iga']['location'] == 'Distinctive Test Area'
        conn = db.connect()
        conn.execute('DELETE FROM iga_catalogue_store')
        conn.commit(); conn.close()
        assert (await c.get('/api/specials?store=iga')).json()['sources']['iga']['location'] is None
        # A store request is bounded and searched in SQL.
        paged = await c.get('/api/specials?store=coles&page=1&page_size=1&q=Sausages')
        assert paged.status_code == 200, paged.text
        page_data = paged.json()
        assert [x['offer_id'] for x in page_data['offers']] == ['1'], page_data
        assert page_data['pagination'] == {'page':1,'page_size':1,'total':1,'pages':1,'has_previous':False,'has_next':False}
        assert page_data['sources']['coles']['refreshed_at']
        aldi_page = await c.get('/api/specials?store=aldi')
        aldi_offer = next(x for x in aldi_page.json()['offers'] if x['item_id']=='aldi-sku-731')
        assert aldi_offer['offer_id']=='active:'+date.today().isoformat()
        assert aldi_offer['product_id'] == existing_product
        assert aldi_page.json()['categories'] == [{'value':'Grocery Specials','label':'Grocery Specials'}]
        aldi_category = await c.get('/api/specials', params={'store':'aldi','category':'Grocery Specials'})
        assert [x['item_id'] for x in aldi_category.json()['offers']] == ['aldi-sku-731']
        bounded = await c.get('/api/specials?store=coles&page=1&page_size=1000')
        assert len(bounded.json()['offers']) == 60
        assert bounded.json()['pagination']['page_size'] == 60
        second = await c.get('/api/specials?store=coles&page=2&page_size=60')
        assert second.json()['pagination']['has_previous'] and not second.json()['pagination']['has_next']
        assert len(second.json()['offers']) == 7
        other_store = await c.get('/api/specials?store=woolworths&page_size=5')
        assert [x['offer_id'] for x in other_store.json()['offers']] == ['88','89']
        offer = page_data['offers'][0]
        oats = other_store.json()['offers'][0]
        sausage_offer = await c.get('/api/specials?store=woolworths&q=Sausages')
        sausage_offer = sausage_offer.json()['offers'][0]
        selected = await c.post('/api/specials/add', json={'store':'woolworths','offer_id':sausage_offer['offer_id']})
        assert selected.status_code == 200 and selected.json()['product_id'] is not None, selected.text
        assert oats['product_id'] == existing_product
        assert {x['offer_id'] for x in bounded.json()['offers'] + second.json()['offers']} == {'1'} | {str(i) for i in range(4,70)}
        assert any(x['offer_id']=='active:'+date.today().isoformat() for x in aldi_page.json()['offers'])
        assert not any(x['name']=='Expired food' for x in aldi_page.json()['offers'])
        added = await c.post('/api/specials/add', json={'store':'coles','offer_id':offer['offer_id']})
        assert added.status_code == 200, added.text
        assert added.json()['outcome'] == 'added'
        assert added.json()['product_id'] is not None
        exact_added = await c.post('/api/specials/add', json={'store':'coles','offer_id':'6'})
        assert exact_added.status_code == 200 and exact_added.json()['product_id']==exact_product, exact_added.text
        check_conn=db.connect()
        exact_item=check_conn.execute('SELECT display_name FROM shopping_list WHERE product_id=?',(exact_product,)).fetchone()
        assert exact_item and exact_item['display_name']=='exact reusable product 1kg'
        checks_before=check_conn.execute('SELECT count(*) FROM store_price_checks WHERE link_id=?',(conflict_link,)).fetchone()[0]
        check_conn.close()
        conflicting_add = await c.post('/api/specials/add', json={'store':'coles','offer_id':'7'})
        assert conflicting_add.status_code == 200 and conflicting_add.json()['outcome']=='added' and conflicting_add.json()['product_id'] is not None, conflicting_add.text
        check_conn=db.connect()
        assert check_conn.execute('SELECT count(*) FROM store_price_checks WHERE link_id=?',(conflict_link,)).fetchone()[0] == checks_before
        assert check_conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0] == 5
        fallback = check_conn.execute("""SELECT i.id,i.product_id,i.display_name,i.store_snapshot FROM shopping_list i
            JOIN shopping_sources s ON s.item_id=i.id WHERE s.kind='special' AND s.source_ref='7' AND s.label='coles'""").fetchone()
        assert fallback and fallback['product_id'] is not None and fallback['display_name']=='Conflicting household product 1kg'
        assert '\"store_item_id\": \"7\"' in fallback['store_snapshot']
        fallback_id = fallback['id']
        check_conn.execute("UPDATE coles_catalogue SET price=2.25 WHERE coles_id=7")
        check_conn.commit()
        check_conn.close()
        fallback_repeat = await c.post('/api/specials/add', json={'store':'coles','offer_id':'7'})
        assert fallback_repeat.status_code == 200 and fallback_repeat.json()['outcome'] == 'already_on_order'
        check_conn=db.connect()
        assert check_conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0] == 5
        assert check_conn.execute("SELECT count(*) FROM shopping_sources WHERE item_id=? AND kind='special' AND source_ref='7'",(fallback_id,)).fetchone()[0] == 1
        assert '"price": 2.25' in check_conn.execute('SELECT store_snapshot FROM shopping_list WHERE id=?',(fallback_id,)).fetchone()[0]
        check_conn.close()
        reused=await c.post('/api/specials/add',json={'store':'woolworths','offer_id':'88'})
        assert reused.status_code==200 and reused.json()['product_id']==existing_product
        conn = db.connect()
        existing = conn.execute('SELECT store_snapshot FROM shopping_list WHERE id=?',(existing_order_item,)).fetchone()
        assert existing['store_snapshot'] and '"store": "woolworths"' in existing['store_snapshot'] and '"price": 4.0' in existing['store_snapshot']
        source = conn.execute('SELECT kind,source_ref,label,amount FROM shopping_sources WHERE item_id=?',(existing_order_item,)).fetchone()
        assert tuple(source) == ('special','88','woolworths',1)
        woolworths_link_id = conn.execute("SELECT id FROM product_store_links WHERE product_id=? AND store='woolworths'",(existing_product,)).fetchone()[0]
        assert conn.execute('SELECT count(*) FROM store_price_checks WHERE link_id=?',(woolworths_link_id,)).fetchone()[0] == 1
        reused_repeat=await c.post('/api/specials/add',json={'store':'woolworths','offer_id':'88'})
        assert reused_repeat.status_code==200 and reused_repeat.json()['outcome']=='already_on_order'
        assert conn.execute('SELECT count(*) FROM store_price_checks WHERE link_id=?',(woolworths_link_id,)).fetchone()[0] == 1
        aldi_added = await c.post('/api/specials/add', json={'store':'aldi','offer_id':'active:'+date.today().isoformat()})
        assert aldi_added.status_code == 200 and aldi_added.json()['product_id'] == existing_product
        assert tuple(conn.execute("SELECT store_item_id FROM product_store_links WHERE product_id=? AND store='aldi'",(existing_product,)).fetchone()) == ('aldi-sku-731',)
        assert conn.execute('SELECT count(*) FROM shopping_list WHERE product_id=?',(existing_product,)).fetchone()[0] == 1
        added_item_id = conn.execute("SELECT item_id FROM shopping_sources WHERE kind='special' AND source_ref=? AND label='coles'",(offer['offer_id'],)).fetchone()[0]
        item = conn.execute('SELECT product_id,name,list_id,display_name,store_snapshot FROM shopping_list WHERE id=?',(added_item_id,)).fetchone()
        count = conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0]
        assert item['product_id'] is not None and item['name']==''
        assert item['display_name']=='Woolworths 6 Pack Beef Sausages 505g'
        assert '"name": "Woolworths 6 Pack Beef Sausages 505g"' in item['store_snapshot'] and '"size": "505g"' in item['store_snapshot'] and '"price": 2.0' in item['store_snapshot']
        assert tuple(conn.execute("SELECT product_id FROM product_store_links WHERE store='coles' AND store_item_id='1'").fetchone()) == (item['product_id'],)
        assert conn.execute('SELECT count(*) FROM products').fetchone()[0] == products_before_specials + 3
        assert count==5
        repeated = await c.post('/api/specials/add', json={'store':'coles','offer_id':offer['offer_id']})
        assert repeated.status_code==200 and repeated.json()['outcome']=='already_on_order'
        assert conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0]==5
        assert conn.execute("SELECT count(*) FROM shopping_sources WHERE kind='special' AND source_ref=? AND label='coles'",(offer['offer_id'],)).fetchone()[0]==1
        assert conn.execute('SELECT count(*) FROM products').fetchone()[0]==products_before_specials + 3
        conn.close()
        async def duplicate_retry():
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                                   headers={'X-Requested-With':'fetch'}, cookies=c.cookies) as retry_client:
                return await retry_client.post('/api/specials/add', json={'store':'coles','offer_id':'8'})
        parallel = await asyncio.wait_for(asyncio.gather(
            c.post('/api/specials/add', json={'store':'coles','offer_id':'8'}), duplicate_retry()), timeout=15)
        assert all(r.status_code == 200 for r in parallel), [r.text for r in parallel]
        assert sorted(r.json()['outcome'] for r in parallel) == ['added','already_on_order'], [r.json() for r in parallel]
        conn = db.connect()
        assert conn.execute('SELECT count(*) FROM shopping_list').fetchone()[0] == 6
        assert conn.execute("SELECT count(*) FROM shopping_sources WHERE kind='special' AND source_ref='8' AND label='coles'").fetchone()[0] == 1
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
