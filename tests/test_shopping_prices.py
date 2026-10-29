import re
import json
import sqlite3
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ShoppingPrices(unittest.TestCase):
    def run_logic(self, template, program):
        source = (ROOT / 'app/templates' / template).read_text()
        script = (ROOT / 'app/static/app.js').read_text().split('function drawHistory(svg, chart)')[1]
        script = 'function drawHistory(svg, chart)' + script + re.findall(r'<script>(.*?)</script>', source, re.S)[0]
        script = script.replace("{{ user.portion_size }}", 'regular').replace("{{ 'true' if user.is_admin else 'false' }}", 'false')
        result = subprocess.run(['node'], input="const assert = require('node:assert/strict');\n" + script + program,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shopping_prices_and_inline_history(self):
        template = (ROOT / 'app/templates/shopping.html').read_text()
        for removed in ('Match this item', 'Auto-match all', 'openMatch(', 'redoMatch(', 'i.sources', 'origin_unknown', "'/products?id='"):
            self.assertNotIn(removed, template)
        self.assertIn('@click.stop="openPicker(i, store.store)"', template)
        self.assertIn('@submit.prevent="searchMatches(i)"', template)
        self.assertIn('@click="pickMatch(i, store.store, candidate)"', template)
        self.assertIn('x-for="store in enabledStores"', template)
        # the trend lives in the history modal now, not a small chart in every row
        self.assertNotIn('x-effect="drawHistory($el, i.historyChart)"', template)
        self.assertIn('@click="openHistory(i, $el)">Price history</button>', template)
        self.run_logic('shopping.html', r'''
const calls = [];
const oops = e => { throw e; };
let fail = false;
const api = async (path, options) => {
  calls.push([path, options]);
  if (path === '/api/shopping/lists') return [{id:1,kind:'order'}];
  if (path === '/api/shopping?list_id=1') return [{id:1, product_id:10, label:'Milk'}, {id:2, label:'Loose'}];
  if (path === '/api/pricing/stores') return [{store:'coles',enabled:1},{store:'aldi',enabled:1},{store:'iga',enabled:0}];
  if (fail) throw Error('offline');
  if (path.endsWith('/history')) return {stores:[{store:'coles',enabled:1,history:[{price:3,checked_at:'2026-10-01'}]}],purchases:[]};
  if (path === '/api/pricing/products/10') return [{store:'coles',store_name:'Milk 2L',latest_check:{price:3}}, {store:'iga',latest_check:{price:1}}];
  if (path === '/api/shopping/1?list_id=1') {assert.deepEqual(options.body, {amount:2}); return {};}
  throw Error('Unexpected ' + path);
};
(async () => {
  const page = shoppingPage();
  await page.load();
  await page.loadPrices(page.items);
  const item = page.items[0];
  assert.equal(page.priceLinks(item).length, 1);
  assert.equal(page.badgePrice(item, 'coles'), '$3.00 · 2L');
  assert.equal(page.badgePrice(item, 'aldi'), '—');
  item.links[0].size = '3L';
  assert.equal(page.badgePrice(item, 'coles'), '$3.00 · 3L');
  assert.ok(page.cheapest(item, page.storeLink(item, 'coles')));
  assert.ok(item.historyChart);
  assert.ok(!calls.some(([path]) => path.includes('undefined')));
  item.amount = 2;
  await page.updateAmount(item);
  fail = true;
  await page.loadPrice(item);
  assert.ok(item.pricingError);
  assert.equal(item.historyChart, null);
  assert.equal(page.priceText(0), '$0.00');
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_order_tiles_show_saved_match_details_and_keep_generic_picker_query(self):
        template = (ROOT / 'app/templates/shopping.html').read_text()
        tile = template.split('class="store-chip"', 1)[1].split('</button>', 1)[0]
        self.assertIn('x-text="storeMatchName(i, store.store)"', tile)
        self.assertIn('class="store-match-size"', tile)
        self.assertIn('x-text="storeMatchStatus(i, store.store)"', tile)
        self.assertIn(':title="storeMatchLabel(i, store.store)"', tile)
        self.assertIn('x-show="storeLink(i, store.store)?.needs_review">Review', tile)
        self.assertNotIn('badgePrice(', tile)
        aria = re.search(r':aria-label="([^"]+)"', tile).group(1)
        self.run_logic('shopping.html', r'''
const calls = [];
const api = async path => { calls.push(path); return []; };
const page = shoppingPage();
page.stores = ['aldi','coles','iga','woolworths'].map(store => ({store,enabled:1}));
const item = {label:'full cream milk', product_id:10, links:[
  {store:'aldi',store_item_id:'a1',store_name:'Farmdale Full Cream Milk',size:'2L',latest_check:{price:3}},
  {store:'coles',store_item_id:'c1',store_name:'Coles Full Cream Milk 2 L',size:'2l',latest_check:{price:3.1}},
  {store:'iga',store_item_id:'i1',store_name:'Pura Light Milk',size:'1L',is_substitute:true,needs_review:true,latest_check:{price:2}}
]};
assert.equal(page.storeMatchLabel(item, 'aldi'), 'Farmdale Full Cream Milk · 2L');
assert.equal(page.storeMatchLabel(item, 'coles'), 'Coles Full Cream Milk 2 L');
assert.equal(page.storeMatchLabel(item, 'iga'), 'Pura Light Milk · 1L');
assert.equal(page.storeMatchName(item, 'coles'), 'Coles Full Cream Milk');
assert.equal(page.storeMatchName(item, 'aldi'), 'Farmdale Full Cream Milk');
assert.equal(page.storeMatchName(item, 'woolworths'), 'No match yet');
assert.equal(page.storeMatchStatus(item, 'aldi'), 'Matched');
assert.equal(page.storeMatchStatus(item, 'iga'), 'Similar');
assert.equal(page.storeMatchLabel(item, 'woolworths'), 'No match yet');
assert.equal(page.storeMatchStatus(item, 'woolworths'), '');
const aria = (i, store) => { with (page) { return ARIA_EXPRESSION; } };
assert.equal(aria(item, {store:'iga'}), 'IGA · Pura Light Milk · 1L · Similar · Review · $2.00');
assert.equal(aria(item, {store:'woolworths'}), 'Woolworths · No match yet · Search for a match');
item.links[0].needs_review = true;
assert.equal(aria(item, {store:'aldi'}), 'Aldi · Farmdale Full Cream Milk · 2L · Matched · Review · $3.00');
for (const [name, size, expected] of [
  ['Milk 12L', '2L', 'Milk 12L · 2L'],
  ['Milk 2 L bottle', '2L', 'Milk 2 L bottle'],
  ['Milk 1L (approx.)', '1L (approx.)', 'Milk 1L (approx.)'],
  ['Water 24 x 600mL', '24 x 600ml', 'Water 24 x 600mL'],
  ['Flour 1.5 kg', '1.5kg', 'Flour 1.5 kg'],
  ['Milk', '', 'Milk'],
  ['Special <Milk>', '2L', 'Special <Milk> · 2L'],
]) {
  item.links[0].store_name = name; item.links[0].size = size;
  assert.equal(page.storeMatchLabel(item, 'aldi'), expected);
}
item.links[0].store_name = 'Brown Onions per kg'; item.links[0].size = '';
item.links[0].latest_check = {price:2.49,unit_price:2.49,unit_measure:'kg'};
assert.equal(page.storeMatchLabel(item, 'aldi'), 'Brown Onions per kg · Sold by weight');
assert.equal(page.offerPrice(item.links[0]), '$2.49/kg');
assert.equal(calls.length, 0);
(async () => {
  for (const store of ['aldi','coles','iga','woolworths']) {
    page.openPicker(item, store);
    assert.equal(item.picker.query, 'full cream milk');
    assert.equal(item.picker.mode, store === 'woolworths' ? 'search' : 'info');
    item.picker.mode = 'search';
    await page.searchMatches(item);
    assert.equal(calls.at(-1), '/api/pricing/search?store=' + store + '&q=full%20cream%20milk');
    page.openPicker(item, store);
    assert.equal(item.picker, null);
  }
  assert.deepEqual(item.links.map(link => link.store_item_id), ['a1','c1','i1']);
})().catch(e => {console.error(e); process.exit(1);});
'''.replace('ARIA_EXPRESSION', aria))

    def test_order_tiles_keep_price_in_header_and_size_beside_name(self):
        from html.parser import HTMLParser

        class TileParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.parents = {}

            def handle_starttag(self, tag, attrs):
                if tag != 'span':
                    return
                classes = dict(attrs).get('class', '').split()
                for name in classes:
                    self.parents[name] = list(self.stack)
                self.stack.append(classes)

            def handle_endtag(self, tag):
                if tag == 'span':
                    self.stack.pop()

        template = (ROOT / 'app/templates/shopping.html').read_text()
        tile = template.split('class="store-chip"', 1)[1].split('</button>', 1)[0]
        parser = TileParser()
        parser.feed(tile)
        self.assertIn(['store-chip-heading'], parser.parents['store-price'])
        for name in ('store-match-label', 'store-match-review', 'store-match-size'):
            self.assertIn(['store-chip-product'], parser.parents[name])
        self.assertEqual(tile.count('class="store-price"'), 1)
        self.assertIn("'is-matched'", tile)
        self.assertIn('style.css?v=24', (ROOT / 'app/templates/base.html').read_text())

    def test_order_rows_lead_with_the_cheapest_price(self):
        css = (ROOT / 'app/static/style.css').read_text()
        template = (ROOT / 'app/templates/shopping.html').read_text()
        row = re.search(r'(?m)^\.shop-row \{([^}]+)\}', css).group(1)
        self.assertIn('"check name best qty actions" "compare compare compare compare compare"', row)
        self.assertIn('grid-template-areas: "check name best" ". qty actions" "compare compare compare"', css)
        self.assertIn('.shopping-page .store-chips .store-picker { left: 0; right: 0; min-width: 0;', css)
        # every store's price sits behind the cheapest one, one tap away
        best = template.index('class="best-price"')
        compare = template.index('class="shop-compare" x-show="i.compareOpen"')
        self.assertLess(best, compare)
        self.assertLess(compare, template.index('class="store-chips"'))
        self.assertIn('@click="i.compareOpen = !i.compareOpen"', template)
        for gone in ('shop-trend', 'viewBox="0 0 560 210"', 'summary-strip', 'retailer-total'):
            self.assertNotIn(gone, template)
        # the small trend in an open kitchen row is unchanged
        shared = re.search(r'(?m)^\.shop-trend svg \{([^}]+)\}', css).group(1)
        self.assertIn('max-height: 44px', shared)
        self.assertNotIn('.shopping-page .shop-trend', css)
        self.run_logic('shopping.html', r'''
const page = shoppingPage();
page.stores = ['aldi','coles','iga','woolworths'].map(store => ({store, enabled:1}));
const item = {id:1, product_id:1, label:'Milk', amount:2, compareOpen:false, links:[
  {store:'aldi', latest_check:{price:3.1}}, {store:'coles', latest_check:{price:2.9}},
  {store:'iga', latest_check:{price:null}}, {store:'woolworths', stale:true, last_seen_at:'2026-09-01', latest_check:{price:1}}]};
assert.equal(page.bestLink(item).store, 'coles');
assert.equal(page.otherPrices(item), 1);
assert.equal(page.bestLabel(item), 'Cheapest at Coles, $2.90. Show every store');
item.compareOpen = true;
assert.match(page.bestLabel(item), /Hide every store$/);
assert.equal(page.bestLink({label:'Loose', links:[]}), null);
assert.equal(page.bestLabel({label:'Loose', links:[]}), 'No price yet for Loose. Show every store');
''')

    def test_history_chart_uses_stable_store_colours_and_distinguishes_overlaps(self):
        self.run_logic('shopping.html', r'''
const point = {price:3, checked_at:'2026-10-01 12:00:00'};
const entry = store => ({store, enabled:1, history:[{...point}]});
const stores = ['aldi','coles','iga','woolworths'];
const page = shoppingPage();
const first = buildHistoryChart({stores:stores.map(entry), purchases:[]});
const reversed = buildHistoryChart({stores:stores.slice().reverse().map(entry), purchases:[]});
const partial = buildHistoryChart({stores:[entry('woolworths'),entry('aldi')], purchases:[]});
const colours = Object.fromEntries(first.stores.map(s => [s.store,s.colour]));
assert.deepEqual(colours, {
  aldi:'var(--store-aldi)', coles:'var(--store-coles)',
  iga:'var(--store-iga)', woolworths:'var(--store-woolworths)'
});
assert.deepEqual(reversed.stores.map(s => s.store), stores);
assert.deepEqual(Object.fromEntries(reversed.stores.map(s => [s.store,s.colour])), colours);
assert.deepEqual(Object.fromEntries(partial.stores.map(s => [s.store,s.colour])), {
  aldi:'var(--store-aldi)', woolworths:'var(--store-woolworths)'
});
assert.equal(new Set(Object.values(colours)).size, 4);
assert.deepEqual(first.stores.map(s => s.points[0].y), [95,95,95,95]);
assert.deepEqual(first.stores.map(s => s.dash), ['', '7 3', '2 3', '8 2 2 2']);
const element = tag => ({tag, children:[], attrs:{}, setAttribute(k,v){this.attrs[k]=v;}, appendChild(x){this.children.push(x);}, replaceChildren(){this.children=[];}});
global.document = {createElementNS: (ns,tag) => element(tag)};
const svg = element('svg'); page.drawHistory(svg, first);
const lines = svg.children.filter(e => e.tag === 'polyline');
assert.deepEqual(lines.map(e => e.attrs.stroke), Object.values(colours));
assert.deepEqual(lines.map(e => e.attrs['stroke-dasharray']), ['', '7 3', '2 3', '8 2 2 2']);
const markers = svg.children.filter(e => e.attrs.tabindex === 0);
assert.equal(markers.length, 4);
assert.deepEqual(markers.map(e => e.tag), ['circle','path','path','path']);
assert.deepEqual(markers.map(e => e.attrs.stroke), Object.values(colours));
assert.ok(markers.every(e => e.attrs.fill === 'none'));
''')

    def test_compact_order_fixture_exercises_match_states_and_pack_formats(self):
        fixture = json.loads((ROOT / 'tests/fixtures/compact_order_tiles.json').read_text())
        self.run_logic('shopping.html', "const fixture = " + json.dumps(fixture) + r'''
const page = shoppingPage();
page.stores = ['aldi', 'coles', 'iga', 'woolworths'].map(store => ({store, enabled:1}));
page.items = fixture;
assert.equal(page.storeMatchName(fixture[0], 'woolworths'), 'No match yet');
assert.equal(page.storeMatchStatus(fixture[1], 'woolworths'), 'Similar');
assert.ok(page.storeLink(fixture[1], 'woolworths').needs_review);
assert.equal(page.offerSize(fixture[1].links[0]), '1.1kg-1.8kg');
assert.equal(page.offerSize(fixture[1].links[1]), 'Sold by weight');
assert.equal(page.storeTotals.length, 4);
assert.equal(page.splitCount, 2);
assert.equal(page.splitTotal, 6.49);
assert.deepEqual(page.storeTotals.map(t => t.count), [2,2,1,1]);
''')

    def test_catalogue_titles_only_remove_unintentional_trailing_repeats(self):
        self.run_logic('shopping.html', r'''
const page = shoppingPage();
assert.equal(page.productTitle('Pura Full Cream Milk Milk'), 'Pura Full Cream Milk');
assert.equal(page.productTitle('Nutino Hazelnut Spread Spread'), 'Nutino Hazelnut Spread');
assert.equal(page.productTitle('Kraft Singles Original ORIGINAL'), 'Kraft Singles Original');
assert.equal(page.productTitle('Tea Tea Tea'), 'Tea');
for (const name of ['Cous Cous', 'Moroccan Medley Cous Cous', 'Vanilla & Ylang Ylang', 'Fifty Fifty',
                    'MCoBeauty Cream Stick Lou Lou', 'Peri Peri', 'Paw Paw',
                    'Very Very Light Blonde', 'Cold And Chesty Cough Cough Liquid Raspberry']) {
  assert.equal(page.productTitle(name), name);
}
assert.equal(page.productTitle(null), '');
''')
        for file in ('shopping.html', 'stock.html'):
            template = (ROOT / 'app/templates' / file).read_text()
            self.assertIn('productTitle(candidate.name)', template)
            self.assertIn('productTitle(storeLink(', template)

    def test_stock_prices(self):
        template = (ROOT / 'app/templates/stock.html').read_text()
        self.assertIn('<template x-if="prices">', template)
        self.assertIn('@click.stop="openPicker(s, store.store)"', template)
        self.assertIn('@submit.prevent="searchMatches(s)"', template)
        self.assertIn('@click="pickMatch(s, store.store, candidate)"', template)
        self.assertIn('x-effect="drawHistory($el, s.historyChart)"', template)
        self.assertGreater(template.index('class="store-chips"'), template.index('class="stock-details"'))
        self.run_logic('stock.html', r'''
let show = false;
const preferences = () => ({show_prices: show});
const calls = [];
const oops = e => {throw e;};
const api = async (path, options) => {
  calls.push([path, options]);
  if (path === '/api/stock') return [{product_id:10,name:'Milk'}, {product_id:11,name:'Bread'}];
  if (path === '/api/pricing/stores') return [{store:'coles',enabled:1}, {store:'aldi',enabled:1}, {store:'iga',enabled:0}];
  if (path.endsWith('/history')) return {stores:[],purchases:[]};
  if (path === '/api/pricing/products/10') return [{store:'coles',size:'2L',store_name:'Full cream milk',latest_check:{price:3}}, {store:'iga',latest_check:{price:1}}];
  if (path.startsWith('/api/pricing/search')) return [{store_item_id:'123',name:'Milk',price:2}];
  return [];
};
(async () => {
  const hidden = stockPage();
  await hidden.load();
  assert.ok(!calls.some(([p]) => p.startsWith('/api/pricing')));
  show = true;
  const page = stockPage(); page.q = 'Milk';
  await page.load();
  await new Promise(resolve => setImmediate(resolve));
  const item = page.items[0];
  assert.ok(!calls.some(([p]) => p.includes('/products/11')));
  assert.equal(page.badgePrice(item, 'coles'), '$3.00 · 2L');
  assert.ok(page.cheapest(item, page.storeLink(item, 'coles')));
  assert.equal(page.badgePrice(item, 'aldi'), '—');
  const count = calls.length;
  await page.loadVisiblePrices(); assert.equal(calls.length, count);
  page.q = ''; await page.loadVisiblePrices();
  assert.ok(calls.some(([p]) => p === '/api/pricing/products/11'));
  page.openPicker(item, 'coles'); assert.equal(item.picker.mode, 'info');
  assert.equal(item.picker.query, 'Milk');
  item.picker.mode = 'search'; await page.searchMatches(item);
  await page.pickMatch(item, 'coles', item.picker.candidates[0]);
  assert.equal(item.picker, null);
  assert.ok(calls.some(([p,o]) => p.endsWith('/10/link') && o.method === 'POST' && o.body.store_name === 'Milk'));
  await page.unlink(item, 'coles');
  assert.ok(calls.some(([p,o]) => p.endsWith('/10/link/coles') && o.method === 'DELETE'));
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_selected_list_is_remembered_and_used(self):
        self.run_logic('shopping_lists.html', r'''
const saved = {'shopping-list': '2'};
const localStorage = {getItem: key => saved[key], setItem: (key, value) => saved[key] = String(value)};
const calls = [];
const oops = e => {throw e;};
const toast = () => {};
const api = async (path, options) => {
  calls.push([path, options]);
  if (path === '/api/shopping/lists?kind=plain') return [{id:1, name:'Shopping', item_count:0}, {id:2, name:'Work', item_count:0}];
  return [];
};
(async () => {
  const page = shoppingPage();
  await page.init();
  assert.equal(page.list_id, 2);
  assert.ok(calls.some(([path]) => path === '/api/shopping?list_id=2'));
  page.list_id = 1;
  await page.selectList();
  assert.equal(saved['shopping-list'], '1');
  page.text = 'Bread';
  await page.add();
  assert.ok(calls.some(([path, opts]) => path === '/api/shopping?list_id=1' && opts?.method === 'POST'));
  saved['shopping-list'] = '999';
  const reloaded = shoppingPage();
  await reloaded.init();
  assert.equal(reloaded.list_id, 1);
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_aisle_ticks_move_to_got_without_reloading(self):
        template = (ROOT / 'app/templates/shopping_lists.html').read_text()
        self.assertIn('x-show="loaded && !items.length"', template)
        self.assertIn('x-for="i in todo"', template)
        self.assertIn('x-for="i in got"', template)
        self.assertLess(template.index('x-for="i in todo"'), template.index('x-for="i in got"'))
        self.run_logic('shopping_lists.html', r'''
const num = n => String(n);
const localStorage = {getItem: () => null, setItem: () => {}};
const toasts = [];
const toast = message => toasts.push(message);
const oops = e => toasts.push('error: ' + e.message);
const calls = [];
let failNext = false;
let resolveLists;
const api = async (path, options) => {
  calls.push([path, options && options.method]);
  if (path === '/api/shopping/lists?kind=plain') {
    if (resolveLists) return new Promise(resolve => { const go = resolveLists; resolveLists = null; go(() => resolve([{id:1, name:'Home', item_count:3}])); });
    return [{id:1, name:'Home', item_count:3}, {id:2, name:'Woolworths', store:'woolworths', item_count:1}];
  }
  if (path === '/api/shopping?list_id=1') return [
    {id:1, label:'Milk', product_id:5, amount:2, unit:'l', done:0},
    {id:2, label:'Birthday card', name:'Birthday card', amount:1, done:0},
    {id:3, label:'Eggs', product_id:6, amount:12, done:0},
  ];
  if (failNext && options) { failNext = false; throw Error('offline'); }
  return {ok:true};
};
(async () => {
  // nothing is shown as empty until the first fetch has come back
  let release;
  resolveLists = go => { release = go; };
  const page = shoppingPage();
  const loading = page.load();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.loaded, false);
  release();
  await loading;
  assert.equal(page.loaded, true);

  await page.load();
  assert.equal(page.list_id, 1);
  assert.equal(page.progressText, '0 of 3');
  assert.equal(page.finishLabel, 'Nothing ticked yet');
  assert.equal(page.amountText(page.items[0]), '2 l');
  assert.equal(page.canRename(), true);
  page.list_id = 2;
  assert.equal(page.canRename(), false);
  assert.equal(page.canDelete(), false);
  page.list_id = 1;

  const before = calls.length;
  const milk = page.items[0], card = page.items[1];
  await page.toggle(milk);
  assert.deepEqual(page.todo.map(i => i.label), ['Birthday card', 'Eggs']);
  assert.deepEqual(page.got.map(i => i.label), ['Milk']);
  assert.equal(page.progressText, '1 of 3');
  assert.equal(page.progress, 33);
  assert.equal(page.countFor(page.lists[0]), 2);
  // one request for the one row, and no list reload behind it
  assert.deepEqual(calls.slice(before), [['/api/shopping/1?list_id=1', 'PUT']]);

  // a failed tick goes back where it was
  failNext = true;
  await page.toggle(card);
  assert.equal(card.done, false);
  assert.equal(page.progressText, '1 of 3');
  assert.ok(toasts.includes('error: offline'));

  await page.toggle(card);
  assert.equal(page.finishLabel, 'Add 1 to kitchen');
  await page.step(milk, 1);
  assert.equal(milk.amount, 3);
  assert.ok(!calls.slice(before).some(([path]) => path.startsWith('/api/shopping/lists') || path === '/api/shopping?list_id=1'));

  const finishing = calls.length;
  await page.finish();
  assert.deepEqual(calls.slice(finishing), [['/api/shopping/1/bought?list_id=1', 'POST'], ['/api/shopping/done?list_id=1', 'DELETE']]);
  assert.deepEqual(page.items.map(i => i.label), ['Eggs']);
  assert.equal(toasts.at(-1), '1 thing added to the kitchen');
  assert.equal(page.progressText, '0 of 1');
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_stock_context_with_legacy_rows(self):
        from app import db as database
        from app.routes import shopping
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(database.SCHEMA)
        db.executescript("""
            INSERT INTO units(id,name) VALUES(1,'mL'),(2,'bottle'),(3,'L'),(4,'piece');
            INSERT INTO unit_conversions(from_unit_id,to_unit_id,factor) VALUES(3,1,1000);
            INSERT INTO products(id,name,unit_id,purchase_unit_id,purchase_factor)
                VALUES(1,'Milk',1,2,2000),(2,'Apples',4,4,1);
            INSERT INTO shopping_lists(id,name) VALUES(1,'Home'),(2,'Work');
            INSERT INTO stock(product_id,amount) VALUES(1,30),(1,70),(2,2);
            INSERT INTO shopping_list(id,list_id,product_id,amount,unit_id) VALUES
                (1,1,1,60,1),(2,1,1,1,2),(3,1,1,0.05,3),(4,1,2,1,4),(5,2,1,60,1);
            INSERT INTO shopping_list(id,list_id,name,amount) VALUES(6,1,'Loose item',1);
        """)
        items = shopping.list_items(db=db, user={'id':1}, list_id=1)
        by_id = {i['id']:i for i in items}
        self.assertNotIn(5, by_id)
        self.assertTrue(by_id[1]['stock_covers_need'])
        self.assertFalse(by_id[2]['stock_covers_need'])
        self.assertTrue(by_id[3]['stock_covers_need'])
        for item in items:
            self.assertNotIn('stock_per_amount', item)
            self.assertNotIn('purchase_size', item)
        self.assertFalse(by_id[6]['stock_covers_need'])
        template = (ROOT / 'app/templates/shopping.html').read_text()
        self.assertIn('x-show="i.stock_covers_need">Already have enough in stock', template)
        self.assertIn('x-model.number="i.amount"', template)
        for removed in ('unitChoice', 'unit-mini', 'unit-choice', 'qty-unit', 'amountText', '/api/units'):
            self.assertNotIn(removed, template)

    def test_add_schedules_background_matching_only_when_needed(self):
        from app import db as database
        from app.routes import shopping
        from fastapi import BackgroundTasks
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(database.SCHEMA)
        db.executescript("""
            INSERT INTO units(id,name) VALUES(1,'piece');
            INSERT INTO products(id,name,unit_id) VALUES(1,'Woolworths Chilli Ground',1),(2,'Other',1);
            INSERT INTO shopping_lists(id,name,kind) VALUES(1,'Home','order');
            INSERT INTO store_settings(store,enabled) VALUES('coles',1),('iga',0);
        """)
        # Prices are matched after the response, not before it -- the add
        # itself only has to queue the task, never run it.
        bt = BackgroundTasks()
        shopping.add(shopping.ItemIn(product_id=1), db=db, user={'id':None}, list_id=1, background_tasks=bt)
        self.assertEqual(len(bt.tasks), 1)
        self.assertEqual(bt.tasks[0].func, shopping._match_in_background)
        self.assertEqual(bt.tasks[0].args, (1, 'Woolworths Chilli Ground'))
        db.execute("INSERT INTO product_store_links(product_id,store,store_item_id,store_name) VALUES(1,'coles','1','Chilli Ground')")
        db.commit()
        # Already matched everywhere it can be -- nothing to queue.
        bt = BackgroundTasks()
        shopping.add(shopping.ItemIn(product_id=1), db=db, user={'id':None}, list_id=1, background_tasks=bt)
        self.assertEqual(len(bt.tasks), 0)
        # A brand-new free-text name on the order list gets its own product so it
        # can still be matched to stores, not left as inert text.
        bt = BackgroundTasks()
        shopping.add(shopping.ItemIn(name='Loose'), db=db, user={'id':None}, list_id=1, background_tasks=bt)
        self.assertEqual(len(bt.tasks), 1)
        self.assertEqual(bt.tasks[0].args[1], 'Loose')
        created = db.execute("SELECT id FROM products WHERE name='Loose'").fetchone()
        self.assertIsNotNone(created)

    def test_estimates_multiply_quantity_by_store_price(self):
        self.run_logic('shopping.html', r'''
const page = shoppingPage();
page.stores = [{store:'aldi',enabled:1}, {store:'coles',enabled:1}];
const pack = {store:'aldi', size:'1.1kg-1.8kg', latest_check:{price:3.50, unit_price:1.75}};
const other = {store:'coles', latest_check:{price:4}};
page.items = [{product_id:1, amount:2, links:[pack, other]}];
assert.equal(page.itemCost(page.items[0], pack), 7);
assert.equal(page.splitTotal, 7);
assert.equal(page.storeTotals[0].total, 7);
assert.equal(page.storeTotals[1].total, 8);
assert.equal(page.bestSingleStore.total, 7);
assert.equal(page.itemCost({amount:1.5}, pack), 5.25);
assert.equal(page.itemCost({amount:2}, {latest_check:{price:0}}), 0);
assert.equal(page.itemCost({amount:2}, {latest_check:{price:null}}), null);
const onions = {store_name:'Brown Onions per kg', latest_check:{price:2.49, unit_price:2.49}};
assert.equal(page.itemCost({amount:2}, onions), 4.98);
''')

    def test_retailer_totals_and_fair_mix_savings(self):
        template = (ROOT / 'app/templates/shopping.html').read_text()
        self.assertIn('x-for="store in storeRanking"', template)
        self.assertIn('x-text="coverageText"', template)
        self.assertIn("x-text=\"splitCount ? money(splitTotal) : '—'\"", template)
        self.run_logic('shopping.html', r'''
const page = shoppingPage();
const stores = ['aldi', 'coles', 'iga', 'woolworths'];
page.stores = stores.map(store => ({store, enabled:1}));
const item = (id, amount, prices) => ({id, product_id:id, amount,
  links: stores.map((store, index) => ({store, latest_check:{price:prices[index]}}))});
page.items = [item(1, 2, [1, 3, 4, 2]), item(2, 1, [5, 1, 3, 4])];
assert.deepEqual(page.storeTotals.map(t => [t.store, t.total, t.count]),
  [['aldi',7,2], ['coles',7,2], ['iga',11,2], ['woolworths',8,2]]);
assert.equal(page.splitTotal, 3);
assert.equal(page.splitCount, 2);
assert.equal(page.splitSavings, 4);
assert.equal(page.savingText, '$4.00 less than getting it all at Aldi');
assert.equal(page.coverageText, 'cheapest mix · 2 of 2 priced');
assert.deepEqual(page.storeRanking.map(t => t.store), ['aldi', 'coles', 'woolworths', 'iga']);
// A cheaper partial store must not become the comparison basket.
page.items[1].links[0].latest_check.price = null;
assert.equal(page.storeTotals[0].total, 2);
assert.equal(page.storeTotals[0].count, 1);
assert.equal(page.bestSingleStore.store, 'coles');
assert.equal(page.splitSavings, 4);
page.items.push({id:3, product_id:3, amount:1, links:[]});
assert.equal(page.splitSavings, 4);
assert.equal(page.coverageText, 'cheapest mix · 2 of 3 priced');
// partly priced stores rank after the ones that price everything
assert.deepEqual(page.storeRanking.map(t => [t.store, t.count]), [['coles',2], ['woolworths',2], ['iga',2], ['aldi',1]]);
// Different subsets of equal size do not cover the mix.
page.items = [item(1, 1, [1,null,null,null]), item(2, 1, [null,2,null,null])];
assert.equal(page.splitCount, 2);
assert.equal(page.bestSingleStore, null);
assert.equal(page.splitSavings, 0);
assert.equal(page.savingText, '');
// Missing free-text and unpriced rows remain visible in coverage.
page.items = [item(1, 1, [0,2,null,null]), item(2, 1, [null,null,null,null]), {id:3,amount:1}];
assert.equal(page.splitCount, 1);
assert.equal(page.splitTotal, 0);
assert.equal(page.splitSavings, 0);
assert.equal(page.savingText, 'Same as getting it all at Aldi');
assert.equal(page.coverageText, 'cheapest mix · 1 of 3 priced');
page.stores[0].enabled = 0;
page.stores.pop();
assert.equal(page.storeTotals.length, 4);
assert.deepEqual(page.storeTotals[0], {store:'aldi',available:true,enabled:false,total:0,count:0});
assert.deepEqual(page.storeTotals[3], {store:'woolworths',available:false,enabled:false,total:0,count:0});
assert.equal(page.splitTotal, 2);
page.items = [item(1, 1, [null,null,null,null])];
assert.equal(page.splitCount, 0);
assert.equal(page.bestSingleStore, null);
assert.ok(page.storeTotals.every(t => t.count === 0));
page.items = [];
assert.equal(page.bestSingleStore, null);
''')

    def test_price_response_has_no_quantity_conversion(self):
        from app import db as database
        from app.routes import pricing
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(database.SCHEMA)
        db.executescript("""
            INSERT INTO units(id,name) VALUES(1,'g');
            INSERT INTO products(id,name,unit_id) VALUES(1,'Chicken',1);
        """)
        link = pricing.pricing.link_product(db, 1, 'aldi', '1', 'Chicken 1.1kg-1.8kg', size='1.1kg-1.8kg')
        pricing.pricing.record_price(db, link, {'price':3.5})
        response = pricing.product_prices(1, db=db)[0]
        self.assertEqual(response['latest_check']['price'], 3.5)
        self.assertNotIn('price_quantity', response)

    def test_settings_store_controls(self):
        template = (ROOT / 'app/templates/settings.html').read_text()
        self.assertLess(template.index('<summary>Store prices</summary>'), template.index('{% if user.is_admin %}'))
        self.assertIn(':disabled="!store.enabled || store.saving"', template)
        self.run_logic('settings.html', r'''
const preferences = () => ({});
const toast = () => {};
const oops = e => {throw e;};
const calls = [];
const api = async (path, options) => {
  calls.push([path, options]);
  if (options) return {store:'iga', ...options.body};
  return [{store:'iga', enabled:0, postcode:''}];
};
(async () => {
  const page = settingsPage();
  await page.loadStores();
  assert.equal(page.stores.length, 1);
  const store = page.stores[0];
  store.postcode = '6000';
  await page.saveStore(store, true);
  assert.deepEqual(calls[1], ['/api/pricing/stores/iga', {method:'PUT', body:{enabled:true, postcode:'6000'}}]);
  assert.equal(store.enabled, true);
  assert.equal(store.saving, false);
  assert.deepEqual(['woolworths','coles','aldi','iga'].map(s => page.storeName(s)), ['Woolworths','Coles','Aldi','IGA']);
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_plain_page_has_only_checklist_controls(self):
        template = (ROOT / 'app/templates/shopping_lists.html').read_text()
        for absent in ('store-chip', 'pricing', 'historyChart', 'openPicker', 'unit_id', 'makeProduct'):
            self.assertNotIn(absent, template)
        for present in ('class="aisle-tick"', 'qty-stepper', 'newList()', 'renameList()', 'deleteList()', 'finish()'):
            self.assertIn(present, template)
        # one way to tick a thing off: tap the row, no separate checkbox or button
        for absent in ('type="checkbox"', 'Got it', '<select', 'The checkbox just ticks'):
            self.assertNotIn(absent, template)
        order = (ROOT / 'app/templates/shopping.html').read_text()
        self.assertNotIn('list-switcher', order)
        self.assertNotIn('Got it', order)
        self.assertIn('Add to list', order)

    def test_order_ignores_saved_plain_selection_and_moves(self):
        self.run_logic('shopping.html', r'''
const oops = e => {throw e;};
const calls = [];
const api = async (path, options) => {
  calls.push([path, options]);
  if (path === '/api/shopping/lists') return [{id:2,kind:'plain'}, {id:7,kind:'order'}];
  return [];
};
(async () => {
  const page = shoppingPage();
  page.list_id = 2;
  await page.init();
  assert.equal(page.list_id, 7);
  await page.moveItem({id:10, moveStore:'woolworths'}, {list_id:2});
  assert.ok(calls.some(([p,o]) => p === '/api/shopping/10/move?list_id=7' && o.method === 'POST' && o.body.list_id === 2));
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_order_add_field_offers_household_products(self):
        template = (ROOT / 'app/templates/shopping.html').read_text()
        self.assertIn('list="order-products"', template)
        self.assertIn('<datalist id="order-products">', template)
        for gone in ('suggestStore', 'liveSuggestions', 'suggestionCache', 'liveSearchCount', 'moveStore', 'newListName'):
            self.assertNotIn(gone, template)
        self.run_logic('shopping.html', r'''
const oops = e => {throw e;};
const calls = [];
const api = async (path, options) => { calls.push([path, options]); return {id:9, product_id:3, label:'Salt', amount:1}; };
(async () => {
  const page = shoppingPage();
  page.list_id = 1;
  page.products = [{id:3, name:'Salt'}];
  page.text = 'salt';
  page.loadPrices = async () => {};
  page.loadPrice = async () => {};
  await page.add();
  assert.deepEqual(calls[0][1].body, {amount:1, product_id:3});
  const item = {links:[]};
  page.openMove(item);
  assert.equal(item.moveOpen, true);
  page.openMove(item);
  assert.equal(item.moveOpen, false);
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_quantity_hint_requires_acceptance(self):
        self.run_logic('shopping.html', r'''
const oops = e => {throw e;};
const calls = [];
const api = async (path, options) => {
  calls.push([path, options]);
  if (options?.method === 'POST') return {id:4, product_id:2, label:'Water', amount:3, typical_amount:24, typical_unit_id:1, typical_unit:'bottle'};
  return {};
};
(async () => {
  const page = shoppingPage();
  page.list_id = 1; page.text = 'Water'; page.amount = 3;
  page.load = async () => { throw Error('no reload expected'); };
  page.loadPrices = async () => {};
  page.loadPrice = async () => {};
  await page.add();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].body.amount, 3);
  assert.equal(page.quantityHint.typical_amount, 24);
  assert.deepEqual(page.items.map(i => [i.id, i.amount]), [[4, 3]]);
  await page.acceptQuantityHint();
  assert.deepEqual(calls[1], ['/api/shopping/4?list_id=1', {method:'PUT', body:{amount:24, unit_id:1}}]);
  assert.equal(page.quantityHint, null);
  assert.deepEqual([page.items[0].amount, page.items[0].unit], [24, 'bottle']);
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_order_taps_change_one_row_without_reloading(self):
        self.run_logic('shopping.html', r'''
const toasts = [];
const oops = e => toasts.push(e.message);
const toast = message => toasts.push(message);
const confirm = () => true;
const calls = [];
let fail = false;
const api = async (path, options) => {
  calls.push([path, options?.method || 'GET']);
  if (path === '/api/shopping/lists') return [{id:1, kind:'order'}];
  if (path === '/api/shopping?list_id=1') return [
    {id:1, product_id:10, label:'Milk', amount:1, done:0},
    {id:2, product_id:11, label:'Bread', amount:1, done:0},
    {id:3, label:'Candles', amount:1, done:0},
  ];
  if (path === '/api/pricing/stores') return [{store:'coles', enabled:1}];
  if (path.endsWith('/history')) return {stores:[], purchases:[]};
  if (path.startsWith('/api/pricing/products/')) return [{store:'coles', latest_check:{price:2}}];
  if (path === '/api/products') return [];
  if (fail) { fail = false; throw Error('offline'); }
  return {ok:true};
};
(async () => {
  const page = shoppingPage();
  await page.load();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.splitTotal, 4);
  const settled = calls.length;
  const [milk, bread, candles] = page.items;

  await page.toggle(milk);
  assert.equal(milk.done, true);
  await page.step(bread, 1);
  assert.equal(bread.amount, 2);
  assert.equal(page.splitTotal, 6);
  bread.amount = 5; await page.updateAmount(bread);
  await page.clearDone();
  assert.deepEqual(page.items.map(i => i.label), ['Bread', 'Candles']);
  await page.makeProduct(candles);
  assert.deepEqual(page.items.map(i => i.label), ['Bread']);
  await page.moveItem(bread, {store:'coles'});
  assert.deepEqual(page.items, []);

  // one request per tap, each for its own row; nothing fetched again and
  // no price blanks out while it happens
  assert.deepEqual(calls.slice(settled), [
    ['/api/shopping/1?list_id=1', 'PUT'],
    ['/api/shopping/2?list_id=1', 'PUT'],
    ['/api/shopping/2?list_id=1', 'PUT'],
    ['/api/shopping/done?list_id=1', 'DELETE'],
    ['/api/shopping/3/make-product?list_id=1', 'POST'],
    ['/api/products', 'GET'],
    ['/api/shopping/2/move?list_id=1', 'POST'],
  ]);

  // a failed tap puts that row back and then fetches the list once
  await page.load();
  await new Promise(resolve => setImmediate(resolve));
  const before = calls.length;
  fail = true;
  await page.toggle(page.items[0]);
  assert.equal(toasts.at(-1), 'offline');
  assert.equal(calls.slice(before).filter(([path]) => path === '/api/shopping?list_id=1').length, 1);
  assert.equal(page.items[0].done, 0);
  fail = true;
  const removed = page.items[1];
  await page.remove(removed);
  assert.ok(page.items.some(i => i.id === removed.id));
})().catch(e => {console.error(e); process.exit(1);});
''')

    def test_order_hero_from_the_compact_fixture(self):
        fixture = json.loads((ROOT / 'tests/fixtures/compact_order_tiles.json').read_text())
        self.run_logic('shopping.html', "const fixture = " + json.dumps(fixture) + r'''
const page = shoppingPage();
page.stores = ['aldi', 'coles', 'iga', 'woolworths'].map(store => ({store, enabled:1}));
page.items = fixture;
assert.equal(page.money(page.splitTotal), '$6.49');
assert.equal(page.coverageText, 'cheapest mix · 2 of 2 priced');
assert.deepEqual(page.storeRanking.map(t => [t.store, page.money(t.total), t.count]),
  [['coles', '$11.49', 2], ['aldi', '$18.99', 2], ['iga', '$4.00', 1], ['woolworths', '$10.99', 1]]);
// nobody has shopped yet: the saving is against the cheapest full basket
assert.equal(page.usualStore, null);
assert.equal(page.savingText, '$5.00 less than getting it all at Coles');
// the household mostly shops at Aldi, which prices the same two things
page.stores.find(s => s.store === 'aldi').bought = 9;
page.stores.find(s => s.store === 'coles').bought = 2;
assert.equal(page.usualStore, 'aldi');
assert.equal(page.savingText, '$12.50 less than getting it all at Aldi, where you usually shop');
// a usual store that can't price the whole mix isn't a fair comparison
page.stores.find(s => s.store === 'woolworths').bought = 20;
assert.equal(page.usualStore, 'woolworths');
assert.equal(page.savingText, '$5.00 less than getting it all at Coles');
''')

    def test_stores_report_how_often_each_was_shopped(self):
        from app import db as database
        from app.routes import pricing
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(database.SCHEMA)
        db.executescript("""
            INSERT INTO units(id,name) VALUES(1,'piece');
            INSERT INTO products(id,name,unit_id) VALUES(1,'Milk',1);
            INSERT INTO store_settings(store,enabled) VALUES('aldi',1),('coles',1);
            INSERT INTO order_history(product_id,amount,store) VALUES(1,1,'aldi'),(1,1,'aldi'),(1,1,'coles'),(1,1,NULL);
            INSERT INTO order_history(product_id,amount,store,created_at) VALUES(1,1,'coles',datetime('now','-400 days'));
        """)
        stores = {s['store']: s['bought'] for s in pricing.list_stores(db=db)}
        self.assertEqual(stores, {'aldi': 2, 'coles': 1})
