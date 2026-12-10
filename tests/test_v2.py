"""The v2 app: pantry, list, meals, shop plan, receipts."""
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

_tmp = tempfile.mkdtemp()
os.environ["LARDER_DATA"] = _tmp

from fastapi.testclient import TestClient  # noqa: E402

from app import db as database, receipts  # noqa: E402
from app.main import app  # noqa: E402

HOUSEHOLD = ("list", "meal_items", "meals", "order_history", "receipts", "store_price_checks",
             "product_store_links", "products", "settings")


def seed_catalogue(conn):
    """Milk and bread at three stores, with a few weeks of history."""
    rows = {
        "coles": [(1, "Coles Full Cream Milk", "Coles", "3L", 4.65), (2, "Coles White Bread Loaf", "Coles", "650g", 2.80)],
        "woolworths": [(11, "Woolworths Full Cream Milk", "Woolworths", "3L", 4.70), (12, "Woolworths White Sandwich Bread", "Woolworths", "700g", 2.70)],
        "aldi": [("a1", "Farmdale Full Cream Milk", "FARMDALE", "3L", 4.29), ("a2", "Bakers Life White Bread", "BAKERS LIFE", "650g", 2.99)],
    }
    keys = {"coles": "coles_id", "woolworths": "stockcode", "aldi": "item_id"}
    for store, items in rows.items():
        key = keys[store]
        for item_id, name, brand, size, price in items:
            conn.execute(f"INSERT OR REPLACE INTO {store}_catalogue({key},name,brand,size,price,updated_at) VALUES(?,?,?,?,?,datetime('now'))",
                         (item_id, name, brand, size, price))
            conn.execute(f"DELETE FROM {store}_catalogue_history WHERE {key}=?", (item_id,))
            for weeks in range(5, 0, -1):
                conn.execute(f"INSERT INTO {store}_catalogue_history({key},price,checked_at) VALUES(?,?,datetime('now',?))",
                             (item_id, price, f"-{weeks * 7} days"))
    conn.commit()


class V2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(app, headers={"X-Requested-With": "test"})
        r = cls.c.post("/api/login", json={"username": "justin", "password": "secret1"})
        assert r.status_code == 200, r.text
        conn = database.connect()
        seed_catalogue(conn)
        conn.close()

    def setUp(self):
        conn = database.connect()
        for t in HOUSEHOLD:
            conn.execute(f"DELETE FROM {t}")
        conn.execute("UPDATE store_settings SET enabled=1")
        conn.execute("UPDATE store_settings SET enabled=0 WHERE store='iga'")
        conn.commit()
        conn.close()

    def ok(self, r):
        self.assertLess(r.status_code, 300, r.text)
        return r.json()

    def add(self, name, **kw):
        return self.ok(self.c.post("/api/products", json={"name": name, **kw}))["id"]

    def pantry(self):
        return {p["name"]: p for p in self.ok(self.c.get("/api/pantry"))}

    # ---- basics

    def test_pages_render_and_need_login(self):
        for path in ("/", "/list", "/meals", "/prices", "/import", "/settings"):
            self.assertEqual(self.c.get(path).status_code, 200, path)
        anon = TestClient(app)
        self.assertIn("/login", anon.get("/", follow_redirects=False).headers["location"])
        self.assertEqual(anon.get("/api/pantry").status_code, 401)

    def test_writes_need_the_app_header(self):
        anon = TestClient(app)
        anon.cookies = self.c.cookies
        self.assertEqual(anon.post("/api/products", json={"name": "Milk"}).status_code, 403)

    def test_new_items_get_matched_and_priced(self):
        pid = self.add("Milk")
        prices = self.ok(self.c.get(f"/api/prices/{pid}"))
        self.assertEqual(prices["stores"]["aldi"]["price"], 4.29)
        self.assertEqual(prices["stores"]["coles"]["price"], 4.65)
        self.assertTrue(prices["history"]["series"])

    # ---- pantry and list

    def test_staple_goes_on_list_when_low_and_off_when_got(self):
        pid = self.add("Milk", staple=True)
        self.ok(self.c.patch(f"/api/products/{pid}", json={"status": "low"}))
        plan = self.ok(self.c.get("/api/list"))
        self.assertEqual([i["name"] for i in plan["items"]], ["Milk"])
        self.assertEqual(plan["items"][0]["reason"], "staple")
        self.ok(self.c.patch(f"/api/products/{pid}", json={"status": "got"}))
        self.assertEqual(self.ok(self.c.get("/api/list"))["items"], [])

    def test_new_staple_that_is_out_goes_on_list(self):
        self.add("Eggs", status="out", staple=True)
        self.assertEqual([i["name"] for i in self.ok(self.c.get("/api/list"))["items"]], ["Eggs"])

    def test_non_staple_low_does_not_add_itself(self):
        pid = self.add("Bread")
        self.ok(self.c.patch(f"/api/products/{pid}", json={"status": "out"}))
        self.assertEqual(self.ok(self.c.get("/api/list"))["items"], [])

    def test_adding_something_you_have_asks_first(self):
        self.add("Milk")
        r = self.ok(self.c.post("/api/list", json={"name": "milk"}))
        self.assertTrue(r["have"])
        self.assertEqual(self.ok(self.c.get("/api/list"))["items"], [])
        self.ok(self.c.post("/api/list", json={"name": "milk", "force": True}))
        self.assertEqual(len(self.ok(self.c.get("/api/list"))["items"]), 1)
        self.assertEqual(self.pantry()["Milk"]["status"], "low")

    def test_ticking_marks_got(self):
        self.ok(self.c.post("/api/list", json={"name": "Bread"}))
        item = self.ok(self.c.get("/api/list"))["items"][0]
        self.ok(self.c.patch(f"/api/list/{item['id']}", json={"done": True}))
        self.assertEqual(self.pantry()["Bread"]["status"], "got")
        plan = self.ok(self.c.get("/api/list"))
        self.assertEqual(plan["items"], [])
        self.assertEqual([d["name"] for d in plan["done"]], ["Bread"])
        self.ok(self.c.post("/api/list/clear-done"))
        self.assertEqual(self.ok(self.c.get("/api/list"))["done"], [])

    # ---- meals

    def test_meal_plan_skips_what_you_have(self):
        self.add("Mince")  # got
        meal = self.ok(self.c.post("/api/meals", json={"name": "spag bol", "items": ["Mince", "Pasta", "Pasta sauce"]}))
        r = self.ok(self.c.post("/api/meals/plan", json={"meal_ids": [meal["id"]]}))
        self.assertEqual(r["added"], ["Pasta", "Pasta sauce"])
        self.assertEqual(r["have"], ["Mince"])
        items = self.ok(self.c.get("/api/list"))["items"]
        self.assertEqual({i["reason"] for i in items}, {"Spag bol"})

    def test_meal_names_are_unique(self):
        self.ok(self.c.post("/api/meals", json={"name": "Tacos"}))
        self.assertEqual(self.c.post("/api/meals", json={"name": "tacos"}).status_code, 400)

    # ---- shop plan

    def test_plan_picks_cheapest_and_skips_second_stop_under_threshold(self):
        self.ok(self.c.post("/api/woolies-discount", json={"used": True}))
        for name in ("Milk", "Bread"):
            self.ok(self.c.post("/api/list", json={"name": name}))
        plan = self.ok(self.c.get("/api/list"))
        # Aldi 4.29+2.99=7.28, Coles 7.45, Woolies 7.40; best split saves pennies
        self.assertEqual(plan["pick"]["stores"], ["aldi"])
        self.assertEqual(plan["pick"]["total"], 7.28)

    def test_plan_takes_second_stop_when_worth_it(self):
        self.ok(self.c.post("/api/woolies-discount", json={"used": True}))
        self.ok(self.c.put("/api/settings", json={"second_stop_min": 0}))
        for name in ("Milk", "Bread"):
            self.ok(self.c.post("/api/list", json={"name": name}))
        plan = self.ok(self.c.get("/api/list"))
        self.assertEqual(sorted(plan["pick"]["stores"]), ["aldi", "woolworths"])
        self.assertEqual(plan["pick"]["total"], round(4.29 + 2.70, 2))

    def test_woolies_discount_counts_until_used(self):
        for name in ("Milk", "Bread"):
            self.ok(self.c.post("/api/list", json={"name": name, "qty": 10}))
        plan = self.ok(self.c.get("/api/list"))
        # Woolies 74.00 less 10% = 66.60 beats Aldi 72.80
        self.assertEqual(plan["pick"]["stores"], ["woolworths"])
        self.assertEqual(plan["pick"]["total"], 66.60)
        self.ok(self.c.post("/api/woolies-discount", json={"used": True}))
        self.assertEqual(self.ok(self.c.get("/api/list"))["pick"]["stores"], ["aldi"])

    def test_woolies_discount_is_capped_at_50(self):
        from app.larder import _plan_cost
        self.assertEqual(_plan_cost([("woolworths", 800.0)], 0.1), (750.0, 50.0))

    def test_disabled_store_left_out(self):
        self.ok(self.c.put("/api/settings", json={"stores": {"aldi": {"enabled": False}}}))
        self.ok(self.c.post("/api/list", json={"name": "Milk"}))
        plan = self.ok(self.c.get("/api/list"))
        self.assertNotIn("aldi", [s["stores"][0] for s in plan["singles"]])

    # ---- receipts

    WOOLIES = """WOOLWORTHS
Piara Waters
TAX INVOICE ABN 88 000 014 675
WW FULL CREAM MILK 3L          4.70
WW WHITE BREAD 700G            2.70
BANANAS CAVENDISH
0.854 kg NET @ $3.90/kg        3.33
DORITOS CHEESE SUPREME
2 @ $3.50 each                 7.00
  Promotional price           -1.00
EVERYDAY EXTRA DISCOUNT        -1.67
SUBTOTAL                       16.73
TOTAL                          15.06
EFTPOS                         15.06
12/12/2026 10:41
"""

    def test_parse_woolies_text(self):
        r = receipts.parse_text(self.WOOLIES)
        self.assertEqual(r["store"], "woolworths")
        self.assertEqual(r["date"], "2026-12-12")
        self.assertEqual(r["total"], 15.06)
        self.assertTrue(r["discount_10"])
        got = [(l["raw"], l["qty"], l["price"]) for l in r["lines"]]
        self.assertEqual(got, [("WW FULL CREAM MILK 3L", 1, 4.70), ("WW WHITE BREAD 700G", 1, 2.70),
                               ("BANANAS CAVENDISH", 1, 3.33), ("DORITOS CHEESE SUPREME", 2, 6.00)])

    def test_parse_coles_and_aldi_layouts(self):
        coles = "Coles Supermarkets\nCOLES MILK FULL CREAM 3L   $4.65\nCOLES BREAD WHITE   $2.80\nTotal $7.45\n03/12/26"
        r = receipts.parse_text(coles)
        self.assertEqual((r["store"], r["date"], len(r["lines"]), r["total"]), ("coles", "2026-12-03", 2, 7.45))
        aldi = "ALDI STORES\nFarmdale Milk 3L        4.29 A\nBakers Life Bread       2.99 A\nTOTAL 7.28\n"
        r = receipts.parse_text(aldi)
        self.assertEqual([l["price"] for l in r["lines"]], [4.29, 2.99])

    def test_html_e_receipt(self):
        html = b"<html><body><table><tr><td>Coles Milk 3L</td><td>$4.65</td></tr><tr><td>Bananas</td><td>$2.10</td></tr></table>coles.com.au</body></html>"
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            r = self.ok(self.c.post("/api/receipts/read", files={"file": ("receipt.html", html, "text/html")}))
        self.assertEqual(r["how"], "python")
        self.assertEqual([l["price"] for l in r["lines"]], [4.65, 2.10])

    def test_pdf_receipt(self):
        from reportlab.pdfgen import canvas
        buf = io.BytesIO()
        pdf = canvas.Canvas(buf)
        for n, line in enumerate(self.WOOLIES.splitlines()):
            pdf.drawString(40, 800 - n * 14, line)
        pdf.save()
        r = self.ok(self.c.post("/api/receipts/read", files={"file": ("r.pdf", buf.getvalue(), "application/pdf")}))
        self.assertEqual(len(r["lines"]), 4)
        self.assertEqual(r["store"], "woolworths")

    def test_photo_without_key_says_so(self):
        r = self.c.post("/api/receipts/read", files={"file": ("r.jpg", b"\xff\xd8\xff fake", "image/jpeg")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("API key", r.json()["detail"])

    def test_photo_goes_to_claude_with_key(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (3000, 4000), "white").save(buf, "JPEG")
        reply = {"content": [{"type": "text", "text": '{"store":"coles","date":"2026-12-01","total":4.65,'
                              '"discount_10":false,"lines":[{"raw":"CL MLK FC 3L","name":"Full cream milk","qty":1,"price":4.65}]}'}]}

        class Resp:
            status_code = 200
            def json(self):
                return reply
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}), patch("app.receipts.httpx.post", return_value=Resp()) as post:
            r = self.ok(self.c.post("/api/receipts/read", files={"file": ("r.jpg", buf.getvalue(), "image/jpeg")}))
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["messages"][0]["content"][0]["type"], "image")
        self.assertEqual(r["lines"][0]["name"], "Full cream milk")
        self.assertEqual(r["how"], "claude")

    def test_lines_point_at_existing_items(self):
        self.add("Milk")
        lines = receipts.suggest(database.connect(), [{"raw": "WW FULL CREAM MILK 3L", "qty": 1, "price": 4.7},
                                                      {"raw": "WW BBQ SAUCE 500ML", "qty": 1, "price": 3}])
        self.assertIsNotNone(lines[0]["product_id"])
        self.assertEqual(lines[0]["name"], "Milk")
        self.assertIsNone(lines[1]["product_id"])
        self.assertEqual(lines[1]["name"], "Bbq sauce")

    def test_confirm_marks_got_records_paid_and_uses_discount(self):
        self.ok(self.c.post("/api/list", json={"name": "Milk"}))
        r = self.ok(self.c.post("/api/receipts/confirm", json={
            "store": "woolworths", "date": date.today().isoformat(), "total": 7.4, "discount_10": True,
            "lines": [{"name": "Milk", "raw": "WW FULL CREAM MILK 3L", "qty": 2, "price": 9.40},
                      {"name": "Bread", "raw": "WW WHITE BREAD", "qty": 1, "price": 2.70}]}))
        self.assertEqual(r["items"], 2)
        pantry = self.pantry()
        self.assertEqual((pantry["Milk"]["status"], pantry["Bread"]["status"]), ("got", "got"))
        plan = self.ok(self.c.get("/api/list"))
        self.assertEqual(plan["items"], [])
        self.assertTrue(plan["discount_used"])
        paid = self.ok(self.c.get(f"/api/prices/{pantry['Milk']['id']}"))["history"]["paid"]
        self.assertEqual(paid[0]["price"], 4.70)
        # next time the same printed line goes straight to the same item
        again = receipts.suggest(database.connect(), [{"raw": "WW WHITE BREAD", "qty": 1, "price": 2.7}])
        self.assertEqual(again[0]["product_id"], pantry["Bread"]["id"])
        receipts_list = self.ok(self.c.get("/api/receipts"))
        self.ok(self.c.delete(f"/api/receipts/{receipts_list[0]['id']}"))
        self.assertEqual(self.ok(self.c.get(f"/api/prices/{pantry['Milk']['id']}"))["history"]["paid"], [])

    # ---- prices

    def test_real_special_shows_in_deals_and_fake_one_does_not(self):
        pid = self.add("Milk")
        conn = database.connect()
        conn.execute("UPDATE coles_catalogue SET price=3.50, was_price=4.65, updated_at=datetime('now') WHERE coles_id=1")
        conn.execute("INSERT INTO coles_catalogue_history(coles_id,price,was_price,checked_at) VALUES(1,3.50,4.65,datetime('now'))")
        # Aldi "special" at its usual price
        conn.execute("UPDATE aldi_catalogue SET was_price=4.99 WHERE item_id='a1'")
        conn.commit()
        from app.pricing import refresh_link_price
        for link in conn.execute("SELECT * FROM product_store_links WHERE product_id=?", (pid,)).fetchall():
            refresh_link_price(conn, dict(link))
        conn.commit()
        try:
            deals = self.ok(self.c.get("/api/deals"))
            self.assertEqual([(d["name"], d["store"], d["price"]) for d in deals], [("Milk", "coles", 3.50)])
        finally:
            seed_catalogue(conn)
            conn.execute("UPDATE coles_catalogue SET was_price=NULL WHERE coles_id=1")
            conn.execute("UPDATE aldi_catalogue SET was_price=NULL WHERE item_id='a1'")
            conn.commit()
            conn.close()

    def test_change_match(self):
        pid = self.add("Milk")
        found = self.ok(self.c.get("/api/search", params={"q": "bread", "store": "coles"}))["coles"]
        self.ok(self.c.post(f"/api/products/{pid}/link", json={"store": "coles", "item_id": found[0]["item_id"]}))
        self.assertEqual(self.ok(self.c.get(f"/api/prices/{pid}"))["stores"]["coles"]["price"], 2.80)


class V1Database(unittest.TestCase):
    def test_v1_household_tables_dropped_catalogue_kept(self):
        root = Path(tempfile.mkdtemp())
        conn = sqlite3.connect(root / "larder.db")
        conn.executescript("""CREATE TABLE units(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE products(id INTEGER PRIMARY KEY, name TEXT, unit_id INTEGER);
            CREATE TABLE stock(id INTEGER PRIMARY KEY, product_id INTEGER);
            INSERT INTO products VALUES(1,'old',1);""")
        conn.executescript(database.SCHEMA.split("CREATE TABLE IF NOT EXISTS store_settings")[0].split(
            "CREATE TABLE IF NOT EXISTS products")[0])  # just schema_migrations/users
        conn.execute("CREATE TABLE coles_catalogue_history(id INTEGER PRIMARY KEY, coles_id INTEGER, price REAL, was_price REAL, unit_price REAL, unit_measure TEXT NOT NULL DEFAULT '', price_basis TEXT NOT NULL DEFAULT '{}', checked_at TEXT)")
        conn.execute("INSERT INTO coles_catalogue_history(coles_id,price,checked_at) VALUES(5,1.0,'2026-01-01')")
        conn.commit()
        conn.close()
        with patch.object(database, "DATA_DIR", root), patch.object(database, "DB_PATH", root / "larder.db"), \
                patch.object(database, "RECEIPT_DIR", root / "receipts"):
            database.init_db()
            conn = database.connect()
            self.assertNotIn("unit_id", {r[1] for r in conn.execute("PRAGMA table_info(products)")})
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='stock'").fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM coles_catalogue_history").fetchone()[0], 1)
            database.init_db()  # second start changes nothing
            conn.close()


if __name__ == "__main__":
    unittest.main()
