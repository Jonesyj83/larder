#!/usr/bin/env python3
"""Refresh the dated, food-only Aldi Special Buys shown on public offer pages."""
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlparse, parse_qs

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db as database
from app.pricing.stores import client

BASE = 'https://www.aldi.com.au'
ALLOWED = {'Grocery Specials', 'Limited Time Only Meat'}


class OffersParser(HTMLParser):
    def __init__(self):
        super().__init__(); self.links=[]; self.cards=[]; self.card=None; self.depth=0

    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag == 'a' and a.get('href'):
            self.links.append(a['href'])
        if tag == 'div' and a.get('id','').startswith('product-tile-'):
            self.card={'id':a['id'].removeprefix('product-tile-'),'text':'','title':''};self.depth=1
        elif self.card is not None and tag == 'div':
            self.depth += 1
        if self.card is not None and tag == 'div' and 'product-tile' in a.get('class','').split():
            self.card['title']=a.get('title','')

    def handle_data(self, data):
        if self.card is not None:self.card['text'] += ' '+data

    def handle_endtag(self, tag):
        if self.card is None or tag != 'div':return
        self.depth -= 1
        if self.depth <= 0:
            self.cards.append(self.card);self.card=None


def dated_pages(html, today=None):
    today=today or date.today(); p=OffersParser();p.feed(html);out=[]
    for href in p.links:
        u=urlparse(urljoin(BASE,href)); day=re.search(r'/special-buys/(\d{4}-\d\d-\d\d)$',u.path)
        theme=parse_qs(u.query).get('theme',[''])[0]
        if not day or theme not in ALLOWED:continue
        try:d=date.fromisoformat(day.group(1))
        except ValueError:continue
        if today-timedelta(days=2) <= d <= today+timedelta(days=14):out.append((d,theme,u.geturl()))
    return sorted(set(out))[:8]


def parse_offer_cards(html, offer_date, category, source_url):
    p=OffersParser();p.feed(html);out=[]
    for c in p.cards:
        name=c['title'].strip();text=' '.join(c['text'].split())
        prices=re.findall(r'\$(\d+(?:\.\d{1,2})?)',text)
        if not name or not prices:continue
        price=float(prices[-1]);size=''
        m=re.search(re.escape(name)+r'\s+(.{1,60}?)\s*\(\s*\$',text)
        if m:size=m.group(1).strip()
        unit=re.search(r'\$\d+(?:\.\d+)?\s+per\s+([^\)]+)',text,re.I)
        prefix=text.split(name,1)[0]
        brand=re.sub(r'^.*?\bOn Sale\s+[A-Za-z]{3}\s+\d{1,2}\s+[A-Za-z]{3}\s*','',prefix,flags=re.I).strip()
        sku=c['id']
        out.append({'offer_id':offer_date.isoformat()+':'+sku,'offer_date':offer_date.isoformat(),
            'category':category,'item_id':sku,'brand':brand,'name':name,'size':size,'price':price,
            'unit_price':None,'unit_measure':unit.group(1).strip() if unit else '',
            'source_url':source_url})
    return out


def refresh(db, session=None, today=None):
    owns=session is None;session=session or client();today=today or datetime.now(ZoneInfo('Australia/Perth')).date()
    try:
        index=session.get(BASE+'/special-buys');index.raise_for_status()
        pages=dated_pages(index.text,today)
        if not pages:raise ValueError('No dated food Special Buys found in Aldi response')
        found=[]
        for day,category,url in pages:
            response=session.get(url);response.raise_for_status()
            found.extend(parse_offer_cards(response.text,day,category,url))
        with db:
            for o in found:
                db.execute('''INSERT INTO aldi_special_offers(offer_id,offer_date,category,item_id,brand,name,size,price,unit_price,unit_measure,source_url,fetched_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,datetime('now')) ON CONFLICT(offer_id) DO UPDATE SET
                    category=excluded.category,brand=excluded.brand,name=excluded.name,size=excluded.size,price=excluded.price,
                    unit_price=excluded.unit_price,unit_measure=excluded.unit_measure,source_url=excluded.source_url,fetched_at=datetime('now')''',
                    tuple(o[k] for k in ('offer_id','offer_date','category','item_id','brand','name','size','price','unit_price','unit_measure','source_url')))
            db.execute("DELETE FROM aldi_special_offers WHERE offer_date < ?", ((today-timedelta(days=2)).isoformat(),))
        return {'pages':len(pages),'offers':len(found),'sample':found[0] if found else None}
    finally:
        if owns:session.close()


def main():
    database.init_db();db=database.connect()
    try:print(refresh(db))
    finally:db.close()

if __name__ == '__main__':main()
