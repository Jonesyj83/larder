"""What this house has bought before. Store matching uses it to prefer the
same products and pack sizes next time."""


def recent(db, product_id, store=None):
    return [dict(r, unit=None) for r in db.execute("""SELECT * FROM order_history WHERE product_id=?
        AND (? IS NULL OR store=?) ORDER BY created_at DESC, id DESC LIMIT 20""",
        (product_id, store, store))]


def typical(entries, fields=("amount",)):
    if not entries:
        return None
    # newest first, so equally frequent choices favour the latest
    counts = {}
    for entry in entries:
        key = tuple(entry[f] for f in fields)
        counts[key] = counts.get(key, 0) + 1
    key = max(counts, key=counts.get)
    return next(e for e in entries if tuple(e[f] for f in fields) == key)
