"""Store qualified quotes from completed refreshes for reversible trend filtering."""

from decimal import Decimal
from functools import lru_cache
import json
import zlib

import product_filter


def init_tables(db):
    # NULL distinguishes a legacy minimum with no recorded SKU from a known empty SKU.
    columns = {row[1] for row in db.execute("PRAGMA table_info(market_minimums)")}
    if "variant" not in columns:
        db.execute("ALTER TABLE market_minimums ADD COLUMN variant TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS trend_round_candidates(
        tier INTEGER NOT NULL, bucket INTEGER NOT NULL, revision INTEGER NOT NULL,
        observed_at REAL NOT NULL, quotes BLOB NOT NULL, PRIMARY KEY(tier,bucket,revision)) WITHOUT ROWID""")
    db.execute("CREATE INDEX IF NOT EXISTS trend_candidates_age ON trend_round_candidates(observed_at)")


def save_round(db, revision, bucket, timestamp, records, cutoff):
    # One compact snapshot per tier. Values and descriptions both belong to this
    # completed scan and remain valid if the shop edits or reuses a listing.
    db.execute("DELETE FROM trend_round_candidates WHERE observed_at<?", (cutoff,))
    for tier, entries in records.items():
        payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        db.execute("""INSERT INTO trend_round_candidates(tier,bucket,revision,observed_at,quotes)
            VALUES(?,?,?,?,?)""", (tier, bucket, revision, timestamp, zlib.compress(payload, 1)))


@lru_cache(maxsize=8192)
def _excluded_title(tier, title):
    return bool(product_filter.automatic_exclusion({"tier": tier, "title": title}))


def visible_points(db, records, tier, metric, cutoff):
    blocked = product_filter.blocked_keys(db)
    blocked_products = {product for product, _ in blocked}
    missing = {}
    result = []
    for record in records:
        point = dict(record)
        hidden = _excluded_title(tier, point["title"])
        if blocked and not hidden:
            product, variant = product_filter.key_for(point)
            if point["variant"] is None:
                # Old builds did not record the winning variant. A rule for this
                # URL could match it, so showing the old price would be ambiguous.
                hidden = product in blocked_products
            else:
                hidden = (product, "") in blocked or (product, variant) in blocked
        if hidden:
            missing[point["bucket"]] = point["cadence_seconds"]
        else:
            result.append(point)

    if not missing:
        return result
    # A legacy bucket typically retained only its winner. Never infer runner-up
    # prices from adjacent rounds or independent per-shop sample timestamps.
    for bucket, cadence in missing.items():
        best_rank = None
        best = None
        snapshots = db.execute("""SELECT observed_at,quotes FROM trend_round_candidates
            WHERE tier=? AND bucket=? AND observed_at>=? ORDER BY revision""", (tier, bucket, cutoff))
        for timestamp, blob in snapshots:
            for title, shop, source, url, variant, total, hourly, qualifier in json.loads(zlib.decompress(blob)):
                value = total if metric == "total" else hourly
                if value is None or _excluded_title(tier, title):
                    continue
                note = qualifier if metric == "total" else ""
                rank = (Decimal(value), bool(note))
                if best_rank is not None and rank >= best_rank:
                    continue
                point = dict(bucket=bucket, value=value, title=title, shop=shop, source=source, url=url,
                             variant=variant, observed_at=timestamp, qualifier=note, cadence_seconds=cadence)
                if blocked and product_filter.is_blocked(blocked, point):
                    continue
                best_rank, best = rank, point
        if best is not None:
            result.append(best)
    return sorted(result, key=lambda point: point["bucket"])
