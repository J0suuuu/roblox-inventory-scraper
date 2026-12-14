"""On-disk cache shared by the inventory and thumbnail workers."""
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace

from roblox import Item, ON_SALE


REMEMBER_PRICE = """
    INSERT INTO last_prices VALUES (?, ?, ?, ?)
    ON CONFLICT(kind, item_id) DO UPDATE SET price=excluded.price, observed=excluded.observed
    WHERE excluded.observed >= last_prices.observed
"""


class Cache:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS inventories (
                    user_id INTEGER PRIMARY KEY,
                    updated REAL NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inventory_access (
                    user_id INTEGER PRIMARY KEY,
                    restricted INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outfit_history (
                    user_id INTEGER NOT NULL,
                    captured REAL NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (user_id, captured)
                );
                CREATE TABLE IF NOT EXISTS last_prices (
                    kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    price INTEGER NOT NULL,
                    observed REAL NOT NULL,
                    PRIMARY KEY (kind, item_id)
                );
                CREATE TABLE IF NOT EXISTS thumbnails (
                    kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    png BLOB NOT NULL,
                    PRIMARY KEY (kind, item_id)
                );
                CREATE TABLE IF NOT EXISTS archive_lookups (
                    kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    price INTEGER,
                    capture TEXT NOT NULL,
                    retry_after REAL NOT NULL,
                    PRIMARY KEY (kind, item_id)
                );
                CREATE TABLE IF NOT EXISTS user_rap (
                    user_id INTEGER PRIMARY KEY,
                    rap INTEGER,
                    checked REAL NOT NULL
                );
            """)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='archived_prices'").fetchone():
                with db:
                    db.execute("""
                        INSERT OR IGNORE INTO archive_lookups
                        SELECT 'Asset', asset_id, price, capture, 0 FROM archived_prices
                    """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def rap(self, user_id):
        with closing(self.connect()) as db:
            return db.execute("SELECT rap, checked FROM user_rap WHERE user_id = ?", (user_id,)).fetchone()

    def save_rap(self, user_id, value, checked):
        with closing(self.connect()) as db, db:
            db.execute("""
                INSERT INTO user_rap VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET rap=excluded.rap, checked=excluded.checked
                WHERE excluded.checked >= user_rap.checked
            """, (user_id, value, checked))

    def inventory(self, user_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT updated, payload FROM inventories WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                return None
            updated, payload = row
            return updated, self.add_last_prices(db, [Item(**item) for item in json.loads(payload)])

    def inventory_restricted(self, user_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT restricted FROM inventory_access WHERE user_id = ?", (user_id,)).fetchone()
            return bool(row[0]) if row else None

    def equipped_history(self, user_id):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT payload FROM outfit_history WHERE user_id = ? ORDER BY captured DESC", (user_id,))
            items = {}
            for (payload,) in rows:
                for row in json.loads(payload):
                    items.setdefault(row["id"], Item(**row))
            return list(items.values())

    def save_inventory(self, user_id, updated, items, *, restricted=None, outfit=None):
        payload = json.dumps([asdict(item) for item in items], ensure_ascii=False, separators=(",", ":"))
        observed = [(item.item_type, item.id, item.price, updated) for item in items
                    if item.state == ON_SALE and item.price is not None]
        with closing(self.connect()) as db, db:
            if restricted is not None:
                db.execute("""
                    INSERT INTO inventory_access VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET restricted=excluded.restricted
                """, (user_id, restricted))
            if outfit is not None:
                db.execute("INSERT INTO outfit_history VALUES (?, ?, ?)",
                           (user_id, updated, json.dumps([asdict(item) for item in outfit], ensure_ascii=False)))
            db.execute("""
                INSERT INTO inventories VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET updated=excluded.updated, payload=excluded.payload
                WHERE excluded.updated >= inventories.updated
            """, (user_id, updated, payload))
            db.executemany(REMEMBER_PRICE, observed)
            return self.add_last_prices(db, items)

    def save_rechecked_prices(self, user_id, updated, items):
        payload = json.dumps([asdict(item) for item in items], ensure_ascii=False, separators=(",", ":"))
        with closing(self.connect()) as db, db:
            db.execute("UPDATE inventories SET payload = ? WHERE user_id = ? AND updated = ?",
                       (payload, user_id, updated))
            db.executemany(REMEMBER_PRICE, [
                (item.item_type, item.id, item.price, item.market_checked_at) for item in items
                if item.state == ON_SALE and item.price is not None and item.market_checked_at
            ])

    def add_last_prices(self, db, items):
        prices = {}
        archived = {}
        for kind in ("Asset", "Bundle"):
            ids = [item.id for item in items if item.price is None and item.item_type == kind]
            for start in range(0, len(ids), 400):
                batch = ids[start:start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    f"SELECT item_id, price FROM last_prices WHERE kind = ? AND item_id IN ({placeholders})",
                    (kind, *batch),
                )
                prices.update(((kind, item_id), price) for item_id, price in rows)
                rows = db.execute(
                    f"""SELECT item_id, price, capture FROM archive_lookups
                    WHERE kind = ? AND price IS NOT NULL AND item_id IN ({placeholders})""",
                    (kind, *batch),
                )
                archived.update(((kind, item_id), (price, capture)) for item_id, price, capture in rows)
        result = []
        for item in items:
            if item.price is None:
                key = item.item_type, item.id
                cached = archived.get(key, (item.archive_price, item.archive_capture))
                if item.archive_price is not None and item.archive_capture > cached[1]:
                    cached = item.archive_price, item.archive_capture
                item = replace(item, last_price=prices.get(key),
                               archive_price=cached[0], archive_capture=cached[1])
            result.append(item)
        return result

    def archive_lookup(self, key):
        with closing(self.connect()) as db:
            return db.execute("""
                SELECT price, capture, retry_after FROM archive_lookups WHERE kind = ? AND item_id = ?
            """, key).fetchone()

    def save_archive_lookup(self, key, price, capture, retry_after):
        with closing(self.connect()) as db, db:
            db.execute("""
                INSERT INTO archive_lookups VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(kind, item_id) DO UPDATE SET
                    price=excluded.price, capture=excluded.capture, retry_after=excluded.retry_after
                WHERE archive_lookups.price IS NULL OR
                    (excluded.price IS NOT NULL AND excluded.capture >= archive_lookups.capture)
            """, (*key, price, capture, retry_after))

    def thumbnails(self, keys):
        by_kind = {}
        for kind, item_id in keys:
            by_kind.setdefault(kind, []).append(item_id)
        images = {}
        with closing(self.connect()) as db:
            for kind, ids in by_kind.items():
                for start in range(0, len(ids), 400):
                    batch = ids[start:start + 400]
                    placeholders = ",".join("?" for _ in batch)
                    rows = db.execute(
                        f"SELECT item_id, png FROM thumbnails WHERE kind = ? AND item_id IN ({placeholders})",
                        (kind, *batch),
                    )
                    images.update(((kind, item_id), png) for item_id, png in rows)
        return images

    def save_thumbnails(self, images):
        with closing(self.connect()) as db, db:
            db.executemany("INSERT OR REPLACE INTO thumbnails VALUES (?, ?, ?)",
                           [(*key, png) for key, png in images.items()])
