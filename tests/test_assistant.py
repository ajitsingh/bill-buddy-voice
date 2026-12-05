"""The draft → correct → confirm workflow, including mid-sentence corrections."""

from decimal import Decimal

from tests.conftest import NOW


def items(*pairs):
    return [{"item": name, "quantity": qty} for name, qty in pairs]


def test_start_entry_builds_draft_from_price_list(assistant, ledger):
    result = assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 2), ("dal", 1))})

    assert result["ok"]
    assert result["draft_version"] == 1
    assert "Total ₹300" in result["read_back"]
    # Nothing written yet.
    assert ledger.entries_on(assistant._clock().date()) == []


def test_hindi_and_devanagari_aliases_resolve(assistant):
    result = assistant.call("start_entry", {"kind": "sale", "items": items(("चावल", 1), ("cheeni", 2), ("doodh", 1))})

    snap = assistant.snapshot()
    assert result["ok"]
    assert [line["item"] for line in snap["lines"]] == ["Rice", "Sugar", "Milk"]


def test_grams_are_converted_for_items_sold_per_kg(assistant):
    assistant.call("start_entry", {"kind": "sale", "items": [{"item": "chawal", "quantity": 500, "unit": "g"}]})

    line = assistant.snapshot()["lines"][0]
    assert line["quantity"] == "0.5"
    assert line["amount"] == "30"


def test_dozen_is_converted_for_items_sold_per_piece(assistant):
    # "Ek dozen ande": eval case 'dozen' failed with 1 egg before this.
    assistant.call("start_entry", {"kind": "sale", "items": [{"item": "ande", "quantity": 1, "unit": "dozen"}]})

    line = assistant.snapshot()["lines"][0]
    assert line["quantity"] == "12"
    assert line["amount"] == "84"


def test_correction_replaces_quantity_and_bumps_version(assistant):
    # "do kilo chawal... nahi nahi, teen kilo"
    assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 2))})
    result = assistant.call("update_entry", {"set_quantities": items(("chawal", 3))})

    assert result["draft_version"] == 2
    assert assistant.snapshot()["lines"][0]["quantity"] == "3"
    assert assistant.snapshot()["total"] == "180"


def test_correction_of_customer(assistant):
    # "Gupta ji ko... sorry, Sharma ji ko"
    assistant.call("start_entry", {"kind": "credit", "customer": "Gupta ji", "items": items(("dal", 1))})
    assistant.call("update_entry", {"customer": "Sharma ji"})

    assert assistant.snapshot()["customer"] == "Sharma"


def test_remove_and_add_items(assistant):
    assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 1), ("dal", 1))})
    assistant.call("update_entry", {"remove_items": ["dal"], "add_items": items(("maggi", 2))})

    assert [line["item"] for line in assistant.snapshot()["lines"]] == ["Rice", "Maggi"]


def test_switch_from_credit_to_cash(assistant):
    # "udhaar nahi, cash hai"
    assistant.call("start_entry", {"kind": "credit", "customer": "Verma", "items": items(("atta", 5))})
    assistant.call("update_entry", {"kind": "sale"})

    assert assistant.snapshot()["kind"] == "sale"


def test_stale_confirmation_is_refused(assistant, ledger):
    assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 2))})
    assistant.call("update_entry", {"set_quantities": items(("chawal", 3))})

    result = assistant.call("confirm_entry", {"draft_version": 1})

    assert not result["ok"]
    assert "changed" in result["error"]
    assert ledger.entries_on(assistant._clock().date()) == []


def test_confirm_saves_entry_and_reduces_stock(assistant, ledger):
    before = ledger.find_product("rice").stock
    assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 3))})

    result = assistant.call("confirm_entry", {"draft_version": 1})

    assert result["ok"] and result["saved"]
    assert ledger.find_product("rice").stock == before - 3
    assert assistant.draft is None
    [entry] = ledger.entries_on(assistant._clock().date())
    assert entry.total == Decimal("180.00")


def test_credit_updates_balance(assistant, ledger):
    sharma = ledger.find_customer("Sharma")
    before = ledger.balance(sharma.id)
    assistant.call(
        "start_entry", {"kind": "credit", "customer": "Sharma ji", "items": items(("chawal", 2), ("dal", 1))}
    )

    result = assistant.call("confirm_entry", {"draft_version": 1})

    assert result["ok"]
    assert ledger.balance(sharma.id) == before + Decimal("300")
    assert result["balance_due"] == "1,450"


def test_credit_over_limit_needs_explicit_approval(assistant, ledger):
    # Gupta owes 1,800 with a 2,000 limit.
    assistant.call("start_entry", {"kind": "credit", "customer": "Gupta", "items": items(("tel", 2))})
    snap = assistant.snapshot()
    assert any("above" in w for w in snap["warnings"])

    refused = assistant.call("confirm_entry", {"draft_version": 1})
    approved = assistant.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})

    assert not refused["ok"] and "approve" in refused["error"]
    assert approved["ok"]


def test_new_customer_credit_needs_approval_then_creates_customer(assistant, ledger):
    assistant.call("start_entry", {"kind": "credit", "customer": "Rekha ji", "items": items(("doodh", 1))})
    assert assistant.snapshot()["new_customer"] is True

    assistant.call("confirm_entry", {"draft_version": 1, "warnings_approved": True})

    assert ledger.find_customer("Rekha") is not None


def test_payment_reduces_due(assistant, ledger):
    fatima = ledger.find_customer("Fatima")
    assistant.call("start_entry", {"kind": "payment", "customer": "Fatima", "amount": 200})

    result = assistant.call("confirm_entry", {"draft_version": 1})

    assert result["ok"]
    assert ledger.balance(fatima.id) == Decimal("220.00")


def test_overpayment_is_a_warning(assistant):
    assistant.call("start_entry", {"kind": "payment", "customer": "Fatima", "amount": 1000})

    assert any("more than" in w for w in assistant.snapshot()["warnings"])


def test_payment_from_new_customer_is_a_warning(assistant):
    # Live test: a misheard name became a new customer on a payment with no warning.
    assistant.call("start_entry", {"kind": "payment", "customer": "Ramuji Acharya", "amount": 300})

    assert any("new customer" in w for w in assistant.snapshot()["warnings"])


def test_stock_shortage_is_a_warning(assistant):
    assistant.call("start_entry", {"kind": "sale", "items": items(("moong", 20))})

    assert any("in stock" in w for w in assistant.snapshot()["warnings"])


def test_unknown_items_are_reported_not_invented(assistant):
    result = assistant.call("start_entry", {"kind": "sale", "items": items(("caviar", 1), ("chawal", 1))})

    assert result["items_not_in_price_list"] == ["caviar"]
    assert len(assistant.snapshot()["lines"]) == 1


def test_credit_without_customer_cannot_be_saved(assistant):
    assistant.call("start_entry", {"kind": "credit", "items": items(("chawal", 1))})

    result = assistant.call("confirm_entry", {"draft_version": 1})

    assert not result["ok"] and "customer" in result["error"]


def test_bad_quantities_are_rejected(assistant):
    assert not assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", -1))})["ok"]
    assert not assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 5000))})["ok"]
    assert not assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", "lots"))})["ok"]


def test_update_without_draft_is_an_error(assistant):
    result = assistant.call("update_entry", {"add_items": items(("chawal", 1))})

    assert not result["ok"] and "no entry" in result["error"].lower()


def test_unknown_tool_and_bad_arguments(assistant):
    assert not assistant.call("delete_everything", {})["ok"]
    assert not assistant.call("start_entry", {"kind": "sale", "bogus": 1})["ok"]


def test_cancel(assistant):
    assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 1))})

    assert assistant.call("cancel_entry", {})["cancelled"] is True
    assert assistant.snapshot() is None


def test_balance_stock_and_summary(assistant):
    assert assistant.call("customer_balance", {"customer": "Singh ji"})["balance_due"] == "2,650"
    assert assistant.call("stock_level", {"item": "aloo"})["item"] == "Potato"
    assistant.call("start_entry", {"kind": "sale", "items": items(("chawal", 1))})
    assistant.call("confirm_entry", {"draft_version": 1})

    summary = assistant.call("today_summary", {})

    assert summary["entries"] == 1
    assert summary["cash_sales"] == "60"
    [entry] = summary["entry_list"]
    assert entry["kind"] == "sale" and entry["items"] == "1 kg Rice" and entry["amount"] == "60"


def test_stock_overview_lists_everything_low_first(assistant, ledger):
    assistant.call("start_entry", {"kind": "sale", "items": [{"item": "moong", "quantity": 6}]})
    assistant.call("confirm_entry", {"draft_version": 1})  # moong 8 → 2 kg, below its 3 kg threshold

    result = assistant.call("stock_overview", {})

    assert result["ok"]
    assert len(result["items"]) == len(ledger.products())
    assert result["items"][0] == {"item": "Moong Dal", "stock": "2 kg", "price": "₹140 per kg", "low": True}
    assert result["low_stock"] == ["Moong Dal"]
    assert any(row["stock"] == "15 L" for row in result["items"])  # Mustard Oil shown in litres


def test_first_name_finds_unique_customer(assistant, ledger):
    ledger.add_customer("Ramu Chacha")

    assert assistant.call("customer_balance", {"customer": "Ramu"})["customer"] == "Ramu Chacha"


def test_ambiguous_first_name_is_not_guessed(assistant, ledger):
    ledger.add_customer("Ramu Chacha")
    ledger.add_customer("Ramu Bhaiya")

    assert not assistant.call("customer_balance", {"customer": "Ramu"})["ok"]


def test_dues_list_largest_first_with_last_payment(assistant):
    assistant.call("start_entry", {"kind": "payment", "customer": "Sharma", "amount": 500})
    assistant.call("confirm_entry", {"draft_version": 1})

    result = assistant.call("dues_list", {})

    names = [row["customer"] for row in result["customers"]]
    assert names == ["Singh", "Gupta", "Sharma", "Fatima"]
    assert result["total_due"] == "5,520"  # 2650 + 1800 + 650 + 420
    sharma = next(row for row in result["customers"] if row["customer"] == "Sharma")
    assert sharma["due"] == "650" and sharma["days_since_payment"] == 0
    assert result["customers"][0]["days_since_payment"] is None


def test_reminders_are_drafted_not_sent(ledger):
    from urllib.parse import unquote

    from app.assistant import ShopAssistant

    bot = ShopAssistant(ledger, clock=lambda: NOW, shop_name="Sharma Kirana", shop_upi_id="sharma@okaxis")
    result = bot.call("draft_reminders", {})

    assert result["sent"] is False
    assert [r["customer"] for r in result["reminders"]] == ["Singh", "Gupta", "Sharma", "Fatima"]
    gupta = result["reminders"][1]
    assert "₹1,800" in gupta["message"] and "Sharma Kirana" in gupta["message"] and "sharma@okaxis" in gupta["message"]
    assert gupta["whatsapp_url"].startswith("https://wa.me/?text=")
    assert unquote(gupta["whatsapp_url"].split("text=")[1]) == gupta["message"]


def test_reminders_for_named_customers_and_phone_numbers(ledger, assistant):
    with ledger._connect() as conn:
        conn.execute("UPDATE customers SET phone = '98765 43210' WHERE name = 'Fatima'")

    result = assistant.call("draft_reminders", {"customers": ["Fatima", "Iyer", "Nobody"]})

    # Iyer owes nothing, so no reminder; Nobody doesn't exist.
    assert [r["customer"] for r in result["reminders"]] == ["Fatima"]
    assert result["reminders"][0]["whatsapp_url"].startswith("https://wa.me/919876543210?text=")
    assert result["customers_not_found"] == ["Nobody"]


def test_customer_statement_lists_khata_and_drafts_whatsapp(assistant):
    assistant.call("start_entry", {"kind": "credit", "customer": "Sharma", "items": items(("chawal", 2))})
    assistant.call("confirm_entry", {"draft_version": 1})
    assistant.call("start_entry", {"kind": "payment", "customer": "Sharma", "amount": 500})
    assistant.call("confirm_entry", {"draft_version": 1})

    result = assistant.call("customer_statement", {"customer": "sharma ji"})

    assert result["ok"] and result["sent"] is False
    statement = result["reminders"][0]
    assert statement["whatsapp_url"].startswith("https://wa.me/")
    assert "udhaar 2 kg Rice ₹120" in statement["message"]
    assert "jama ₹500" in statement["message"]
    assert f"Kul baaki: ₹{result['balance_due']}" in statement["message"]


def test_customer_statement_unknown_customer_is_refused(assistant):
    result = assistant.call("customer_statement", {"customer": "Nobody"})

    assert not result["ok"]
