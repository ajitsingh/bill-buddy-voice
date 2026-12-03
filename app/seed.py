"""Demo data for a typical kirana shop. Run: python -m app.seed"""

import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.config import get_settings
from app.ledger import Ledger

# name, unit, price per unit, stock, low-stock threshold, aliases (Hinglish + Devanagari)
PRODUCTS = [
    ("Rice", "kg", "60", "40", "5", ("chawal", "chaawal", "चावल", "basmati")),
    ("Toor Dal", "kg", "180", "12", "5", ("dal", "daal", "arhar", "दाल", "तूर दाल")),
    ("Moong Dal", "kg", "140", "8", "3", ("moong", "मूंग")),
    ("Sugar", "kg", "48", "25", "5", ("cheeni", "chini", "shakkar", "चीनी")),
    ("Atta", "kg", "42", "50", "10", ("aata", "gehun ka atta", "आटा")),
    ("Mustard Oil", "l", "175", "15", "3", ("sarson tel", "sarso ka tel", "tel", "तेल")),
    ("Salt", "kg", "28", "20", "4", ("namak", "नमक", "tata salt")),
    ("Milk", "l", "66", "20", "5", ("doodh", "dudh", "दूध")),
    ("Tea", "pcs", "130", "18", "4", ("chai patti", "chai", "चाय")),
    ("Parle-G", "pcs", "10", "120", "24", ("parle g", "biscuit", "बिस्कुट")),
    ("Maggi", "pcs", "14", "60", "12", ("noodles", "मैगी")),
    ("Soap", "pcs", "38", "30", "6", ("sabun", "साबुन")),
    ("Eggs", "pcs", "7", "90", "30", ("anda", "ande", "अंडा")),
    ("Onion", "kg", "40", "30", "5", ("pyaz", "pyaaz", "प्याज")),
    ("Potato", "kg", "30", "35", "5", ("aloo", "aalu", "आलू")),
]

# name, credit limit, due carried over from the paper notebook
CUSTOMERS = [
    ("Sharma", "3000", "1150"),
    ("Gupta", "2000", "1800"),
    ("Verma", "2500", "0"),
    ("Fatima", "1500", "420"),
    ("Iyer", "2000", "0"),
    ("Singh", "4000", "2650"),
]


def seed(ledger: Ledger, now: datetime | None = None) -> bool:
    """Load demo data into an empty ledger. Returns False if data already exists."""
    if ledger.products():
        return False
    now = now or datetime.now()
    for name, unit, price, stock, low, aliases in PRODUCTS:
        ledger.add_product(name, unit, Decimal(price), Decimal(stock), aliases, Decimal(low))
    for name, limit, due in CUSTOMERS:
        customer = ledger.add_customer(name, credit_limit=Decimal(limit))
        if Decimal(due) > 0:
            ledger.record_opening_balance(customer.id, Decimal(due), now - timedelta(days=12))
    return True


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else get_settings().database_path
    if seed(Ledger(path)):
        print(f"Seeded demo shop data into {path}")
    else:
        print(f"{path} already has data; nothing changed")


if __name__ == "__main__":
    main()
