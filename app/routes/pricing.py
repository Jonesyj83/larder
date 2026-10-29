import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..auth import current_user
from ..db import get_db, row, rows
from .. import pricing
from ..pricing.stores import STORES, is_on_special
from ..stock import purchase_history

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/pricing", tags=["pricing"], dependencies=[Depends(current_user)])


class StoreIn(BaseModel):
    enabled: bool
    postcode: str = Field(default="", max_length=20)


class WeightBasis(BaseModel):
    per_kg: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    quantity_kg: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    rate_price: bool = False
    estimated: bool = False


class LinkIn(BaseModel):
    price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    was_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    unit_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    unit_measure: str | None = Field(default=None, max_length=100)
    price_basis: WeightBasis | None = None
    on_special: bool | None = None
    size: str = Field(default="", max_length=200)
    store: str
    store_item_id: str = Field(min_length=1, max_length=200)
    store_name: str = Field(min_length=1, max_length=500)


def check_store(store):
    if store not in STORES:
        raise HTTPException(404, "Unknown store")


def check_product(db, product_id, status=404):
    """status is 400 when the id came in a request body rather than the path."""
    if not db.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise HTTPException(status, "Product not found")


@router.get("/stores")
def list_stores(db=Depends(get_db)):
    passes = pricing.last_full_passes(db)
    settings = rows(db.execute("SELECT * FROM store_settings ORDER BY store"))
    # How often each store was shopped lately, so the order list can measure
    # its saving against the store the household actually uses.
    bought = {r["store"]: r["n"] for r in db.execute("""SELECT store, COUNT(*) AS n FROM order_history
        WHERE store IS NOT NULL AND created_at >= datetime('now', '-180 days') GROUP BY store""")}
    for setting in settings:
        setting.update(passes.get(setting["store"], {}))
        setting["bought"] = bought.get(setting["store"], 0)
    return settings


@router.put("/stores/{store}")
def set_store(store: str, data: StoreIn, db=Depends(get_db)):
    check_store(store)
    db.execute("""INSERT INTO store_settings(store,enabled,postcode) VALUES(?,?,?)
        ON CONFLICT(store) DO UPDATE SET enabled=excluded.enabled,postcode=excluded.postcode""",
        (store, int(data.enabled), data.postcode.strip()))
    db.commit()
    return row(db.execute("SELECT * FROM store_settings WHERE store=?", (store,)))


@router.get("/search")
def search_store(store: str, q: str = Query(min_length=1, max_length=200), db=Depends(get_db)):
    check_store(store)
    if not q.strip():
        raise HTTPException(400, "Search can't be empty")
    setting = db.execute("SELECT * FROM store_settings WHERE store=?", (store,)).fetchone()
    if store == "iga" and (not setting or not setting["postcode"].strip()):
        raise HTTPException(400, "IGA matching requires an area or postcode in Settings")
    try:
        return pricing.search(store, q.strip(), setting["postcode"] if setting else "", conn=db)
    except Exception:
        log.warning("Store search failed for %s", store, exc_info=True)
        raise HTTPException(502, "Store search unavailable")


@router.post("/products/auto-match")
def auto_match_all(db=Depends(get_db)):
    return pricing.auto_match_all(db)


@router.post("/products/{product_id}/link")
def set_link(product_id: int, data: LinkIn, db=Depends(get_db), user=Depends(current_user)):
    check_store(data.store)
    check_product(db, product_id)
    if not data.store_item_id.strip() or not data.store_name.strip():
        raise HTTPException(400, "Item ID and store name can't be empty")
    with db:
        link_id = pricing.link_product(db, product_id, data.store, data.store_item_id.strip(),
                                       data.store_name.strip(), user["id"], size=data.size.strip())
        pricing.record_price(db, link_id, data.model_dump())
    return row(db.execute("SELECT * FROM product_store_links WHERE id=?", (link_id,)))


@router.delete("/products/{product_id}/link/{store}")
def delete_link(product_id: int, store: str, db=Depends(get_db)):
    check_store(store)
    check_product(db, product_id)
    db.execute("DELETE FROM product_store_links WHERE product_id=? AND store=?", (product_id, store))
    db.commit()
    return {"ok": True}


@router.get("/products/{product_id}")
def product_prices(product_id: int, db=Depends(get_db)):
    check_product(db, product_id)
    links = rows(db.execute("SELECT * FROM product_store_links WHERE product_id=? ORDER BY store", (product_id,)))
    for link in links:
        link.update(pricing.link_price(db, link))
    return links


@router.get("/products/{product_id}/history")
def product_history(product_id: int, db=Depends(get_db)):
    check_product(db, product_id)
    links = rows(db.execute("""SELECT l.*, COALESCE(s.enabled,0) AS enabled
        FROM product_store_links l LEFT JOIN store_settings s ON s.store=l.store
        WHERE l.product_id=? ORDER BY l.store""", (product_id,)))
    for link in links:
        checks = rows(db.execute("""SELECT * FROM store_price_checks WHERE link_id=?
            ORDER BY checked_at,id""", (link["id"],)))
        # This is deliberately an explicit allowlist: store and identifier
        # column names cannot come from request data.
        catalogue_history = {
            "coles": ("coles_catalogue_history", "coles_id"),
            "woolworths": ("woolworths_catalogue_history", "stockcode"),
            "aldi": ("aldi_catalogue_history", "item_id"),
            "iga": ("iga_catalogue_history", "item_id"),
        }
        source = catalogue_history.get(link["store"])
        catalogue_rows = []
        if source:
            table, id_column = source
            catalogue_rows = rows(db.execute(
                f"SELECT price,was_price,unit_price,unit_measure,price_basis,checked_at,id "
                f"FROM {table} WHERE {id_column}=? ORDER BY checked_at,id",
                (link["store_item_id"],)))
        for observation in catalogue_rows:
            observation["source"] = "catalogue"
        for check in checks:
            check["source"] = "daily_check"
        observations = checks + catalogue_rows
        observations.sort(key=lambda item: (item["checked_at"], item["id"], item["source"]))
        # The usual price comes from the weekly catalogue observations only;
        # the recorded checks are copies of those and would skew it.
        typical, dates = pricing.usual_price(catalogue_rows)
        link["typical_price"] = typical
        link["history_dates"] = dates
        link["enough_history"] = typical is not None
        for item in observations:
            item["on_special"] = is_on_special(item["price"], item["was_price"])
            item["special_verdict"] = pricing.special_verdict(item, typical)
            item["fake_special"] = item["special_verdict"] == "not_cheaper"
        link["history"] = observations
    return {"stores": links, "purchases": purchase_history(db, product_id)}
