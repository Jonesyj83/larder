import json
import logging
from typing import Optional

from .. import pricing, order_history
from .. import db as database

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import stock as st
from ..auth import current_user
from ..db import begin, get_db, row, rows
from .stock import MAX_AMOUNT, DatedInput
from .pricing import LinkIn, check_store

router = APIRouter(prefix="/api/shopping", tags=["shopping list"])

log = logging.getLogger(__name__)


def _match_in_background(product_id, product_name, connect=None):
    """Runs after the add response has already gone out -- its own
    connection, since the request's is closed by the time this fires."""
    conn = (connect or database.connect)()
    try:
        # Every store matches against its locally crawled catalogue.
        pricing.auto_match_live(conn, product_id, product_name)
    except Exception:
        log.warning("Background matching failed for product %s", product_id, exc_info=True)
    finally:
        conn.close()


class ItemIn(BaseModel):
    store_match: Optional[LinkIn] = None
    product_id: Optional[int] = None
    name: str = ""  # for things that aren't a product yet
    amount: float = Field(default=1, gt=0, le=MAX_AMOUNT, allow_inf_nan=False)
    unit_id: Optional[int] = None
    note: str = ""


class ItemEdit(BaseModel):
    store: Optional[str] = None
    amount: Optional[float] = Field(default=None, gt=0, le=MAX_AMOUNT, allow_inf_nan=False)
    unit_id: Optional[int] = None
    note: Optional[str] = None
    done: Optional[bool] = None
    name: Optional[str] = None


class BoughtIn(DatedInput):
    store: Optional[str] = None
    location_id: Optional[int] = None
    expires_on: Optional[str] = None
    # What was actually paid, when it differs from the store's listed price.
    price: Optional[float] = Field(default=None, ge=0, le=MAX_AMOUNT, allow_inf_nan=False)


ITEM_SQL = """
SELECT i.*, COALESCE(i.display_name, p.name, i.name) AS label, u.name AS unit, p.picture,
       p.unit_id AS stock_unit_id, p.purchase_unit_id
FROM shopping_list i
LEFT JOIN products p ON p.id = i.product_id
LEFT JOIN units u ON u.id = i.unit_id
"""


def add_item(db, product_id, amount, unit_id=None, name="", note="", user_id=None, source="manual", source_ref="", source_label="", list_id=None, display_name=None, store_snapshot=None):
    """Adds to the list, or bumps the amount if the product is already on it."""
    list_id = resolve_list(db, list_id)
    if product_id:
        p = row(db.execute("SELECT unit_id, purchase_unit_id FROM products WHERE id = ?", (product_id,)))
        if not p:
            raise HTTPException(404, "Product not found")
        unit_id = unit_id or p['purchase_unit_id'] or p['unit_id']
        existing = row(db.execute(
            "SELECT id FROM shopping_list WHERE product_id = ? AND unit_id = ? AND done = 0 AND list_id = ? AND display_name IS ? AND store_snapshot IS ?", (product_id,unit_id,list_id,display_name,store_snapshot)))
        if existing:
            db.execute("UPDATE shopping_list SET amount = amount + ? WHERE id = ?", (amount, existing["id"]))
            record_source(db, existing["id"], source, source_ref, source_label, amount, user_id)
            return existing["id"]
    elif not name.strip():
        raise HTTPException(400, "Need a product or a name")
    cur = db.execute(
        "INSERT INTO shopping_list (product_id, name, amount, unit_id, note, added_by, list_id, display_name, store_snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (product_id, name.strip(), amount, unit_id, note, user_id, list_id, display_name, store_snapshot))
    record_source(db, cur.lastrowid, source, source_ref, source_label, amount, user_id)
    return cur.lastrowid


def record_source(db, item_id, kind, ref, label, amount, user_id):
    db.execute('INSERT INTO shopping_sources(item_id,kind,source_ref,label,amount,added_by) VALUES(?,?,?,?,?,?)',
               (item_id,kind,str(ref),label,amount,user_id))


def listed_amount(db, product_id, list_id=None):
    """How much of a product is already on the list, in its stock unit. A pack
    on the list counts towards pieces the plan needs, instead of being ignored."""
    list_id = resolve_list(db, list_id)
    p = st.get_product(db, product_id)
    total = 0.0
    for item in rows(db.execute("SELECT amount, unit_id FROM shopping_list WHERE product_id = ? AND done = 0 AND list_id = ?",
                                (product_id,list_id))):
        try:
            total += st.to_stock_units(db, p, item["amount"], item["unit_id"])
        except st.StockError:
            pass  # a unit we can't convert doesn't count either way
    return total


def _check_unit(db, unit_id):
    if unit_id is not None and not db.execute("SELECT 1 FROM units WHERE id = ?", (unit_id,)).fetchone():
        raise HTTPException(400, "No such unit")


def resolve_list(db, list_id=None):
    if list_id is None:
        found = db.execute("SELECT id FROM shopping_lists WHERE kind='order' ORDER BY id LIMIT 1").fetchone()
    else:
        found = db.execute("SELECT id FROM shopping_lists WHERE id=?", (list_id,)).fetchone()
    if not found:
        raise HTTPException(404, "Shopping list not found")
    return found["id"]


class ListIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


def list_name(data):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Need a list name")
    return name


@router.get("/lists")
def lists(db=Depends(get_db), user=Depends(current_user), kind: Optional[str] = None):
    return rows(db.execute("""SELECT l.*, (SELECT COUNT(*) FROM shopping_list i
        WHERE i.list_id=l.id AND i.done=0) AS item_count FROM shopping_lists l WHERE (? IS NULL OR l.kind=?) ORDER BY l.id""", (kind, kind)))


@router.post("/lists", status_code=201)
def create_list(data: ListIn, db=Depends(get_db), user=Depends(current_user)):
    cur = db.execute("INSERT INTO shopping_lists(name,created_by) VALUES (?,?)", (list_name(data), user["id"]))
    db.commit()
    return row(db.execute("SELECT * FROM shopping_lists WHERE id=?", (cur.lastrowid,)))


@router.put("/lists/{list_id}")
def rename_list(list_id: int, data: ListIn, db=Depends(get_db), user=Depends(current_user)):
    resolve_list(db, list_id)
    target = db.execute("SELECT kind,store FROM shopping_lists WHERE id=?", (list_id,)).fetchone()
    if target['kind'] == 'order' or target['store']:
        raise HTTPException(409, "Fixed lists cannot be renamed")
    db.execute("UPDATE shopping_lists SET name=? WHERE id=?", (list_name(data), list_id))
    db.commit()
    return row(db.execute("SELECT * FROM shopping_lists WHERE id=?", (list_id,)))


@router.delete("/lists/{list_id}")
def delete_list(list_id: int, db=Depends(get_db), user=Depends(current_user)):
    begin(db)
    resolve_list(db, list_id)
    target = db.execute("SELECT kind,store FROM shopping_lists WHERE id=?", (list_id,)).fetchone()
    if target['kind'] == 'order' or target['store']:
        raise HTTPException(409, "Fixed lists cannot be deleted")
    target = db.execute("SELECT id FROM shopping_lists WHERE id!=? AND kind='plain' AND store IS NULL ORDER BY id LIMIT 1", (list_id,)).fetchone()
    if not target:
        raise HTTPException(409, "Cannot delete the last shopping list")
    db.execute("UPDATE shopping_list SET list_id=? WHERE list_id=?", (target["id"], list_id))
    db.execute("DELETE FROM shopping_lists WHERE id=?", (list_id,))
    db.commit()
    return {"ok": True}


class MoveIn(BaseModel):
    store: Optional[str] = None
    list_id: Optional[int] = None
    name: Optional[str] = Field(default=None, max_length=200)


@router.post("/{item_id}/move")
def move(item_id: int, data: MoveIn, db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    begin(db)
    item = db.execute("SELECT * FROM shopping_list WHERE id=? AND list_id=?",
                      (item_id, resolve_list(db, list_id))).fetchone()
    if not item:
        raise HTTPException(404, "Not on the list")
    display_name = item['name']
    note = item['note']
    selected = item['store_snapshot']
    if data.store is None and data.list_id is not None:
        target = db.execute("SELECT store FROM shopping_lists WHERE id=? AND kind='plain'", (data.list_id,)).fetchone()
        if target and target['store']:
            data = data.model_copy(update={'store': target['store']})
    if data.store is not None:
        link = db.execute("""SELECT l.* FROM product_store_links l
            JOIN store_settings s ON s.store=l.store AND s.enabled=1
            WHERE l.product_id=? AND l.store=?""", (item['product_id'], data.store)).fetchone()
        if not link:
            raise HTTPException(400, "Choose a matched store")
        selected = json.dumps(order_history.snapshot(db, item['product_id'], data.store), sort_keys=True)
        display_name = link['store_name']
        if link['size'] and link['size'].casefold() not in display_name.casefold():
            display_name += ' ' + link['size']
        current = pricing.link_price(db, link)
        check = current['latest_check']
        if current['stale']:
            price = f"not seen since {current['last_seen_at'][:10]}"
        elif not check or check['price'] is None:
            price = 'price not checked yet'
        else:
            price = f"${check['price']:.2f}"
        context = f"{data.store.title()} · {price}"
        note = context + (' · ' + note if note else '')
    if data.store is not None:
        database.ensure_store_lists(db)
        target_id = db.execute("SELECT id FROM shopping_lists WHERE store=?", (data.store,)).fetchone()["id"]
    elif (data.list_id is None) == (data.name is None):
        raise HTTPException(400, "Choose a list or a new list name")
    elif data.list_id is not None:
        target = db.execute("SELECT id FROM shopping_lists WHERE id=? AND kind='plain'", (data.list_id,)).fetchone()
        if not target:
            raise HTTPException(404, "Shopping list not found")
        target_id = target['id']
    else:
        name = data.name.strip()
        if not name:
            raise HTTPException(400, "Need a list name")
        target = db.execute("SELECT id FROM shopping_lists WHERE kind='plain' AND name=? COLLATE NOCASE ORDER BY id LIMIT 1", (name,)).fetchone()
        target_id = target['id'] if target else db.execute(
            "INSERT INTO shopping_lists(name,created_by) VALUES(?,?)", (name, user['id'])).lastrowid
    db.execute("UPDATE shopping_list SET list_id=?, name=?, note=?, display_name=?, store_snapshot=? WHERE id=?",
               (target_id, display_name, note, display_name if data.store else item['display_name'], selected, item_id))
    db.commit()
    return row(db.execute(ITEM_SQL + " WHERE i.id=?", (item_id,)))


@router.get("")
def list_items(db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    items = rows(db.execute(ITEM_SQL + " WHERE i.list_id = ? ORDER BY i.done, label COLLATE NOCASE", (resolve_list(db, list_id),)))
    for item in items:
        item['stock_covers_need'] = False
        if item['product_id']:
            product = st.get_product(db, item['product_id'])
            try:
                needed = st.to_stock_units(db, product, item['amount'], item['unit_id'])
                item['stock_covers_need'] = st.in_stock(db, item['product_id']) + 1e-9 >= needed
            except st.StockError:
                pass
        item['sources'] = rows(db.execute('SELECT kind,source_ref,label,amount,created_at FROM shopping_sources WHERE item_id=? ORDER BY id', (item['id'],)))
        recorded = sum(s['amount'] for s in item['sources'])
        item['origin_unknown'] = not item['sources'] or abs(recorded - item['amount']) > 1e-9
    return items


@router.post("", status_code=201)
def add(data: ItemIn, db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None,
        *, background_tasks: BackgroundTasks = None):  # type: ignore[assignment]
    _check_unit(db, data.unit_id)
    begin(db)
    product_id = data.product_id
    if data.store_match:
        match = data.store_match
        check_store(match.store)
        if not match.store_item_id.strip() or not match.store_name.strip() or not data.name.strip():
            raise HTTPException(400, "Need an item name and store product")
        if not db.execute("SELECT 1 FROM store_settings WHERE store=? AND enabled=1", (match.store,)).fetchone():
            raise HTTPException(400, "Store is not enabled")
        if not product_id:
            found = db.execute("SELECT id FROM products WHERE name=? COLLATE NOCASE", (data.name.strip(),)).fetchone()
            if found:
                product_id = found['id']
            else:
                unit = db.execute("SELECT id FROM units WHERE lower(name)='each' ORDER BY id LIMIT 1").fetchone()
                unit_id = unit['id'] if unit else db.execute("INSERT INTO units(name) VALUES('each')").lastrowid
                product_id = db.execute("INSERT INTO products(name,unit_id) VALUES(?,?)", (data.name.strip(), unit_id)).lastrowid
        link_id = pricing.link_product(db, product_id, match.store, match.store_item_id.strip(),
                                       match.store_name.strip(), user['id'], size=match.size.strip())
        pricing.record_price(db, link_id, match.model_dump())
    elif not product_id and data.name.strip() and db.execute(
            "SELECT kind FROM shopping_lists WHERE id=?", (resolve_list(db, list_id),)).fetchone()['kind'] == 'order':
        # A brand-new free-text item on the order list still needs a product behind it
        # so it can be auto-matched to stores, not just sit there as plain text.
        found = db.execute("SELECT id FROM products WHERE name=? COLLATE NOCASE", (data.name.strip(),)).fetchone()
        if found:
            product_id = found['id']
        else:
            unit = db.execute("SELECT id FROM units WHERE lower(name)='each' ORDER BY id LIMIT 1").fetchone()
            unit_id = unit['id'] if unit else db.execute("INSERT INTO units(name) VALUES('each')").lastrowid
            product_id = db.execute("INSERT INTO products(name,unit_id) VALUES(?,?)", (data.name.strip(), unit_id)).lastrowid
    if data.store_match:
        database.ensure_store_lists(db)
        list_id = db.execute("SELECT id FROM shopping_lists WHERE store=?", (data.store_match.store,)).fetchone()['id']
    display_name = None
    if data.store_match:
        display_name = data.store_match.store_name.strip()
        size = data.store_match.size.strip()
        if size and size.casefold() not in display_name.casefold():
            display_name += ' ' + size
    item_id = add_item(db, product_id, data.amount, data.unit_id, display_name or data.name,
                       data.note, user["id"], list_id=list_id, display_name=display_name,
                       store_snapshot=json.dumps(order_history.snapshot(db, product_id, data.store_match.store), sort_keys=True) if data.store_match else None)
    db.commit()
    if product_id and not data.store_match and db.execute("SELECT kind FROM shopping_lists WHERE id=?", (resolve_list(db, list_id),)).fetchone()['kind'] == 'order':
        missing = db.execute("""SELECT 1 FROM store_settings s WHERE enabled=1 AND NOT EXISTS (
            SELECT 1 FROM product_store_links l WHERE l.product_id=? AND l.store=s.store)""",
            (product_id,)).fetchone()
        if missing:
            product_name = db.execute("SELECT name FROM products WHERE id=?", (product_id,)).fetchone()["name"]
            # Matching every store's catalogue happens after the response, so
            # the item shows straight away and its prices appear on the next
            # reload. A direct call with no background_tasks (tests, scripts)
            # leaves matching to the nightly job.
            if background_tasks is not None:
                background_tasks.add_task(_match_in_background, product_id, product_name)
    result = row(db.execute(ITEM_SQL + " WHERE i.id = ?", (item_id,)))
    if product_id and not data.store_match:
        hint = order_history.typical(order_history.recent(db, product_id))
        if hint:
            result.update(typical_amount=hint['amount'], typical_unit_id=hint['unit_id'], typical_unit=hint['unit'])
    return result



@router.get("/history/{product_id}")
def history(product_id: int, db=Depends(get_db), user=Depends(current_user)):
    if not db.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise HTTPException(404, "Product not found")
    return order_history.recent(db, product_id)


@router.post("/add-missing")
def add_missing(db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    """Put everything that's below its minimum stock on the list."""
    begin(db)
    list_id = resolve_list(db, list_id)
    missing = rows(db.execute("""
        SELECT p.id, p.unit_id, p.min_stock - COALESCE((SELECT SUM(amount) FROM stock s WHERE s.product_id = p.id), 0) AS need
        FROM products p WHERE p.min_stock > 0"""))
    added = 0
    for m in missing:
        if m["need"] > 0:
            on_list = db.execute("SELECT 1 FROM shopping_list WHERE product_id = ? AND done = 0 AND list_id = ?", (m["id"],list_id)).fetchone()
            if not on_list:
                add_item(db, m["id"], m["need"], m["unit_id"], user_id=user["id"], source="low_stock", source_label="Low stock", list_id=list_id)
                added += 1
    db.commit()
    return {"added": added}


@router.put("/{item_id}")
def edit(item_id: int, data: ItemEdit, db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    begin(db)
    item = row(db.execute("SELECT * FROM shopping_list WHERE id = ? AND list_id = ?", (item_id, resolve_list(db, list_id))))
    if not item:
        raise HTTPException(404, "Not on the list")
    _check_unit(db, data.unit_id)
    if data.name is not None and not item["product_id"] and not data.name.strip():
        raise HTTPException(400, "Need a name")
    for field in ("amount", "unit_id", "note", "name"):
        val = getattr(data, field)
        if val is not None:
            item[field] = val.strip() if field == "name" else val
    if "unit_id" in data.model_fields_set:
        item["unit_id"] = data.unit_id
    if data.done is not None:
        item["done"] = int(data.done)
    db.execute("UPDATE shopping_list SET amount = ?, unit_id = ?, note = ?, name = ?, done = ? WHERE id = ?",
               (item["amount"], item["unit_id"], item["note"], item["name"], item["done"], item_id))
    db.commit()
    return row(db.execute(ITEM_SQL + " WHERE i.id = ?", (item_id,)))


class MakeProductIn(BaseModel):
    pass


@router.post("/{item_id}/make-product")
def make_product(item_id: int, data: MakeProductIn | None = None, db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    """Turn a freeform shopping entry into a product and add the purchase to stock."""
    begin(db)
    item = row(db.execute("SELECT * FROM shopping_list WHERE id=? AND list_id=?", (item_id,resolve_list(db, list_id))))
    if not item:
        db.rollback()
        raise HTTPException(404, "Not on the list")
    if item["product_id"]:
        db.rollback()
        raise HTTPException(409, "This item is already linked to a product")
    name = item["name"].strip()
    product = row(db.execute("SELECT id FROM products WHERE name=? COLLATE NOCASE", (name,)))
    # The amount is in the item's own unit ("Flour, 2, kg"); an existing
    # product converts it to its stock unit or refuses.
    unit_id = item["unit_id"]
    if product:
        product_id = product["id"]
        if unit_id is None:
            existing = st.get_product(db, product_id)
            unit_id = existing['purchase_unit_id'] or existing['unit_id']
    else:
        if unit_id is None:
            default_unit = db.execute("""SELECT id FROM units
                WHERE lower(name) IN ('each','piece','pieces','item','items','unit','count')
                ORDER BY CASE lower(name) WHEN 'each' THEN 0 WHEN 'piece' THEN 1 ELSE 2 END, id
                LIMIT 1""").fetchone()
            if default_unit:
                unit_id = default_unit['id']
            else:
                unit_id = db.execute("INSERT INTO units(name) VALUES('each')").lastrowid
        cur = db.execute("INSERT INTO products(name,unit_id) VALUES(?,?)", (name, unit_id))
        product_id = cur.lastrowid
    try:
        stock = st.purchase(db, product_id, item["amount"], unit_id, user_id=user["id"], commit=False)
    except st.StockError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    db.execute("DELETE FROM shopping_list WHERE id=?", (item_id,))
    db.commit()
    from .products import load_product
    return {"product": load_product(db, product_id), "stock": stock}


@router.post("/{item_id}/bought")
def bought(item_id: int, data: BoughtIn | None = None, db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    """Tick it off and put it straight into stock."""
    # one transaction, so pressing "Got it" in two tabs can't add the stock twice
    begin(db)
    item = row(db.execute("SELECT * FROM shopping_list WHERE id = ? AND list_id = ?", (item_id,resolve_list(db, list_id))))
    if not item:
        db.rollback()
        raise HTTPException(404, "Not on the list")
    selected = json.loads(item['store_snapshot']) if item['store_snapshot'] else None
    source = db.execute("SELECT store FROM shopping_lists WHERE id=?", (item['list_id'],)).fetchone()
    store = selected['store'] if selected else source['store'] or (data.store if data else None)
    # Legacy retailer items have no reliable product selection to recover.
    if selected is None and source['store']:
        selected = dict(store=store, size='', store_item_id='', store_name=item['display_name'] or item['name'],
                        store_brand='', is_substitute=0)
    result = None
    if item["product_id"]:
        data = data or BoughtIn()
        if selected is None and store:
            selected = order_history.snapshot(db, item["product_id"], store)
        price = data.price
        if price is None:
            # No unit on the item means the product's own stock unit.
            unit = db.execute("""SELECT u.name FROM products p JOIN units u ON u.id=COALESCE(?, p.unit_id)
                WHERE p.id=?""", (item["unit_id"], item["product_id"])).fetchone()
            price = pricing.bought_price(db, item["product_id"], store, selected, item["amount"],
                                         unit["name"] if unit else "")
        try:
            result = st.purchase(db, item["product_id"], item["amount"], item["unit_id"],
                                 data.location_id, data.expires_on, price, user["id"], commit=False)
        except st.StockError as e:
            db.rollback()
            raise HTTPException(400, str(e))
    display_name = item['display_name']
    # Older moved items keep their selected title in name.
    if not display_name and item['name'].strip():
        source = db.execute("SELECT kind FROM shopping_lists WHERE id=?", (item['list_id'],)).fetchone()
        if source['kind'] == 'plain':
            display_name = item['name'].strip()
    if result and display_name:
        db.execute("UPDATE stock SET display_name=? WHERE id=?", (display_name, result['stock_id']))
    if result and selected:
        db.execute("UPDATE stock SET store_snapshot=? WHERE id=?", (json.dumps(selected, sort_keys=True), result['stock_id']))
    order_history.record(db, item, store, selected=selected)
    db.execute("DELETE FROM shopping_list WHERE id = ?", (item_id,))
    db.commit()
    return {"ok": True, "stock": result}


@router.delete("/done")
def clear_done(db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    db.execute("DELETE FROM shopping_list WHERE done = 1 AND list_id = ?", (resolve_list(db, list_id),))
    db.commit()
    return {"ok": True}


@router.delete("/{item_id}")
def remove(item_id: int, db=Depends(get_db), user=Depends(current_user), list_id: Optional[int] = None):
    db.execute("DELETE FROM shopping_list WHERE id = ? AND list_id = ?", (item_id,resolve_list(db, list_id)))
    db.commit()
    return {"ok": True}
