"""The shop's books: customers, products, stock and confirmed entries.

Everything here is deterministic. The voice agent never writes to these tables
directly; it goes through ``app.assistant.ShopAssistant``, which only calls
``Ledger.record`` after the owner has confirmed a draft.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from difflib import get_close_matches
from pathlib import Path
from typing import Literal

from app.money import round_rupees

EntryKind = Literal["sale", "credit", "payment"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    phone         TEXT,
    credit_limit  TEXT NOT NULL DEFAULT '2000'
);
CREATE TABLE IF NOT EXISTS products (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    aliases       TEXT NOT NULL DEFAULT '',
    unit          TEXT NOT NULL,
    price         TEXT NOT NULL,
    stock         TEXT NOT NULL,
    low_stock_at  TEXT NOT NULL DEFAULT '0'
);
CREATE TABLE IF NOT EXISTS entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL CHECK (kind IN ('sale', 'credit', 'payment')),
    customer_id   INTEGER REFERENCES customers (id),
    total         TEXT NOT NULL,
    entry_date    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    lines         TEXT NOT NULL DEFAULT '[]',
    note          TEXT,
    voided_at     TEXT,
    voided_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_entries_date ON entries (entry_date);
CREATE INDEX IF NOT EXISTS idx_entries_customer ON entries (customer_id);
CREATE TABLE IF NOT EXISTS approvals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    action        TEXT NOT NULL CHECK (action IN ('record', 'undo')),
    summary       TEXT NOT NULL,
    reasons       TEXT NOT NULL,
    payload       TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_at    TEXT,
    result        TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       TEXT NOT NULL,
    day      TEXT NOT NULL,
    type     TEXT NOT NULL,
    value    REAL,
    detail   TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_day ON events (day, type);
CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    action  TEXT NOT NULL,
    detail  TEXT NOT NULL
);
"""

UNIT_FACTORS = {
    # unit spoken -> (base unit, multiplier)
    "g": ("kg", Decimal("0.001")),
    "gram": ("kg", Decimal("0.001")),
    "kg": ("kg", Decimal("1")),
    "kilo": ("kg", Decimal("1")),
    "ml": ("l", Decimal("0.001")),
    "l": ("l", Decimal("1")),
    "litre": ("l", Decimal("1")),
    "liter": ("l", Decimal("1")),
    "pc": ("pcs", Decimal("1")),
    "piece": ("pcs", Decimal("1")),
    "dozen": ("pcs", Decimal("12")),
    "darjan": ("pcs", Decimal("12")),
}


@dataclass(frozen=True)
class Customer:
    id: int
    name: str
    phone: str | None
    credit_limit: Decimal


@dataclass(frozen=True)
class Product:
    id: int
    name: str
    aliases: tuple[str, ...]
    unit: str
    price: Decimal
    stock: Decimal
    low_stock_at: Decimal


@dataclass(frozen=True)
class Line:
    product_id: int
    name: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    amount: Decimal


@dataclass(frozen=True)
class Entry:
    id: int
    kind: EntryKind
    customer: str | None
    total: Decimal
    entry_date: date
    created_at: datetime
    lines: list[Line] = field(default_factory=list)
    customer_id: int | None = None


@dataclass(frozen=True)
class Approval:
    id: int
    created_at: datetime
    action: str
    summary: str
    reasons: list[str]
    payload: dict
    status: str


class LedgerError(ValueError):
    pass


def normalise(text: str) -> str:
    return " ".join(text.casefold().replace("-", " ").split())


def convert_quantity(quantity: Decimal, spoken_unit: str | None, product_unit: str) -> Decimal:
    """Convert e.g. 500 g into 0.5 for a product sold per kg."""
    if not spoken_unit:
        return quantity
    unit = normalise(spoken_unit).rstrip("s")
    if unit not in UNIT_FACTORS:
        return quantity
    base, factor = UNIT_FACTORS[unit]
    if base != normalise(product_unit):
        return quantity
    return quantity * factor


class Ledger:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(entries)")}
            for column in ("voided_at", "voided_reason"):
                if column not in columns:  # databases created before undo existed
                    conn.execute(f"ALTER TABLE entries ADD COLUMN {column} TEXT")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path)
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ lookups

    def products(self) -> list[Product]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, aliases, unit, price, stock, low_stock_at FROM products ORDER BY name"
            ).fetchall()
        return [_product(row) for row in rows]

    def customers(self) -> list[Customer]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, name, phone, credit_limit FROM customers ORDER BY name").fetchall()
        return [_customer(row) for row in rows]

    def find_product(self, spoken: str) -> Product | None:
        """Match a spoken item name against names and aliases ("chawal" -> Rice)."""
        wanted = normalise(spoken)
        catalogue: dict[str, Product] = {}
        for product in self.products():
            catalogue[normalise(product.name)] = product
            for alias in product.aliases:
                catalogue[normalise(alias)] = product
        if wanted in catalogue:
            return catalogue[wanted]
        match = get_close_matches(wanted, list(catalogue), n=1, cutoff=0.75)
        return catalogue[match[0]] if match else None

    def find_customer(self, spoken: str) -> Customer | None:
        wanted = normalise(spoken).removesuffix(" ji").strip()
        by_name = {normalise(c.name): c for c in self.customers()}
        if wanted in by_name:
            return by_name[wanted]
        match = get_close_matches(wanted, list(by_name), n=1, cutoff=0.8)
        if match:
            return by_name[match[0]]
        # "Ramu" for "Ramu Chacha": accept a first-name match only if it's unique.
        first_name = [c for name, c in by_name.items() if name.split()[0] == wanted]
        return first_name[0] if len(first_name) == 1 else None

    def dues(self) -> list[tuple[Customer, Decimal, date | None]]:
        """Customers who owe money, largest first, with their last payment date."""
        with self._connect() as conn:
            last_paid = dict(
                conn.execute(
                    "SELECT customer_id, MAX(entry_date) FROM entries "
                    "WHERE kind = 'payment' AND voided_at IS NULL GROUP BY customer_id"
                ).fetchall()
            )
        owing = []
        for customer in self.customers():
            due = self.balance(customer.id)
            if due > 0:
                paid = last_paid.get(customer.id)
                owing.append((customer, due, date.fromisoformat(paid) if paid else None))
        return sorted(owing, key=lambda row: row[1], reverse=True)

    def balance(self, customer_id: int) -> Decimal:
        """Money the customer owes the shop: credit given minus payments received."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT kind, total FROM entries "
                "WHERE customer_id = ? AND kind IN ('credit', 'payment') AND voided_at IS NULL",
                (customer_id,),
            ).fetchall()
        owed = Decimal("0")
        for kind, total in rows:
            owed += Decimal(total) if kind == "credit" else -Decimal(total)
        return round_rupees(owed)

    def customer_entries(self, customer_id: int, limit: int = 10) -> list[Entry]:
        """The customer's latest khata entries (credit and payment), oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT e.id, e.kind, c.name, e.total, e.entry_date, e.created_at, e.lines, e.customer_id
                   FROM entries e JOIN customers c ON c.id = e.customer_id
                   WHERE e.customer_id = ? AND e.kind IN ('credit', 'payment') AND e.voided_at IS NULL
                   ORDER BY e.id DESC LIMIT ?""",
                (customer_id, limit),
            ).fetchall()
        return [_entry(row) for row in reversed(rows)]

    def entries_on(self, day: date) -> list[Entry]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT e.id, e.kind, c.name, e.total, e.entry_date, e.created_at, e.lines, e.customer_id
                   FROM entries e LEFT JOIN customers c ON c.id = e.customer_id
                   WHERE e.entry_date = ? AND e.voided_at IS NULL ORDER BY e.id""",
                (day.isoformat(),),
            ).fetchall()
        return [_entry(row) for row in rows]

    def entry(self, entry_id: int) -> Entry | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT e.id, e.kind, c.name, e.total, e.entry_date, e.created_at, e.lines, e.customer_id
                   FROM entries e LEFT JOIN customers c ON c.id = e.customer_id
                   WHERE e.id = ? AND e.voided_at IS NULL AND COALESCE(e.note, '') != 'opening balance'""",
                (entry_id,),
            ).fetchone()
        return _entry(row) if row else None

    def last_entry(self) -> Entry | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT e.id, e.kind, c.name, e.total, e.entry_date, e.created_at, e.lines, e.customer_id
                   FROM entries e LEFT JOIN customers c ON c.id = e.customer_id
                   WHERE e.voided_at IS NULL AND COALESCE(e.note, '') != 'opening balance'
                   ORDER BY e.id DESC LIMIT 1"""
            ).fetchone()
        return _entry(row) if row else None

    def recent_match(self, kind: str, customer_id: int | None, total: Decimal, since: datetime) -> Entry | None:
        """An identical entry saved recently, used to catch accidental duplicates."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT e.id, e.kind, c.name, e.total, e.entry_date, e.created_at, e.lines, e.customer_id
                   FROM entries e LEFT JOIN customers c ON c.id = e.customer_id
                   WHERE e.kind = ? AND e.customer_id IS ? AND e.total = ? AND e.created_at >= ?
                     AND e.voided_at IS NULL
                   ORDER BY e.id DESC LIMIT 1""",
                (kind, customer_id, str(total), since.isoformat()),
            ).fetchone()
        return _entry(row) if row else None

    def approvals(self, status: str | None = "pending") -> list[Approval]:
        query = "SELECT id, created_at, action, summary, reasons, payload, status FROM approvals"
        params: tuple = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        with self._connect() as conn:
            rows = conn.execute(query + " ORDER BY id DESC LIMIT 50", params).fetchall()
        return [
            Approval(r[0], datetime.fromisoformat(r[1]), r[2], r[3], json.loads(r[4]), json.loads(r[5]), r[6])
            for r in rows
        ]

    def events_on(self, day: date) -> list[tuple[str, float | None, str | None]]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT type, value, detail FROM events WHERE day = ? ORDER BY id", (day.isoformat(),)
            ).fetchall()

    # ------------------------------------------------------------------ writes

    def add_customer(self, name: str, phone: str | None = None, credit_limit: Decimal = Decimal("2000")) -> Customer:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO customers (name, phone, credit_limit) VALUES (?, ?, ?)",
                (name.strip(), phone, str(credit_limit)),
            )
            self._audit(conn, "customer.add", {"name": name})
        return Customer(cursor.lastrowid, name.strip(), phone, credit_limit)

    def add_product(
        self,
        name: str,
        unit: str,
        price: Decimal,
        stock: Decimal,
        aliases: tuple[str, ...] = (),
        low_stock_at: Decimal = Decimal("0"),
    ) -> Product:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO products (name, aliases, unit, price, stock, low_stock_at) VALUES (?, ?, ?, ?, ?, ?)",
                (name, ",".join(aliases), unit, str(price), str(stock), str(low_stock_at)),
            )
        return Product(cursor.lastrowid, name, aliases, unit, price, stock, low_stock_at)

    def record(
        self,
        kind: EntryKind,
        customer_id: int | None,
        lines: list[Line],
        total: Decimal,
        when: datetime,
        note: str | None = None,
    ) -> int:
        """Persist a confirmed entry and adjust stock, atomically."""
        if kind in ("credit", "payment") and customer_id is None:
            raise LedgerError(f"A {kind} entry needs a customer.")
        if kind != "payment" and not lines:
            raise LedgerError("A sale or credit entry needs at least one item.")

        payload = json.dumps(lines_to_json(lines))
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO entries (kind, customer_id, total, entry_date, created_at, lines, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (kind, customer_id, str(total), when.date().isoformat(), when.isoformat(), payload, note),
            )
            for line in lines:
                (stock,) = conn.execute("SELECT stock FROM products WHERE id = ?", (line.product_id,)).fetchone()
                conn.execute(
                    "UPDATE products SET stock = ? WHERE id = ?",
                    (str(Decimal(stock) - line.quantity), line.product_id),
                )
            self._audit(conn, "entry.record", {"id": cursor.lastrowid, "kind": kind, "total": str(total)})
        return cursor.lastrowid

    def void(self, entry_id: int, when: datetime, reason: str) -> Entry:
        """Undo an entry: keep the row for the audit trail, put stock back."""
        entry = self.entry(entry_id)
        if entry is None:
            raise LedgerError(f"Entry #{entry_id} doesn't exist or was already undone.")
        with self._connect() as conn:
            conn.execute(
                "UPDATE entries SET voided_at = ?, voided_reason = ? WHERE id = ? AND voided_at IS NULL",
                (when.isoformat(), reason, entry_id),
            )
            for line in entry.lines:
                (stock,) = conn.execute("SELECT stock FROM products WHERE id = ?", (line.product_id,)).fetchone()
                conn.execute(
                    "UPDATE products SET stock = ? WHERE id = ?", (str(Decimal(stock) + line.quantity), line.product_id)
                )
            self._audit(conn, "entry.void", {"id": entry_id, "reason": reason})
        return entry

    def request_approval(self, action: str, summary: str, reasons: list[str], payload: dict, when: datetime) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO approvals (created_at, action, summary, reasons, payload) VALUES (?, ?, ?, ?, ?)",
                (when.isoformat(), action, summary, json.dumps(reasons, ensure_ascii=False), json.dumps(payload)),
            )
            self._audit(conn, "approval.request", {"id": cursor.lastrowid, "action": action})
        return cursor.lastrowid

    def close_approval(self, approval_id: int, status: str, when: datetime, result: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE approvals SET status = ?, decided_at = ?, result = ? WHERE id = ? AND status = 'pending'",
                (status, when.isoformat(), result, approval_id),
            )
            self._audit(conn, f"approval.{status}", {"id": approval_id})
        return cursor.rowcount == 1

    def log_event(self, when: datetime, kind: str, value: float | None = None, detail: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO events (at, day, type, value, detail) VALUES (?, ?, ?, ?, ?)",
                (when.isoformat(), when.date().isoformat(), kind, value, detail),
            )

    def record_opening_balance(self, customer_id: int, amount: Decimal, when: datetime) -> int:
        """Carry over a due from the paper notebook. It has no item lines and does not touch stock."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO entries (kind, customer_id, total, entry_date, created_at, lines, note)
                   VALUES ('credit', ?, ?, ?, ?, '[]', 'opening balance')""",
                (customer_id, str(round_rupees(amount)), when.date().isoformat(), when.isoformat()),
            )
            self._audit(conn, "entry.opening_balance", {"customer_id": customer_id, "amount": str(amount)})
        return cursor.lastrowid

    def audit(self, action: str, detail: dict) -> None:
        with self._connect() as conn:
            self._audit(conn, action, detail)

    @staticmethod
    def _audit(conn: sqlite3.Connection, action: str, detail: dict) -> None:
        conn.execute(
            "INSERT INTO audit_log (at, action, detail) VALUES (?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), action, json.dumps(detail, ensure_ascii=False)),
        )


def _customer(row: tuple) -> Customer:
    return Customer(row[0], row[1], row[2], Decimal(row[3]))


def _product(row: tuple) -> Product:
    aliases = tuple(a for a in row[2].split(",") if a)
    return Product(row[0], row[1], aliases, row[3], Decimal(row[4]), Decimal(row[5]), Decimal(row[6]))


def lines_to_json(lines: list[Line]) -> list[dict]:
    return [
        {
            "product_id": line.product_id,
            "name": line.name,
            "quantity": str(line.quantity),
            "unit": line.unit,
            "unit_price": str(line.unit_price),
            "amount": str(line.amount),
        }
        for line in lines
    ]


def lines_from_json(items: list[dict]) -> list[Line]:
    return [
        Line(
            product_id=item["product_id"],
            name=item["name"],
            quantity=Decimal(item["quantity"]),
            unit=item["unit"],
            unit_price=Decimal(item["unit_price"]),
            amount=Decimal(item["amount"]),
        )
        for item in items
    ]


def _entry(row: tuple) -> Entry:
    lines = lines_from_json(json.loads(row[6]))
    return Entry(
        id=row[0],
        kind=row[1],
        customer=row[2],
        total=Decimal(row[3]),
        entry_date=date.fromisoformat(row[4]),
        created_at=datetime.fromisoformat(row[5]),
        lines=lines,
        customer_id=row[7] if len(row) > 7 else None,
    )
