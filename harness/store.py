"""
store.py - the harness's memory, in one SQLite file.

WHY: "the same request twice must change nothing" only works if the harness
REMEMBERS what it already did. Memory in a Python variable would vanish if the
container restarts, so everything important is written to disk.

Design: one generic table of documents: (kind, key) -> JSON.
  kind examples: orders, products, versions:<product>, deliveries, actions,
                 approvals, events, tickets, ledger
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS docs (kind TEXT, key TEXT, body TEXT, ts REAL, "
                "PRIMARY KEY (kind, key))")

    def get(self, kind: str, key: str):
        with self.lock:
            row = self.db.execute("SELECT body FROM docs WHERE kind=? AND key=?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind: str, key: str, obj) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO docs VALUES (?,?,?,?)",
                            (kind, key, json.dumps(obj, default=str), time.time()))

    def atomic_switch(self, pid: str, new_version: str, version_obj: dict, product_obj: dict) -> None:
        """Promote a staged version to live and update the product pointer in one SQLite transaction."""
        now = time.time()
        v_json = json.dumps(version_obj, default=str)
        p_json = json.dumps(product_obj, default=str)
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT OR REPLACE INTO docs VALUES (?,?,?,?)",
                                (f"versions:{pid}", new_version, v_json, now))
                self.db.execute("INSERT OR REPLACE INTO docs VALUES (?,?,?,?)",
                                ("products", pid, p_json, now))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def delete(self, kind: str, key: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM docs WHERE kind=? AND key=?", (kind, key))

    def put_if_absent(self, kind: str, key: str, obj) -> bool:
        """True if we stored it (first time), False if it already existed.
        This single atomic step is how duplicates are detected."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO docs VALUES (?,?,?,?)",
                                  (kind, key, json.dumps(obj, default=str), time.time()))
            return cur.rowcount == 1

    def list(self, kind: str) -> list:
        with self.lock:
            rows = self.db.execute("SELECT key, body FROM docs WHERE kind=? ORDER BY ts", (kind,)).fetchall()
        return [(k, json.loads(b)) for k, b in rows]

    def ledger(self, **row) -> None:
        """Append one row to the ledger (brief item 4): product, stage, harness, model, tokens, cost..."""
        row.setdefault("ts", time.time())
        with self.lock:
            n = self.db.execute("SELECT COUNT(*) FROM docs WHERE kind='ledger'").fetchone()[0]
        self.put("ledger", f"{n + 1:06d}", row)
