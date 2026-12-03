import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.assistant import ShopAssistant
from partner import export, golden, synthetic
from partner.metrics import pseudonymous_shop_id

SQL = (Path(__file__).parents[1] / "partner/sql/views.sql").read_text()


@pytest.fixture(scope="module")
def rows():
    return [r.to_json() for r in synthetic.generate()]


def test_synthetic_rows_are_labelled(rows):
    assert all(r["synthetic"] for r in rows)
    assert {"shop_id", "area", "metric_date", "outstanding_credit"} <= set(rows[0])


def test_no_customer_level_fields_in_partner_data(rows):
    forbidden = {"customer", "customer_id", "name", "phone", "items"}
    assert not forbidden & set(rows[0])


def test_small_areas_are_hidden(rows):
    assert "Kaiserbagh" not in golden.eligible_areas(rows)
    assert "Kaiserbagh" not in golden.comparisons(rows)
    assert "Kaiserbagh" not in golden.latest_overdue_share(rows)
    assert "COUNT(DISTINCT shop_id) >= 5" in SQL


def test_planted_patterns_are_found(rows):
    comp = golden.comparisons(rows)
    share = golden.latest_overdue_share(rows)

    risky = [c.area for c in comp.values() if c.growth_pct > 5 and c.repay_last < c.repay_previous - 0.05]
    assert risky == ["Aminabad"]
    assert min(comp.values(), key=lambda c: c.growth_pct).area == "Chowk"
    assert max(share, key=share.get) == "Nishatganj"


def test_validation_sheet_has_privacy_questions(rows):
    qs = golden.questions(rows)

    assert len(qs) == 8
    assert "Kaiserbagh" in qs[6][0]
    assert "not available" in qs[7][1]


def test_shop_ids_are_keyed_and_stable():
    a = pseudonymous_shop_id("sharma-kirana", "salt-1")

    assert a == pseudonymous_shop_id("sharma-kirana", "salt-1")
    assert a != pseudonymous_shop_id("sharma-kirana", "salt-2")
    assert "sharma" not in a
    with pytest.raises(ValueError):
        pseudonymous_shop_id("sharma-kirana", "")


def test_export_from_a_real_ledger(ledger, tmp_path):
    day = datetime(2026, 12, 5, 11, 0)
    bot = ShopAssistant(ledger, clock=lambda: day)
    bot.call("start_entry", {"kind": "sale", "items": [{"item": "chawal", "quantity": 2}]})
    bot.call("confirm_entry", {"draft_version": 1})
    bot.call("start_entry", {"kind": "credit", "customer": "Verma", "items": [{"item": "dal", "quantity": 1}]})
    bot.call("confirm_entry", {"draft_version": 1})
    bot.call("start_entry", {"kind": "payment", "customer": "Sharma", "amount": 150})
    bot.call("confirm_entry", {"draft_version": 1})

    db = ledger._path
    metrics = export.shop_metrics(db, "abc", "Aliganj", "Lucknow", "v1", date(2026, 12, 5), date(2026, 12, 5))

    [today] = metrics
    assert today.cash_sales == Decimal("120")
    assert today.credit_given == Decimal("180")  # opening balances are not counted as new credit
    assert today.payments_received == Decimal("150")
    # Opening dues 1150+1800+420+2650 = 6020, + 180 credit − 150 paid
    assert today.outstanding_credit == Decimal("6050")
    assert today.customers_with_dues == 5
    assert today.entries == 3


def test_export_skips_shops_without_consent(ledger, tmp_path, monkeypatch, capsys):
    shops = tmp_path / "shops.json"
    shops.write_text(
        json.dumps(
            [
                {"key": "a", "db": str(ledger._path), "area": "Aliganj", "consent": False},
                {"key": "b", "db": str(ledger._path), "area": "Aliganj", "consent": True, "consent_version": "v1"},
            ]
        )
    )
    out = tmp_path / "metrics.ndjson"
    monkeypatch.setenv("PARTNER_SALT", "test-salt")
    monkeypatch.setattr(
        "sys.argv", ["export", "--shops", str(shops), "--start", "2026-12-01", "--end", "2026-12-02", "--out", str(out)]
    )

    export.main()

    lines = out.read_text().splitlines()
    assert len(lines) == 2
    assert {json.loads(line)["shop_id"] for line in lines} == {pseudonymous_shop_id("b", "test-salt")}
    assert "skipping a" in capsys.readouterr().out
