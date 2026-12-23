"""재무제표 읽기와 인용 검증: 틀린 숫자보다 빠진 숫자가 낫다. 자료는 모두 가상이다."""

from __future__ import annotations

import datetime as dt
import io
from collections.abc import Sequence

import pytest
from tve_engine.models import CurrencyUnit

from tve_core.agents.context import AgentContext
from tve_core.agents.tools import Citation, collect_evidence
from tve_core.documents import Document, ingest
from tve_core.evidence import CitationStatus, verify_quote
from tve_core.financials import (
    FinancialExtract,
    OperatingSuggestions,
    extract_financials,
    merge_extracts,
    suggest_operating_inputs,
)

from .builders import make_docx, make_hwpx, make_pdf, make_xlsx

WON = ["(단위: 백만원)"]
Rows = Sequence[Sequence[object]]


def xlsx(**sheets: Rows) -> Document:
    return ingest(make_xlsx(dict(sheets)), "재무제표.xlsx")


def pdf(*lines: str) -> Document:
    return ingest(make_pdf([list(lines)]), "재무제표.pdf")


def read(document: Document) -> FinancialExtract:
    return extract_financials(document)


def amounts(fx: FinancialExtract, account: str) -> dict[str, float]:
    return {v.period: v.value for v in fx.values if v.account == account}


def suggest(fx: FinancialExtract) -> OperatingSuggestions:
    return suggest_operating_inputs(fx, target_unit=CurrencyUnit.MILLION_WON)


def revenue(fx: FinancialExtract) -> float:
    found = suggest(fx).base_year_revenue
    assert found is not None
    return found.value


# ----- 빈 칸과 열 위치 (ai-05, docs-04) ---------------------------------------------


def test_blank_current_year_cell_is_left_missing_in_spreadsheet() -> None:
    fx = read(
        xlsx(
            a=[
                WON,
                ["과목", "2025", "2024"],
                ["매출액", 1200, 1000],
                ["감가상각비", None, 40],
                ["매출채권", 200, 180],
                ["재고자산", None, 90],
                ["매입채무", 50, 40],
            ]
        )
    )
    assert amounts(fx, "depreciation") == {"2024": 40}
    assert amounts(fx, "inventories") == {"2024": 90}
    s = suggest(fx)
    assert "depreciation_ratio" not in s.ratios and "nwc_ratio" not in s.ratios
    assert any("inventories" in m for m in s.missing)


def test_blank_cell_between_years_keeps_its_own_year_in_word_table() -> None:
    table = [
        ["과목", "2023", "2024", "2025"],
        ["매출액", "900", "1,000", "1,200"],
        ["감가상각비", "", "40", ""],
    ]
    fx = read(ingest(make_docx("재무", ["(단위: 백만원)"], table), "재무제표.docx"))
    assert amounts(fx, "depreciation") == {"2024": 40}


def test_dash_is_still_zero() -> None:
    fx = read(xlsx(a=[WON, ["과목", "2025", "2024"], ["감가상각비", "-", 90]]))
    assert amounts(fx, "depreciation") == {"2025": 0, "2024": 90}


def test_note_number_is_not_an_amount() -> None:
    """ai 추가 5: 당기 칸이 비면 주석 번호 3이 당기 금액이 되었다."""
    fx = read(
        xlsx(
            a=[
                WON,
                ["과목", "주석", "2025", "2024"],
                ["매출액", 12, 1200, 1000],
                ["감가상각비", 3, None, 40],
            ]
        )
    )
    assert amounts(fx, "depreciation") == {"2024": 40}


def test_ruled_pdf_table_wins_over_its_text_line() -> None:
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

    make_pdf([["글꼴 등록"]])
    rows = [
        ["단위: 백만원", "2025", "2024"],
        ["매출액", "1,200", "1,000"],
        ["감가상각비", "", "90"],
        ["당기순이익", "(120)", "△ 80"],
    ]
    table = Table(rows)
    font = ("FONT", (0, 0), (-1, -1), "HYSMyeongJo-Medium", 9)
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black), font]))
    buf = io.BytesIO()
    SimpleDocTemplate(buf).build([table])
    fx = read(ingest(buf.getvalue(), "재무제표.pdf"))
    assert amounts(fx, "revenue") == {"2025": 1200, "2024": 1000}
    assert amounts(fx, "depreciation") == {"2024": 90}
    assert amounts(fx, "net_income") == {"2025": -120, "2024": -80}


def test_pdf_line_with_fewer_numbers_than_years_is_reported() -> None:
    fx = read(pdf("(단위: 백만원)", "과목 2025 2024", "매출액 1,200 1,000", "감가상각비 90"))
    assert amounts(fx, "depreciation") == {}
    assert any("감가상각비 90" in w and "직접 입력" in w for w in fx.warnings)


def test_pdf_note_number_is_not_taken_when_an_amount_is_missing() -> None:
    fx = read(
        pdf(
            "(단위: 백만원)",
            "과목 주석 2025 2024",
            "매출액 5 1,200 1,000",
            "매출원가 5, 6 700 600",
            "감가상각비 3 40",
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1200, "2024": 1000}
    assert amounts(fx, "cogs") == {"2025": 700, "2024": 600}
    assert amounts(fx, "depreciation") == {}
    assert any("감가상각비 3 40" in w for w in fx.warnings)


# ----- 기간마다 두 열 (docs 추가 1) ---------------------------------------------------


def test_detail_and_total_columns_under_one_year() -> None:
    fx = read(
        xlsx(
            a=[
                WON,
                ["과목", "2025", None, "2024", None],
                ["매출액", None, 2000, None, 1000],
                ["매출원가", 1200, 1200, 700, 700],
                ["판매비와관리비", 30, 300, 20, 200],
                ["재고자산", 30, None, 20, None],
            ]
        )
    )
    assert amounts(fx, "revenue") == {"2025": 2000, "2024": 1000}
    assert amounts(fx, "cogs") == {"2025": 1200, "2024": 700}
    assert amounts(fx, "sga") == {"2025": 300, "2024": 200}
    assert amounts(fx, "inventories") == {"2025": 30, "2024": 20}
    assert suggest(fx).ratios["cogs_ratio"].value == pytest.approx(0.6)


def test_total_smaller_than_detail_is_left_out() -> None:
    rows = [WON, ["과목", "2025", None, "2024", None], ["감가상각비", 50, 20, 1, 1]]
    fx = read(xlsx(a=rows))
    assert amounts(fx, "depreciation") == {"2024": 1}
    assert any("감가상각비" in w and "합계" in w for w in fx.warnings)


@pytest.mark.parametrize("share_first", [False, True])
def test_share_column_is_not_an_amount(share_first: bool) -> None:
    def pair(amount: int, share: int) -> list[object]:
        return [share, amount] if share_first else [amount, share]

    sub = ["구성비", "금액"] if share_first else ["금액", "구성비"]
    fx = read(
        xlsx(
            a=[
                WON,
                ["과목", "2025", None, "2024", None],
                [None, *sub, *sub],
                ["매출액", *pair(2000, 100), *pair(1000, 100)],
                ["매출원가", *pair(1200, 60), *pair(700, 70)],
            ]
        )
    )
    assert amounts(fx, "revenue") == {"2025": 2000, "2024": 1000}
    assert amounts(fx, "cogs") == {"2025": 1200, "2024": 700}


def test_header_placed_over_the_total_column_only_is_refused() -> None:
    fx = read(
        xlsx(a=[WON, ["과목", None, "2025", None, "2024"], ["매출원가", 1200, 1200, 700, 700]])
    )
    assert fx.values == []
    assert any("어긋나" in w for w in fx.warnings)


def test_merged_header_with_fewer_cells_than_rows() -> None:
    """한글 표는 병합된 제목이 한 칸으로 읽혀 금액 행의 칸이 더 많다."""
    table = [
        ["과목", "주석", "제10기", "제9기"],
        ["매출액", "5", "", "2,000", "", "1,000"],
        ["매출원가", "", "1,200", "1,200", "", "700"],
    ]
    fx = read(ingest(make_hwpx(["(단위: 백만원)"], table), "재무제표.hwpx"))
    assert amounts(fx, "revenue") == {"제10기": 2000, "제9기": 1000}
    assert amounts(fx, "cogs") == {"제10기": 1200, "제9기": 700}


# ----- 금액 단위 (ai-06, docs-05) ----------------------------------------------------

BALANCE_WON: Rows = [
    ["재무상태표"],
    ["(단위: 원)"],
    ["과목", "2025"],
    ["매출채권", 200_000_000],
    ["재고자산", 50_000_000],
    ["매입채무", 50_000_000],
]
INCOME_THOUSAND: Rows = [
    ["손익계산서"],
    ["(단위: 천원)"],
    ["과목", "2025"],
    ["매출액", 1_000_000],
]


@pytest.mark.parametrize("separate_files", [False, True])
def test_statements_in_different_units(separate_files: bool) -> None:
    if separate_files:
        fx = merge_extracts([read(xlsx(a=BALANCE_WON)), read(xlsx(b=INCOME_THOUSAND))])
    else:
        fx = read(xlsx(a=BALANCE_WON, b=INCOME_THOUSAND))
    s = suggest(fx)
    assert s.base_year_revenue is not None
    assert s.base_year_revenue.value == pytest.approx(1000)
    assert s.ratios["nwc_ratio"].value == pytest.approx(0.2)
    assert any("단위" in w and "환산" in w for w in fx.warnings)
    # 인용에 쓰는 원문 값은 바꾸지 않는다
    receivables = fx.get("receivables", "2025")
    assert receivables is not None and receivables.value == 200_000_000


@pytest.mark.parametrize("separate_files", [False, True])
def test_unknown_unit_is_not_mixed_with_known_ones(separate_files: bool) -> None:
    income: Rows = [["손익계산서"], ["과목", "2025"], ["매출액", 1000]]
    if separate_files:
        fx = merge_extracts([read(xlsx(a=BALANCE_WON)), read(xlsx(b=income))])
    else:
        cost: Rows = [["(단위: 천원)"], ["과목", "2025"], ["매출원가", 1]]
        fx = read(xlsx(a=BALANCE_WON, b=income, c=cost))
    s = suggest(fx)
    assert s.base_year_revenue is None
    assert s.ratios == {}
    assert any("순운전자본" in m and "단위" in m for m in s.missing)


def test_only_unit_in_the_file_is_applied_with_a_warning() -> None:
    fx = read(
        xlsx(
            a=[["(단위: 천원)"], ["과목", "2025"], ["재고자산", 5]],
            손익=[["과목", "2025"], ["매출액", 2_000_000]],
        )
    )
    assert revenue(fx) == pytest.approx(2000)
    assert any("'손익' 시트" in w and "천원" in w for w in fx.warnings)


def test_unit_of_one_item_does_not_change_the_table() -> None:
    fx = read(
        xlsx(
            a=[
                ["(단위: 천원)"],
                ["과목", "2025"],
                ["주당순이익 (단위: 원)", 500],
                ["매출액", 2_000_000],
            ]
        )
    )
    assert revenue(fx) == pytest.approx(2000)
    fx = read(pdf("(단위: 천원)", "과목 2025", "주당순이익 (단위: 원)", "매출액 2,000,000"))
    assert revenue(fx) == pytest.approx(2000)


def test_unsupported_unit_is_reported() -> None:
    fx = read(xlsx(a=[["(단위: 천달러)"], ["과목", "2025"], ["매출액", 5000]]))
    assert suggest(fx).base_year_revenue is None
    assert any("천달러" in w for w in fx.warnings)


# ----- 최근 결산 기간 (ai-18, docs-06) ------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        ["2024년도", "2025년도"],
        ["2024-12-31", "2025-12-31"],
        [dt.datetime(2024, 12, 31), dt.datetime(2025, 12, 31)],
        ["2024(A)", "2025(A)"],
        ["FY2024", "FY2025"],
        ["2024년 실적", "2025년 실적"],
        ["2024년 12월", "2025년 12월"],
        ["전기", "당기"],
        ["제 9 기", "제 10 기"],
        ["제9(전)기", "제10(당)기"],
        ["2024.1.1 ~ 2024.12.31", "2025.1.1 ~ 2025.12.31"],
        ["2024.06.30", "2025.06.30"],
    ],
)
def test_older_first_columns_use_the_latest_year(header: list[object]) -> None:
    fx = read(xlsx(a=[WON, ["과목", *header], ["매출액", 1000, 2000], ["매출원가", 800, 1000]]))
    assert revenue(fx) == 2000
    assert suggest(fx).ratios["cogs_ratio"].value == pytest.approx(0.5)


@pytest.mark.parametrize(
    "header",
    [
        ["2026.06.30", "2025.12.31"],
        ["2026.03.31", "2025.06.30"],
        ["2026년 반기", "2025년"],
        ["2026년 3분기 누적", "2025년"],
        ["제10기 반기", "제9기"],
        ["당반기", "전기"],
        ["2026(E)", "2025(A)"],
        ["2026년 1월 1일부터 2026년 6월 30일까지", "2025년"],
    ],
)
def test_interim_column_is_skipped_with_a_warning(header: list[str]) -> None:
    fx = read(xlsx(a=[WON, ["과목", *header], ["매출액", 700, 1200]]))
    assert revenue(fx) == 1200
    assert any("한 해 전체의 결산값이 아닌" in w for w in fx.warnings)


def test_half_year_dates_written_above_the_table() -> None:
    fx = read(
        pdf(
            "손익계산서",
            "제 10 기 2026년 1월 1일부터 2026년 6월 30일까지",
            "제 9 기 2025년 1월 1일부터 2025년 12월 31일까지",
            "(단위: 백만원)",
            "과목 제 10(당) 기 제 9(전) 기",
            "매출액 700 1,200",
        )
    )
    assert revenue(fx) == 1200


def test_common_pdf_header_in_split_text() -> None:
    lines = ("(단위: 백만원)", "과목 제 10(당) 기 제 9(전) 기", "매출액 2,000 1,000")
    fx = read(pdf(*lines))
    assert amounts(fx, "revenue") == {"제10기": 2000, "제9기": 1000}
    assert revenue(fx) == 2000
    fx = read(pdf("(단위: 백만원)", "과목 제 9(전) 기 제 10(당) 기", "매출액 1,000 2,000"))
    assert revenue(fx) == 2000
    chosen = suggest_operating_inputs(
        fx, target_unit=CurrencyUnit.MILLION_WON, period="제 9(전) 기"
    )
    assert chosen.period == "제9기"


def test_header_of_another_sheet_is_not_reused() -> None:
    first: Rows = [WON, ["과목", "2025", "2024"], ["재고자산", 10, 9]]
    fx = read(xlsx(a=first, b=[WON, ["과목", "2024년도", "2025년도"], ["매출액", 1000, 2000]]))
    assert amounts(fx, "revenue") == {"2024": 1000, "2025": 2000}
    fx = read(xlsx(a=first, b=[WON, ["과목", "'24", "'25"], ["매출액", 1000, 2000]]))
    assert "2025" not in amounts(fx, "revenue")


@pytest.mark.parametrize("header", [["과목", "'24", "'25"], ["과목", "2025.12.31", "2025.06.30"]])
def test_evaluator_is_asked_when_the_latest_year_is_unknown(header: list[str]) -> None:
    fx = read(xlsx(a=[WON, header, ["매출액", 1000, 2000]]))
    assert fx.latest_period() is None
    assert any("직접 지정" in w for w in fx.warnings)
    with pytest.raises(ValueError, match="직접 지정"):
        suggest(fx)


def test_closing_month_is_judged_over_all_files() -> None:
    """반기 비교 손익계산서만 보면 6월 결산 같지만, 재무상태표에 12월 말이 있다."""
    income = read(xlsx(a=[WON, ["과목", "2026.06.30", "2025.06.30"], ["매출액", 700, 600]]))
    balance = read(xlsx(a=[WON, ["과목", "2026.06.30", "2025.12.31"], ["재고자산", 5, 6]]))
    fx = merge_extracts([income, balance])
    assert fx.latest_period() is None
    assert amounts(fx, "revenue") == {"2026.06": 700, "2025.06": 600}


# ----- 숨은 시트 ---------------------------------------------------------------------


def test_hidden_sheet_does_not_replace_the_visible_statement() -> None:
    old: Rows = [WON, ["과목", "2025"], ["매출액", 1], ["감가상각비", 1]]
    new: Rows = [WON, ["과목", "2025"], ["매출액", 1200]]
    fx = read(ingest(make_xlsx({"옛 손익 (숨은 시트)": old, "손익": new}), "재무제표.xlsx"))
    assert amounts(fx, "revenue") == {"2025": 1200}
    assert amounts(fx, "depreciation") == {}
    assert any("숨은 시트" in w for w in fx.warnings)
    fx = read(ingest(make_xlsx({"손익 (숨은 시트)": new}), "재무제표.xlsx"))
    assert revenue(fx) == 1200
    assert any("옛 자료" in w for w in fx.warnings)


# ----- 띄어 쓴 음수 표시 (docs-18) -----------------------------------------------------


@pytest.mark.parametrize(
    ("line", "account", "expected"),
    [
        ("매출총이익 100 △ 50", "gross_profit", {"2025": 100, "2024": -50}),
        ("영업이익 ( 120) 80", "operating_income", {"2025": -120, "2024": 80}),
        ("영업이익 ( 120 ) 80", "operating_income", {"2025": -120, "2024": 80}),
        ("당기순이익 △ 150 △ 30", "net_income", {"2025": -150, "2024": -30}),
        ("당기순이익 - 30", "net_income", {"2025": 0, "2024": 30}),
    ],
)
def test_minus_sign_separated_by_a_space(
    line: str, account: str, expected: dict[str, float]
) -> None:
    fx = read(pdf("(단위: 백만원)", "과목 2025 2024", line))
    assert amounts(fx, account) == expected


# ----- 인용 검증 (ai-11, docs-11, docs 추가 3) ------------------------------------------

SENTENCE = (
    "2027년 매출액은 1,500백만원으로 전년 대비 크게 늘어날 것으로 예상하며 "
    "국내 공급 계약을 바탕으로 한다."
)
LOSS = "2025년 매출액은 1,200,000천원이며 영업이익은 △500백만원으로 전년 대비 감소하였다."


def text(*lines: str) -> Document:
    return ingest("\n".join(lines).encode(), "사업계획서.txt")


@pytest.mark.parametrize(
    "quote",
    [
        SENTENCE.replace("백만원", "억원"),
        "500백만원으로 전년 대비",
        "2025년 매출액은 1,200",
        "점유율은 12",
        "5년 매출액은 1,200,000천원",
        "500백만원으로 전년 대비 감소",
        LOSS.replace("△", ""),
        "수수료는 약 5백",
    ],
)
def test_altered_or_cut_number_is_refused(quote: str) -> None:
    check = verify_quote(quote, text(SENTENCE, LOSS, "점유율은 12.5%이다.", "수수료는 약 5백만원"))
    assert check.status == CitationStatus.NUMBER_MISMATCH
    assert not check.status.accepted


def test_number_boundary_allows_correct_quotes() -> None:
    table = [["매출액", "1,500", "1,200", "신규 거래처 확보로 전년 대비 크게 증가하였음"]]
    d = ingest(make_docx("가상", [], table), "사업계획서.docx")
    assert verify_quote("매출액 1,500", d).status == CitationStatus.EXACT
    assert verify_quote("매출액1,500", d).status == CitationStatus.NORMALIZED
    # 공백을 없애 이웃한 칸의 숫자가 붙어도 다른 숫자로 보지 않는다
    check = verify_quote("매출액 1,500 1,200 신규 거래처 확보로 전년 대비 크게 증가하였다", d)
    assert check.status == CitationStatus.FUZZY
    # 숫자가 잘린 곳이 먼저 나와도 온전한 곳이 있으면 받는다
    d = text("비용은 1,500 이고 매출", "수수료는 500 이고 매출", "▲ 2025년 매출은 100억원")
    assert verify_quote("500 이고 매출", d).status == CitationStatus.EXACT
    assert verify_quote("2025년 매출은 100억원", d).status == CitationStatus.EXACT
    spaced = SENTENCE.replace("1,500백만원", "1,500 백만 원")
    assert verify_quote(spaced, text(SENTENCE)).status == CitationStatus.NORMALIZED


def test_fuzzy_quote_shows_the_source_sentence() -> None:
    """'늘어날'을 '줄어들'로 바꾼 인용은 원문 문장으로 보인다."""
    d = text("1. 전망", SENTENCE, "2. 위험")
    ctx = AgentContext.create("p1", [d])
    changed = SENTENCE.replace("늘어날", "줄어들")
    accepted, rejected = collect_evidence(ctx, [Citation(document_id=d.id, quote=changed)], [])
    assert rejected == []
    assert accepted[0].quote == SENTENCE
    assert accepted[0].check is not None and accepted[0].check.matched_text == SENTENCE
    assert accepted[0].check.note is not None and "원문" in accepted[0].check.note
