"""The stylesheet keeps one type scale, one accent and one set of store colours."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / 'app/static/style.css').read_text()
TEMPLATES = {p.name: p.read_text() for p in (ROOT / 'app/templates').glob('*.html')}


def rules(css):
    """(at-rule context, selector, body) for every rule, comments removed."""
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    found, stack, start = [], [], 0
    for i, ch in enumerate(css):
        if ch == '{':
            stack.append(css[start:i].strip())
            start = i + 1
        elif ch == '}':
            selector = stack.pop() if stack else ''
            body = css[start:i].strip()
            if not selector.startswith('@'):
                found.append((tuple(stack), ' '.join(selector.split()), body))
            start = i + 1
    return found


def declarations(prop):
    return [(sel, value.strip()) for _, sel, body in rules(CSS)
            for value in re.findall(r'(?:^|;)\s*' + prop + r'\s*:\s*([^;]+)', body)]


def token(name):
    return re.search(r'--' + name + r':\s*([^;]+);', CSS).group(1).strip()


class DesignSystem(unittest.TestCase):
    def test_type_scale_is_tokens_only_and_never_tiny(self):
        sizes = {name: token(name) for name in ('t-hero', 't-h1', 't-title', 't-body', 't-meta')}
        for name, value in sizes.items():
            self.assertRegex(value, r'^\d*\.?\d+rem$', name)
            self.assertGreaterEqual(float(value[:-3]), .8, name)
        self.assertGreater(float(sizes['t-hero'][:-3]), float(sizes['t-h1'][:-3]))
        for selector, value in declarations('font-size'):
            self.assertRegex(value, r'^var\(--t-(hero|h1|title|body|meta)\)$', selector)
        self.assertNotRegex(CSS, r'font:\s*\d')

    def test_one_self_hosted_font(self):
        faces = re.findall(r'@font-face\s*\{([^}]*)\}', CSS)
        self.assertTrue(faces)
        for face in faces:
            self.assertIn('Atkinson Hyperlegible Next', face)
            source = re.search(r'url\("([^"]+)"\)', face).group(1)
            self.assertFalse(source.startswith(('http:', 'https:', '//')))
            self.assertTrue((ROOT / 'app/static' / source).is_file(), source)
        self.assertTrue((ROOT / 'app/static/fonts/OFL.txt').is_file())
        self.assertTrue(token('font').startswith('"Atkinson Hyperlegible Next"'))
        self.assertNotIn('Trebuchet', CSS)
        self.assertIn('fonts/atkinson-hyperlegible-next-latin.woff2', TEMPLATES['base.html'])

    def test_shadows_are_kept_for_floating_things(self):
        shadows = declarations('box-shadow')
        self.assertLessEqual(len(shadows), 2, shadows)
        floating = ' '.join(sel for sel, value in shadows if 'shadow-float' in value)
        self.assertIn('.modal', floating)
        for flat in ('.card', '.recipe-card', '.week .day', '.topbar'):
            self.assertNotIn(flat + ',', floating + ',')

    def test_each_selector_is_defined_once(self):
        seen = {}
        for context, selector, _ in rules(CSS):
            key = (context, selector)
            self.assertNotIn(key, seen, f'{selector} is defined twice in {context or "the top level"}')
            seen[key] = True

    def test_dead_classes_are_gone(self):
        dead = ('btn', 'idea-grid', 'idea-grid-wrap', 'numeric', 'ok-btn', 'product-suggestions',
                'add-product-search', 'special-product-results', 'special-review', 'substitute-mark',
                'summary-divider', 'sr-only', 'spacer')
        for name in dead:
            self.assertNotRegex(CSS, r'\.' + re.escape(name) + r'(?![\w-])', name)
            for page, html in TEMPLATES.items():
                self.assertNotRegex(html, r'class="[^"]*(?<![\w-])' + re.escape(name) + r'(?![\w-])', (page, name))
        # classes the templates use but nothing styled are styled now, or gone
        for name in ('eyebrow', 'special-search', 'special-pagination'):
            if any(name in html for html in TEMPLATES.values()):
                self.assertRegex(CSS, r'\.' + name + r'\b')
        self.assertNotIn('var(--radius)', CSS)

    def test_store_colours_are_shared_and_distinct(self):
        stores = ('woolworths', 'coles', 'aldi', 'iga')
        colours = {store: token('store-' + store).lower() for store in stores}
        self.assertEqual(len(set(colours.values())), 4)
        for signal in ('accent', 'warn', 'ok', 'bad'):
            self.assertNotIn(token(signal).lower(), colours.values(), signal)
        for store in stores:
            colour = [body for _, selector, body in rules(CSS) if f'.store-chip[data-store="{store}"]' in selector]
            self.assertEqual(colour, [f'--sc: var(--store-{store});'], store)
            # the cheapest price in each order row and the store ranking share it
            self.assertTrue(any(f'.best-price[data-store="{store}"]' in selector and f'--store-{store}' in body
                                for _, selector, body in rules(CSS)), store)
        chart = (ROOT / 'app/static/app.js').read_text()
        palette = re.search(r'const historyStoreColours = \{([^}]*)\}', chart).group(1)
        for store in stores:
            self.assertIn(f"{store}:'var(--store-{store})'", palette)
        self.assertNotRegex(palette, r'#[0-9a-fA-F]{3,6}')

    def test_accent_is_not_decoration(self):
        for _, selector, body in rules(CSS):
            if 'var(--accent)' not in body:
                continue
            self.assertNotRegex(selector, r'(^|[ ,])(a|h1|\.stars|\.star-btn|summary)\b(?![\w-])', selector)
            if selector in ('.topbar .nav.on', '.seg button.on, .tabs button.on'):
                self.assertNotIn('background: var(--accent)', body)

    def test_ui_icons_are_svg_not_emoji(self):
        for page, html in TEMPLATES.items():
            for glyph in ('\U0001F50D', '\U0001F9FA', '＋', '✕'):
                self.assertNotIn(glyph, html, (page, glyph))
        icons = TEMPLATES['_icons.html']
        for name in ('search', 'plus', 'close', 'more'):
            self.assertIn(f"name == '{name}'", icons)
        self.assertIn('aria-hidden="true"', icons)


if __name__ == '__main__':
    unittest.main()
