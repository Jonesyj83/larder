"""JSON API the pages talk to."""
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from . import larder, pricing, receipts
from .auth import check_password, current_user, hash_password, start_session, waste_a_check
from .db import RECEIPT_DIR, STORES, get_db, get_setting, row, rows, set_setting
from .larder import LarderError

log = logging.getLogger(__name__)
open_api = APIRouter(prefix="/api")
api = APIRouter(prefix="/api", dependencies=[Depends(current_user)])

Name = Field(min_length=1, max_length=120)


def fail(exc):
    raise HTTPException(400, str(exc))


# ---- login -------------------------------------------------------------------

class LoginIn(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=1024)


_failures, _lock = {}, threading.Lock()


@open_api.post("/login")
def login(data: LoginIn, request: Request, db=Depends(get_db)):
    key = (request.client.host if request.client else "", data.username.casefold())
    now = time.monotonic()
    with _lock:
        recent = [t for t in _failures.get(key, []) if now - t < 900]
        _failures[key] = recent
    if len(recent) >= 10:
        raise HTTPException(429, "Too many wrong passwords. Try again in 15 minutes.")
    if not db.execute("SELECT 1 FROM users").fetchone():
        # first run: the first login makes the account
        if len(data.password) < 6 or not data.username.strip():
            raise HTTPException(400, "Pick a username and a password of 6+ characters")
        db.execute("INSERT INTO users(username,password_hash) VALUES(?,?)",
                   (data.username.strip(), hash_password(data.password)))
        db.commit()
    user = row(db.execute("SELECT * FROM users WHERE username=?", (data.username.strip(),)))
    if not user:
        waste_a_check(data.password)
    if not user or not check_password(data.password, user["password_hash"]):
        with _lock:
            _failures.setdefault(key, []).append(now)
        raise HTTPException(401, "Wrong username or password")
    start_session(request, user)
    return {"ok": True}


@open_api.post("/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


class PasswordIn(BaseModel):
    old_password: str = Field(max_length=1024)
    new_password: str = Field(min_length=6, max_length=1024)


@api.post("/password")
def change_password(data: PasswordIn, request: Request, db=Depends(get_db), user=Depends(current_user)):
    if not check_password(data.old_password, user["password_hash"]):
        raise HTTPException(400, "Current password is wrong")
    db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(data.new_password), user["id"]))
    db.commit()
    start_session(request, row(db.execute("SELECT * FROM users WHERE id=?", (user["id"],))))
    return {"ok": True}


# ---- pantry --------------------------------------------------------------------

@api.get("/pantry")
def pantry(db=Depends(get_db)):
    return rows(db.execute("""SELECT p.id, p.name, p.status, p.staple, p.updated_at,
        EXISTS(SELECT 1 FROM list l WHERE l.product_id=p.id AND l.done=0) AS on_list
        FROM products p ORDER BY p.name COLLATE NOCASE"""))


class ProductIn(BaseModel):
    name: str = Name
    status: Literal["got", "low", "out"] = "got"
    staple: bool = False


@api.post("/products")
def add_product(data: ProductIn, db=Depends(get_db)):
    try:
        pid, new = larder.get_or_create(db, data.name, data.status)
        if new and data.staple:
            db.execute("UPDATE products SET staple=1 WHERE id=?", (pid,))
            db.commit()
        larder.set_status(db, pid, data.status)
    except LarderError as e:
        fail(e)
    return {"id": pid, "new": new}


class ProductEdit(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    status: Optional[Literal["got", "low", "out"]] = None
    staple: Optional[bool] = None


@api.patch("/products/{pid}")
def edit_product(pid: int, data: ProductEdit, db=Depends(get_db)):
    if not db.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, "No such item")
    try:
        if data.name is not None:
            name = larder.clean_name(data.name)
            other = larder.find_product(db, name)
            if other and other["id"] != pid:
                raise LarderError("You already have an item called that")
            db.execute("UPDATE products SET name=? WHERE id=?", (name, pid))
        if data.staple is not None:
            db.execute("UPDATE products SET staple=? WHERE id=?", (int(data.staple), pid))
        db.commit()
        if data.status is not None:
            larder.set_status(db, pid, data.status)
        elif data.staple:
            p = db.execute("SELECT status FROM products WHERE id=?", (pid,)).fetchone()
            if p["status"] != "got":
                larder.add_to_list(db, pid, reason="staple")
    except LarderError as e:
        fail(e)
    return {"ok": True}


@api.delete("/products/{pid}")
def delete_product(pid: int, db=Depends(get_db)):
    db.execute("DELETE FROM products WHERE id=?", (pid,))
    db.commit()
    return {"ok": True}


# ---- list ------------------------------------------------------------------------

@api.get("/list")
def get_list(db=Depends(get_db)):
    plan = larder.shop_plan(db)
    plan["done"] = rows(db.execute("""SELECT l.id, l.qty, p.name FROM list l JOIN products p ON p.id=l.product_id
        WHERE l.done=1 ORDER BY p.name COLLATE NOCASE"""))
    plan["discount_used"] = get_setting(db, "woolies_discount_used", "") == time.strftime("%Y-%m")
    return plan


class ListIn(BaseModel):
    name: str = Name
    qty: int = Field(default=1, ge=1, le=99)
    force: bool = False


@api.post("/list")
def add_list(data: ListIn, db=Depends(get_db)):
    try:
        existing = larder.find_product(db, data.name)
        if existing and existing["status"] == "got" and not data.force:
            return {"have": True, "name": existing["name"]}
        pid, _ = larder.get_or_create(db, data.name, status="out")
        if existing and existing["status"] == "got":
            db.execute("UPDATE products SET status='low' WHERE id=?", (pid,))
        larder.add_to_list(db, pid, data.qty)
    except LarderError as e:
        fail(e)
    return {"ok": True}


class ListEdit(BaseModel):
    done: Optional[bool] = None
    qty: Optional[int] = Field(default=None, ge=1, le=99)


@api.patch("/list/{lid}")
def edit_list(lid: int, data: ListEdit, db=Depends(get_db)):
    try:
        if data.qty is not None:
            db.execute("UPDATE list SET qty=? WHERE id=?", (data.qty, lid))
            db.commit()
        if data.done is not None:
            larder.tick(db, lid, data.done)
    except LarderError as e:
        fail(e)
    return {"ok": True}


@api.delete("/list/{lid}")
def remove_list(lid: int, db=Depends(get_db)):
    db.execute("DELETE FROM list WHERE id=?", (lid,))
    db.commit()
    return {"ok": True}


@api.post("/list/clear-done")
def clear_done(db=Depends(get_db)):
    db.execute("DELETE FROM list WHERE done=1")
    db.commit()
    return {"ok": True}


class DiscountIn(BaseModel):
    used: bool


@api.post("/woolies-discount")
def woolies_discount(data: DiscountIn, db=Depends(get_db)):
    set_setting(db, "woolies_discount_used", time.strftime("%Y-%m") if data.used else "")
    db.commit()
    return {"ok": True}


# ---- meals --------------------------------------------------------------------

@api.get("/meals")
def meals(db=Depends(get_db)):
    out = rows(db.execute("SELECT id, name FROM meals ORDER BY name COLLATE NOCASE"))
    for m in out:
        m["items"] = rows(db.execute("""SELECT p.id, p.name, p.status FROM meal_items i
            JOIN products p ON p.id=i.product_id WHERE i.meal_id=? ORDER BY p.name COLLATE NOCASE""", (m["id"],)))
    return out


class MealIn(BaseModel):
    name: str = Name
    items: list[str] = Field(default_factory=list, max_length=60)


def _save_meal_items(db, meal_id, items):
    db.execute("DELETE FROM meal_items WHERE meal_id=?", (meal_id,))
    for name in items:
        if name.strip():
            pid, _ = larder.get_or_create(db, name, status="out")
            db.execute("INSERT OR IGNORE INTO meal_items(meal_id,product_id) VALUES(?,?)", (meal_id, pid))
    db.commit()


@api.post("/meals")
def add_meal(data: MealIn, db=Depends(get_db)):
    try:
        name = larder.clean_name(data.name)
        if db.execute("SELECT 1 FROM meals WHERE name=?", (name,)).fetchone():
            raise LarderError("There's already a meal called that")
        mid = db.execute("INSERT INTO meals(name) VALUES(?)", (name,)).lastrowid
        _save_meal_items(db, mid, data.items)
    except LarderError as e:
        fail(e)
    return {"id": mid}


@api.put("/meals/{mid}")
def edit_meal(mid: int, data: MealIn, db=Depends(get_db)):
    if not db.execute("SELECT 1 FROM meals WHERE id=?", (mid,)).fetchone():
        raise HTTPException(404, "No such meal")
    try:
        name = larder.clean_name(data.name)
        if db.execute("SELECT 1 FROM meals WHERE name=? AND id!=?", (name, mid)).fetchone():
            raise LarderError("There's already a meal called that")
        db.execute("UPDATE meals SET name=? WHERE id=?", (name, mid))
        _save_meal_items(db, mid, data.items)
    except LarderError as e:
        fail(e)
    return {"ok": True}


@api.delete("/meals/{mid}")
def delete_meal(mid: int, db=Depends(get_db)):
    db.execute("DELETE FROM meals WHERE id=?", (mid,))
    db.commit()
    return {"ok": True}


class PlanIn(BaseModel):
    meal_ids: list[int] = Field(max_length=100)


@api.post("/meals/plan")
def plan(data: PlanIn, db=Depends(get_db)):
    return larder.plan_meals(db, data.meal_ids)


# ---- prices ----------------------------------------------------------------------

@api.get("/prices/{pid}")
def prices(pid: int, db=Depends(get_db)):
    p = row(db.execute("SELECT * FROM products WHERE id=?", (pid,)))
    if not p:
        raise HTTPException(404, "No such item")
    return {"product": p, "stores": larder.store_prices(db, pid), "history": larder.price_history(db, pid),
            "enabled": larder.enabled_stores(db)}


@api.get("/deals")
def deals(db=Depends(get_db)):
    return larder.deals(db)


@api.get("/search")
def search(q: str = Query(min_length=1, max_length=120), store: Optional[str] = None, db=Depends(get_db)):
    q = q.strip()
    if not q:
        raise HTTPException(400, "Type something to search for")
    out = {}
    for s in db.execute("SELECT * FROM store_settings WHERE enabled=1 ORDER BY store").fetchall():
        if store and s["store"] != store:
            continue
        try:
            found = pricing.search(s["store"], q, s["postcode"], conn=db)
        except Exception:
            log.warning("Search failed at %s", s["store"], exc_info=True)
            found = []
        out[s["store"]] = [{"item_id": str(c["store_item_id"]), "name": c["name"], "size": c.get("size") or "",
                            "price": c.get("price"), "was_price": c.get("was_price")} for c in found[:8]]
    return out


class LinkIn(BaseModel):
    store: Literal["woolworths", "coles", "aldi", "iga"]
    item_id: str = Field(min_length=1, max_length=100)


@api.post("/products/{pid}/link")
def link(pid: int, data: LinkIn, db=Depends(get_db), user=Depends(current_user)):
    if not db.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, "No such item")
    table, key = pricing._CATALOGUE_TABLES[data.store]
    item = db.execute(f"SELECT * FROM {table} WHERE {key}=?", (data.item_id,)).fetchone()
    if not item:
        raise HTTPException(400, "That product isn't in the store's catalogue")
    with db:
        link_id = pricing.link_product(db, pid, data.store, data.item_id, item["name"], user["id"], size=item["size"])
        pricing.record_price(db, link_id, dict(item), checked_at=item["updated_at"])
    return {"ok": True}


@api.delete("/products/{pid}/link/{store}")
def unlink(pid: int, store: str, db=Depends(get_db)):
    db.execute("DELETE FROM product_store_links WHERE product_id=? AND store=?", (pid, store))
    db.commit()
    return {"ok": True}


# ---- receipts --------------------------------------------------------------------

@api.post("/receipts/read")
async def read_receipt(file: Optional[UploadFile] = File(default=None), text: str = Form(default=""),
                       db=Depends(get_db)):
    if file is not None:
        data = await file.read(receipts.MAX_BYTES + 1)
        name, ctype = file.filename or "", file.content_type or ""
    else:
        data, name, ctype = text.encode(), "pasted.txt", "text/plain"
    try:
        result = receipts.read(db, data, name, ctype)
    except receipts.ReceiptError as e:
        fail(e)
    token = secrets.token_hex(12) + (Path(name).suffix.lower()[:6] if Path(name).suffix else ".txt")
    (RECEIPT_DIR / token).write_bytes(data)
    result["file"] = token
    return result


class LineIn(BaseModel):
    name: str = Name
    raw: str = Field(default="", max_length=200)
    qty: int = Field(default=1, ge=1, le=999)
    price: Optional[float] = Field(default=None, ge=0, le=10000)


class ReceiptIn(BaseModel):
    file: str = Field(default="", max_length=40, pattern=r"^[0-9a-f]{24}(\.[a-z0-9]{1,5})?$|^$")
    store: Optional[Literal["woolworths", "coles", "aldi", "iga"]] = None
    date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    total: Optional[float] = Field(default=None, ge=0, le=100000)
    discount_10: bool = False
    lines: list[LineIn] = Field(min_length=1, max_length=300)


@api.post("/receipts/confirm")
def confirm_receipt(data: ReceiptIn, db=Depends(get_db)):
    when = data.date or time.strftime("%Y-%m-%d")
    rid = db.execute("INSERT INTO receipts(store,bought_on,total,file) VALUES(?,?,?,?)",
                     (data.store, when, data.total, data.file)).lastrowid
    db.commit()
    done = 0
    for line in data.lines:
        try:
            pid, _ = larder.get_or_create(db, line.name, status="got")
        except LarderError:
            continue
        db.execute("""INSERT INTO order_history(product_id,amount,store,price_paid,receipt_id,receipt_text,created_at)
            VALUES(?,?,?,?,?,?,?)""", (pid, line.qty, data.store, line.price, rid, line.raw, when + " 12:00:00"))
        larder.set_status(db, pid, "got")
        done += 1
    if data.store == "woolworths" and data.discount_10:
        set_setting(db, "woolies_discount_used", when[:7])
    db.commit()
    return {"ok": True, "items": done}


@api.get("/receipts")
def receipt_list(db=Depends(get_db)):
    return rows(db.execute("""SELECT r.*, COUNT(h.id) AS items FROM receipts r
        LEFT JOIN order_history h ON h.receipt_id=r.id GROUP BY r.id ORDER BY r.bought_on DESC, r.id DESC LIMIT 30"""))


@api.delete("/receipts/{rid}")
def delete_receipt(rid: int, db=Depends(get_db)):
    r = db.execute("SELECT file FROM receipts WHERE id=?", (rid,)).fetchone()
    if r and r["file"]:
        (RECEIPT_DIR / r["file"]).unlink(missing_ok=True)
    db.execute("DELETE FROM receipts WHERE id=?", (rid,))
    db.commit()
    return {"ok": True}


# ---- settings ----------------------------------------------------------------------

@api.get("/settings")
def settings(db=Depends(get_db)):
    passes = pricing.last_full_passes(db)
    stores = rows(db.execute("SELECT * FROM store_settings ORDER BY store"))
    for s in stores:
        s.update(passes.get(s["store"], {}))
    return {"stores": stores,
            "woolies_discount_pct": float(get_setting(db, "woolies_discount_pct", "10")),
            "second_stop_min": float(get_setting(db, "second_stop_min", "10")),
            "has_api_key": bool(receipts.api_key(db)),
            "api_key_from_env": bool(__import__("os").environ.get("ANTHROPIC_API_KEY"))}


class StoreIn(BaseModel):
    enabled: bool
    postcode: str = Field(default="", max_length=40)


class SettingsIn(BaseModel):
    stores: dict[str, StoreIn] = Field(default_factory=dict)
    woolies_discount_pct: Optional[float] = Field(default=None, ge=0, le=50)
    second_stop_min: Optional[float] = Field(default=None, ge=0, le=500)
    anthropic_api_key: Optional[str] = Field(default=None, max_length=300)


@api.put("/settings")
def save_settings(data: SettingsIn, db=Depends(get_db)):
    for store, s in data.stores.items():
        if store in STORES:
            db.execute("UPDATE store_settings SET enabled=?, postcode=? WHERE store=?",
                       (int(s.enabled), s.postcode.strip(), store))
    if data.woolies_discount_pct is not None:
        set_setting(db, "woolies_discount_pct", data.woolies_discount_pct)
    if data.second_stop_min is not None:
        set_setting(db, "second_stop_min", data.second_stop_min)
    if data.anthropic_api_key is not None:
        set_setting(db, "anthropic_api_key", data.anthropic_api_key.strip())
    db.commit()
    return {"ok": True}
