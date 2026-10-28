#!/usr/bin/env python3
"""Nightly upkeep for this household's store links, outside the web process.

Run from a checkout with its virtual environment and LARDER_DATA set to the
same directory as the web service. Example cron entry (nightly at 03:15):
15 3 * * * cd /opt/larder && LARDER_DATA=/var/lib/larder .venv/bin/python scripts/refresh_prices.py >> /var/log/larder-prices.log 2>&1

Store prices come from the weekly catalogue crawls (scripts/*_catalogue_crawl.py),
not from asking the stores. Each night this:

- looks up every linked item in its store's local catalogue by its retailer ID
  and records a price observation only when the catalogue shows a different
  price from the last one recorded, dated by the crawl that saw it. A product
  missing from the last two crawls records nothing; the app shows when it was
  last seen instead.
- tries to match products to the stores they aren't linked to yet, against the
  same local catalogues.
- refreshes Aldi's dated Special Buys, the one step that goes over the network.

None of the catalogue work makes a request, so none of it is paced.
"""
import logging
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db as database
from app.pricing import auto_match_all, refresh_link_price

log = logging.getLogger(__name__)


def refresh_prices(db, match_limit=None, only_stores=None, exclude_stores=(), match=True):
    skipped = set(exclude_stores)
    if only_stores:
        enabled = {r["store"] for r in db.execute("SELECT store FROM store_settings WHERE enabled=1")}
        skipped |= enabled - set(only_stores)
    outcomes = {"recorded": 0, "unchanged": 0, "stale": 0, "missing": 0}
    links = db.execute("""SELECT l.* FROM product_store_links l
        JOIN store_settings s ON s.store=l.store WHERE s.enabled=1 ORDER BY l.store,l.id""").fetchall()
    for link in links:
        if link["store"] in skipped:
            continue
        with db:
            outcomes[refresh_link_price(db, link)] += 1
    matched = 0
    if match:
        matched = len(auto_match_all(db, excluded_stores=skipped, max_searches=match_limit)["matched"])
    summary = {"links_checked": sum(outcomes.values()), "prices_recorded": outcomes["recorded"],
               "unchanged": outcomes["unchanged"], "not_listed": outcomes["stale"],
               "not_in_catalogue": outcomes["missing"], "matches_added": matched}
    log.info("Links checked: %(links_checked)s; new prices recorded: %(prices_recorded)s; "
             "unchanged: %(unchanged)s; no longer listed: %(not_listed)s; "
             "not in the catalogue: %(not_in_catalogue)s; missing store matches added: %(matches_added)s", summary)
    return summary


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s")
    database.init_db()
    db = database.connect()
    try:
        refresh_prices(db)
        # Aldi dated Special Buys come from Aldi's site. A blocked or changed
        # page must not undo the catalogue work above.
        try:
            from scripts.aldi_specials import refresh as refresh_aldi_specials
            log.info("Aldi dated offers refreshed: %s", refresh_aldi_specials(db))
        except Exception:
            log.warning("Aldi dated offer refresh failed; linked prices and matching have completed", exc_info=True)
    finally:
        db.close()


if __name__ == "__main__":
    main()
