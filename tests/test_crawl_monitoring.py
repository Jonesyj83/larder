"""Whether a catalogue crawl really worked, and what happens when it didn't."""
import configparser
import contextlib
import io
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import db as database
from scripts import catalogue_crawl
from scripts.coles_catalogue_crawl import crawl as coles_crawl

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_SERVICES = ('larder-coles-catalogue.service', 'larder-woolworths-catalogue.service',
                      'larder-aldi-catalogue.service', 'larder-iga-catalogue.service')


def product(coles_id, price=1.0):
    return {"coles_id": coles_id, "name": f"Item {coles_id}", "brand": "", "size": "1kg",
            "price": price, "was_price": None, "unit_price": None, "unit_measure": ""}


def unit(name):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read(ROOT / 'scripts' / name)
    return parser


class CrawlDatabase(unittest.TestCase):
    """A real database file, since main() closes the connection it's given."""

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.path = Path(folder) / 'larder.db'
        conn = sqlite3.connect(self.path)
        conn.executescript(database.SCHEMA)
        conn.close()

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def run_main(self, fetch, categories=('drinks',), store='coles', page_size=2, **kwargs):
        def crawl(db):
            return coles_crawl(db, categories=list(categories), fetch=fetch, delay=0, page_size=page_size,
                               sleep=lambda _: None, log=lambda *_: None, max_retries=1)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = catalogue_crawl.main(store, crawl, connect=self.connect, **kwargs)
        return status, out.getvalue()


class ExitStatus(CrawlDatabase):
    def test_a_blocked_crawl_exits_non_zero(self):
        def fetch(category, page):
            raise ValueError('blocked')
        status, out = self.run_main(fetch)
        self.assertEqual(status, 1)
        self.assertIn('hit a block', out)

    def test_a_block_part_way_through_still_exits_non_zero(self):
        def fetch(category, page):
            if page == 2:
                raise ValueError('blocked')
            return [product(page * 100 + i) for i in range(10)], 30
        self.assertEqual(self.run_main(fetch, page_size=10)[0], 1)

    def test_a_completed_pass_exits_zero(self):
        def fetch(category, page):
            return [product(1)], 1
        status, out = self.run_main(fetch)
        self.assertEqual(status, 0)
        self.assertIn('finished a full pass', out)

    def test_every_store_script_returns_the_status(self):
        from unittest.mock import patch
        from scripts import (aldi_catalogue_crawl, coles_catalogue_crawl, iga_catalogue_crawl,
                             woolworths_catalogue_crawl)
        for module, store in ((coles_catalogue_crawl, 'coles'), (woolworths_catalogue_crawl, 'woolworths'),
                              (aldi_catalogue_crawl, 'aldi'), (iga_catalogue_crawl, 'iga')):
            with patch.object(module, 'run_main', return_value=1) as run:
                self.assertEqual(module.main(), 1, store)
            self.assertEqual(run.call_args.args[:2], (store, module.crawl))


class UnbufferedLogs(unittest.TestCase):
    def test_every_scheduled_python_service_is_unbuffered(self):
        for name in CATALOGUE_SERVICES + ('larder-price-refresh.service', 'larder-backup.service'):
            self.assertEqual(unit(name)['Service']['Environment'], 'PYTHONUNBUFFERED=1', name)


if __name__ == '__main__':
    unittest.main()
