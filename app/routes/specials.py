import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user
from ..db import begin, get_db, row, rows
from ..pricing import CATALOGUE_STALE_DAYS, fresh_catalogue_sql
from ..pricing.stores import discount_was_price
from .shopping import add_item, record_source, resolve_list, _match_in_background

router = APIRouter(prefix='/api/specials', tags=['specials'], dependencies=[Depends(current_user)])
STORES = {
    'aldi': ('aldi_special_offers', 'offer_id', 'name'),
    'coles': ('coles_catalogue', 'coles_id', 'name'),
    'iga': ('iga_catalogue', 'item_id', 'name'),
    'woolworths': ('woolworths_catalogue', 'stockcode', 'name'),
}
WOOLWORTHS_CATEGORY_LABELS = {
    '1-E5BEE36E': 'Fruit & Veg', '1_D5A2236': 'Poultry, Meat & Seafood',
    '1_3151F6F': 'Deli', '1_6E4F4E4': 'Dairy, Eggs & Fridge',
    '1_DEB537E': 'Bakery', '1_ACA2FC2': 'Freezer',
    '1_717445A': 'Snacks & Confectionery', '1_39FD49C': 'Pantry',
    '1_F229FBE': 'International Foods', '1_5AF3A0A': 'Drinks',
    '1_8E4DA6F': 'Beer, Wine & Spirits', '1_8D61DD6': 'Beauty',
    '1_894D0A8': 'Personal Care', '1_9851658': 'Health & Wellness',
    '1_2432B58': 'Cleaning & Maintenance', '1_717A94B': 'Baby',
    '1_61D6FEB': 'Pet', '1_DEA3ED5': 'Home & Lifestyle',
}
COLES_CATEGORY_LABELS = {
    'health-beauty': 'Health & beauty', 'pantry': 'Pantry', 'liquorland': 'Liquorland',
    'chips-chocolates-snacks': 'Chips, chocolate & snacks', 'health-dietary': 'Health & dietary',
    'drinks': 'Drinks', 'home-garden': 'Home & garden', 'international-foods': 'International foods',
    'cleaning-laundry': 'Cleaning & laundry', 'pet': 'Pet', 'dairy-eggs-fridge': 'Dairy, eggs & fridge',
    'frozen': 'Frozen', 'baby': 'Baby', 'meat-seafood': 'Meat & seafood', 'deli': 'Deli',
    'bakery': 'Bakery', 'big-pack-value': 'Big pack value',
}
IGA_CATEGORY_LABELS = {
    'pantry': 'Pantry', 'drinks': 'Drinks', 'household': 'Household',
    'health_and_beauty': 'Health & beauty', 'dairy_eggs_and_fridge': 'Dairy, eggs & fridge',
    'frozen': 'Frozen', 'pet': 'Pet', 'bakery': 'Bakery', 'liquor_food': 'Liquor',
    'baby': 'Baby', 'fruit_and_vegetable': 'Fruit & vegetables',
    'meat_seafood_and_deli': 'Meat, seafood & deli',
}


def _taxonomy(classification, native_category='', store=''):
    """Return a readable source category and its native alcohol classification."""
    try:
        data = json.loads(classification or '{}')
    except (TypeError, ValueError):
        data = {}
    paths = data.get('primary') if isinstance(data, dict) else []
    paths = [p for p in paths if isinstance(p, list)] if isinstance(paths, list) else []
    labels = [str(label).strip() for path in paths for label in path if str(label).strip()]
    retailer = data.get('retailer') if isinstance(data, dict) else {}
    heir = retailer.get('merchandiseHeir') if isinstance(retailer, dict) else {}
    group = heir.get('categoryGroup') if isinstance(heir, dict) else None
    native = str(native_category or '').strip()
    if store == 'woolworths':
        alcohol = native == '1_8E4DA6F'
    elif store == 'coles':
        alcohol = native.casefold() == 'liquorland' or str(group or '').casefold() == 'liquor'
    elif store == 'iga':
        alcohol = native.casefold().replace('_', ' ') == 'liquor food'
    else:
        alcohol = str(group or '').casefold() == 'liquor'
    # The second breadcrumb level is the useful browse grouping (e.g. Wine,
    # Pantry, Spirits); use the root when the source has no deeper level.
    category = next((str(path[1]).strip() for path in paths if len(path) > 1 and str(path[1]).strip()), None)
    if not category:
        category = next((str(path[0]).strip() for path in paths if path and str(path[0]).strip()), None)
    if native and store == 'woolworths' and native in WOOLWORTHS_CATEGORY_LABELS:
        category = WOOLWORTHS_CATEGORY_LABELS[native]
    elif native and store == 'coles' and native.casefold() == 'liquorland':
        category = 'Liquorland'
    elif native and store == 'iga' and native.casefold().replace('_', ' ') == 'liquor food':
        category = 'Liquor'
    return category, alcohol, labels


def _native_category_label(value, store):
    """Format a source category for display without changing its filter value."""
    value = str(value or '').strip()
    if store == 'woolworths':
        return WOOLWORTHS_CATEGORY_LABELS.get(value, 'Other')
    if store == 'coles':
        return COLES_CATEGORY_LABELS.get(value.casefold(), value.replace('-', ' ').replace('_', ' ').title())
    if store == 'iga':
        return IGA_CATEGORY_LABELS.get(value.casefold(), value.replace('_', ' ').replace('-', ' ').title())
    return value


def _alcohol_sql(alias, store):
    native = {'woolworths': f"{alias}.category='1_8E4DA6F'",
              'coles': f"lower({alias}.category)='liquorland'",
              'iga': f"lower(replace({alias}.category,'_',' '))='liquor food'"}.get(store, '0')
    # Native source categories and Coles' merchandise group identify alcohol;
    # arbitrary path labels can describe non-alcohol products such as wine gums.
    return f"({native} OR COALESCE(lower(json_extract({alias}.classification,'$.retailer.merchandiseHeir.categoryGroup'))='liquor',0))"


def _special_categories(db, store, where, params, deals):
    table = STORES[store][0]
    deal_filter = '' if deals == 'all' else (' AND ' if where else ' WHERE ') + (_alcohol_sql('c', store) if deals == 'alcohol' else f'NOT {_alcohol_sql("c", store)}')
    data = rows(db.execute(f'SELECT DISTINCT c.category FROM {table} c WHERE {where}{deal_filter}', params))
    values = {str(item['category']).strip() for item in data if item['category'] and str(item['category']).strip()}
    options = [{'value': value, 'label': _native_category_label(value, store)} for value in values]
    return sorted(options, key=lambda item: item['label'].casefold())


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
        status[store] = {'available': age is not None and -1 <= age <= CATALOGUE_STALE_DAYS,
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
                  AND {fresh_catalogue_sql(None)} ORDER BY name"""))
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


def specials_page(db, store, page=1, page_size=50, q='', category='', deals='grocery', today=None):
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
    source = {'available': age is not None and -1 <= age <= CATALOGUE_STALE_DAYS,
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
        where = f"price IS NOT NULL AND was_price IS NOT NULL AND was_price>price AND {fresh_catalogue_sql(None)}"
        if not source['available']:
            where += ' AND 0'
        order = 'name COLLATE NOCASE'
    search_params = []
    if search:
        pattern = '%' + q.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        search_params.extend((pattern, pattern))
    category_where = where + search
    if store == 'aldi':
        categories = rows(db.execute(f'SELECT DISTINCT category FROM {table} WHERE {category_where} ORDER BY category', [*params, *search_params]))
        categories = [{'value': value, 'label': value} for value in
                      sorted({r['category'] for r in categories if r['category']}, key=str.casefold)]
    else:
        categories = _special_categories(db, store, f"{where}{search}", [*params, *search_params], deals)
    deal_filter = ''
    if store != 'aldi' and deals == 'alcohol':
        deal_filter = f' AND {_alcohol_sql("c", store)}'
    elif store != 'aldi' and deals != 'all':
        deal_filter = f' AND NOT {_alcohol_sql("c", store)}'
    filter_params = []
    if category:
        where += ' AND c.category=?'
        filter_params.append(category)
    where += deal_filter
    query_params = [*params, *filter_params, *search_params]
    total = row(db.execute(f'SELECT COUNT(*) AS n FROM {table} c WHERE {where}{search}', query_params))['n']
    offset = (page - 1) * page_size
    date_fields = 'c.offer_date,c.category,c.fetched_at AS updated_at' if store == 'aldi' else 'NULL AS offer_date,c.category,c.updated_at,c.classification'
    select = f"""SELECT CAST(c.{id_col} AS TEXT) AS offer_id,c.{item_col} AS item_id,c.brand,c.name,c.size,c.price,
        {'NULL' if store == 'aldi' else 'c.was_price'} AS was_price,c.unit_price,c.unit_measure,{date_fields},
        l.product_id
        FROM {table} c LEFT JOIN product_store_links l ON l.store=? AND l.store_item_id=CAST(c.{item_col} AS TEXT)
        WHERE {where}{search} ORDER BY {order} LIMIT ? OFFSET ?"""
    records = rows(db.execute(select, [store, *query_params, page_size, offset]))
    for rec in records:
        if store != 'aldi':
            native_category = rec.get('category')
            rec['category'], rec['is_alcohol'], _ = _taxonomy(rec.pop('classification', '{}'), native_category, store)
            rec['category'] = _native_category_label(native_category, store) if native_category else rec['category']
        else:
            rec['is_alcohol'] = False
        rec.update(store=store, saving=round(rec['was_price'] - rec['price'], 2) if rec['was_price'] else None,
                   offer_state=('active' if rec.get('offer_date') == today.isoformat() else 'upcoming') if rec.get('offer_date') else None)
    pages = (total + page_size - 1) // page_size
    return {'offers': records, 'categories': categories, 'sources': {store: source}, 'aldi_caveat': 'Prices may vary between stores and stock is limited.',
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
    if age is None or not -1 <= age <= CATALOGUE_STALE_DAYS:
        return None
    date_filter = ' AND offer_date>=? AND offer_date<=?' if store == 'aldi' else f" AND price IS NOT NULL AND was_price IS NOT NULL AND was_price>price AND {fresh_catalogue_sql(None)}"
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
def list_specials(store: str | None = None, page: int = 1, page_size: int = 50, q: str = '',
                  category: str = '', deals: str = 'grocery', db=Depends(get_db)):
    if store is None:
        return specials(db)
    return specials_page(db, store, page, page_size, q, category, deals)


class AddSpecial(BaseModel):
    store: str
    offer_id: str = Field(min_length=1, max_length=200)


@router.post('/add')
def add_special(data: AddSpecial, db=Depends(get_db), user=Depends(current_user), background_tasks: BackgroundTasks = None):
    if data.store not in STORES:
        raise HTTPException(404, 'Unknown store')
    begin(db)
    offer = _special_offer(db, data.store, data.offer_id)
    if not offer:
        raise HTTPException(409, 'That offer is no longer available. Refresh Specials and review it again.')
    exact = row(db.execute('SELECT product_id FROM product_store_links WHERE store=? AND store_item_id=?',
                           (data.store, str(offer['item_id']))))
    product_id = exact['product_id'] if exact else None
    if product_id is None:
        existing = row(db.execute('SELECT id FROM products WHERE name=? COLLATE NOCASE ORDER BY id LIMIT 1',
                                  (offer['name'].strip(),)))
        if existing:
            conflict = row(db.execute('SELECT 1 FROM product_store_links WHERE product_id=? AND store=?',
                                      (existing['id'], data.store)))
            if not conflict:
                product_id = existing['id']
    size = (offer.get('size') or '').strip()
    if product_id is None:
        product_name = offer['name'].strip()
        if row(db.execute('SELECT 1 FROM products WHERE name=? COLLATE NOCASE LIMIT 1', (product_name,))):
            qualifiers = ' '.join(part for part in ((offer.get('brand') or '').strip(), size) if part)
            base_name = f"{product_name} ({qualifiers or 'special'})"
            product_name = base_name
            suffix = 2
            while row(db.execute('SELECT 1 FROM products WHERE name=? COLLATE NOCASE LIMIT 1', (product_name,))):
                product_name = f"{base_name} {suffix}"
                suffix += 1
        unit = row(db.execute("SELECT id FROM units WHERE lower(name)='each' ORDER BY id LIMIT 1"))
        unit_id = unit['id'] if unit else db.execute("INSERT INTO units(name) VALUES('each')").lastrowid
        product_id = db.execute("INSERT INTO products(name,unit_id) VALUES(?,?)", (product_name, unit_id)).lastrowid
    display_name = offer['name'].strip()
    if size and size.casefold() not in display_name.casefold():
        display_name = f'{display_name} {size}'
    link = row(db.execute('SELECT id FROM product_store_links WHERE store=? AND store_item_id=?',
                          (data.store, str(offer['item_id']))))
    list_id = resolve_list(db)
    store_snapshot = json.dumps({'store':data.store,'store_item_id':str(offer['item_id']),'offer_id':data.offer_id,'name':offer['name'],
        'size':offer.get('size') or '', 'price':offer['price'],'offer_date':offer.get('offer_date')},sort_keys=True)
    already = row(db.execute("""SELECT i.id FROM shopping_list i
        JOIN shopping_sources s ON s.item_id=i.id
        WHERE i.product_id IS NULL AND i.list_id=? AND i.done=0 AND s.kind='special'
          AND s.source_ref=? AND s.label=? ORDER BY i.id LIMIT 1""",
        (list_id, data.offer_id, data.store)))
    if not already:
        already = row(db.execute("SELECT id FROM shopping_list WHERE product_id=? AND list_id=? AND done=0 ORDER BY id LIMIT 1",
                                 (product_id, list_id)))
    with db:
        if product_id is not None and not exact and not link:
            cur = db.execute("""INSERT INTO product_store_links(product_id,store,store_item_id,store_name,size,matched_by)
                VALUES(?,?,?,?,?,?)""", (product_id,data.store,str(offer['item_id']),offer['name'],offer.get('size') or '',user['id']))
            link_id = cur.lastrowid
        elif exact or link:
            link_id = (exact and link and link['id']) or (link and link['id'])
        else:
            link_id = None
        if already:
            already_source = row(db.execute("SELECT 1 FROM shopping_sources WHERE item_id=? AND kind='special' AND source_ref=? AND label=?",
                                           (already['id'], data.offer_id, data.store)))
        else:
            already_source = None
        was_price = discount_was_price(offer['price'], offer.get('was_price'))
        observed = (offer['price'], was_price, offer.get('unit_price'), offer.get('unit_measure') or '', int(was_price is not None))
        if link_id and not already_source:
            db.execute("""INSERT INTO store_price_checks(link_id,price,was_price,unit_price,unit_measure,on_special)
                VALUES(?,?,?,?,?,?)""", (link_id, *observed))
        elif link_id and already_source:
            check = row(db.execute("SELECT id FROM store_price_checks WHERE link_id=? ORDER BY checked_at DESC,id DESC LIMIT 1", (link_id,)))
            if check:
                db.execute("UPDATE store_price_checks SET price=?,was_price=?,unit_price=?,unit_measure=?,on_special=? WHERE id=?",
                    (*observed, check['id']))
            else:
                db.execute("""INSERT INTO store_price_checks(link_id,price,was_price,unit_price,unit_measure,on_special)
                    VALUES(?,?,?,?,?,?)""", (link_id, *observed))
        if already:
            outcome, item_id = 'already_on_order', already['id']
            product_unit = row(db.execute('SELECT COALESCE(p.purchase_unit_id,p.unit_id) AS unit_id FROM products p WHERE p.id=?', (product_id,)))
            unit_id = product_unit['unit_id'] if product_unit else None
            db.execute('UPDATE shopping_list SET product_id=?,unit_id=COALESCE(unit_id,?),store_snapshot=?,display_name=? WHERE id=?',
                       (product_id,unit_id,store_snapshot,display_name,item_id))
            if not already_source:
                record_source(db, item_id, 'special', data.offer_id, data.store, 1, user['id'])
        else:
            item_id = add_item(db, product_id, 1, name='', user_id=user['id'], source='special',
                source_ref=data.offer_id, source_label=data.store, list_id=list_id, display_name=display_name,
                store_snapshot=store_snapshot)
            outcome = 'added'
    missing = db.execute("""SELECT 1 FROM store_settings s WHERE enabled=1 AND NOT EXISTS (
        SELECT 1 FROM product_store_links l WHERE l.product_id=? AND l.store=s.store)""", (product_id,)).fetchone()
    if missing and background_tasks is not None:
        name = row(db.execute("SELECT name FROM products WHERE id=?", (product_id,)))['name']
        background_tasks.add_task(_match_in_background, product_id, name)
    return {'outcome':outcome,'product_id':product_id,'item_id':item_id,'store':data.store}
