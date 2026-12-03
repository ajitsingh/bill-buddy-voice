"""Small helpers for rupee arithmetic and Indian-style number formatting."""

from decimal import ROUND_HALF_UP, Decimal

PAISA = Decimal("0.01")


def to_decimal(value: float | int | str | None) -> Decimal | None:
    if value is None:
        return None
    # Going through str avoids float artefacts like 0.1 -> 0.1000000000000000055...
    return Decimal(str(value))


def round_rupees(value: Decimal) -> Decimal:
    return value.quantize(PAISA, rounding=ROUND_HALF_UP)


def format_inr(value: Decimal) -> str:
    """Format with lakh/crore grouping: 1234567.5 -> '12,34,567.50'.

    Whole amounts drop the paise: 4350 -> '4,350'.
    """
    amount = round_rupees(value)
    sign = "-" if amount < 0 else ""
    whole, paise = f"{abs(amount):.2f}".split(".")

    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups: list[str] = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join([*groups, tail])

    return f"{sign}{whole}" if paise == "00" else f"{sign}{whole}.{paise}"
