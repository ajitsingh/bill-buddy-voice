"""Generate a clearly labelled SYNTHETIC partner dataset with known patterns.

    python -m partner.synthetic --out partner/out/synthetic.ndjson

Real pilot data won't exist before the demo, so this dataset lets us validate
the Gemini Enterprise agent against answers we know in advance:

* Aminabad      sales rising, repayments slowing (the "risk" story)
* Gomti Nagar   healthy growth, good repayments
* Chowk         sales declining
* Nishatganj    high overdue share
* Kaiserbagh    only 3 shops, so it must NEVER appear in answers (privacy floor)

Every row has ``synthetic = true``.
"""

import argparse
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np

from partner.metrics import DailyShopMetrics, pseudonymous_shop_id

END = date(2026, 11, 29)
DAYS = 56
CITY = "Lucknow"

# area: (shops, base daily sales, weekly sales trend,
#        base repayment ratio, weekly repayment trend, starting overdue share)
AREAS = {
    "Aminabad": (8, 9000, 0.035, 0.95, -0.035, 0.10),
    "Aliganj": (8, 7000, 0.0, 0.92, 0.0, 0.12),
    "Gomti Nagar": (9, 11000, 0.025, 0.98, 0.0, 0.06),
    "Chowk": (7, 6500, -0.03, 0.90, 0.0, 0.15),
    "Indira Nagar": (8, 10000, 0.005, 0.94, 0.0, 0.09),
    "Hazratganj": (6, 12000, 0.0, 0.93, 0.0, 0.08),
    "Nishatganj": (7, 6000, 0.0, 0.80, 0.0, 0.35),
    "Kaiserbagh": (3, 8000, 0.0, 0.90, 0.0, 0.10),
}


def generate(seed: int = 42, salt: str = "synthetic-demo-salt") -> list[DailyShopMetrics]:
    rng = np.random.default_rng(seed)
    start = END - timedelta(days=DAYS - 1)
    rows: list[DailyShopMetrics] = []
    for area, (shops, base, trend, repay, repay_trend, overdue_share) in AREAS.items():
        for n in range(shops):
            shop_id = pseudonymous_shop_id(f"{area}-{n}", salt)
            size = rng.uniform(0.7, 1.3)
            outstanding = Decimal(str(round(base * size * 0.8, 2)))
            for offset in range(DAYS):
                day = start + timedelta(days=offset)
                week = offset / 7
                weekday_boost = 1.25 if day.weekday() == 6 else 1.0
                sales = base * size * (1 + trend) ** week * weekday_boost * rng.uniform(0.85, 1.15)
                credit = sales * rng.uniform(0.22, 0.30)
                ratio = max(0.3, repay + repay_trend * week + rng.normal(0, 0.03))
                payments = credit * ratio
                outstanding = max(Decimal("0"), outstanding + Decimal(str(round(credit - payments, 2))))
                overdue = outstanding * Decimal(str(round(min(0.9, overdue_share + rng.normal(0, 0.01)), 4)))
                rows.append(
                    DailyShopMetrics(
                        shop_id=shop_id,
                        area=area,
                        city=CITY,
                        metric_date=day,
                        cash_sales=Decimal(str(round(sales - credit, 2))),
                        credit_given=Decimal(str(round(credit, 2))),
                        payments_received=Decimal(str(round(payments, 2))),
                        outstanding_credit=outstanding,
                        customers_with_dues=int(rng.integers(6, 30)),
                        overdue_amount=overdue,
                        entries=int(rng.integers(40, 140)),
                        consent_version="synthetic",
                        synthetic=True,
                    )
                )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=Path("partner/out/synthetic.ndjson"))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    rows = generate(args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row.to_json()) + "\n")
    print(f"wrote {len(rows)} synthetic rows to {args.out}")


if __name__ == "__main__":
    main()
