"""SQLite storage. One file, in data/ (or wherever LARDER_DATA points)."""
import os
import sqlite3
from pathlib import Path

DATA_DIR = Path(os.environ.get("LARDER_DATA", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = DATA_DIR / "larder.db"
RECEIPT_DIR = DATA_DIR / "receipts"
STORES = ("woolworths", "coles", "aldi", "iga")

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Everything in the house, or that has been. status is got, low or out.
-- A staple goes on the list by itself when it runs low or out.
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'got' CHECK (status IN ('got','low','out')),
    staple INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS meals (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS meal_items (
    meal_id INTEGER NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    PRIMARY KEY (meal_id, product_id)
);

-- The one shopping list.
CREATE TABLE IF NOT EXISTS list (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL UNIQUE REFERENCES products(id) ON DELETE CASCADE,
    qty INTEGER NOT NULL DEFAULT 1 CHECK (qty > 0),
    done INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',   -- 'staple', a meal name, or '' when added by hand
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY,
    store TEXT,
    bought_on TEXT,
    total REAL,
    file TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- What was bought, where, and what was paid. Also teaches store matching
-- which pack sizes and products this house actually buys.
CREATE TABLE IF NOT EXISTS order_history (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    amount REAL NOT NULL DEFAULT 1,
    store TEXT,
    size TEXT NOT NULL DEFAULT '',
    store_item_id TEXT NOT NULL DEFAULT '',
    store_name TEXT NOT NULL DEFAULT '',
    store_brand TEXT NOT NULL DEFAULT '',
    is_substitute INTEGER NOT NULL DEFAULT 0,
    price_paid REAL,
    receipt_text TEXT NOT NULL DEFAULT '',
    receipt_id INTEGER REFERENCES receipts(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS order_history_product ON order_history(product_id, created_at);

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Everything below is store prices: links from products to store items,
-- and the weekly catalogue crawls with their full history.
CREATE TABLE IF NOT EXISTS store_settings (
    store TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    postcode TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS product_store_links (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    store TEXT NOT NULL,
    store_item_id TEXT NOT NULL,
    store_name TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    needs_review INTEGER NOT NULL DEFAULT 0,
    is_substitute INTEGER NOT NULL DEFAULT 0,
    matched_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(product_id, store)
);
CREATE INDEX IF NOT EXISTS product_store_links_item ON product_store_links(store, store_item_id);
CREATE TABLE IF NOT EXISTS store_price_checks (
    id INTEGER PRIMARY KEY,
    link_id INTEGER NOT NULL REFERENCES product_store_links(id) ON DELETE CASCADE,
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    on_special INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS store_price_checks_latest ON store_price_checks(link_id, checked_at DESC, id DESC);

-- Coles blocks repeat requests to its live search, but its plain category
-- browse pages aren't walled at all -- so instead of searching Coles per
-- item, the whole catalogue gets crawled periodically and cached here, and
-- matching runs against this table like any other local lookup.
CREATE TABLE IF NOT EXISTS coles_catalogue (
    coles_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    category TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS coles_catalogue_name ON coles_catalogue(name);

-- Every crawl run's observation, kept forever -- coles_catalogue above is
-- only ever the latest snapshot (overwritten each run so matching stays
-- fast), but the history graph and "is this special actually real" both
-- need to see every price a product has ever shown, not just the newest
-- one. Same append-only idea as store_price_checks, just for the raw
-- catalogue instead of a household-matched product.
CREATE TABLE IF NOT EXISTS coles_catalogue_history (
    id INTEGER PRIMARY KEY,
    coles_id INTEGER NOT NULL REFERENCES coles_catalogue(coles_id) ON DELETE CASCADE,
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS coles_catalogue_history_latest ON coles_catalogue_history(coles_id, checked_at DESC, id DESC);

-- Coles' soft rate limit doesn't clear inside one run, so a crawl needs to
-- pick up next time where this one got cut off, not restart from scratch
-- and burn the same five pages for nothing.
-- products counts this pass's results so far; last_products is what the
-- category held the last time it finished, so a category that suddenly
-- comes back empty can be told apart from one that has simply run out.
CREATE TABLE IF NOT EXISTS coles_crawl_progress (
    category TEXT PRIMARY KEY,
    next_page INTEGER NOT NULL DEFAULT 1,
    done INTEGER NOT NULL DEFAULT 0,
    products INTEGER NOT NULL DEFAULT 0,
    last_products INTEGER
);

-- Same idea as the three Coles tables above, for Woolworths. Their search
-- box isn't blocked at all, but crawling the whole range up front still
-- beats asking live every time -- instant matching, and real history for
-- every product instead of just the ones on someone's list.
CREATE TABLE IF NOT EXISTS woolworths_catalogue (
    stockcode INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    category TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS woolworths_catalogue_name ON woolworths_catalogue(name);

CREATE TABLE IF NOT EXISTS woolworths_catalogue_history (
    id INTEGER PRIMARY KEY,
    stockcode INTEGER NOT NULL REFERENCES woolworths_catalogue(stockcode) ON DELETE CASCADE,
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS woolworths_catalogue_history_latest ON woolworths_catalogue_history(stockcode, checked_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS woolworths_crawl_progress (
    category TEXT PRIMARY KEY,
    next_page INTEGER NOT NULL DEFAULT 1,
    done INTEGER NOT NULL DEFAULT 0,
    products INTEGER NOT NULL DEFAULT 0,
    last_products INTEGER
);

-- Same idea again for Aldi. Aldi's own category pages already render
-- their full contents in one go (no further pagination), so each
-- category here only ever takes a single page -- the table shape stays
-- identical to the other two stores regardless.
CREATE TABLE IF NOT EXISTS aldi_catalogue (
    item_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    category TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS aldi_catalogue_name ON aldi_catalogue(name);

CREATE TABLE IF NOT EXISTS aldi_catalogue_history (
    id INTEGER PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES aldi_catalogue(item_id) ON DELETE CASCADE,
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS aldi_catalogue_history_latest ON aldi_catalogue_history(item_id, checked_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS aldi_crawl_progress (
    category TEXT PRIMARY KEY,
    next_page INTEGER NOT NULL DEFAULT 1,
    done INTEGER NOT NULL DEFAULT 0,
    products INTEGER NOT NULL DEFAULT 0,
    last_products INTEGER
);

CREATE TABLE IF NOT EXISTS aldi_special_offers (
    offer_id TEXT PRIMARY KEY, offer_date TEXT NOT NULL, category TEXT NOT NULL,
    item_id TEXT NOT NULL, brand TEXT NOT NULL DEFAULT '', name TEXT NOT NULL,
    size TEXT NOT NULL DEFAULT '', price REAL, unit_price REAL, unit_measure TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL, fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS aldi_special_offers_date ON aldi_special_offers(offer_date);

-- IGA prices belong to one physical store, not a national range.
CREATE TABLE IF NOT EXISTS iga_catalogue (
    item_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    category TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS iga_catalogue_name ON iga_catalogue(name);

CREATE TABLE IF NOT EXISTS iga_catalogue_history (
    id INTEGER PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES iga_catalogue(item_id) ON DELETE CASCADE,
    price REAL,
    was_price REAL,
    unit_price REAL,
    unit_measure TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS iga_catalogue_history_latest ON iga_catalogue_history(item_id, checked_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS iga_crawl_progress (
    category TEXT PRIMARY KEY,
    next_page INTEGER NOT NULL DEFAULT 1,
    done INTEGER NOT NULL DEFAULT 0,
    products INTEGER NOT NULL DEFAULT 0,
    last_products INTEGER
);

-- Each store's current catalogue pass: when it began, how many products it
-- has seen so far, and how many the last good complete pass saw, so a pass
-- that suddenly finds far fewer is flagged rather than taken as the store's
-- new range. started_at is NULL while the start of the pass isn't known.
CREATE TABLE IF NOT EXISTS crawl_passes (
    store TEXT PRIMARY KEY,
    started_at TEXT,
    products INTEGER NOT NULL DEFAULT 0,
    last_products INTEGER
);

-- One row per catalogue crawl run, written when it starts and filled in when
-- it ends, so a run that was blocked, went wrong or was killed part way is on
-- record and not only in a log file. completed_pass marks the run that
-- finished a whole pass; collapsed marks a pass that saw far fewer products
-- than the last good one. error says what went wrong, NULL for a good run.
CREATE TABLE IF NOT EXISTS crawl_runs (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    products_seen INTEGER,
    blocked INTEGER,
    completed_pass INTEGER,
    collapsed INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS crawl_runs_by_store ON crawl_runs(store, finished_at);

CREATE TABLE IF NOT EXISTS iga_catalogue_store (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    store_id TEXT NOT NULL,
    location TEXT NOT NULL
);

"""

# Remember the previous rowid because INSERT OR REPLACE can give text-keyed
# catalogue rows a new rowid without firing their delete triggers.
for _store, _key in (("coles", "coles_id"), ("woolworths", "stockcode"),
                     ("aldi", "item_id"), ("iga", "item_id")):
    _table = f"{_store}_catalogue"
    _mapping = f"{_table}_search_rows"
    SCHEMA += f"""
CREATE TABLE IF NOT EXISTS {_mapping}(item_id TEXT PRIMARY KEY, source_rowid INTEGER NOT NULL);
"""
    _indexes = []
    for _suffix, _tokenizer in (("fts", "porter unicode61 remove_diacritics 2"),
                                ("trigrams", "trigram")):
        _fts = f"{_table}_{_suffix}"
        _indexes.append(_fts)
        SCHEMA += f"""
CREATE VIRTUAL TABLE IF NOT EXISTS {_fts} USING fts5(name, brand, tokenize='{_tokenizer}');
INSERT OR REPLACE INTO {_fts}(rowid,name,brand) SELECT rowid,name,brand FROM {_table}
    WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE name='{_fts}_v1');
INSERT OR IGNORE INTO schema_migrations(name) VALUES('{_fts}_v1');
"""
    # Populate the rowid map once; subsequent writes maintain it with both indexes.
    SCHEMA += f"""
INSERT OR REPLACE INTO {_mapping}(item_id,source_rowid) SELECT {_key},rowid FROM {_table}
    WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE name='{_mapping}_v1');
INSERT OR IGNORE INTO schema_migrations(name) VALUES('{_mapping}_v1');
"""
    for _event in ("INSERT", "UPDATE", "DELETE"):
        _body = ""
        if _event != "INSERT":
            for _fts in _indexes:
                _body += f"DELETE FROM {_fts} WHERE rowid=old.rowid;\n"
            _body += f"DELETE FROM {_mapping} WHERE item_id=old.{_key};\n"
        if _event != "DELETE":
            for _fts in _indexes:
                _body += f"DELETE FROM {_fts} WHERE rowid=(SELECT source_rowid FROM {_mapping} WHERE item_id=new.{_key});\n"
                _body += f"INSERT OR REPLACE INTO {_fts}(rowid,name,brand) VALUES(new.rowid,new.name,new.brand);\n"
            _body += f"INSERT OR REPLACE INTO {_mapping}(item_id,source_rowid) VALUES(new.{_key},new.rowid);\n"
        SCHEMA += f"CREATE TRIGGER IF NOT EXISTS {_table}_search_{_event.lower()} AFTER {_event} ON {_table} BEGIN\n{_body}END;\n"

# v1 household tables. Their data isn't carried over; the catalogue and its
# price history are, since those took weeks of crawling to build.
V1_TABLES = ("household_notes_fts", "household_notes", "api_keys", "locations", "unit_conversions",
             "barcodes", "stock", "stock_log", "shopping_list", "shopping_lists", "shopping_sources",
             "recipe_ingredients", "recipes", "planned_cooks", "meal_plan", "cooked_batches",
             "planning_requests", "household_preferences", "store_price_checks",
             "product_store_links", "order_history", "products", "units", "users")


def _drop_v1(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(products)")}
    if "unit_id" not in cols:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    for t in V1_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.execute("PRAGMA foreign_keys = ON")


def connect():
    # a write waits out a crawl's lock rather than failing after 5s
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _private(path, mode):
    try:
        if path.exists() and path.stat().st_uid == os.getuid():
            path.chmod(mode)
    except OSError:
        pass


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RECEIPT_DIR.mkdir(parents=True, exist_ok=True)
    conn = connect()
    conn.execute("PRAGMA journal_mode = WAL")
    _private(DATA_DIR, 0o700)
    _private(DB_PATH, 0o600)
    _drop_v1(conn)
    conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
    conn.executemany("INSERT OR IGNORE INTO store_settings(store) VALUES (?)", [(s,) for s in STORES])
    conn.commit()
    conn.close()


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def get_setting(db, key, default=None):
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_setting(db, key, value):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def row(cur):
    r = cur.fetchone()
    return dict(r) if r else None
