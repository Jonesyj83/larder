"""Smaller screen fixes: act where you are, one place for each setting, no lost drafts."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / 'app/static/app.js').read_text()


def template(name):
    return (ROOT / 'app/templates' / name).read_text()


def script(name, index=0):
    return re.findall(r'<script>(.*?)</script>', template(name), re.S)[index]


def run_node(source):
    result = subprocess.run(['node'], input=source, text=True, capture_output=True, timeout=15)
    return result.returncode, result.stderr


class ReviewFixes(unittest.TestCase):
    def run_js(self, source):
        code, stderr = run_node("const assert = require('node:assert/strict');\n" + source)
        self.assertEqual(code, 0, stderr)

    def test_use_by_rows_can_be_used_or_binned_in_place(self):
        html = template('expiring.html')
        row = html.split('{% macro dated_row(cls) %}')[1].split('{% endmacro %}')[0]
        self.assertIn("$dispatch('stock-modal', {product_id: s.product_id, mode: 'consume'})", row)
        self.assertIn("$dispatch('stock-modal', {product_id: s.product_id, mode: 'consume', spoiled: true})", row)
        for cls in ('bad', 'warn', 'ok'):
            self.assertIn("{{ dated_row('%s') }}" % cls, html)
        self.assertIn('{% include "_stock_modal.html" %}', html)
        self.assertIn('@stock-changed.window="load()"', html)
        # "Fine for now" repeats the kitchen, so it starts folded away
        fresh = html.split('<template x-if="fresh.length">')[1].split('</template>\n    </template>')[0]
        self.assertIn('<details class="fresh-group">', fresh)
        self.assertNotIn('<details class="fresh-group" open', fresh)

    def test_scan_mode_sits_under_the_camera_and_the_engine_lives_in_settings(self):
        scan = template('scan.html')
        content = scan.split('{% block content %}')[1]
        camera = content.index('class="scanner"')
        mode = content.index('class="seg seg-wide scan-mode"')
        self.assertLess(camera, mode)
        self.assertLess(mode, content.index('class="space-top row toolbar"'))
        self.assertNotIn('zxing (QR', scan)
        self.assertNotIn('saveEngine', scan)
        self.assertNotIn('class="tabs"', content.split('class="scanner"')[0])
        settings = template('settings.html')
        self.assertIn('<summary>Barcode scanner</summary>', settings)
        self.assertIn('x-model="scanner" @change="saveScanner()"', settings)
        self.run_js("""
const saved = {};
const localStorage = {getItem: key => saved[key] ?? null, setItem: (key, value) => { saved[key] = value; }};
const window = {};
const toasts = [];
const toast = message => toasts.push(message), oops = e => { throw e; };
const api = async path => [];
const preferences = () => ({});
""" + script('settings.html').replace("'{{ user.portion_size }}'", "'regular'")
            .replace("{{ 'true' if user.is_admin else 'false' }}", 'false') + """
(async () => {
  const page = settingsPage();
  await page.init();
  // no built-in detector on this browser: the other scanner is the one in use
  assert.equal(page.hasNativeScanner, false);
  assert.equal(page.scanner, 'zxing');
  page.scanner = 'native';
  page.saveScanner();
  assert.equal(saved['larder.scanEngine'], 'native');
  assert.deepEqual(toasts, ['Saved']);
  const again = settingsPage();
  await again.init();
  assert.equal(again.scanner, 'native');
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_recipes_are_text_rows_and_delete_is_kept_apart(self):
        html = template('recipes.html')
        listing = html.split('<div class="recipe-list">')[1].split('</div>')[0]
        self.assertIn('class="recipe-row"', listing)
        # a photo only when there is one, never an empty strip
        self.assertIn('<template x-if="r.picture"><img class="recipe-photo"', listing)
        self.assertIn('<span class="recipe-state ok" x-show="r.can_make">can make</span>', listing)
        for gone in ('recipe-card', 'recipe-thumb', 'recipe-grid'):
            self.assertNotIn(gone, html)
            self.assertNotIn('.' + gone, (ROOT / 'app/static/style.css').read_text())
        actions = html.split('class="space-top row recipe-actions">')[1].split('</div>')[0]
        self.assertTrue(actions.strip().startswith('<button class="primary"'))
        self.assertNotIn('remove()', actions)
        self.assertNotIn('edit(current)', actions)
        menu = html.split('<summary aria-label="Recipe options"')[1].split('</details>')[0]
        self.assertLess(menu.index('edit(current)'), menu.index('class="danger"'))
        self.assertIn('remove()', menu)

    def test_meal_plan_folds_empty_days_and_finds_today(self):
        html = template('mealplan.html')
        self.assertIn("meals.some(m => m.day === d) ? '' : 'is-empty'", html)
        css = (ROOT / 'app/static/style.css').read_text()
        phone = css.split('@media (max-width: 800px) {')[1].split('\n}')[0]
        self.assertIn('.week .day.is-empty .empty-state { display: none; }', phone)
        self.run_js("""
let narrow = true;
const window = {matchMedia: () => ({matches: narrow})};
const scrolled = [];
const today = () => '2026-10-12', addDays = (iso, n) => iso, saveRequestId = () => 'r';
""" + script('mealplan.html').replace('{{ user.id }}', '1') + """
const page = planPage();
page.$el = {querySelector: selector => selector === '.week .day.today' ? {scrollIntoView: options => scrolled.push(options)} : null};
page.showToday();
assert.deepEqual(scrolled, [{block: 'start'}]);
narrow = false;
page.showToday();
assert.equal(scrolled.length, 1);
""")

    def test_editors_and_dialogs_announce_themselves_and_take_focus(self):
        dialogs = {
            '_stock_modal.html': 'stock-modal-title',
            'products.html': 'product-editor-title',
            'recipes.html': 'recipe-editor-title',
            'mealplan.html': 'meal-editor-title',
        }
        for page, title in dialogs.items():
            html = template(page)
            opening = next(line for line in html.splitlines() if 'aria-labelledby="%s"' % title in line)
            self.assertIn('role="dialog"', opening, page)
            self.assertIn('aria-modal="true"', opening, page)
            self.assertIn('focusFirst($el)', opening, page)
            self.assertIn('id="%s"' % title, html, page)
        cook = next(line for line in template('recipes.html').splitlines() if 'aria-labelledby="cook-title"' in line)
        self.assertIn('role="dialog"', cook)
        self.assertIn('focusFirst($el)', cook)
        # the first meaningful field, not the Purchase/Consume tabs above it
        self.assertIn('x-model.number="amount" required data-first', template('_stock_modal.html'))
        base = template('base.html')
        toast = base.split('role="status"')[1].split('</div>\n</div>')[0]
        self.assertIn('class="toast"', toast)
        self.run_js("""
const focused = [];
const node = name => ({name, focus() { focused.push(name); }});
""" + '//' + APP_JS.split('// Editors keep a copy')[1] + """
focusFirst({querySelector: selector => selector.startsWith('[data-first]') ? node('amount') : null});
assert.deepEqual(focused, ['amount']);
""")

    def test_a_stray_backdrop_tap_does_not_lose_an_edited_draft(self):
        for page, close in (('recipes.html', 'dismissForm()'), ('products.html', 'dismissForm()'), ('mealplan.html', 'dismissMeal()')):
            self.assertIn('@click.self="%s"' % close, template(page), page)
        helpers = 'function selectIngredient' + APP_JS.split('function selectIngredient')[1]
        prelude = """
const window = {};
let answer = false, asked = 0;
const confirm = () => { asked++; return answer; };
const api = async () => ({});
const today = () => '2026-10-12', addDays = (iso, n) => iso, oops = e => { throw e; }, toast = () => {};
""" + helpers
        self.run_js(prelude + script('recipes.html') + """
const page = recipesPage();
page.edit(null);
page.dismissForm();
assert.equal(page.form, null);
assert.equal(asked, 0);
page.edit(null);
page.form.name = 'Lamb shanks';
page.dismissForm();
assert.equal(asked, 1);
assert.equal(page.form.name, 'Lamb shanks');
answer = true;
page.dismissForm();
assert.equal(page.form, null);
""")
        self.run_js(prelude + script('mealplan.html').replace('{{ user.id }}', '1') + """
const page = planPage();
page.household = [{id: 1, factor: 1}];
page.openAdd('2026-10-13');
page.dismissMeal();
assert.equal(page.adding, null);
page.openAdd('2026-10-13');
page.adding.note = 'Leftovers';
page.dismissMeal();
assert.equal(page.adding.note, 'Leftovers');
assert.equal(asked, 1);
""")
        self.run_js(prelude + script('products.html') + """
(async () => {
  const page = productsPage();
  page.units = [{id: 1, name: 'piece'}];
  await page.edit(null);
  // a new picture saves straight away, so it is not a draft to lose
  page.form.picture = 'new.jpg';
  page.dismissForm();
  assert.equal(page.form, null);
  await page.edit(null);
  page.form.notes = 'The good one';
  page.dismissForm();
  assert.equal(page.form.notes, 'The good one');
  assert.equal(asked, 1);
})().catch(e => { console.error(e); process.exit(1); });
""")


if __name__ == '__main__':
    unittest.main()
