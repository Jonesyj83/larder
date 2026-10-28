"""Shared walk-the-whole-catalogue logic, used by the Coles, Woolworths and
Aldi and IGA crawlers. Each store's own script just supplies its category list,
its own fetch function, and which tables/id column to write into -- the
resume-on-failure, backoff and append-only history bits are identical
across the stores so they live here once."""
import argparse
import fcntl
import json
import os
import sqlite3
import sys
import time

from app.pricing import price_observation
from app.pricing.stores import discount_was_price

STORE_NAMES = {"coles": "Coles", "woolworths": "Woolworths", "aldi": "Aldi", "iga": "IGA"}


# A finished pass that sees fewer than this share of the products the last
# good pass saw is taken as a broken crawl, not as the store's new range.
COLLAPSE_RATIO = 0.7


def crawl(db, *, catalogue_table, history_table, progress_table, id_field,
          categories, fetch, delay=12.0, page_size=48, sleep=None, log=print, max_retries=2, classification=False,
          resume_only=False):
    sleep = sleep or time.sleep
    store = catalogue_table.removesuffix("_catalogue")
    extra_column = ", classification" if classification else ""
    extra_value = ",?" if classification else ""
    extra_update = ", classification=CASE WHEN ? THEN classification ELSE excluded.classification END" if classification else ""

    def saved_progress():
        return {r["category"]: r for r in db.execute(
            f"SELECT category, next_page, done, products, last_products FROM {progress_table}").fetchall()}

    progress = saved_progress()
    states = [progress.get(category) for category in categories]
    if resume_only and not any(state and not state["done"] for state in states):
        # Nothing part way through: the last pass finished, or none has begun.
        # Starting a new pass is the weekly run's job, so leave everything be.
        log("nothing to resume -- the last pass finished")
        return {"categories": len(categories), "products": 0, "blocked": False, "suspect": [],
                "complete": False, "idle": True}
    # A complete pass is the starting point for the next scheduled crawl.
    # Any unfinished category means this is a resume, so preserve all saved
    # category/page positions in that case.
    new_pass = not any(states)
    if (states and any(state and state["done"] for state in states)
            and all(state is None or state["done"] for state in states)):
        db.execute(f"UPDATE {progress_table} SET next_page=1, done=0, products=0 WHERE category IN ({','.join('?' for _ in categories)})",
                   tuple(categories))
        # A category the store no longer lists would otherwise sit unfinished
        # for good, and look like work for a resume run every day.
        db.execute(f"DELETE FROM {progress_table} WHERE category NOT IN ({','.join('?' for _ in categories)})",
                   tuple(categories))
        progress = saved_progress()
        new_pass = True
    if new_pass:
        db.execute("""INSERT INTO crawl_passes(store, started_at, products) VALUES(?, datetime('now'), 0)
            ON CONFLICT(store) DO UPDATE SET started_at=excluded.started_at, products=0""", (store,))
    else:
        # Resuming a pass that began before passes were dated.
        db.execute("INSERT OR IGNORE INTO crawl_passes(store, started_at) VALUES(?, NULL)", (store,))
    db.commit()
    pass_started = db.execute("SELECT started_at FROM crawl_passes WHERE store=?", (store,)).fetchone()["started_at"]
    # Products already written this pass, by id. A product listed in more
    # than one category keeps the first one it was seen in, so its category
    # doesn't flip with crawl order, and its price is only written again if
    # it has actually changed since.
    written = set()
    total_written = 0
    suspect = []
    requested = False
    for category in categories:
        state = progress.get(category)
        if state and state["done"]:
            continue
        page = state["next_page"] if state else 1
        seen = state["products"] if state and page > 1 else 0
        previously = state["last_products"] if state else None
        misses = 0
        while True:
            if requested:
                sleep(delay)
            requested = True
            try:
                products, total = fetch(category, page)
            except Exception as exc:
                misses += 1
                # A soft block doesn't clear mid-run no matter how long
                # this one run backs off for -- better to save the spot
                # and come back next time than burn every remaining
                # category trying the same wall and getting nothing.
                log(f"{category} page {page} failed: {type(exc).__name__}: {exc}")
                if misses >= max_retries:
                    log(f"blocked for now -- picking back up at {category} page {page} next run")
                    db.execute(f"""INSERT INTO {progress_table}(category, next_page, done, products) VALUES(?,?,0,?)
                        ON CONFLICT(category) DO UPDATE SET next_page=excluded.next_page, done=0, products=excluded.products""",
                        (category, page, seen))
                    db.commit()
                    return {"categories": len(categories), "products": total_written, "blocked": True,
                            "suspect": suspect, "complete": False}
                sleep(delay * (3 ** misses))
                continue
            if not products and page == 1 and previously:
                # Nothing at all where the last pass found products is far
                # more likely a page that failed to parse, or a retailer
                # change, than a whole category emptying overnight.
                misses += 1
                log(f"{category} came back empty, though it had {previously} products last time")
                if misses < max_retries:
                    sleep(delay * (3 ** misses))
                    continue
                # Left unfinished, so the next run asks again. That run takes
                # an empty answer at its word, so a category the store really
                # has dropped doesn't hold up every pass from then on.
                db.execute(f"""INSERT INTO {progress_table}(category, next_page, done, products, last_products) VALUES(?,1,0,0,0)
                    ON CONFLICT(category) DO UPDATE SET next_page=1, done=0, products=0, last_products=0""", (category,))
                db.commit()
                suspect.append(category)
                break
            misses = 0
            if not products:
                # Run out of results after some pages -- the normal end.
                db.execute(f"""INSERT INTO {progress_table}(category, next_page, done, products, last_products) VALUES(?,?,1,?,?)
                    ON CONFLICT(category) DO UPDATE SET next_page=excluded.next_page, done=1,
                        products=excluded.products, last_products=excluded.last_products""", (category, page, seen, seen))
                db.commit()
                break
            for p in products:
                if catalogue_table == 'aldi_catalogue':
                    from app.pricing.stores import aldi_classification
                    p = dict(p, classification=aldi_classification(category))
                # Whatever a store's adapter sends, only a real discount
                # is kept as a was price in the snapshot or the history.
                p = dict(p, was_price=discount_was_price(p["price"], p["was_price"]))
                item_id = p[id_field]
                # Written by an earlier run of this same pass counts too, when
                # a block meant the pass was finished off by a later run.
                stored = db.execute(f"SELECT updated_at FROM {catalogue_table} WHERE {id_field}=?", (item_id,)).fetchone()
                repeat = item_id in written or bool(stored and pass_started and stored["updated_at"] > pass_started)
                written.add(item_id)
                db.execute(f"""INSERT INTO {catalogue_table}
                        ({id_field}, name, brand, size, price, was_price, unit_price, unit_measure, price_basis, category{extra_column}, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?{extra_value},datetime('now'))
                    ON CONFLICT({id_field}) DO UPDATE SET
                        name=excluded.name, brand=excluded.brand, size=excluded.size,
                        price=excluded.price, was_price=excluded.was_price, unit_price=excluded.unit_price,
                        unit_measure=excluded.unit_measure, price_basis=excluded.price_basis,
                        category=CASE WHEN ? THEN category ELSE excluded.category END{extra_update}, updated_at=excluded.updated_at""",
                    (item_id, p["name"], p["brand"], p["size"], p["price"], p["was_price"],
                     p["unit_price"], p["unit_measure"], json.dumps(p.get("price_basis") or {}), category) +
                    ((json.dumps(p.get("classification") or {}, ensure_ascii=False),) if classification else ()) +
                    (repeat,) + ((repeat,) if classification else ()))
                if repeat:
                    latest = db.execute(f"""SELECT * FROM {history_table} WHERE {id_field}=?
                        ORDER BY checked_at DESC, id DESC LIMIT 1""", (item_id,)).fetchone()
                    if latest and price_observation(dict(latest)) == price_observation(p):
                        continue
                else:
                    total_written += 1
                # Append-only -- this is what the price-history graph and
                # fake-special checks actually read from. The row above
                # only ever holds the latest snapshot for fast matching.
                # Every pass adds one row per product even when the price
                # hasn't moved: the usual price is a median over those
                # weekly sightings, and a "special" at the same price week
                # after week is only caught because each week is on record.
                db.execute(f"""INSERT INTO {history_table}
                        ({id_field}, price, was_price, unit_price, unit_measure, price_basis, checked_at)
                    VALUES (?,?,?,?,?,?,datetime('now'))""",
                    (item_id, p["price"], p["was_price"], p["unit_price"], p["unit_measure"], json.dumps(p.get("price_basis") or {})))
            seen += len(products)
            # The page that comes back short is the last one, whatever size
            # the store's pages have drifted to; so is the page that brings
            # the count up to the total the store reports.
            finished = len(products) < page_size or bool(total) and seen >= total
            if len(products) < page_size and total and seen < total:
                log(f"{category} page {page} came back short with {seen} of {total} seen -- "
                    f"taking it as the last page; the store's page size may have changed")
            db.execute(f"""INSERT INTO {progress_table}(category, next_page, done, products, last_products) VALUES(?,?,?,?,?)
                ON CONFLICT(category) DO UPDATE SET next_page=excluded.next_page, done=excluded.done,
                    products=excluded.products, last_products=COALESCE(excluded.last_products, last_products)""",
                (category, page + 1, int(finished), seen, seen if finished else None))
            db.execute("UPDATE crawl_passes SET products=products+? WHERE store=?", (len(products), store))
            db.commit()
            log(f"{category} page {page}: {len(products)} products ({total} total in category)")
            if finished:
                break
            page += 1
    result = {"categories": len(categories), "products": total_written, "blocked": False,
              "suspect": suspect, "complete": not suspect}
    if result["complete"]:
        result.update(_finish_pass(db, store, log))
    return result


def _finish_pass(db, store, log):
    """Compare a complete pass's product count with the last good pass's."""
    row = db.execute("SELECT started_at, products, last_products FROM crawl_passes WHERE store=?", (store,)).fetchone()
    if not row or row["started_at"] is None:
        return {"pass_products": None, "previous_pass_products": None, "collapsed": False}
    count, previous = row["products"], row["last_products"]
    collapsed = bool(previous) and count < previous * COLLAPSE_RATIO
    if collapsed:
        # Kept out of the baseline, so the next pass is still judged against
        # the last one that looked right.
        log(f"this pass saw {count} products, under {COLLAPSE_RATIO:.0%} of the {previous} "
            f"the last good pass saw -- treating it as a failed crawl")
    else:
        db.execute("UPDATE crawl_passes SET last_products=? WHERE store=?", (count, store))
        db.commit()
    return {"pass_products": count, "previous_pass_products": previous, "collapsed": collapsed}


def main(store, crawl, connect=None, argv=()):
    """Run one store's crawl from its script. Returns the exit status: 0 for
    a finished pass, 1 when a block stopped it short, a category came back
    empty unexpectedly, or the pass saw far fewer products than the last one,
    so systemd records that run as failed instead of looking like a good one.

    With --resume-only it only carries on a pass that a block or failure left
    unfinished, and does nothing (successfully) when the last pass finished,
    so it can run daily without ever crawling a finished pass again."""
    parser = argparse.ArgumentParser(description=f"Crawl the whole {STORE_NAMES[store]} catalogue.")
    parser.add_argument("--resume-only", action="store_true",
                        help="only carry on an unfinished pass; do nothing if the last one finished")
    resume_only = parser.parse_args(argv).resume_only
    from app import db as database
    if connect is None:
        database.init_db()
        connect = database.connect
    database.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # One crawl per store at a time. A resume run that finds the weekly one
    # going leaves it to it; the weekly run waits for a resume to finish.
    lock = os.open(database.DATA_DIR / f"{store}-catalogue.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if resume_only else 0))
        except BlockingIOError:
            print(f"{STORE_NAMES[store]} catalogue crawl is already running, leaving it to finish")
            return 0
        return _run(store, crawl, connect, resume_only)
    finally:
        os.close(lock)


def _run(store, crawl, connect, resume_only):
    db = connect()
    try:
        if resume_only and not db.execute(
                f"SELECT 1 FROM {store}_crawl_progress WHERE done=0 LIMIT 1").fetchone():
            print(f"{STORE_NAMES[store]} catalogue crawl: nothing to resume, the last pass finished")
            return 0
        run_id = db.execute("INSERT INTO crawl_runs(store) VALUES(?)", (store,)).lastrowid
        db.commit()
        try:
            result = crawl(db, resume_only=True) if resume_only else crawl(db)
        except BaseException as exc:
            _record_failure(db, run_id, f"{type(exc).__name__}: {exc}")
            raise
        if result.get("idle"):
            # Only the categories left over from a pass the store no longer
            # lists were unfinished; nothing was crawled, so it isn't a run.
            db.execute("DELETE FROM crawl_runs WHERE id=?", (run_id,))
            db.commit()
            print(f"{STORE_NAMES[store]} catalogue crawl: nothing to resume, the last pass finished")
            return 0
        good = succeeded(result)
        db.execute("""UPDATE crawl_runs SET finished_at=datetime('now'), products_seen=?, blocked=?,
                completed_pass=?, collapsed=?, error=? WHERE id=?""",
            (result["products"], int(result["blocked"]), int(result["complete"] and not result["blocked"]),
             int(bool(result.get("collapsed"))), None if good else outcome(result), run_id))
        db.commit()
    finally:
        db.close()
    print(f"{STORE_NAMES[store]} catalogue crawl: {result['products']} new/updated products this run, {outcome(result)}")
    return 0 if good else 1


def _record_failure(db, run_id, error):
    # The run's own error is the one worth seeing, so a database that won't
    # take this note (say it's locked) only gets a line in the log.
    try:
        db.rollback()
        db.execute("UPDATE crawl_runs SET finished_at=datetime('now'), error=? WHERE id=?", (error, run_id))
        db.commit()
    except sqlite3.Error as exc:
        print(f"could not record the failed run: {exc}", file=sys.stderr)


def succeeded(result):
    return result["complete"] and not result["blocked"] and not result.get("collapsed")


def outcome(result):
    notes = []
    if result["blocked"]:
        notes.append("hit a block, will resume next run")
    if result["suspect"]:
        notes.append(f"came back empty for {', '.join(result['suspect'])} unexpectedly, will try again next run")
    if result.get("collapsed"):
        notes.append(f"finished a pass but saw only {result['pass_products']} products against "
                     f"{result['previous_pass_products']} last time, so it doesn't count")
    return "; ".join(notes) or "finished a full pass"
