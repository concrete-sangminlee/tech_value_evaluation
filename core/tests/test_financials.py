from __future__ import annotations

import pytest
from tve_engine.models import CurrencyUnit

from tve_core.documents import ingest
from tve_core.financials import (
    extract_financials,
    match_account,
    merge_extracts,
    parse_number,
    suggest_operating_inputs,
)

from .builders import BALANCE_SHEET_ROWS, INCOME_STATEMENT_ROWS, make_pdf, make_xlsx


@pytest.mark.parametrize(
    ("token", "value"),
    [
        ("1,234", 1234),
        ("(1,234)", -1234),
        ("△1,234", -1234),
        ("-", 0),
        ("12.5", 12.5),
        ("1234567", 1234567),
        ("매출", None),
        ("2025년", None),
    ],
)
def test_parse_number(token: str, value: float | None) -> None:
    assert parse_number(token) == value


@pytest.mark.parametrize(
    ("label", "account"),
    [
        ("Ⅰ. 매출액", "revenue"),
        ("IV. 판매비와 관리비", "sga"),
        ("영업이익(손실)", "operating_income"),
        ("매출채권 (주석 4,5)", "receivables"),
        ("  감가상각비", "depreciation"),
        ("기타 수익", None),
    ],
)
def test_match_account(label: str, account: str | None) -> None:
    assert match_account(label) == account


def test_extract_from_xlsx_income_statement() -> None:
    doc = ingest(make_xlsx({"손익계산서": INCOME_STATEMENT_ROWS}), "fs.xlsx")
    fx = extract_financials(doc)
    assert fx.unit == CurrencyUnit.THOUSAND_WON
    assert fx.periods == ["2025", "2024"]
    assert fx.latest_period() == "2025"
    revenue = fx.get("revenue", "2025")
    assert revenue is not None and revenue.value == 1_500_000
    assert revenue.anchor.locator == "sheet:손익계산서!A4:D4"
    # 주석 번호(5)가 있는 행도 기간 열에 맞춰 읽는다
    sga = fx.get("sga", "2024")
    assert sga is not None and sga.value == 250_000
    # 괄호·△ 음수, 손실 라벨
    net = fx.get("net_income", "2025")
    assert net is not None and net.value == -20_000
    net_prev = fx.get("net_income", "2024")
    assert net_prev is not None and net_prev.value == -10_000
    assert any("기타 수익" in r for r in fx.unmatched_rows)


def test_extract_from_pdf_text_lines() -> None:
    pdf = make_pdf(
        [
            [
                "손익계산서",
                "(단위: 백만원)",
                "과목 2025년 2024년",
                "매출액 1,500 1,200",
                "매출원가 900 720",
                "판매비와 관리비 300 250",
                "영업손실 120 0",
            ]
        ]
    )
    fx = extract_financials(ingest(pdf, "fs.pdf"))
    assert fx.unit == CurrencyUnit.MILLION_WON
    assert fx.periods == ["2025", "2024"]
    assert fx.get("sga", "2025").value == 300  # type: ignore[union-attr]
    assert fx.get("operating_income", "2025").value == -120  # type: ignore[union-attr]
    assert fx.get("revenue", "2024").anchor.page == 1  # type: ignore[union-attr]


def test_missing_unit_warns() -> None:
    fx = extract_financials(
        ingest(make_xlsx({"IS": [["과목", "2025"], ["매출액", 100]]}), "a.xlsx")
    )
    assert fx.unit is None
    assert any("단위" in w for w in fx.warnings)


def test_suggest_operating_inputs_with_unit_conversion() -> None:
    income = extract_financials(ingest(make_xlsx({"IS": INCOME_STATEMENT_ROWS}), "is.xlsx"))
    balance = extract_financials(ingest(make_xlsx({"BS": BALANCE_SHEET_ROWS}), "bs.xlsx"))
    fx = merge_extracts([income, balance])
    s = suggest_operating_inputs(fx, target_unit=CurrencyUnit.MILLION_WON)
    assert s.period == "2025"
    assert s.base_year_revenue is not None
    assert s.base_year_revenue.value == pytest.approx(1_500)  # 1,500,000천원 = 1,500백만원
    assert s.ratios["cogs_ratio"].value == pytest.approx(0.6)
    assert s.ratios["sga_ratio"].value == pytest.approx(0.2)
    assert s.ratios["depreciation_ratio"].value == pytest.approx(0.03)
    assert s.ratios["nwc_ratio"].value == pytest.approx((210_000 + 150_000 - 90_000) / 1_500_000)
    nwc_inputs = {v.account for v in s.ratios["nwc_ratio"].inputs}
    assert nwc_inputs == {"receivables", "inventories", "payables", "revenue"}
    assert s.missing == []


def test_suggest_reports_missing_inputs() -> None:
    fx = extract_financials(ingest(make_xlsx({"IS": INCOME_STATEMENT_ROWS}), "is.xlsx"))
    s = suggest_operating_inputs(fx, target_unit=CurrencyUnit.MILLION_WON, period="2024")
    assert "nwc_ratio" not in s.ratios
    assert any("순운전자본" in m for m in s.missing)
    with pytest.raises(ValueError, match="매출액"):
        suggest_operating_inputs(fx, target_unit=CurrencyUnit.MILLION_WON, period="2019")
