"""The household side: pantry, list, meals and the shop plan."""
import logging
from datetime import date
from itertools import combinations

from . import pricing
from .db import STORES, get_setting, rows

log = logging.getLogger(__name__)
STORE_NAMES = {"woolworths": "Woolworths", "coles": "Coles", "aldi": "Aldi", "iga": "IGA"}

# Everyday Extra / Everyday Mobile: 10% off one Woolworths shop a month, on up to $500.
WOOLIES_DISCOUNT_CAP = 50.0


class LarderError(ValueError):
    pass


def clean_name(name):
    name = " ".join((name or "").split())
    if not name:
        raise LarderError("Name can't be empty")
    if len(name) > 120:
        raise LarderError("Name is too long")
    return name[0].upper() + name[1:]


def find_product(db, name):
    r = db.execute("SELECT * FROM products WHERE name=? COLLATE NOCASE", (" ".join(name.split()),)).fetchone()
    return dict(r) if r else None


def get_or_create(db, name, status="got", match=True):
    """A product by name, made if it's new. New products get matched to the
    stores' catalogues straight away so they have prices."""
    name = clean_name(name)
    existing = find_product(db, name)
    if existing:
        return existing["id"], False
    pid = db.execute("INSERT INTO products(name,status) VALUES(?,?)", (name, status)).lastrowid
    db.commit()
    if match:
        try:
            pricing.auto_match_live(db, pid, name)
        except Exception:
            log.warning("Store matching failed for %s", name, exc_info=True)
    return pid, True


def set_status(db, product_id, status):
    if status not in ("got", "low", "out"):
        raise LarderError("Status must be got, low or out")
    p = db.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if not p:
        raise LarderError("No such item")
    db.execute("UPDATE products SET status=?, updated_at=datetime('now') WHERE id=?", (status, product_id))
    if status == "got":
        # got it now, so it doesn't need buying
        db.execute("DELETE FROM list WHERE product_id=? AND done=0", (product_id,))
    elif p["staple"]:
        add_to_list(db, product_id, reason="staple", commit=False)
    db.commit()


def add_to_list(db, product_id, qty=1, reason="", commit=True):
    db.execute("""INSERT INTO list(product_id,qty,reason) VALUES(?,?,?)
        ON CONFLICT(product_id) DO UPDATE SET done=0,
            qty=CASE WHEN list.done THEN excluded.qty ELSE list.qty END,
            reason=CASE WHEN list.reason='' OR list.done THEN excluded.reason ELSE list.reason END""",
               (product_id, qty, reason))
    if commit:
        db.commit()


def tick(db, list_id, done=True):
    item = db.execute("SELECT * FROM list WHERE id=?", (list_id,)).fetchone()
    if not item:
        raise LarderError("Not on the list")
    db.execute("UPDATE list SET done=? WHERE id=?", (int(done), list_id))
    db.execute("UPDATE products SET status=?, updated_at=datetime('now') WHERE id=?",
               ("got" if done else "out", item["product_id"]))
    db.commit()


def plan_meals(db, meal_ids):
    """Put everything the chosen meals need on the list, except what's here."""
    added, have = [], []
    for meal_id in meal_ids:
        meal = db.execute("SELECT * FROM meals WHERE id=?", (meal_id,)).fetchone()
        if not meal:
            continue
        for p in db.execute("""SELECT p.* FROM meal_items m JOIN products p ON p.id=m.product_id
                WHERE m.meal_id=? ORDER BY p.name""", (meal_id,)):
            if p["status"] == "got":
                have.append(p["name"])
            else:
                add_to_list(db, p["id"], reason=meal["name"], commit=False)
                added.append(p["name"])
    db.commit()
    return {"added": sorted(set(added)), "have": sorted(set(have) - set(added))}


# ---- prices -----------------------------------------------------------------

def enabled_stores(db):
    return [r["store"] for r in db.execute("SELECT store FROM store_settings WHERE enabled=1 ORDER BY store")]


def store_prices(db, product_id):
    """Current price at each enabled store the product is matched at."""
    enabled = set(enabled_stores(db))
    out = {}
    for link in db.execute("SELECT * FROM product_store_links WHERE product_id=?", (product_id,)):
        if link["store"] not in enabled:
            continue
        info = pricing.link_price(db, dict(link))
        check = info["latest_check"]
        out[link["store"]] = {
            "name": link["store_name"], "size": link["size"], "item_id": link["store_item_id"],
            "substitute": bool(link["is_substitute"]), "review": bool(link["needs_review"]),
            "price": None if info["stale"] or not check else check["price"],
            "was_price": None if info["stale"] or not check else check["was_price"],
            "as_of": info["price_as_of"], "stale": info["stale"],
        }
    return out


def woolies_discount(db):
    """The 10% left to use this month, as a fraction (0 when used or off)."""
    try:
        pct = float(get_setting(db, "woolies_discount_pct", "10"))
    except ValueError:
        pct = 0
    if pct <= 0 or get_setting(db, "woolies_discount_used", "") == date.today().strftime("%Y-%m"):
        return 0.0
    return pct / 100


def _plan_cost(assignment, discount):
    """assignment: [(store, cost)] -> (total, woolies saving)."""
    total = sum(c for _, c in assignment)
    woolies = sum(c for s, c in assignment if s == "woolworths")
    saving = min(woolies * discount, WOOLIES_DISCOUNT_CAP) if woolies else 0
    return round(total - saving, 2), round(saving, 2)


def shop_plan(db):
    items = rows(db.execute("""SELECT l.*, p.name FROM list l JOIN products p ON p.id=l.product_id
        WHERE l.done=0 ORDER BY p.name COLLATE NOCASE"""))
    discount = woolies_discount(db)
    try:
        min_saving = float(get_setting(db, "second_stop_min", "10"))
    except ValueError:
        min_saving = 10.0
    stores = enabled_stores(db)
    for item in items:
        item["prices"] = store_prices(db, item["product_id"])
        item["costs"] = {s: round(v["price"] * item["qty"], 2) for s, v in item["prices"].items()
                         if v["price"] is not None}

    def evaluate(chosen):
        assignment, missing = [], []
        for item in items:
            options = {s: c for s, c in item["costs"].items() if s in chosen}
            if not options:
                missing.append(item["id"])
                continue
            # rank Woolies with its discount applied; the cap is settled in the total
            best = min(options, key=lambda s: options[s] * (1 - discount if s == "woolworths" else 1))
            assignment.append((item["id"], best, options[best]))
        total, saving = _plan_cost([(s, c) for _, s, c in assignment], discount)
        return {"stores": list(chosen), "total": total, "woolies_saving": saving,
                "missing": len(missing), "assign": {i: s for i, s, _ in assignment}}

    singles = [evaluate((s,)) for s in stores]
    pairs = [evaluate(p) for p in combinations(stores, 2)]
    key = lambda plan: (plan["missing"], plan["total"])
    best_single = min(singles, key=key) if singles else None
    best_pair = min(pairs, key=key) if pairs else None
    pick = best_single
    if best_pair and best_single and any(i["costs"] for i in items):
        if best_pair["missing"] < best_single["missing"] or (
                best_pair["missing"] == best_single["missing"]
                and best_single["total"] - best_pair["total"] >= min_saving):
            pick = best_pair
    for item in items:
        item["store"] = pick["assign"].get(item["id"]) if pick else None
    return {
        "items": items,
        "singles": sorted(singles, key=key),
        "pick": pick,
        "saving_vs_one_stop": round(best_single["total"] - pick["total"], 2) if pick and best_single else 0,
        "woolies_discount": discount,
        "min_saving": min_saving,
        "unpriced": [i["name"] for i in items if not i["costs"]],
    }


def price_history(db, product_id):
    """Every price each matched store has shown, plus what was actually paid."""
    tables = {"coles": ("coles_catalogue_history", "coles_id"),
              "woolworths": ("woolworths_catalogue_history", "stockcode"),
              "aldi": ("aldi_catalogue_history", "item_id"),
              "iga": ("iga_catalogue_history", "item_id")}
    enabled = set(enabled_stores(db))
    series = []
    for link in rows(db.execute("SELECT * FROM product_store_links WHERE product_id=? ORDER BY store", (product_id,))):
        if link["store"] not in enabled:
            continue
        table, key = tables[link["store"]]
        catalogue = rows(db.execute(f"SELECT id,price,was_price,checked_at FROM {table} WHERE {key}=? ORDER BY checked_at,id",
                                    (link["store_item_id"],)))
        checks = rows(db.execute("SELECT id,price,was_price,checked_at FROM store_price_checks WHERE link_id=? ORDER BY checked_at,id",
                                 (link["id"],)))
        typical, dates = pricing.usual_price(catalogue)
        by_day = {}
        for obs in checks + catalogue:
            if obs["price"] is not None and obs["checked_at"]:
                by_day[obs["checked_at"][:10]] = obs
        points = []
        for day in sorted(by_day):
            obs = by_day[day]
            points.append({"date": day, "price": obs["price"], "was_price": obs["was_price"],
                           "verdict": pricing.special_verdict(obs, typical)})
        series.append({"store": link["store"], "name": link["store_name"], "usual": typical,
                       "points": points})
    paid = [{"date": r["created_at"][:10], "price": round(r["price_paid"] / (r["amount"] or 1), 2), "store": r["store"]}
            for r in db.execute("""SELECT * FROM order_history WHERE product_id=? AND price_paid IS NOT NULL
                ORDER BY created_at""", (product_id,))]
    return {"series": series, "paid": paid}


def deals(db):
    """Your items that are on special now and really cheaper than usual."""
    out = []
    for p in rows(db.execute("SELECT id,name,status FROM products ORDER BY name COLLATE NOCASE")):
        history = price_history(db, p["id"])
        for s in history["series"]:
            if not s["points"]:
                continue
            last = s["points"][-1]
            current = store_prices(db, p["id"]).get(s["store"])
            if not current or current["price"] is None or current["price"] != last["price"]:
                continue
            if last["verdict"] == "cheaper":
                out.append({"product_id": p["id"], "name": p["name"], "status": p["status"],
                            "store": s["store"], "price": last["price"], "usual": s["usual"],
                            "was_price": last["was_price"]})
    out.sort(key=lambda d: -(d["usual"] - d["price"]) / d["usual"])
    return out
