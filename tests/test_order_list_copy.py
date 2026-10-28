"""Things added from recipes, the meal plan and the kitchen land on the Order
list, and the wording has to say so."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OrderListCopy(unittest.TestCase):
    def test_actions_that_add_to_the_order_list_say_so(self):
        for page in ('stock', 'recipes', 'mealplan'):
            html = (ROOT / f'app/templates/{page}.html').read_text()
            self.assertNotRegex(html, r'(?i)(to|on) (the )?shopping list', page)
            self.assertIn('Order list', html, page)
        self.assertIn("toast(orderListAdded(r.added)", (ROOT / 'app/templates/recipes.html').read_text())
        self.assertIn("toast(orderListAdded(r.added))", (ROOT / 'app/templates/mealplan.html').read_text())

    def test_order_list_toast_wording(self):
        script = (ROOT / 'app/static/app.js').read_text()
        helper = re.search(r'function orderListAdded\(n\) \{.*?\n\}', script, re.S).group(0)
        program = helper + """
const assert = require('node:assert/strict');
assert.equal(orderListAdded(1), 'Added 1 item to the Order list');
assert.equal(orderListAdded(3), 'Added 3 items to the Order list');
assert.equal(orderListAdded(0), 'Already on the Order list');
"""
        result = subprocess.run(['node'], input=program, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
