import sqlite3
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..db import BUILTIN_CONVERSIONS, get_db, row, rows

router = APIRouter(prefix="/api", tags=["locations & units"], dependencies=[Depends(current_user)])


class LocationIn(BaseModel):
    name: str = Field(max_length=100)
    is_freezer: Optional[bool] = None
    sort: int = Field(default=0, ge=-1_000_000, le=1_000_000)  # sqlite can't store past 64 bits


class UnitIn(BaseModel):
    name: str = Field(max_length=50)
    name_plural: str = Field(default="", max_length=50)


class ConversionIn(BaseModel):
    from_unit_id: int
    to_unit_id: int
    # bounded both ways so chaining rules can't overflow to infinity or round to zero
    factor: float = Field(ge=1e-9, le=1e9, allow_inf_nan=False)


def _name(s):
    s = (s or "").strip()
    if not s:
        raise HTTPException(400, "Name can't be empty")
    return s


@router.get("/locations")
def list_locations(db=Depends(get_db)):
    return rows(db.execute("""
        SELECT l.*, (SELECT COUNT(DISTINCT product_id) FROM stock s WHERE s.location_id = l.id) AS product_count
        FROM locations l ORDER BY sort, name"""))


@router.post("/locations", status_code=201)
def add_location(data: LocationIn, db=Depends(get_db)):
    try:
        cur = db.execute("INSERT INTO locations (name, is_freezer, sort) VALUES (?, ?, ?)",
                         (_name(data.name), int(bool(data.is_freezer)), data.sort))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "There's already a location called that")
    db.commit()
    return row(db.execute("SELECT * FROM locations WHERE id = ?", (cur.lastrowid,)))


@router.put("/locations/{loc_id}")
def edit_location(loc_id: int, data: LocationIn, db=Depends(get_db)):
    try:
        db.execute("UPDATE locations SET name = ?, is_freezer = COALESCE(?, is_freezer), sort = ? WHERE id = ?",
                   (_name(data.name), (int(data.is_freezer) if data.is_freezer is not None else None), data.sort, loc_id))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "There's already a location called that")
    db.commit()
    loc = row(db.execute("SELECT * FROM locations WHERE id = ?", (loc_id,)))
    if not loc:
        raise HTTPException(404, "Location not found")
    return loc


@router.delete("/locations/{loc_id}")
def delete_location(loc_id: int, db=Depends(get_db)):
    stored = db.execute("SELECT COUNT(*) FROM cooked_batches WHERE location_id = ?", (loc_id,)).fetchone()[0]
    if stored:
        raise HTTPException(400, f"Still holds {stored} stored meal(s), move or use them first")
    try:
        db.execute("DELETE FROM locations WHERE id = ?", (loc_id,))
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        raise HTTPException(400, "Location still holds stored meals, move or use them first")
    return {"ok": True}


@router.get("/units")
def list_units(db=Depends(get_db)):
    return rows(db.execute("SELECT * FROM units ORDER BY name"))


@router.post("/units", status_code=201)
def add_unit(data: UnitIn, db=Depends(get_db)):
    name = _name(data.name)
    try:
        cur = db.execute("INSERT INTO units (name, name_plural) VALUES (?, ?)",
                         (name, data.name_plural.strip() or name))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "That unit already exists")
    db.commit()
    return row(db.execute("SELECT * FROM units WHERE id = ?", (cur.lastrowid,)))


@router.put("/units/{unit_id}")
def edit_unit(unit_id: int, data: UnitIn, db=Depends(get_db)):
    name = _name(data.name)
    try:
        db.execute("UPDATE units SET name = ?, name_plural = ? WHERE id = ?",
                   (name, data.name_plural.strip() or name, unit_id))
    except sqlite3.IntegrityError:
        raise HTTPException(400, "That unit already exists")
    db.commit()
    unit = row(db.execute("SELECT * FROM units WHERE id = ?", (unit_id,)))
    if not unit:
        raise HTTPException(404, "Unit not found")
    return unit


@router.delete("/units/{unit_id}")
def delete_unit(unit_id: int, db=Depends(get_db)):
    used = db.execute("SELECT COUNT(*) FROM products WHERE unit_id = ? OR purchase_unit_id = ?",
                      (unit_id, unit_id)).fetchone()[0]
    if used:
        raise HTTPException(400, f"Still used by {used} product(s)")
    try:
        db.execute("DELETE FROM units WHERE id = ?", (unit_id,))
        db.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(400, "Unit is still used by a recipe")
    return {"ok": True}


@router.get("/conversions")
def list_conversions(db=Depends(get_db)):
    out = rows(db.execute("""
        SELECT c.*, f.name AS from_unit, t.name AS to_unit FROM unit_conversions c
        JOIN units f ON f.id = c.from_unit_id JOIN units t ON t.id = c.to_unit_id
        ORDER BY f.name"""))
    for c in out:
        c["automatic"] = any(c["from_unit"].lower() == f.lower() and c["to_unit"].lower() == t.lower() and c["factor"] == factor
                             for f, t, factor in BUILTIN_CONVERSIONS)
    return out


@router.post("/conversions", status_code=201)
def add_conversion(data: ConversionIn, db=Depends(get_db)):
    if data.factor <= 0 or data.from_unit_id == data.to_unit_id:
        raise HTTPException(400, "Pick two different units and a factor above zero")
    for unit_id in (data.from_unit_id, data.to_unit_id):
        if not db.execute("SELECT id FROM units WHERE id=?", (unit_id,)).fetchone():
            raise HTTPException(400, "Conversion unit not found")
    db.execute("""INSERT INTO unit_conversions (from_unit_id, to_unit_id, factor) VALUES (?, ?, ?)
                  ON CONFLICT(from_unit_id, to_unit_id) DO UPDATE SET factor = excluded.factor""",
               (data.from_unit_id, data.to_unit_id, data.factor))
    db.commit()
    return {"ok": True}


@router.delete("/conversions/{conv_id}")
def delete_conversion(conv_id: int, db=Depends(get_db)):
    db.execute("DELETE FROM unit_conversions WHERE id = ?", (conv_id,))
    db.commit()
    return {"ok": True}
