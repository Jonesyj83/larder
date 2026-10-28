#!/usr/bin/env python3
"""Rebuilds the local Aldi catalogue by walking every category page.

search_aldi() already visits a handful of category pages per query and
throws away anything that isn't a good match for the search term -- this
walks every one of Aldi's real category pages (same ones their own site
links to) and keeps everything, so matching becomes a local lookup and
every product gets a timestamped history entry on every run, the same
idea as the Coles and Woolworths catalogue crawls.

Each Aldi category page renders its whole contents in one response (no
further pagination), so every category here only ever takes one page --
page_size is set high enough that the shared crawl loop always treats
page 1 as the last page.

Meant to run on a schedule: python scripts/aldi_catalogue_crawl.py
"""
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.pricing import stores
from scripts.catalogue_crawl import crawl as _crawl, main as run_main

PAGE_SIZE = 9999


def without_parents(categories):
    """Leave out every category whose own subcategories are listed too.

    Aldi's top-level pages (/products/pantry/k/...) only show the first 30
    or so of what their subcategories (/products/pantry/canned-food/k/...)
    list in full, so crawling both just writes the same products twice."""
    paths = {category: re.sub(r"/k/[^/]+/?$", "", category) for category in categories}
    return [category for category in categories
            if not any(other.startswith(paths[category] + "/") for other in paths.values())]


def crawl(db, categories=None, delay=1.0, fetch=None, sleep=None, log=print, max_retries=2, resume_only=False):
    session = None
    if categories is None or fetch is None:
        session = stores.client()
    try:
        if categories is None:
            categories = without_parents(stores._categories(session))
        if fetch is None:
            fetch = lambda category, page: stores.browse_aldi_category(category, session=session)
        return _crawl(db, catalogue_table="aldi_catalogue", history_table="aldi_catalogue_history",
                      progress_table="aldi_crawl_progress", id_field="item_id", categories=categories,
                      fetch=fetch, delay=delay, page_size=PAGE_SIZE, sleep=sleep, log=log, max_retries=max_retries, classification=True,
                      resume_only=resume_only)
    finally:
        if session is not None:
            session.close()


def main():
    return run_main("aldi", crawl, argv=sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
