import json
import sqlite3
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db as database
from scripts.aldi_catalogue_crawl import crawl, without_parents, PAGE_SIZE

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def product(item_id, name, price=1.0):
    return {"item_id": item_id, "name": name, "brand": "", "size": "1kg",
            "price": price, "was_price": None, "unit_price": None, "unit_measure": ""}


class AldiCatalogueCrawl(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(database.SCHEMA)
        self.addCleanup(self.db.close)

    def test_a_category_page_is_captured_whole_in_a_single_pass(self):
        def fetch(category, page):
            items = [product(str(i), f"Item {i}") for i in range(5)]
            return items, len(items)
        result = crawl(self.db, categories=["/products/fresh/k/1"], delay=0, fetch=fetch, sleep=lambda s: None, log=lambda *a: None)
        self.assertEqual(result["products"], 5)
        self.assertFalse(result["blocked"])
        row = self.db.execute("SELECT done FROM aldi_crawl_progress WHERE category='/products/fresh/k/1'").fetchone()
        self.assertEqual(row["done"], 1)

    def test_every_run_appends_a_history_row_instead_of_only_overwriting(self):
        def fetch(category, page):
            return [product("1", "Bananas", price=2.0)], 1
        crawl(self.db, categories=["/products/fresh/k/1"], delay=0, fetch=fetch, sleep=lambda s: None, log=lambda *a: None)
        def fetch2(category, page):
            return [product("1", "Bananas", price=2.5)], 1
        self.db.execute("UPDATE aldi_crawl_progress SET next_page=1, done=0 WHERE category='/products/fresh/k/1'")
        self.db.commit()
        crawl(self.db, categories=["/products/fresh/k/1"], delay=0, fetch=fetch2, sleep=lambda s: None, log=lambda *a: None)
        prices = [r["price"] for r in self.db.execute(
            "SELECT price FROM aldi_catalogue_history WHERE item_id='1' ORDER BY id").fetchall()]
        self.assertEqual(prices, [2.0, 2.5])
        latest = self.db.execute("SELECT price FROM aldi_catalogue WHERE item_id='1'").fetchone()
        self.assertEqual(latest["price"], 2.5)

    def test_discovers_real_categories_and_shares_one_session_when_not_overridden(self):
        from unittest.mock import patch, MagicMock
        from app.pricing import stores
        fake_session = MagicMock()
        with patch.object(stores, 'client', return_value=fake_session), \
             patch.object(stores, '_categories', return_value=["/products/fresh/k/1"]) as cats, \
             patch.object(stores, 'browse_aldi_category', return_value=([], 0)) as browse:
            crawl(self.db, delay=0, sleep=lambda s: None, log=lambda *a: None)
        cats.assert_called_once_with(fake_session)
        browse.assert_called_once_with("/products/fresh/k/1", session=fake_session)
        fake_session.close.assert_called_once()


class CrossListedProducts(unittest.TestCase):
    """Aldi lists a product under more than one category in the same pass."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(database.SCHEMA)
        self.addCleanup(self.db.close)

    def crawl(self, pages, categories=("/products/a/k/1", "/products/b/k/2")):
        def fetch(category, page):
            found = pages[category]
            if isinstance(found, Exception):
                raise found
            return found, len(found)
        return crawl(self.db, categories=list(categories), delay=0, fetch=fetch, sleep=lambda s: None,
                     log=lambda *a: None, max_retries=1)

    def history(self, item_id="1"):
        return [tuple(r) for r in self.db.execute(
            "SELECT price FROM aldi_catalogue_history WHERE item_id=? ORDER BY id", (item_id,))]

    def category(self, item_id="1"):
        return self.db.execute("SELECT category FROM aldi_catalogue WHERE item_id=?", (item_id,)).fetchone()[0]

    def test_a_product_in_two_categories_is_written_once_and_keeps_the_first(self):
        result = self.crawl({"/products/a/k/1": [product("1", "Oats"), product("2", "Rice")],
                             "/products/b/k/2": [product("1", "Oats"), product("3", "Tea")]})
        self.assertEqual(self.history(), [(1.0,)])
        self.assertEqual(self.category(), "/products/a/k/1")
        classification = json.loads(self.db.execute(
            "SELECT classification FROM aldi_catalogue WHERE item_id='1'").fetchone()[0])
        self.assertEqual(classification["retailer"]["category"], "/products/a/k/1")
        self.assertEqual(result["products"], 3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM aldi_catalogue_history").fetchone()[0], 3)

    def test_a_price_that_changed_between_the_two_is_still_recorded(self):
        self.crawl({"/products/a/k/1": [product("1", "Oats", 2.0)], "/products/b/k/2": [product("1", "Oats", 1.5)]})
        self.assertEqual(self.history(), [(2.0,), (1.5,)])
        self.assertEqual(self.category(), "/products/a/k/1")

    def test_the_next_pass_still_records_an_unchanged_price(self):
        # One row per pass is what the usual price and the fake-special check
        # are worked out from, so an unchanged week is still written.
        pages = {"/products/a/k/1": [product("1", "Oats")], "/products/b/k/2": [product("1", "Oats")]}
        self.crawl(pages)
        self.db.execute("UPDATE crawl_passes SET started_at=datetime('now','-1 hour')")
        self.db.execute("UPDATE aldi_catalogue SET updated_at=datetime('now','-2 hours')")
        self.crawl(pages)
        self.assertEqual(self.history(), [(1.0,), (1.0,)])

    def test_a_pass_finished_by_a_later_run_does_not_write_it_again(self):
        self.crawl({"/products/a/k/1": [product("1", "Oats")], "/products/b/k/2": ValueError("blocked")})
        self.db.execute("UPDATE crawl_passes SET started_at=datetime('now','-1 hour')")
        result = self.crawl({"/products/a/k/1": AssertionError("finished last run"),
                             "/products/b/k/2": [product("1", "Oats"), product("3", "Tea")]})
        self.assertTrue(result["complete"])
        self.assertEqual(self.history(), [(1.0,)])
        self.assertEqual(self.category(), "/products/a/k/1")
        self.assertEqual(result["products"], 1)


class ParentCategories(unittest.TestCase):
    def setUp(self):
        # Aldi's own navigation, as the crawl last fetched it.
        self.live = json.loads((FIXTURES / "aldi_categories.json").read_text())

    def test_parents_with_listed_children_are_dropped_from_the_real_list(self):
        kept = without_parents(self.live)
        dropped = sorted(set(self.live) - set(kept))
        self.assertEqual(len(dropped), 16)
        self.assertIn("/products/pantry/k/970000000", dropped)
        self.assertIn("/products/baby/k/1030000000", dropped)
        self.assertIn("/products/baby/baby-food/k/1111111236", kept)
        for parent in dropped:
            stem = parent.split("/k/")[0] + "/"
            self.assertTrue(any(child.startswith(stem) for child in kept), parent)
        for category in kept:
            stem = category.split("/k/")[0] + "/"
            self.assertFalse(any(other.startswith(stem) for other in kept if other != category), category)

    def test_a_category_without_children_is_kept(self):
        self.assertEqual(without_parents(["/products/a/k/1", "/products/ab/k/2", "/products/a/b/k/3"]),
                         ["/products/ab/k/2", "/products/a/b/k/3"])

    def test_the_crawl_walks_only_the_children(self):
        from unittest.mock import patch, MagicMock
        from app.pricing import stores
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(database.SCHEMA)
        self.addCleanup(db.close)
        with patch.object(stores, "client", return_value=MagicMock()), \
             patch.object(stores, "_categories", return_value=self.live), \
             patch.object(stores, "browse_aldi_category", return_value=([], 0)) as browse:
            crawl(db, delay=0, sleep=lambda s: None, log=lambda *a: None)
        walked = {call.args[0] for call in browse.call_args_list}
        self.assertEqual(walked, set(without_parents(self.live)))
        self.assertNotIn("/products/pantry/k/970000000", walked)


if __name__ == "__main__":
    unittest.main()
