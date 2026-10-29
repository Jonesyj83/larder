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


if __name__ == '__main__':
    unittest.main()
