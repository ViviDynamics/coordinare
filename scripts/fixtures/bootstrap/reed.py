"""Load a ledger, then read it back in input order."""
from __future__ import annotations

import csv
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

from reed_money import cents  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from pathlib import Path


def run(sample: Path) -> list[tuple[str, int]]:
    with closing(sqlite3.connect(':memory:')) as db, sample.open(newline='') as rows:
        db.execute('CREATE TABLE ledger (code TEXT PRIMARY KEY, amount INTEGER NOT NULL)')
        db.executemany('INSERT INTO ledger VALUES (?, ?)', ((r['id'], cents(r['amount'])) for r in csv.DictReader(rows)))
        return list(db.execute('SELECT code, amount FROM ledger ORDER BY rowid'))
