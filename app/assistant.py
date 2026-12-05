"""Tools the voice agent can call, and the draft → confirm workflow behind them.

The model's job is to understand speech and decide *which* tool to call.
Everything that touches money happens here, in code:

* ``start_entry`` / ``update_entry`` only change an in-memory draft and return a
  read-back with totals computed from the price list.
* Each change bumps ``draft.version``. ``confirm_entry`` must quote the version it
  read back, so a confirmation can never apply to a draft the owner hasn't heard
  (e.g. after a mid-sentence correction).
* Warnings (credit over limit, low stock, new customer) must be explicitly
  approved by the owner before the entry is saved.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from app.ledger import (
    Approval,
    Customer,
    Ledger,
    LedgerError,
    Line,
    Product,
    convert_quantity,
    lines_from_json,
    lines_to_json,
)
from app.money import format_inr, round_rupees

MAX_QUANTITY = Decimal("1000")
DUPLICATE_WINDOW = timedelta(minutes=10)
Role = str  # "owner" can approve warnings; "staff" (a helper at the counter) must ask the owner
MAX_PAYMENT = Decimal("500000")
VALID_KINDS = ("sale", "credit", "payment")


@dataclass
class DraftLine:
    product: Product
    quantity: Decimal

    @property
    def amount(self) -> Decimal:
        return round_rupees(self.quantity * self.product.price)


@dataclass
class Draft:
    kind: str
    customer: Customer | None = None
    new_customer_name: str | None = None
    lines: list[DraftLine] = field(default_factory=list)
    payment: Decimal | None = None
    version: int = 1

    @property
    def total(self) -> Decimal:
        if self.kind == "payment":
            return self.payment or Decimal("0")
        return round_rupees(sum((line.amount for line in self.lines), Decimal("0")))

    @property
    def customer_name(self) -> str | None:
        return self.customer.name if self.customer else self.new_customer_name


class ToolError(Exception):
    """A problem the agent should explain to the owner, not a crash."""


class ShopAssistant:
    def __init__(
        self,
        ledger: Ledger,
        clock: Callable[[], datetime] = datetime.now,
        role: Role = "owner",
        shop_name: str = "Bill Buddy Kirana",
        shop_upi_id: str = "",
    ) -> None:
        self.ledger = ledger
        self.draft: Draft | None = None
        self.role = role
        self.shop_name = shop_name
        self.shop_upi_id = shop_upi_id
        self._clock = clock

    # ------------------------------------------------------------------ dispatch

    def call(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        handler = getattr(self, f"tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"Unknown tool {name}"}
        try:
            return {"ok": True, **handler(**(args or {}))}
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}
        except TypeError as exc:
            return {"ok": False, "error": f"Bad arguments for {name}: {exc}"}

    # ------------------------------------------------------------------ tools

    def tool_start_entry(
        self,
        kind: str,
        customer: str | None = None,
        items: list[dict] | None = None,
        amount: float | str | None = None,
    ) -> dict:
        if kind not in VALID_KINDS:
            raise ToolError("kind must be sale, credit or payment")
        draft = Draft(kind=kind)
        not_found = self._add_items(draft, items or [])
        if customer:
            self._set_customer(draft, customer)
        if kind == "payment":
            draft.payment = _money(amount, "amount")
        self.draft = draft
        return self._read_back(not_found)

    def tool_update_entry(
        self,
        set_quantities: list[dict] | None = None,
        add_items: list[dict] | None = None,
        remove_items: list[str] | None = None,
        customer: str | None = None,
        kind: str | None = None,
        amount: float | str | None = None,
    ) -> dict:
        draft = self._require_draft()
        not_found: list[str] = []

        for change in set_quantities or []:
            line = self._find_line(draft, change.get("item", ""))
            if line is None:
                not_found += self._add_items(draft, [change])
            else:
                line.quantity = _quantity(change, line.product)
        for spoken in remove_items or []:
            line = self._find_line(draft, spoken)
            if line is None:
                not_found.append(spoken)
            else:
                draft.lines.remove(line)
        not_found += self._add_items(draft, add_items or [])
        if customer:
            self._set_customer(draft, customer)
        if kind:
            if kind not in VALID_KINDS:
                raise ToolError("kind must be sale, credit or payment")
            draft.kind = kind
        if amount is not None:
            draft.payment = _money(amount, "amount")

        draft.version += 1
        return self._read_back(not_found)

    def tool_confirm_entry(self, draft_version: int, warnings_approved: bool = False) -> dict:
        draft = self._require_draft()
        if int(draft_version) != draft.version:
            raise ToolError(
                f"The draft changed (now version {draft.version}). Read the latest draft back to the owner first."
            )
        problems = self._blocking_problems(draft)
        if problems:
            raise ToolError("Cannot save yet: " + "; ".join(problems))
        warnings = self._warnings(draft)
        if warnings and not warnings_approved:
            raise ToolError("Owner must approve these warnings first: " + "; ".join(warnings))
        if warnings and self.role != "owner":
            return self._escalate_draft(draft, warnings)

        customer = draft.customer
        if customer is None and draft.new_customer_name:
            customer = self.ledger.add_customer(draft.new_customer_name)

        lines = [
            Line(
                product_id=line.product.id,
                name=line.product.name,
                quantity=line.quantity,
                unit=line.product.unit,
                unit_price=line.product.price,
                amount=line.amount,
            )
            for line in draft.lines
        ]
        try:
            entry_id = self.ledger.record(
                kind=draft.kind,
                customer_id=customer.id if customer else None,
                lines=lines,
                total=draft.total,
                when=self._clock(),
                note=("warnings approved: " + "; ".join(warnings)) if warnings else None,
            )
        except LedgerError as exc:
            raise ToolError(str(exc)) from exc

        result = {
            "saved": True,
            "entry_id": entry_id,
            "kind": draft.kind,
            "total": format_inr(draft.total),
        }
        if customer:
            result["customer"] = customer.name
            result["balance_due"] = format_inr(self.ledger.balance(customer.id))
        self.draft = None
        return result

    def tool_cancel_entry(self) -> dict:
        had_draft = self.draft is not None
        self.draft = None
        return {"cancelled": had_draft}

    def tool_customer_balance(self, customer: str) -> dict:
        found = self.ledger.find_customer(customer)
        if found is None:
            raise ToolError(f"No customer called {customer}")
        return {"customer": found.name, "balance_due": format_inr(self.ledger.balance(found.id))}

    def tool_stock_level(self, item: str) -> dict:
        product = self.ledger.find_product(item)
        if product is None:
            raise ToolError(f"{item} is not in the price list")
        return {
            "item": product.name,
            "stock": f"{_plain(product.stock)} {product.unit}",
            "price": f"₹{format_inr(product.price)} per {product.unit}",
            "low": product.stock <= product.low_stock_at,
        }

    def tool_dues_list(self) -> dict:
        today = self._clock().date()
        rows = [
            {
                "customer": customer.name,
                "due": format_inr(due),
                "limit": format_inr(customer.credit_limit),
                "days_since_payment": (today - paid).days if paid else None,
            }
            for customer, due, paid in self.ledger.dues()
        ]
        total = sum((due for _, due, _ in self.ledger.dues()), Decimal("0"))
        return {"customers": rows[:20], "count": len(rows), "total_due": format_inr(total)}

    def tool_draft_reminders(self, customers: list[str] | None = None) -> dict:
        """Prepare polite WhatsApp reminders. Nothing is sent: the owner taps each one."""
        owing = {c.id: (c, due) for c, due, _ in self.ledger.dues()}
        if customers:
            chosen, unknown = [], []
            for spoken in customers:
                found = self.ledger.find_customer(spoken)
                if found is None:
                    unknown.append(spoken)
                elif found.id in owing:
                    chosen.append(owing[found.id])
        else:
            chosen, unknown = list(owing.values()), []
        reminders = []
        for customer, due in chosen:
            text = (
                f"Namaste {customer.name} ji, {self.shop_name} se yaad dilana tha: "
                f"aapka ₹{format_inr(due)} baaki hai. Suvidha ho to jama kar dijiye."
            )
            if self.shop_upi_id:
                text += f" UPI: {self.shop_upi_id}"
            text += " Dhanyavaad!"
            reminders.append(
                {
                    "customer": customer.name,
                    "due": format_inr(due),
                    "message": text,
                    "whatsapp_url": _whatsapp_url(customer.phone, text),
                }
            )
        result = {
            "reminders": reminders,
            "sent": False,
            "next": "Tell the owner the reminders are ready on screen; they tap 'Send on WhatsApp' for each.",
        }
        if unknown:
            result["customers_not_found"] = unknown
        return result

    def tool_customer_statement(self, customer: str) -> dict:
        """The customer's recent khata as a WhatsApp message. Nothing is sent: the owner taps it."""
        found = self.ledger.find_customer(customer)
        if found is None:
            raise ToolError(f"No customer called {customer}")
        due = self.ledger.balance(found.id)
        rows = []
        for entry in self.ledger.customer_entries(found.id):
            day = entry.entry_date.strftime("%d %b")
            if entry.kind == "payment":
                rows.append(f"{day}: jama ₹{format_inr(entry.total)}")
            elif entry.lines:
                items = ", ".join(f"{_plain(line.quantity)} {_unit(line.unit)} {line.name}" for line in entry.lines)
                rows.append(f"{day}: udhaar {items} ₹{format_inr(entry.total)}")
            else:
                rows.append(f"{day}: pichhla baaki ₹{format_inr(entry.total)}")
        text = "\n".join(
            [f"Namaste {found.name} ji, {self.shop_name} se aapka hisaab:", *rows, f"Kul baaki: ₹{format_inr(due)}"]
        )
        if self.shop_upi_id and due > 0:
            text += f"\nUPI: {self.shop_upi_id}"
        text += "\nDhanyavaad!"
        return {
            "customer": found.name,
            "balance_due": format_inr(due),
            "entries": len(rows),
            "reminders": [
                {
                    "customer": found.name,
                    "due": format_inr(due),
                    "message": text,
                    "whatsapp_url": _whatsapp_url(found.phone, text),
                }
            ],
            "sent": False,
            "next": "Say the balance in one sentence and that the statement is ready on screen to send on WhatsApp.",
        }

    def tool_stock_overview(self) -> dict:
        products = self.ledger.products()
        items = sorted(
            (
                {
                    "item": p.name,
                    "stock": f"{_plain(p.stock)} {_unit(p.unit)}",
                    "price": f"₹{format_inr(p.price)} per {_unit(p.unit)}",
                    "low": p.stock <= p.low_stock_at,
                }
                for p in products
            ),
            key=lambda row: (not row["low"], row["item"]),
        )
        return {"items": items, "low_stock": [row["item"] for row in items if row["low"]]}

    def tool_today_summary(self) -> dict:
        entries = self.ledger.entries_on(self._clock().date())
        totals = {kind: Decimal("0") for kind in VALID_KINDS}
        for entry in entries:
            totals[entry.kind] += entry.total
        low = [p.name for p in self.ledger.products() if p.stock <= p.low_stock_at]
        return {
            "entries": len(entries),
            "entry_list": [
                {
                    "time": entry.created_at.strftime("%H:%M"),
                    "kind": entry.kind,
                    "customer": entry.customer,
                    "items": ", ".join(
                        f"{_plain(line.quantity)} {_unit(line.unit)} {line.name}" for line in entry.lines
                    ),
                    "amount": format_inr(entry.total),
                }
                for entry in entries[-25:]
            ],
            "cash_sales": format_inr(totals["sale"]),
            "credit_given": format_inr(totals["credit"]),
            "payments_received": format_inr(totals["payment"]),
            "low_stock": low,
        }

    def tool_undo_last_entry(self, entry_id: int | None = None, confirmed: bool = False) -> dict:
        entry = self.ledger.entry(int(entry_id)) if entry_id else self.ledger.last_entry()
        if entry is None:
            raise ToolError("There is no saved entry to undo.")
        summary = _entry_summary(entry.kind, entry.customer, entry.lines, entry.total)
        if not confirmed:
            return {
                "entry_id": entry.id,
                "read_back": f"Undo entry #{entry.id}: {summary}?",
                "next": "Ask the owner to confirm, then call undo_last_entry with confirmed=true and this entry_id.",
            }
        if self.role != "owner":
            approval_id = self.ledger.request_approval(
                "undo",
                f"Undo #{entry.id}: {summary}",
                ["undo requested by counter staff"],
                {"entry_id": entry.id},
                self._clock(),
            )
            return {"undone": False, "pending_approval": approval_id, "sent_to": "owner"}
        self.ledger.void(entry.id, self._clock(), "undone by voice")
        result = {"undone": True, "entry_id": entry.id}
        if entry.customer_id:
            result["customer"] = entry.customer
            result["balance_due"] = format_inr(self.ledger.balance(entry.customer_id))
        return result

    def _escalate_draft(self, draft: Draft, warnings: list[str]) -> dict:
        """Counter staff can't approve exceptions: park the entry for the owner."""
        lines = [
            Line(line.product.id, line.product.name, line.quantity, line.product.unit, line.product.price, line.amount)
            for line in draft.lines
        ]
        payload = {
            "kind": draft.kind,
            "customer_id": draft.customer.id if draft.customer else None,
            "new_customer_name": draft.new_customer_name if draft.customer is None else None,
            "lines": lines_to_json(lines),
            "total": str(draft.total),
        }
        summary = _entry_summary(draft.kind, draft.customer_name, lines, draft.total)
        approval_id = self.ledger.request_approval("record", summary, warnings, payload, self._clock())
        self.draft = None
        return {"saved": False, "pending_approval": approval_id, "sent_to": "owner", "reasons": warnings}

    # ------------------------------------------------------------------ state for the UI

    def snapshot(self) -> dict | None:
        return None if self.draft is None else self._snapshot_of(self.draft)

    def _snapshot_of(self, draft: Draft) -> dict:
        return {
            "version": draft.version,
            "kind": draft.kind,
            "customer": draft.customer_name,
            "new_customer": draft.customer is None and draft.new_customer_name is not None,
            "lines": [
                {
                    "item": line.product.name,
                    "quantity": _plain(line.quantity),
                    "unit": _unit(line.product.unit),
                    "rate": format_inr(line.product.price),
                    "amount": format_inr(line.amount),
                }
                for line in draft.lines
            ],
            "total": format_inr(draft.total),
            "warnings": self._warnings(draft),
            "problems": self._blocking_problems(draft),
        }

    # ------------------------------------------------------------------ helpers

    def _require_draft(self) -> Draft:
        if self.draft is None:
            raise ToolError("There is no entry in progress. Start one first.")
        return self.draft

    def _add_items(self, draft: Draft, items: list[dict]) -> list[str]:
        not_found = []
        for item in items:
            spoken = str(item.get("item", "")).strip()
            product = self.ledger.find_product(spoken) if spoken else None
            if product is None:
                not_found.append(spoken or "(blank)")
                continue
            quantity = _quantity(item, product)
            existing = next((line for line in draft.lines if line.product.id == product.id), None)
            if existing:
                existing.quantity += quantity
            else:
                draft.lines.append(DraftLine(product, quantity))
        return not_found

    def _find_line(self, draft: Draft, spoken: str) -> DraftLine | None:
        product = self.ledger.find_product(spoken)
        if product is None:
            return None
        return next((line for line in draft.lines if line.product.id == product.id), None)

    def _set_customer(self, draft: Draft, spoken: str) -> None:
        found = self.ledger.find_customer(spoken)
        draft.customer = found
        draft.new_customer_name = None if found else spoken.strip().removesuffix(" ji").strip().title()

    def _blocking_problems(self, draft: Draft) -> list[str]:
        problems = []
        if draft.kind in ("credit", "payment") and not draft.customer_name:
            problems.append(f"a {draft.kind} needs a customer name")
        if draft.kind != "payment" and not draft.lines:
            problems.append("no items in the entry")
        if draft.kind == "payment" and not draft.payment:
            problems.append("payment amount is missing")
        return problems

    def _warnings(self, draft: Draft) -> list[str]:
        warnings = []
        for line in draft.lines:
            if line.quantity > line.product.stock:
                warnings.append(f"only {_plain(line.product.stock)} {line.product.unit} {line.product.name} in stock")
        if draft.kind == "credit":
            if draft.customer is None and draft.new_customer_name:
                warnings.append(f"{draft.new_customer_name} is a new customer")
            elif draft.customer is not None:
                after = self.ledger.balance(draft.customer.id) + draft.total
                if after > draft.customer.credit_limit:
                    warnings.append(
                        f"{draft.customer.name}'s due would be ₹{format_inr(after)}, "
                        f"above the ₹{format_inr(draft.customer.credit_limit)} limit"
                    )
        if draft.kind == "payment" and draft.customer is not None and draft.payment:
            due = self.ledger.balance(draft.customer.id)
            if draft.payment > due:
                warnings.append(f"payment is more than the ₹{format_inr(due)} due")
        # Cash sales repeat legitimately (two people buy one Maggi); credit and
        # payments for the same customer and amount within minutes usually don't.
        if draft.kind in ("credit", "payment") and draft.customer is not None and draft.total > 0:
            twin = self.ledger.recent_match(
                draft.kind, draft.customer.id, draft.total, self._clock() - DUPLICATE_WINDOW
            )
            if twin is not None:
                warnings.append(f"looks like a duplicate of entry #{twin.id} saved at {twin.created_at:%H:%M}")
        return warnings

    def _read_back(self, not_found: list[str]) -> dict:
        draft = self._require_draft()
        snap = self._snapshot_of(draft)
        if draft.kind == "payment":
            summary = f"Payment of ₹{snap['total']} from {snap['customer'] or 'unknown customer'}"
        else:
            items = ", ".join(
                f"{line['quantity']} {line['unit']} {line['item']} ₹{line['amount']}" for line in snap["lines"]
            )
            who = f" for {snap['customer']}" if snap["customer"] else ""
            summary = f"{draft.kind.title()}{who}: {items or 'no items yet'}. Total ₹{snap['total']}"
        result = {
            "draft_version": draft.version,
            "read_back": summary,
            "warnings": snap["warnings"],
            "missing": snap["problems"],
        }
        if not_found:
            result["items_not_in_price_list"] = not_found
        return result


def _quantity(item: dict, product: Product) -> Decimal:
    try:
        quantity = Decimal(str(item.get("quantity", 1)))
    except InvalidOperation as exc:
        raise ToolError(f"Could not understand the quantity for {product.name}") from exc
    quantity = convert_quantity(quantity, item.get("unit"), product.unit)
    if quantity <= 0 or quantity > MAX_QUANTITY:
        raise ToolError(f"Quantity for {product.name} must be between 0 and {MAX_QUANTITY}")
    return quantity


def _money(value: float | str | None, label: str) -> Decimal:
    if value is None:
        raise ToolError(f"{label} is required")
    try:
        amount = round_rupees(Decimal(str(value)))
    except InvalidOperation as exc:
        raise ToolError(f"Could not understand the {label}") from exc
    if amount <= 0 or amount > MAX_PAYMENT:
        raise ToolError(f"{label} must be between 0 and {MAX_PAYMENT}")
    return amount


def _whatsapp_url(phone: str | None, text: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    return f"https://wa.me/{digits}?text={quote(text)}"


def _unit(unit: str) -> str:
    return "L" if unit == "l" else unit


def _plain(value: Decimal) -> str:
    """1.500 -> '1.5', 2.000 -> '2'."""
    return format(value.normalize(), "f")


def _entry_summary(kind: str, customer: str | None, lines: list[Line], total: Decimal) -> str:
    label = {"sale": "Cash sale", "credit": "Udhaar", "payment": "Payment"}[kind]
    items = ", ".join(f"{_plain(line.quantity)} {_unit(line.unit)} {line.name}" for line in lines)
    parts = [label, customer or "", items, f"₹{format_inr(total)}"]
    return " · ".join(p for p in parts if p)


def apply_approval(ledger: Ledger, approval: Approval, approve: bool, when: datetime) -> str:
    """Carry out (or drop) a request the owner has decided on. Returns a short result."""
    if not approve:
        ledger.close_approval(approval.id, "rejected", when, "rejected by owner")
        return "rejected"
    payload = approval.payload
    try:
        if approval.action == "undo":
            ledger.void(int(payload["entry_id"]), when, f"undone with owner approval #{approval.id}")
            result = f"entry #{payload['entry_id']} undone"
        else:
            customer_id = payload["customer_id"]
            if customer_id is None and payload.get("new_customer_name"):
                customer_id = ledger.add_customer(payload["new_customer_name"]).id
            entry_id = ledger.record(
                kind=payload["kind"],
                customer_id=customer_id,
                lines=lines_from_json(payload["lines"]),
                total=Decimal(payload["total"]),
                when=when,
                note=f"approved by owner (request #{approval.id}): " + "; ".join(approval.reasons),
            )
            result = f"saved as entry #{entry_id}"
    except LedgerError as exc:
        ledger.close_approval(approval.id, "rejected", when, f"could not apply: {exc}")
        return f"could not apply: {exc}"
    ledger.close_approval(approval.id, "approved", when, result)
    return result
