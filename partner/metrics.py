"""Shared definitions for the partner (distributor / lender) data product.

One row per shop per day, with no customer-level data at all. Shops are
pseudonymised with a keyed hash, and areas with fewer than ``MIN_SHOPS_PER_AREA``
shops are never shown (see ``sql/views.sql`` and ``golden.py``).
"""

import hashlib
import hmac
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal

MIN_SHOPS_PER_AREA = 5
OVERDUE_AFTER_DAYS = 30


@dataclass(frozen=True)
class DailyShopMetrics:
    shop_id: str
    area: str
    city: str
    metric_date: date
    cash_sales: Decimal
    credit_given: Decimal
    payments_received: Decimal
    outstanding_credit: Decimal
    customers_with_dues: int
    overdue_amount: Decimal
    entries: int
    consent_version: str
    synthetic: bool

    def to_json(self) -> dict:
        row = asdict(self)
        row["metric_date"] = self.metric_date.isoformat()
        for key, value in row.items():
            if isinstance(value, Decimal):
                row[key] = str(value.quantize(Decimal("0.01")))
        return row


def pseudonymous_shop_id(shop_key: str, salt: str) -> str:
    if not salt:
        raise ValueError("A secret salt is required so shop ids can't be reversed.")
    return hmac.new(salt.encode(), shop_key.encode(), hashlib.sha256).hexdigest()[:16]


def iso_week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())
