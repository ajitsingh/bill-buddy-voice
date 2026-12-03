"""Export consented, aggregated daily metrics from shop ledgers for the partner agent.

    python -m partner.export --shops shops.json --start 2026-10-01 --end 2026-11-30 --out partner/out/metrics.ndjson

``shops.json`` lists each shop's ledger and its consent:

    [{"key": "sharma-kirana-aliganj", "db": "data/shop.db", "area": "Aliganj", "city": "Lucknow",
      "consent": true, "consent_version": "2026-12-v1"}]

Shops without ``"consent": true`` are skipped. No customer names, phone numbers
or items leave the shop: only daily totals per shop.
"""

import argparse
import json
import os
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from partner.metrics import OVERDUE_AFTER_DAYS, DailyShopMetrics, pseudonymous_shop_id


def shop_metrics(
    db: Path, shop_id: str, area: str, city: str, consent_version: str, start: date, end: date
) -> list[DailyShopMetrics]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT kind, customer_id, total, entry_date, COALESCE(note, '') FROM entries "
            "WHERE voided_at IS NULL ORDER BY entry_date, id"
        ).fetchall()
    finally:
        conn.close()

    by_day: dict[date, list[tuple]] = defaultdict(list)
    for kind, customer_id, total, entry_date, note in rows:
        by_day[date.fromisoformat(entry_date)].append((kind, customer_id, Decimal(total), note))

    balances: dict[int, Decimal] = defaultdict(Decimal)
    last_payment: dict[int, date] = {}
    first_credit: dict[int, date] = {}
    out: list[DailyShopMetrics] = []
    day = min([start, *by_day.keys()]) if by_day else start
    while day <= end:
        cash = credit = payments = Decimal("0")
        entries = 0
        for kind, customer_id, total, note in by_day.get(day, []):
            if kind == "sale":
                cash += total
            elif kind == "credit":
                balances[customer_id] += total
                first_credit.setdefault(customer_id, day)
                if note != "opening balance":
                    credit += total
            elif kind == "payment":
                payments += total
                balances[customer_id] -= total
                last_payment[customer_id] = day
            entries += note != "opening balance"
        if day >= start:
            owing = {c: b for c, b in balances.items() if b > 0}
            cutoff = day - timedelta(days=OVERDUE_AFTER_DAYS)
            overdue = sum(
                (b for c, b in owing.items() if last_payment.get(c, first_credit.get(c, day)) <= cutoff),
                Decimal("0"),
            )
            out.append(
                DailyShopMetrics(
                    shop_id=shop_id,
                    area=area,
                    city=city,
                    metric_date=day,
                    cash_sales=cash,
                    credit_given=credit,
                    payments_received=payments,
                    outstanding_credit=sum(owing.values(), Decimal("0")),
                    customers_with_dues=len(owing),
                    overdue_amount=overdue,
                    entries=entries,
                    consent_version=consent_version,
                    synthetic=False,
                )
            )
        day += timedelta(days=1)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shops", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, default=Path("partner/out/metrics.ndjson"))
    args = parser.parse_args()

    salt = os.environ.get("PARTNER_SALT", "")
    shops = json.loads(args.shops.read_text(encoding="utf-8"))
    rows: list[DailyShopMetrics] = []
    for shop in shops:
        if shop.get("consent") is not True:
            print(f"skipping {shop['key']}: no consent")
            continue
        rows += shop_metrics(
            Path(shop["db"]),
            pseudonymous_shop_id(shop["key"], salt),
            shop["area"],
            shop.get("city", ""),
            shop.get("consent_version", "unknown"),
            args.start,
            args.end,
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row.to_json()) + "\n")
    print(f"wrote {len(rows)} rows to {args.out}")


if __name__ == "__main__":
    main()
