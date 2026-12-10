"""Reading receipts from any store.

PDFs, emailed e-receipts and pasted text are read with plain Python. Photos
need eyes, so they go to the Claude API, which only happens when an API key
is set (ANTHROPIC_API_KEY, or saved in Settings). With a key, text receipts
go to Claude too, since it copes better with odd layouts."""
import base64
import io
import json
import logging
import os
import re
from datetime import date, datetime
from html import unescape

import httpx

from . import pricing
from .db import get_setting

log = logging.getLogger(__name__)

API_URL = "https://api.anthropic.com/v1/messages"
MODEL = os.environ.get("LARDER_RECEIPT_MODEL", "claude-haiku-5-5")
MAX_BYTES = 15 * 1024 * 1024

STORE_WORDS = (("woolworths", ("woolworths", "woolies", "everyday rewards")),
               ("coles", ("coles", "flybuys")),
               ("aldi", ("aldi",)),
               ("iga", ("iga", "supa iga", "foodland")))
SKIP = re.compile(r"\b(sub ?total|total|gst|eftpos|change|cash|visa|mastercard|amex|debit|credit|balance|"
                  r"rounding|points|tax invoice|abn|card|approved|you saved|savings|items?\s*$|"
                  r"tender|payment|auth|ref|terminal|bag fee|reusable bag)\b", re.I)
DISCOUNT_10 = re.compile(r"(extra discount|everyday extra|10\s*%\s*(off|discount)|staff discount|mobile discount)", re.I)
PRICE_END = re.compile(r"(-?)\$?\s?(\d{1,4}\.\d{2})\s*(-?)\s*[A-Z#*^]{0,2}\s*$")
QTY_LINE = re.compile(r"^\s*(?:qty\s*)?(\d{1,3})\s*(?:@|x)\s*\$?(\d{1,4}\.\d{2})", re.I)
WEIGHED = re.compile(r"(\d+\.\d{1,3})\s*kg\b.*?@\s*\$?(\d+\.\d{2})\s*/\s*kg", re.I)
DATE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b")


class ReceiptError(ValueError):
    pass


def api_key(db):
    return os.environ.get("ANTHROPIC_API_KEY") or get_setting(db, "anthropic_api_key", "") or ""


# ---- getting text out --------------------------------------------------------

def kind_of(filename, content_type, data):
    name = (filename or "").lower()
    if data[:4] == b"%PDF" or name.endswith(".pdf"):
        return "pdf"
    if (content_type or "").startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif")):
        return "image"
    return "text"


def pdf_text(data):
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as exc:
        raise ReceiptError("Couldn't open that PDF") from exc


def plain_text(data):
    text = data.decode("utf-8", errors="replace")
    if "<html" in text.lower() or "<table" in text.lower():
        # an emailed e-receipt saved as HTML: rows become lines
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", text)
        text = re.sub(r"(?i)</t[dh]>", "  ", text)
        text = unescape(re.sub(r"<[^>]+>", "", text))
    return text


# ---- plain Python parsing -----------------------------------------------------

def guess_store(text):
    low = text.lower()
    for store, words in STORE_WORDS:
        if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words):
            return store
    return None


def guess_date(text):
    for d, m, y in DATE.findall(text):
        y = int(y) + (2000 if len(y) == 2 else 0)
        try:
            found = date(y, int(m), int(d))
        except ValueError:
            continue
        if 2000 < found.year <= date.today().year + 1:
            return found.isoformat()
    return None


def parse_text(text):
    """Best effort at any supermarket's printed or emailed layout:
    item lines end in a price, quantity and weight lines follow their item,
    and negative lines are discounts on the item above."""
    lines, pending, total, discount_10 = [], None, None, False
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        if DISCOUNT_10.search(line):
            discount_10 = True
            continue
        price_match = PRICE_END.search(line)
        if re.match(r"^(total|amount due|balance due)\b", line, re.I) and price_match:
            total = float(price_match.group(2))
            continue
        qty = QTY_LINE.match(line)
        if qty and (pending or lines):
            target = pending or lines[-1]
            target["qty"] = int(qty.group(1))
            if price_match:
                target["price"] = float(price_match.group(2))
            if pending:
                lines.append(pending)
                pending = None
            continue
        if WEIGHED.search(line) and (pending or lines) and not re.search(r"[a-z]{3}", WEIGHED.sub("", line), re.I):
            target = pending or lines[-1]
            if price_match:
                target["price"] = float(price_match.group(2))
            if pending:
                lines.append(pending)
                pending = None
            continue
        if SKIP.search(line):
            continue
        if price_match:
            value = float(price_match.group(2))
            negative = bool(price_match.group(1) or price_match.group(3))
            name = line[:price_match.start()].strip(" $:-")
            name = WEIGHED.sub("", name).strip()
            if negative:
                if lines and lines[-1]["price"] is not None:
                    lines[-1]["price"] = round(lines[-1]["price"] - value, 2)
                continue
            if not re.search(r"[A-Za-z]{2}", name):
                continue
            if pending:
                pending = None
            lines.append({"raw": name, "qty": 1, "price": value})
        elif re.search(r"[A-Za-z]{3}", line) and len(line) < 60:
            # a name with its price on the next line
            pending = {"raw": line, "qty": 1, "price": None}
    lines = [l for l in lines if l["price"] is not None and l["price"] >= 0]
    return {"store": guess_store(text), "date": guess_date(text), "total": total,
            "discount_10": discount_10, "lines": lines}


# ---- Claude ----------------------------------------------------------------------

PROMPT = """This is a supermarket receipt (Australia). Return JSON only, no prose:
{"store": "woolworths"|"coles"|"aldi"|"iga"|null, "date": "YYYY-MM-DD"|null, "total": number|null,
 "discount_10": true if a 10% member/Everyday Extra/mobile/insurance discount was applied else false,
 "lines": [{"raw": text as printed, "name": short plain grocery name a person would put on a shopping list
   (e.g. "Full cream milk", "Bananas", "Chicken thighs" - no brand unless it matters, no size),
   "qty": whole number of packs/items (1 for weighed produce), "price": final amount paid for the line after any line discounts}]}
Leave out bags, deposits, totals, payments and savings summaries."""


def _image_payload(data):
    """Shrink big phone photos; the API caps images at 5 MB and receipts read fine at 2000px."""
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.thumbnail((2000, 2000))
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=85)
        return "image/jpeg", out.getvalue()
    except Exception:
        if len(data) > 5 * 1024 * 1024:
            raise ReceiptError("That photo is too big - try a smaller one")
        media = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
        return media, data


def ask_claude(key, kind, data, text=None):
    if kind == "image":
        media, data = _image_payload(data)
        block = {"type": "image", "source": {"type": "base64", "media_type": media,
                                             "data": base64.b64encode(data).decode()}}
    elif kind == "pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                "data": base64.b64encode(data).decode()}}
    else:
        block = {"type": "text", "text": "Receipt text:\n" + text[:30000]}
    try:
        r = httpx.post(API_URL, timeout=90, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": MODEL, "max_tokens": 4000,
                  "messages": [{"role": "user", "content": [block, {"type": "text", "text": PROMPT}]}]})
    except httpx.HTTPError as exc:
        raise ReceiptError("Couldn't reach Claude to read the receipt") from exc
    if r.status_code == 401:
        raise ReceiptError("Claude API key was rejected - check it in Settings")
    if r.status_code >= 400:
        log.warning("Claude receipt read failed: %s %s", r.status_code, r.text[:300])
        raise ReceiptError("Claude couldn't read the receipt (error %s)" % r.status_code)
    reply = "".join(b.get("text", "") for b in r.json().get("content", []))
    found = re.search(r"\{.*\}", reply, re.S)
    try:
        result = json.loads(found.group(0)) if found else None
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise ReceiptError("Claude's answer didn't make sense - try a clearer photo")
    return result


def _tidy(result):
    lines = []
    for l in result.get("lines") or []:
        if not isinstance(l, dict):
            continue
        try:
            price = round(float(l.get("price")), 2) if l.get("price") is not None else None
            qty = max(1, int(float(l.get("qty") or 1)))
        except (TypeError, ValueError):
            continue
        raw = str(l.get("raw") or l.get("name") or "").strip()[:120]
        if raw and price is not None and price >= 0:
            lines.append({"raw": raw, "name": str(l.get("name") or "").strip()[:80], "qty": qty, "price": price})
    store = result.get("store") if result.get("store") in ("woolworths", "coles", "aldi", "iga") else None
    when = result.get("date")
    try:
        when = datetime.strptime(when, "%Y-%m-%d").date().isoformat() if when else None
    except (TypeError, ValueError):
        when = None
    try:
        total = round(float(result["total"]), 2) if result.get("total") is not None else None
    except (TypeError, ValueError):
        total = None
    return {"store": store, "date": when, "total": total,
            "discount_10": bool(result.get("discount_10")), "lines": lines}


def read(db, data, filename="", content_type=""):
    """Turn an uploaded receipt into lines. Returns the parse plus how it was read."""
    if not data:
        raise ReceiptError("That file is empty")
    if len(data) > MAX_BYTES:
        raise ReceiptError("That file is too big (15 MB max)")
    kind = kind_of(filename, content_type, data)
    key = api_key(db)
    text = None
    if kind == "pdf":
        text = pdf_text(data)
    elif kind == "text":
        text = plain_text(data)
    if key:
        result = _tidy(ask_claude(key, kind if kind != "text" else "text", data, text))
        how = "claude"
    elif kind == "image":
        raise ReceiptError("Reading photos needs a Claude API key (Settings). PDFs and e-receipts work without one.")
    else:
        if not text or not text.strip():
            raise ReceiptError("No text in that PDF - it's probably a scan. Add a Claude API key in Settings to read scans.")
        result = _tidy(parse_text(text))
        how = "python"
    if not result["lines"]:
        raise ReceiptError("Couldn't find any items on that receipt")
    result["how"] = how
    suggest(db, result["lines"])
    return result


# ---- matching lines to the pantry ----------------------------------------------

def _words(text):
    return pricing.name_words(re.sub(r"\d+(\.\d+)?\s*(g|kg|ml|l|pk|pack)\b", " ", text, flags=re.I))


NOISE = {"ww", "woolworths", "coles", "aldi", "iga", "essentials", "pk", "ea", "each", "kg", "nett", "net"}


def suggest(db, lines):
    """Point each line at an existing pantry item when the names agree,
    otherwise suggest a tidy new name."""
    products = [(dict(p), _words(p["name"]) - NOISE) for p in db.execute("SELECT id,name FROM products")]
    # what this house bought before, by printed name
    known = {r["receipt_text"].casefold(): r["product_id"] for r in db.execute(
        "SELECT receipt_text, product_id FROM order_history WHERE receipt_text!='' ORDER BY id")}
    for line in lines:
        line["product_id"] = known.get(line["raw"].casefold())
        words = _words(line["raw"] + " " + line.get("name", "")) - NOISE
        if not line["product_id"]:
            best = None
            for p, pw in products:
                if pw and pw <= words and (best is None or len(pw) > len(best[1])):
                    best = (p, pw)
            line["product_id"] = best[0]["id"] if best else None
        if line["product_id"]:
            line["name"] = next(p["name"] for p, _ in products if p["id"] == line["product_id"])
        elif not line.get("name"):
            name = re.sub(r"\b(ww|woolworths|coles|aldi|iga)\b", " ", line["raw"], flags=re.I)
            name = re.sub(r"\d+(\.\d+)?\s*(g|kg|ml|l|pk|pack)\b|\d+x\b", " ", name, flags=re.I)
            name = " ".join(name.split()).capitalize()
            line["name"] = name or line["raw"]
        line["keep"] = True
    return lines
