import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..db import get_db, row, rows
from .shopping import add_item, record_source, resolve_list
from .pricing import check_product

router = APIRouter(prefix='/api/specials', tags=['specials'], dependencies=[Depends(current_user)])
STORES = {
    'aldi': ('aldi_special_offers', 'offer_id', 'name'),
    'coles': ('coles_catalogue', 'coles_id', 'name'),
    'iga': ('iga_catalogue', 'item_id', 'name'),
    'woolworths': ('woolworths_catalogue', 'stockcode', 'name'),
}


def _freshness(db, store):
    if store == 'aldi':
        return row(db.execute('SELECT MAX(fetched_at) AS at FROM aldi_special_offers'))
    table = STORES[store][0]
    return row(db.execute(f'SELECT MAX(updated_at) AS at FROM {table}'))


def _iga_location(db):
    configured = row(db.execute('SELECT location FROM iga_catalogue_store WHERE id=1'))
    return configured['location'] if configured and configured['location'] else None


def specials(db, today=None):
    today = today or datetime.now(ZoneInfo('Australia/Perth')).date()
    out = []
    status = {}
    for store, (table, id_col, name_col) in STORES.items():
        stamp = _freshness(db, store)
        age = None
        if stamp and stamp['at']:
            try:
                age = (datetime.fromisoformat(stamp['at']).date() - today).days * -1
            except ValueError:
                pass
        status[store] = {'available': age is not None and -1 <= age <= 10,
                         'refreshed_at': stamp['at'] if stamp else None, 'age_days': age}
        if store == 'iga':
            status[store]['location'] = _iga_location(db)
        if store == 'aldi':
            records = rows(db.execute("""SELECT offer_id AS offer_id, item_id, brand, name, size, price,
                NULL AS was_price, unit_price, unit_measure, offer_date, category, fetched_at AS updated_at
                FROM aldi_special_offers WHERE offer_date>=? AND offer_date<=?
                ORDER BY offer_date,name""", (today.isoformat(), (today + timedelta(days=14)).isoformat())))
            if not status[store]['available']:
                records = []
        else:
            records = rows(db.execute(f"""SELECT CAST({id_col} AS TEXT) AS offer_id,{id_col} AS item_id,
                brand,name,size,price,was_price,unit_price,unit_measure,NULL AS offer_date,category,updated_at
                FROM {table} WHERE price IS NOT NULL AND was_price IS NOT NULL AND was_price>price
                  AND updated_at>=datetime('now','-10 days') ORDER BY name"""))
        if store != 'aldi' and not status[store]['available']:
            records = []
        for rec in records:
            link = row(db.execute('SELECT product_id FROM product_store_links WHERE store=? AND store_item_id=?',
                                  (store, str(rec['item_id']))))
            rec['product_id'] = link['product_id'] if link else None
            rec.update(store=store, saving=round(rec['was_price'] - rec['price'], 2) if rec['was_price'] else None,
                       offer_state=('active' if rec.get('offer_date') == today.isoformat() else 'upcoming')
                       if rec.get('offer_date') else None)
            out.append(rec)
    out.sort(key=lambda x: (x['store'], x.get('offer_date') or '', x['name'].casefold()))
    return {'offers': out, 'sources': status, 'aldi_caveat': 'Prices may vary between stores and stock is limited.'}


def specials_page(db, store, page=1, page_size=50, q='', today=None):
    """Return one bounded store page, with filtering and paging performed by SQLite."""
    if store not in STORES:
        raise HTTPException(404, 'Unknown store')
    page = max(1, page)
    page_size = min(60, max(1, page_size))
    today = today or datetime.now(ZoneInfo('Australia/Perth')).date()
    status = _freshness(db, store)
    age = None
    if status and status['at']:
        try:
            age = (datetime.fromisoformat(status['at']).date() - today).days * -1
        except ValueError:
            pass
    source = {'available': age is not None and -1 <= age <= 10,
              'refreshed_at': status['at'] if status else None, 'age_days': age}
    if store == 'iga':
        source['location'] = _iga_location(db)
    table, id_col, _ = STORES[store]
    item_col = 'item_id' if store == 'aldi' else id_col
    search = f" AND (name LIKE ? ESCAPE '\\' OR brand LIKE ? ESCAPE '\\')" if q.strip() else ''
    params = []
    if store == 'aldi':
        where = 'offer_date>=? AND offer_date<=?'
        params.extend((today.isoformat(), (today + timedelta(days=14)).isoformat()))
        if not source['available']:
            where += ' AND 0'
        order = 'offer_date,name COLLATE NOCASE'
    else:
        where = "price IS NOT NULL AND was_price IS NOT NULL AND was_price>price AND updated_at>=datetime('now','-10 days')"
        if not source['available']:
            where += ' AND 0'
        order = 'name COLLATE NOCASE'
    if search:
        pattern = '%' + q.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        params.extend((pattern, pattern))
    total = row(db.execute(f'SELECT COUNT(*) AS n FROM {table} WHERE {where}{search}', params))['n']
    offset = (page - 1) * page_size
    date_fields = 'c.offer_date,c.category,c.fetched_at AS updated_at' if store == 'aldi' else 'NULL AS offer_date,c.category,c.updated_at'
    select = f"""SELECT CAST(c.{id_col} AS TEXT) AS offer_id,c.{item_col} AS item_id,c.brand,c.name,c.size,c.price,
        {'NULL' if store == 'aldi' else 'c.was_price'} AS was_price,c.unit_price,c.unit_measure,{date_fields},
        l.product_id
        FROM {table} c LEFT JOIN product_store_links l ON l.store=? AND l.store_item_id=CAST(c.{item_col} AS TEXT)
        WHERE {where}{search} ORDER BY {order} LIMIT ? OFFSET ?"""
    records = rows(db.execute(select, [store, *params, page_size, offset]))
    for rec in records:
        rec.update(store=store, saving=round(rec['was_price'] - rec['price'], 2) if rec['was_price'] else None,
                   offer_state=('active' if rec.get('offer_date') == today.isoformat() else 'upcoming') if rec.get('offer_date') else None)
    pages = (total + page_size - 1) // page_size
    return {'offers': records, 'sources': {store: source}, 'aldi_caveat': 'Prices may vary between stores and stock is limited.',
            'pagination': {'page': page, 'page_size': page_size, 'total': total, 'pages': pages,
                           'has_previous': page > 1, 'has_next': offset + len(records) < total}}


def _special_offer(db, store, offer_id, today=None):
    """Look up one selected offer directly so add confirmation is independent of paging."""
    today = today or datetime.now(ZoneInfo('Australia/Perth')).date()
    table, id_col, _ = STORES[store]
    item_col = 'item_id' if store == 'aldi' else id_col
    stamp = _freshness(db, store)
    try:
        age = (datetime.fromisoformat(stamp['at']).date() - today).days * -1 if stamp and stamp['at'] else None
    except ValueError:
        age = None
    if age is None or not -1 <= age <= 10:
        return None
    date_filter = ' AND offer_date>=? AND offer_date<=?' if store == 'aldi' else " AND price IS NOT NULL AND was_price IS NOT NULL AND was_price>price AND updated_at>=datetime('now','-10 days')"
    params = [offer_id]
    if store == 'aldi':
        params.extend((today.isoformat(), (today + timedelta(days=14)).isoformat()))
    rec = row(db.execute(f"""SELECT CAST(c.{id_col} AS TEXT) AS offer_id,c.{item_col} AS item_id,c.brand,c.name,c.size,c.price,
        {'NULL' if store == 'aldi' else 'c.was_price'} AS was_price,c.unit_price,c.unit_measure,
        {'c.offer_date,c.category,c.fetched_at AS updated_at' if store == 'aldi' else 'NULL AS offer_date,c.category,c.updated_at'},
        l.product_id FROM {table} c LEFT JOIN product_store_links l ON l.store=? AND l.store_item_id=CAST(c.{item_col} AS TEXT)
        WHERE CAST(c.{id_col} AS TEXT)=?{date_filter} LIMIT 1""", [store, *params]))
    if rec:
        rec.update(store=store, saving=round(rec['was_price'] - rec['price'], 2) if rec['was_price'] else None,
                   offer_state=('active' if rec.get('offer_date') == today.isoformat() else 'upcoming') if rec.get('offer_date') else None)
    return rec


@router.get('')
def list_specials(store: str | None = None, page: int = 1, page_size: int = 50, q: str = '', db=Depends(get_db)):
    if store is None:
        return specials(db)
    return specials_page(db, store, page, page_size, q)


class AddSpecial(BaseModel):
    store: str
    offer_id: str = Field(min_length=1, max_length=200)
    product_id: int | None = None
    create_product: bool = False
    product_name: str = Field(default='', max_length=200)


@router.post('/add')
def add_special(data: AddSpecial, db=Depends(get_db), user=Depends(current_user)):
    if data.store not in STORES:
        raise HTTPException(404, 'Unknown store')
    offer = _special_offer(db, data.store, data.offer_id)
    if not offer:
        raise HTTPException(409, 'That offer is no longer available. Refresh Specials and review it again.')
    id_col = STORES[data.store][1]
    exact = row(db.execute('SELECT product_id FROM product_store_links WHERE store=? AND store_item_id=?',
                           (data.store, str(offer['item_id']))))
    if exact:
        product_id = exact['product_id']
        if data.product_id and data.product_id != product_id:
            raise HTTPException(409, 'This store item is already linked to a different household product.')
    elif data.product_id:
        check_product(db, data.product_id)
        conflict = row(db.execute('SELECT product_id FROM product_store_links WHERE product_id=? AND store=?',
                                  (data.product_id, data.store)))
        if conflict:
            raise HTTPException(409, 'This household product already has a different match for this store.')
        product_id = data.product_id
    elif data.create_product and data.product_name.strip():
        unit = row(db.execute("SELECT id FROM units WHERE name='each' COLLATE NOCASE ORDER BY id LIMIT 1"))
        if not unit:
            unit = row(db.execute('SELECT id FROM units ORDER BY id LIMIT 1'))
        cur = db.execute('INSERT INTO products(name,unit_id) VALUES(?,?)', (data.product_name.strip(), unit['id']))
        product_id = cur.lastrowid
    else:
        raise HTTPException(400, 'Choose an existing household product or enter a name to create one.')
    link = row(db.execute('SELECT id FROM product_store_links WHERE product_id=? AND store=?', (product_id, data.store)))
    with db:
        if not link:
            cur = db.execute("""INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size,matched_by)
                VALUES(?,?,?,?,?,?)""", (product_id,data.store,str(offer['item_id']),offer['name'],offer.get('size') or '',user['id']))
            link_id = cur.lastrowid
        else:
            link_id = link['id']
        db.execute("""INSERT INTO store_price_checks(link_id,price,was_price,unit_price,unit_measure,on_special)
            VALUES(?,?,?,?,?,1)""", (link_id,offer['price'],offer.get('was_price'),offer.get('unit_price'),offer.get('unit_measure') or ''))
        list_id = resolve_list(db)
        store_snapshot = json.dumps({'store':data.store,'store_item_id':str(offer['item_id']),'offer_id':data.offer_id,'name':offer['name'],
            'size':offer.get('size') or '', 'price':offer['price'],'offer_date':offer.get('offer_date')},sort_keys=True)
        already = row(db.execute("""SELECT id FROM shopping_list WHERE product_id=? AND list_id=? AND done=0
            ORDER BY id LIMIT 1""", (product_id,list_id)))
        if already:
            outcome, item_id = 'already_on_order', already['id']
            db.execute('UPDATE shopping_list SET store_snapshot=? WHERE id=?', (store_snapshot, item_id))
            record_source(db, item_id, 'special', data.offer_id, data.store, 1, user['id'])
        else:
            item_id = add_item(db, product_id, 1, name='', user_id=user['id'], source='special',
                source_ref=data.offer_id, source_label=data.store, list_id=list_id,
                store_snapshot=store_snapshot)
            outcome = 'added'
    return {'outcome':outcome,'product_id':product_id,'item_id':item_id,'store':data.store}
