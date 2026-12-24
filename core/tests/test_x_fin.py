"""재무제표 읽기와 인용 검증: 틀린 숫자보다 빠진 숫자가 낫다. 자료는 모두 가상이다."""

from __future__ import annotations

import datetime as dt
import io
import json
from collections.abc import Sequence

import pytest
from tve_engine.models import CurrencyUnit

from tve_core.agents.context import AgentContext
from tve_core.agents.tools import Citation, ExtractFinancials, collect_evidence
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


# ----- 예전에 바르게 읽던 재무제표가 다시 읽히는지 (r-read-01~08) ---------------------------

THOUSAND = ["(단위: 천원)"]


def csv_file(*lines: str) -> Document:
    return ingest("\n".join(["(단위: 천원)", *lines]).encode(), "재무제표.csv")


@pytest.mark.parametrize(
    ("lines", "quote"),
    [
        (["2023년 매출 1,000", "2024년 매출 1,200"], "2024년 매출 1,200"),
        (["1. 매출액 1500000", "2. 매출원가 900000"], "2. 매출원가 900000"),
        (["401 매출액 1500", "402 매출원가 900"], "402 매출원가 900"),
        (["비고 -", "3개 기관이 참여한다"], "3개 기관이 참여한다"),
        (["▲ 3개국 수출 계약 체결"], "3개국 수출 계약 체결"),
        (["요약", "△ 12개 특허 출원 완료"], "12개 특허 출원 완료"),
        (["공고일은 2025. 3. 5. 이고 접수는 4월이다"], "공고일은 2025.3.5. 이고 접수는 4월이다"),
        (["공고일은 2025.12.31 이고 접수는 4월이다"], "공고일은 2025. 12. 31 이고 접수는 4월이다"),
    ],
)
def test_correct_quotes_are_accepted(lines: list[str], quote: str) -> None:
    assert verify_quote(quote, text(*lines)).status in (
        CitationStatus.EXACT,
        CitationStatus.NORMALIZED,
    )


@pytest.mark.parametrize(
    ("lines", "quote"),
    [
        (["매출은 1,", "500백만원이라고 적었다"], "500백만원이라고 적었다"),
        (["매출은 약 1,", "500백만원이라고 적었다"], "매출은 약 1,"),
        (["매출은 약 1,", "500백만원이라고 적었다"], "매출은 약 1"),
        (["매출 12,500백만원이다"], "500백만원이다"),
        (["증감 △ 50개 기업"], "50개 기업"),
        (["▲ 3억원 투자 손실"], "3억원 투자 손실"),
        (["공고일은 2025. 3. 5. 이고 접수는 4월이다"], "공고일은 2025. 3. 6. 이고 접수는 4월이다"),
    ],
)
def test_cut_numbers_and_signs_are_still_refused(lines: list[str], quote: str) -> None:
    assert not verify_quote(quote, text(*lines)).status.accepted


def test_every_row_returned_by_the_tool_can_be_cited() -> None:
    rows: Rows = [
        THOUSAND,
        ["과목", "2025", "2024"],
        ["1. 매출액", 1500, 1200],
        ["2. 매출원가", 9, 7],
    ]
    d = xlsx(a=rows)
    for v in read(d).values:
        assert verify_quote(v.row_text, d, v.anchor).status == CitationStatus.EXACT


@pytest.mark.parametrize("sub", [None, "금액 비율 금액 비율", "금액 구성비(%) 금액 구성비(%)"])
def test_percent_columns_in_pdf(sub: str | None) -> None:
    fx = read(
        pdf(
            "(단위: 천원)",
            "과목 2025년 2024년",
            *([sub] if sub else []),
            "매출액 1,500,000 100.0% 1,200,000 100.0%",
            "매출원가 900,000 60.0% 1,200,000 0",
            "감가상각비 45,000 3.0%",
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 1_200_000}
    assert amounts(fx, "depreciation") == {}
    assert any("감가상각비" in w for w in fx.warnings)


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("과목 2025년 2024년 증감률(%)", "매출액 1,500 1,200 25.0"),
        ("과목 2025년 2024년 증감률(%)", "매출액 1,500 1,200 25.0%"),
        ("과목 2025년 구성비(%) 2024년 구성비(%)", "매출액 1,500 100.0 1,200 100.0"),
        ("과목 2025년 2024년 증감액 증감율(%)", "매출액 1,500 1,200 300 25.0"),
        ("과목 2025년 2024년 증감액 %", "매출액 1,500 1,200 300 25.0"),
        ("재무현황 2025년 2024년", "매출액 1,500 1,200"),
        ("재무현황 2025 2024", "매출액 1,500 1,200"),
        ("과목 관련주석 2025년 2024년", "매출액 5 1,500 1,200"),
        ("과목 주석 2025년 2024년", "매출액 3.1 1,500 1,200"),
        ("과목 (연결) 2025년(연결) 2024년(연결)", "매출액 1,500 1,200"),
    ],
)
def test_pdf_headers_with_rates_and_leading_words(header: str, row: str) -> None:
    fx = read(pdf("(단위: 백만원)", header, row))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}


def test_growth_rate_does_not_fill_a_missing_amount() -> None:
    fx = read(
        pdf(
            "(단위: 천원)",
            "과목 2024년 2025년 증감률(%)",
            "매출액 1,200,000 1,500,000 25.0",
            "감가상각비 45,000 25.0",
        )
    )
    assert amounts(fx, "revenue") == {"2024": 1_200_000, "2025": 1_500_000}
    assert amounts(fx, "depreciation") == {}


# ----- 한 시트·쪽에 놓인 둘째 표 -----


@pytest.mark.parametrize("name", ["손익", "주요 손익", "매출 및 이익", "주식회사 가나다"])
@pytest.mark.parametrize("years", [["2024", "2025"], ["2023", "2024", "2025"]])
@pytest.mark.parametrize("suffix", ["", "년"])
def test_second_table_uses_its_own_years(name: str, years: list[str], suffix: str) -> None:
    sales = {"2023": 1000, "2024": 1200, "2025": 1500}
    header = [name, *(y + suffix for y in years)]
    row = ["매출액", *(f"{sales[y]:,}" for y in years)]
    first = [["과목", "2025", "2024"], ["매출채권", "210", "180"]]
    table = [r + [""] * (4 - len(r)) for r in [*first, header, row]]
    documents = [
        xlsx(a=[WON, *first, header, ["매출액", *(sales[y] for y in years)]]),
        ingest(make_docx("재무", WON, table), "재무제표.docx"),
        pdf(WON[0], *(" ".join(r) for r in [*first, header, row])),
        ingest(
            ("(단위: 백만원)\n" + "\n".join(";".join(r) for r in table)).encode(), "재무제표.csv"
        ),
    ]
    for d in documents:
        fx = read(d)
        assert amounts(fx, "revenue") == {y: sales[y] for y in years}
        assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}
        assert suffix or any("새 기간 제목" in w for w in fx.warnings)


def test_rows_of_plain_numbers_do_not_become_a_header() -> None:
    head: Rows = [WON, ["과목", 2025, 2024], ["매출채권", 210, 180]]
    tail: Rows = [["매출액", 1500, 1200]]
    for row in (["종업원", 2010, 1995], ["작성일", "2026.01.15"], ["준공연도", "2023년"]):
        fx = read(xlsx(a=[*head, row, *tail]))
        assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    fx = read(xlsx(a=[*head, ["종업원", 2010, 1995], *tail]))
    assert any("종업원" in w for w in fx.warnings)


@pytest.mark.parametrize(
    "rows",
    [
        [["손익", 2025, 2023], ["매출액", 1500, 1000]],
        [["손익", "2023년"], ["매출액", 1000]],
        [["손익", "2023년", "구성비"], [None, "금액", "비율"], ["매출액", 1000, 100]],
        [["손익", "2023년 비교분"], ["매출액", 1000]],
        [[None, "이하 손익", "2025년 기준"], ["매출액", 1000, 1500]],
        [["구분", "가 제품", "나 제품"], ["매출액", 7, 5]],
    ],
)
def test_uncertain_second_header_never_keeps_the_old_years(rows: Rows) -> None:
    fx = read(xlsx(a=[WON, ["과목", 2025, 2024], ["매출채권", 210, 180], *rows]))
    found = amounts(fx, "revenue")
    assert found.get("2025") in (None, 1500) and "2024" not in found
    assert found.get("2023") in (None, 1000)


def test_relative_header_below_a_year_header() -> None:
    rows: Rows = [
        WON,
        ["과목", 2025, 2024],
        ["매출액", 1500, 1200],
        ["항목", "당기 실적", "전기 실적"],
    ]
    fx = read(xlsx(a=[*rows, ["재고자산", 150, 140]]))
    assert amounts(fx, "inventories") == {"2025": 150, "2024": 140}


def test_page_number_that_looks_like_a_year() -> None:
    pages = [
        [WON[0], "과목 2025년 2024년", "매출액 1,500 1,200", "2026"],
        ["2027", "재고자산 150 140"],
    ]
    fx = read(ingest(make_pdf(pages), "재무제표.pdf"))
    assert amounts(fx, "inventories") == {"2025": 150, "2024": 140}


# ----- CSV -----


@pytest.mark.parametrize(
    "lines",
    [
        ["과목,2025년,2024년", "매출액,1500,1200", "감가상각비,45,", "매출채권,210,180"],
        [
            "과목,2025년,2024년,비고",
            "매출액,1500,1200,수출 포함",
            "감가상각비,45,,",
            "매출채권,210,180",
        ],
        [
            "과목,2025년,,2024년,",
            ",금액,구성비,금액,구성비",
            "매출액,1500,100%,1200,100%",
            "감가상각비,45,3%,,",
            "매출채권,210,14%,180,15%",
        ],
        [
            "과목,2025년,,2024년,",
            ",세부,합계,세부,합계",
            "매출액,700,1500,600,1200",
            "감가상각비,,45,,",
            "매출채권,,210,,180",
        ],
    ],
)
def test_csv_rows_are_one_table(lines: list[str]) -> None:
    fx = read(csv_file(*lines))
    assert fx.periods == ["2025", "2024"]
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "depreciation") == {"2025": 45}
    assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}


@pytest.mark.parametrize(
    "rows",
    [
        ["감가상각비,1,500,", "매출액,150,000,120,000"],
        ["매출액,150,500,120,900"],
    ],
)
def test_csv_amounts_split_at_commas_are_refused(rows: list[str]) -> None:
    fx = read(csv_file("과목,2025년,2024년", *rows))
    assert fx.values == []
    assert any("매출액" in w for w in fx.warnings)


# ----- 기간 제목 -----


@pytest.mark.parametrize(
    "form",
    [
        "제{t}기 {y}년 1월 1일부터 12월 31일까지",
        "{y}.1.1 ~ 12.31",
        "'{s}년",
        "{s}년",
        "FY{s}",
        "{y}년(연결)",
        "{y}년(별도)",
        "{y}년(감사)",
        "{y}년*",
        "{y}년 주1)",
        "{y}년 연간",
        "{y}1231",
        "Dec-{s}",
    ],
)
def test_written_years_are_read(form: str) -> None:
    old, new = (form.format(y=2000 + s, s=s, t=s - 15) for s in (24, 25))
    fx = read(xlsx(a=[WON, ["과목", old, new], ["매출액", 1200, 1500]]))
    assert amounts(fx, "revenue") == {"2024": 1200, "2025": 1500}
    assert revenue(fx) == 1500
    fx = read(pdf(WON[0], f"과목 {old} {new}", "매출액 1,200 1,500"))
    assert amounts(fx, "revenue") == {"2024": 1200, "2025": 1500}


def test_statements_on_two_sheets_with_short_years() -> None:
    balance: Rows = [WON, ["과목", "'25년말", "'24년말"], ["재고자산", 150, 140]]
    income: Rows = [WON, ["과목", "'25년", "'24년"], ["매출액", 1500, 1200]]
    fx = read(xlsx(재무상태표=balance, 손익계산서=income))
    assert fx.periods == ["2025", "2024"]


@pytest.mark.parametrize(
    "header", ["2025년 누계", "2025년 1~9월", "2025년 1월 1일부터 9월 30일까지"]
)
def test_part_of_a_year_is_not_a_full_year(header: str) -> None:
    fx = read(xlsx(a=[WON, ["과목", header, "2024년"], ["매출액", 1100, 1200]]))
    assert revenue(fx) == 1200
    assert "2025" not in fx.periods


def test_consolidated_and_separate_columns_are_kept_apart() -> None:
    header = ["과목", "2025년(연결)", "2025년(별도)"]
    fx = read(xlsx(a=[WON, header, ["매출액", 1500, 900]]))
    assert amounts(fx, "revenue") == {"2025 연결": 1500, "2025 별도": 900}
    with pytest.raises(ValueError, match="2025 연결, 2025 별도"):
        suggest(fx)
    two_rows = [["과목", "2025년", None], [None, "연결", "별도"], ["매출액", 900, 1500]]
    assert amounts(read(xlsx(a=[WON, *two_rows])), "revenue") == {
        "2025 연결": 900,
        "2025 별도": 1500,
    }
    parts = [
        read(xlsx(a=[WON, ["과목", f"2025년({b})"], ["매출액", n]]))
        for b, n in (("연결", 1500), ("별도", 900))
    ]
    assert [p.periods for p in parts] == [["2025"], ["2025"]]
    merged = merge_extracts(parts)
    assert amounts(merged, "revenue") == {"2025 연결": 1500, "2025 별도": 900}
    assert merged.latest_period() is None


def test_unknown_word_next_to_a_year_is_not_chosen() -> None:
    fx = read(xlsx(a=[WON, ["과목", "2025년 비교분", "2024년"], ["매출액", 1100, 1200]]))
    assert amounts(fx, "revenue") == {"2025 비교분": 1100, "2024": 1200}
    assert any("비교분" in w and "직접 지정" in w for w in fx.warnings)


@pytest.mark.parametrize(
    ("header", "opening"),
    [
        (["2025.12.31", "2024.12.31", "2024.01.01"], "2024 기초"),
        (["2025.03.31", "2024.03.31", "2023.04.01"], "2023 기초"),
    ],
)
def test_opening_balance_column(header: list[str], opening: str) -> None:
    balance: Rows = [WON, ["과목", *header], ["재고자산", 150, 140, 130]]
    income: Rows = [WON, ["과목", "2025", "2024"], ["매출액", 1500, 1200]]
    fx = merge_extracts([read(xlsx(a=income)), read(xlsx(a=balance))])
    assert fx.latest_period() == "2025"
    assert amounts(fx, "inventories") == {"2025": 150, "2024": 140, opening: 130}


def test_spreadsheet_dates_on_the_first_day_are_not_opening_balances() -> None:
    header = ["과목", dt.datetime(2025, 12, 1), dt.datetime(2024, 12, 1)]
    assert revenue(read(xlsx(a=[WON, header, ["매출액", 1500, 1200]]))) == 1500


# ----- 읽지 못한 파일 -----


def test_unreadable_file_is_named_and_does_not_hide_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = xlsx(a=[WON, ["과목", "2025"], ["매출액", 1500]])
    bad = ingest(make_xlsx({"a": [["과목", "2025"], ["매출액", 1]]}), "망가진 표.xlsx")

    def fake(document: Document) -> FinancialExtract:
        if document.id == bad.id:
            raise IndexError("list index out of range")
        return extract_financials(document)

    monkeypatch.setattr("tve_core.agents.tools.extract_financials", fake)
    ctx = AgentContext.create("p1", [bad, good])
    tool = ExtractFinancials()
    out = tool.run(tool.Args(document_ids=[bad.id, good.id]), ctx)
    result = json.loads(out.content)
    assert not out.is_error
    assert result["suggestions"][0]["value"] == 1500
    assert "망가진 표.xlsx" in result["warnings"][0]
    out = tool.run(tool.Args(document_ids=[bad.id]), ctx)
    assert out.is_error and "망가진 표.xlsx" in out.content


# ----- 글줄의 숫자를 열에 맞추기: 주석 번호, 증감 열, 비고 -----

BOTH = {"2025": 1_500_000, "2024": 1_200_000}


@pytest.mark.parametrize("closing", [False, True])
@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("과목 2024년 2025년 증감액 증감률 비고", "매출액 1,200,000 1,500,000 300,000 25.0%"),
        ("구분 2024년 2025년 증감액 증감률", "매출액 1,200,000 1,500,000 300,000 25.0%"),
        ("구분 2024년 2025년 증감액 증감률", "매출액 1,200,000 1,500,000 300,000 흑자전환"),
        ("과목 주석 2024년 2025년 증감액 증감률", "매출액 4 1,200,000 1,500,000 300,000 25.0"),
        ("구분 주석 2025년 2024년 증감률", "매출액 3.1 1,500,000 1,200,000 25.0%"),
        ("구분 주석 2025년 2024년 증감률", "매출액 12 1,500,000 1,200,000 25.0%"),
        ("구분 주석 2025년 2024년 증감", "매출액 4 1,500,000 1,200,000"),
        ("과목 주석 2025년 구성비 2024년 구성비", "매출액 4 1,500,000 100.0% 1,200,000 100.0%"),
        ("과목 주석 2025년 구성비 2024년 구성비", "매출액 3.1 1,500,000 100.0 1,200,000 100.0"),
        ("과목 2025년 구성비 2024년 구성비 증감률", "매출액 1,500,000 100.0 1,200,000 100.0"),
        ("과목 2025년 2024년 증감률 비고", "매출액 1,500,000 1,200,000 25.0"),
        ("과목 2025년 2024년 증감률", "매출액 1,500,000 1,200,000 25.0"),
    ],
)
def test_amounts_are_not_mixed_with_notes_and_changes(header: str, row: str, closing: bool) -> None:
    years = [w.rstrip("년") for w in header.split() if w.startswith("20")]
    dates = ["결산일 " + " ".join(f"{y}.12.31" for y in years)] if closing else []
    fx = read(pdf("(단위: 천원)", header, *dates, row))
    assert amounts(fx, "revenue") == BOTH
    assert fx.warnings == []


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("과목 2025년 2024년 증감액 증감률 비고", "매출액 1,200,000 1,500,000 (300,000) (20.0)"),
        ("구분 주석 2025년 2024년 증감액 증감률", "매출액 4 1,200,000 1,500,000 (300,000) (20.0)"),
    ],
)
def test_falling_sales_keep_their_years(header: str, row: str) -> None:
    fx = read(pdf("(단위: 천원)", header, row))
    assert amounts(fx, "revenue") == {"2025": 1_200_000, "2024": 1_500_000}


@pytest.mark.parametrize(
    "row",
    [
        "매출액 1,200,000 1,500,000 (300,000) (20.0)",
        "매출액 1,200,000 1,500,000 300,000 25.0%",
        "매출액 1,200 1,500 300 25",
    ],
)
def test_change_columns_missing_from_the_header_are_refused(row: str) -> None:
    fx = read(pdf("(단위: 천원)", "과목 2025년 2024년", row))
    assert fx.values == []
    assert any("매출액" in w and "직접 입력" in w for w in fx.warnings)


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("과목 2025년 2024년 증감액 증감률", "매출액 1,200,000 1,200,000 100.0%"),
        ("과목 2025년 2024년 증감액 증감률", "매출액 1,200,000 (1,200,000) -"),
        ("과목 2023년 2024년 2025년 증감액 증감률", "매출액 1,000 1,200 200 20.0%"),
        ("과목 2025년 구성비 2024년 구성비 증감률", "매출액 1,200,000 100.0 25.0"),
        ("과목 2025년 구성비 2024년 구성비 증감액", "매출액 1,200,000 100.0% (1,200,000) -"),
        ("과목 주석 2025년 2024년", "매출액 3.1 1200"),
        ("과목 주석 2025년", "매출액 3.1"),
    ],
)
def test_blank_year_is_not_filled_with_a_change_or_a_note(header: str, row: str) -> None:
    fx = read(pdf("(단위: 천원)", header, row))
    assert fx.values == []
    assert any("매출액" in w and "직접 입력" in w for w in fx.warnings)


def test_dash_at_the_end_of_a_short_row_is_reported() -> None:
    fx = read(pdf("(단위: 천원)", "과목 2025년 2024년 증감률", "매출액 1,500 -"))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 0}
    assert any("끝 '-'" in w for w in fx.warnings)


@pytest.mark.parametrize(
    ("header", "below", "row"),
    [
        (
            "과목 주석 2025년 2024년",
            "금액 구성비 금액 구성비",
            "4 1,500,000 100.0% 1,200,000 100.0%",
        ),
        ("과목 2025년 2024년 비고", "금액 구성비 금액 구성비", "1,500,000 100.0 1,200,000 100.0"),
        (
            "과목 2025년 2024년 증감",
            "과목 금액 구성비 금액 구성비 금액 비율",
            "1,500,000 100.0% 1,200,000 100.0% 300,000 25.0%",
        ),
        (
            "과목 2025년 2024년 증감률",
            "금액 구성비 금액 구성비",
            "1,500,000 100.0 1,200,000 100.0 25.0",
        ),
        ("과목 당기 전기 증감률", "2025년 2024년", "1,500,000 1,200,000 25.0"),
    ],
)
def test_two_line_headers_with_notes_and_remarks(header: str, below: str, row: str) -> None:
    fx = read(pdf("(단위: 천원)", header, below, "매출액 " + row))
    assert amounts(fx, "revenue") == BOTH


def test_one_year_with_shares_and_remarks() -> None:
    lines = ["과목 제10기(2025년) 비고", "금액 구성비", "매출액 42,870 6.3"]
    assert amounts(read(pdf(WON[0], *lines)), "revenue") == {"2025": 42870}


def test_more_amount_columns_than_years_are_not_guessed() -> None:
    lines = ["※ 2025년 12월 31일 현재 기준", "금액 구성비 금액 구성비 금액 구성비"]
    row = "매출액 900 1.0% 1,200 2.0% 1,500 3.0%"
    assert "2025" not in amounts(read(pdf(WON[0], *lines, row)), "revenue")


# ----- 날짜나 금액을 적은 행은 새 기간 제목이 아니다 -----


@pytest.mark.parametrize(
    "event",
    [
        "차입금 만기|2027년|2026년",
        "정기주주총회일|2026.03.27|2025.03.28",
        "이익처분확정일|2026년 3월 27일|2025년 3월 28일",
        "특허 등록|2019.03.05|2021.04.01",
        "과제 수행|2023.04|2025.03",
        "결산일|2025.12.31|2024.12.31",
        "회계기간|2025.01.01~2025.12.31|2024.01.01~2024.12.31",
        "기타포괄손익|(2030)|(1998)",
        "종업원 수|2030|2021",
        "종업원 수|1998|1997",
        "종업원 1인당 매출|2010|1995",
    ],
)
def test_rows_of_dates_and_numbers_keep_the_years(event: str) -> None:
    rows = [
        ["구분", "2025년", "2024년"],
        ["매출액", "1,500", "1,200"],
        event.split("|"),
        ["매출채권", "210", "180"],
    ]
    table = "\n".join(";".join(r) for r in rows)
    documents = [
        pdf(WON[0], *(" ".join(r) for r in rows)),
        xlsx(a=[WON, *rows]),
        ingest(make_docx("재무", WON, rows), "재무제표.docx"),
        ingest(f"{WON[0]}\n{table}".encode(), "재무제표.csv"),
    ]
    for d in documents:
        fx = read(d)
        assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
        assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}


def test_relative_title_alone_starts_a_new_table() -> None:
    lines = [
        *("과목 당기 전기 전전기 증감률", "재고자산 150 140 130 7.1"),
        *("주요 계정 전기 당기 증감률", "매출액 1,200 1,500 25.0"),
    ]
    assert amounts(read(pdf(WON[0], *lines)), "revenue") == {"당기": 1500, "전기": 1200}


def test_years_later_than_the_first_table_are_reported() -> None:
    lines = [
        "과목 2025년 2024년",
        "재고자산 150 140",
        "손익 변동 2026년 2027년",
        "매출액 1,800 2,000",
    ]
    fx = read(pdf(WON[0], *lines))
    assert amounts(fx, "revenue") == {"2026": 1800, "2027": 2000}
    assert any("손익 변동" in w for w in fx.warnings)


def test_far_apart_years_never_name_the_amounts_below() -> None:
    lines = [
        "과목 2025년 2024년",
        "재고자산 150 140",
        "시장 규모 2024년 2028년",
        "매출액 1,800 2,000",
    ]
    fx = read(pdf(WON[0], *lines))
    assert all(p.startswith("열") for p in amounts(fx, "revenue"))
    assert any("시장 규모" in w for w in fx.warnings)


@pytest.mark.parametrize("name", ["손익", "주요 손익", "(손익)", "재무 항목"])
@pytest.mark.parametrize("first", ["과목", "재무 항목"])
def test_second_table_of_one_year(name: str, first: str) -> None:
    import docx

    d = docx.Document()
    d.add_paragraph(WON[0])
    tables = [
        [[first, "2025.12.31"], ["매출채권", "210"], ["재고자산", "150"], ["매입채무", "90"]],
        [[name, "2025.12.31"], ["매출액", "1,500"], ["매출원가", "900"]],
    ]
    for rows in tables:
        table = d.add_table(rows=len(rows), cols=2)
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                table.cell(r, c).text = value
        d.add_paragraph("나. 손익 현황")
        d.add_paragraph(WON[0])
    buf = io.BytesIO()
    d.save(buf)
    fx = read(ingest(buf.getvalue(), "재무제표.docx"))
    assert fx.periods == ["2025"]
    assert suggest(fx).ratios["nwc_ratio"].value == pytest.approx(0.18)


def test_company_profile_table_does_not_name_a_year() -> None:
    profile = [["준공", "2019년"], ["매출액", "1,500"]]
    fx = read(ingest(make_docx("현황", WON, profile), "회사 소개.docx"))
    assert "2019" not in fx.periods


def test_years_in_brackets_after_a_title_word() -> None:
    fx = read(xlsx(a=[WON, ["과목", "(2025)", "(2024)"], ["매출액", 1500, 1200]]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}


# ----- 증감 열과 그 이름 --------------------------------------------------------------


def files(*rows: str) -> dict[str, Document]:
    """'과목|2025년|2024년'처럼 적은 표를 파일 종류마다 만든다. 단위는 백만원."""
    table = [r.split("|") for r in rows]
    csv = "\n".join([*WON, *(",".join(f'"{c}"' for c in r) for r in table)])
    return {
        "xlsx": xlsx(a=[WON, *table]),
        "csv": ingest(csv.encode(), "재무제표.csv"),
        "docx": ingest(make_docx("재무", WON, table), "재무제표.docx"),
        "pdf": pdf(*WON, *(" ".join(c for c in r if c) for r in table)),
    }


KINDS = pytest.mark.parametrize("kind", ["xlsx", "csv", "docx", "pdf"])


@pytest.mark.parametrize(
    "name",
    ["전년대비 증감률", "증감률(전년대비)", "전년대비 성장률", "전년 대비 증감율(%)", "증감비율"],
)
def test_note_column_does_not_take_a_small_decimal_amount(name: str) -> None:
    fx = read(pdf("(단위: 억원)", f"과목 주석 2025년 2024년 {name}", "매출액 88.2 60.5 45.8"))
    assert amounts(fx, "revenue") == {"2025": 88.2, "2024": 60.5}


def test_growth_rate_is_never_an_amount() -> None:
    header = "과목 주석 2025년 2024년 전년대비 증감률"
    fx = read(pdf("(단위: 백만원)", header, "영업이익 59 △ 5 1280.0"))
    assert 1280 not in amounts(fx, "operating_income").values()
    assert fx.warnings


@pytest.mark.parametrize(
    "name",
    [
        "전년대비 증감률",
        "전년 대비 증감률(%)",
        "전년대비 성장률",
        "전년 대비 증가율",
        "YoY",
        "YoY(%)",
        "전년비",
        "전년동기대비",
        "변동률",
        "증 감 률",
        "증감(률)",
        "증감률 (B/A)",
        "대비(%)",
    ],
)
@pytest.mark.parametrize("sign", ["", "%"])
def test_growth_column_names(name: str, sign: str) -> None:
    lines = [f"과목 2025년 2024년 {name}", f"매출액 1,500,000 1,200,000 25.0{sign}"]
    fx = read(pdf(*WON, *lines, f"매출원가 900,000 720,000 25.0{sign}"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 720_000}
    assert fx.warnings == []


@pytest.mark.parametrize(
    "name", ["전년대비 증감액 증감률", "증감금액 증감비율", "전년대비 증감률", "증감 %"]
)
def test_change_amount_and_rate_columns(name: str) -> None:
    row = "매출액 1,500,000 1,200,000 300,000 25.0"
    fx = read(pdf(*WON, f"과목 2025년 2024년 {name}", row))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}


@pytest.mark.parametrize("name", ["대비(%)", "대비", "대비 증감률"])
def test_last_term_before_a_versus_column_is_a_period(name: str) -> None:
    """'당기 전기 대비(%)'를 '당기'와 '전기 대비'로 읽으면 전기 값이 당기 값이 된다."""
    header = f"구분 주석 당기 전기 {name}"
    fx = read(pdf(*WON, header, "매출액 29 287 (89.9)", "매출원가 12 32 113 (71.7)"))
    assert amounts(fx, "revenue") == {"당기": 29, "전기": 287}
    assert amounts(fx, "cogs") == {"당기": 32, "전기": 113}


def test_three_years_with_change_amount_and_rate_under_one_name() -> None:
    header = "과목 2025년 2024년 2023년 전년대비 증감률"
    fx = read(pdf(*WON, header, "매출액 1,500,000 1,200,000 1,000,000 300,000 25.0"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000, "2023": 1_000_000}


def test_growth_that_fits_only_the_swapped_years_is_refused() -> None:
    fx = read(pdf(*WON, "과목 2024년 2025년 증감률", "매출액 1,500,000 1,200,000 25.0%"))
    assert amounts(fx, "revenue") == {}
    assert any("서로 바꾸어야" in w for w in fx.warnings)


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("과목 2025년 2024년 증감액 증감률", "매출액 7,559,909 △ 3,462,025 △ 45.8%"),
        ("과목 주석 2025년 2024년 증감률", "매출액 15 170 △ 65 △ 27.7%"),
        ("과목 주석 2025년 2024년 2023년 증감액 증감률", "매출액 17 30,765 44,466 △ 13,701 △ 30.8"),
        ("과목 2025년 2024년 2023년 전년대비 증감률", "매출액 3,214,907 6,390,266 519,934 19.3%"),
        ("과목 2025년 2024년 2023년 전년대비 증감률", "매출액 2,569,648 2,483,176 86,472 3.5%"),
    ],
)
def test_change_does_not_fill_a_blank_year(header: str, row: str) -> None:
    fx = read(pdf(*WON, header, row))
    assert amounts(fx, "revenue") == {}
    assert any("매출액" in w and "직접 입력" in w for w in fx.warnings)


def test_unknown_last_column_is_read_only_when_the_growth_fits() -> None:
    header = "과목 2025년 2024년 업종평균"
    fx = read(pdf(*WON, header, "매출액 1,500,000 1,200,000 1,100,000"))
    assert amounts(fx, "revenue") == {}
    assert any("뜻을 모르는 열" in w for w in fx.warnings)
    fx = read(pdf(*WON, header, "매출액 1,500,000 1,200,000 25.0"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("구분 2025년 2024년 2023년 평균", "1,500,000 1,200,000 1,000,000 1,233,333"),
        ("구분 2023년 2024년 2025년 연평균", "1,000,000 1,200,000 1,500,000 1,233,333"),
        ("구분 2025년 2024년 2023년 합계", "1,500,000 1,200,000 1,000,000 3,700,000"),
    ],
)
def test_average_and_sum_columns(header: str, row: str) -> None:
    fx = read(pdf(*WON, header, f"매출액 {row}"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000, "2023": 1_000_000}
    assert fx.warnings == []


def test_note_column_at_the_right_end() -> None:
    header = "과목 2025년 2024년 주석"
    fx = read(pdf("(단위: 억원)", header, "매출액 45.3 40.2 12", "매출원가 25.3 20.2 13"))
    assert amounts(fx, "revenue") == {"2025": 45.3, "2024": 40.2}
    fx = read(pdf(*WON, header, "매출액 1,500,000 1,200,000 12", "매출원가 900,000 720,000 5,17"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 720_000}
    assert amounts(read(pdf(*WON, "과목 2025년 주석", "매출액 45.3 12")), "revenue") == {
        "2025": 45.3
    }


# ----- 표 중간이나 제목 아래의 줄 --------------------------------------------------------


@KINDS
@pytest.mark.parametrize(
    "event",
    [
        "신제품 출시|2024년|2023년",
        "공장 준공|2024년|2025년",
        "특허 출원|2024년|2025년",
        "ISO 인증|2023년|2024년",
        "본사 사옥|2024년|2025년",
    ],
)
def test_event_row_does_not_replace_the_years(kind: str, event: str) -> None:
    rows = ["매출액|1,500,000|1,200,000", "매출원가|900,000|720,000"]
    fx = read(files("과목|2025년|2024년", event, *rows)[kind])
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert any(event.partition("|")[0] in w for w in fx.warnings)


@KINDS
def test_event_row_between_accounts(kind: str) -> None:
    rows = ["매출액|1,500,000|1,200,000", "신제품 출시|2024년|2025년", "매출채권|210,000|180,000"]
    fx = read(files("과목|2025년|2024년", *rows)[kind])
    assert amounts(fx, "receivables") == {"2025": 210_000, "2024": 180_000}
    assert any("신제품 출시" in w for w in fx.warnings)


@KINDS
def test_second_unknown_row_does_not_become_the_header(kind: str) -> None:
    """모르는 줄 때문에 앞 제목을 버린 뒤, 또 나온 모르는 줄을 제목으로 쓰지 않는다."""
    rows = ["매출액|1,500,000|1,200,000", "해외 법인|2023년|2024년", "매출원가|900,000|720,000"]
    more = ["전환사채|2024년|2025년", "매출채권|210,000|180,000"]
    fx = read(files("과목|2025년|2024년", *rows, *more)[kind])
    assert all(p.startswith("열") for p in amounts(fx, "cogs"))
    assert all(p.startswith("열") for p in amounts(fx, "receivables"))
    assert any("해외 법인" in w and "직접 입력" in w for w in fx.warnings)


@KINDS
def test_new_years_in_a_named_table_are_reported(kind: str) -> None:
    first = ["과목|2025년|2024년", "매출채권|210,000|180,000"]
    fx = read(files(*first, "주요 손익|2024년|2025년", "매출액|1,200,000|1,500,000")[kind])
    assert amounts(fx, "revenue") == {"2024": 1_200_000, "2025": 1_500_000}
    assert any("새 기간 제목으로" in w and "주요 손익" in w for w in fx.warnings)


@KINDS
@pytest.mark.parametrize(
    "below",
    [
        "회계기간|12개월|12개월",
        "|(12개월)|(12개월)",
        "결산월|12월|12월",
        "결산월|12월말|12월말",
    ],
)
def test_months_below_the_years_do_not_erase_them(kind: str, below: str) -> None:
    fx = read(files("과목|2025년|2024년", below, "매출액|1,500,000|1,200,000")[kind])
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert revenue(fx) == 1_500_000


@KINDS
def test_nine_months_below_the_years_is_not_a_full_year(kind: str) -> None:
    fx = read(files("과목|2025년|2024년", "|9개월|12개월", "매출액|1,500,000|1,200,000")[kind])
    assert "2025" not in amounts(fx, "revenue")
    assert fx.warnings


@pytest.mark.parametrize("order", ["제15기|제14기", "제14기|제15기"])
def test_term_row_in_the_middle_keeps_the_years(order: str) -> None:
    rows = ["매출액|1,500,000|1,200,000", f"결산기|{order}", "매출원가|900,000|720,000"]
    fx = read(files("과목|2025년|2024년", *rows)["docx"])
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 720_000}
    assert any("결산기" in w for w in fx.warnings) == (order == "제14기|제15기")


# ----- 연도 표기 -----------------------------------------------------------------------


@KINDS
@pytest.mark.parametrize(
    "years",
    [
        "2025년(12개월)|2024년(12개월)",
        "2025년 ①|2024년 ②",
        "2025Y|2024Y",
        "CY2025|CY2024",
        "25.12.31|24.12.31",
        "'25.12|'24.12",
        "2025.1~12|2024.1~12",
    ],
)
def test_more_ways_to_write_a_full_year(kind: str, years: str) -> None:
    fx = read(files(f"과목|{years}", "매출액|1,500,000|1,200,000")[kind])
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert suggest(fx).period == "2025"


# ----- 다르게 볼 여지가 남은 값 ------------------------------------------------------------


def test_doubtful_first_number_is_reported() -> None:
    fx = read(pdf("(단위: 억원)", "과목 주석 2025년 2024년", "매출액 45.3 40.2"))
    assert amounts(fx, "revenue") == {"2025": 45.3, "2024": 40.2}
    fx = read(pdf("(단위: 억원)", "과목 주석 2025년 2024년", "매출액 12.3 40.2"))
    assert amounts(fx, "revenue") == {} or any("주석 번호" in w for w in fx.warnings)


def test_written_growth_that_differs_is_reported() -> None:
    fx = read(pdf(*WON, "과목 2025년 2024년 증감률", "매출액 1,500,000 1,200,000 31.0%"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert any("계산한 값과 다릅니다" in w for w in fx.warnings)


def test_right_number_is_doubted_when_it_is_not_always_the_total() -> None:
    rows = [["매출액", 10, 90, 20, 80], ["매출원가", 60, 30, 50, 20]]
    fx = read(xlsx(a=[WON, ["과목", "2025", None, "2024", None], *rows]))
    assert amounts(fx, "revenue") == {"2025": 90, "2024": 80}
    assert any("매출액" in w and "오른쪽을 합계로" in w for w in fx.warnings)


# ----- 제목에 숨은 열과 단위 (문서 글줄) --------------------------------------------------

TWO = ["과목 2025년 2024년", "매출액 1,500,000 1,200,000", "매출원가 900,000 720,000"]
K = "(단위: 천원)"


def told(fx: FinancialExtract, *words: str) -> bool:
    """낱말이 모두 든 경고가 하나라도 있는가."""
    return any(all(w in warning for w in words) for warning in fx.warnings)


def word(*parts: str | list[list[str]]) -> Document:
    """글과 표를 적은 순서대로 담은 Word 문서."""
    from docx import Document as Word

    document = Word()
    for part in parts:
        if isinstance(part, str):
            document.add_paragraph(part)
            continue
        table = document.add_table(len(part), len(part[0]))
        for n, row in enumerate(part):
            for m, cell in enumerate(row):
                table.cell(n, m).text = cell
    buf = io.BytesIO()
    document.save(buf)
    return ingest(buf.getvalue(), "재무.docx")


@pytest.mark.parametrize(
    "note", ["주 석", "Notes", "주석사항", "주석 No", "참고주석", "참조", "주 기", "주기번호"]
)
def test_note_column_is_seen_however_it_is_written(note: str) -> None:
    rows = ["매출액 5 1,500,000 1,200,000", "이자비용 17 3,200"]
    fx = read(pdf(K, f"과목 {note} 2025년 2024년", *rows))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert amounts(fx, "interest_expense") == {}
    assert told(fx, "이자비용 17 3,200", "직접 입력")


def test_undeclared_note_number_with_a_blank_year_is_reported() -> None:
    rows = ["매출액 4 1,500,000 1,200,000", "이자비용 17 3,200"]
    fx = read(pdf(K, "과목 2025년 2024년", *rows))
    assert told(fx, "이자비용 17 3,200", "주석 번호")


@pytest.mark.parametrize("note", ["4~5", "4-5", "주4", "5,6"])
def test_note_references_do_not_lose_the_row(note: str) -> None:
    fx = read(pdf(K, "과목 주석 2025년 2024년", f"매출액 {note} 1,500,000 1,200,000"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}


@pytest.mark.parametrize(
    ("unit", "won"),
    [
        ("(단 위 : 백만원)", 10**6),
        ("(백만원)", 10**6),
        ("(단위: 백만)", 10**6),
        ("[억원]", 10**8),
        ("(억원, %)", 10**8),
        ("(單位: 백만원)", 10**6),
        ("(백만 원)", 10**6),
        ("(단위 - 백만원)", 10**6),
        ("(기준: 백만원)", 10**6),
    ],
)
def test_other_ways_to_write_a_unit_replace_the_earlier_one(unit: str, won: int) -> None:
    lines = [K, "과목 2025년 2024년", "매출채권 210,000 180,000", "손익계산서", unit]
    fx = read(pdf(*lines, "과목 2025년 2024년", "매출액 1,500 1,200"))
    units = {v.unit.won_multiplier for v in fx.values if v.account == "revenue" and v.unit}
    assert units == {won}


def test_unit_of_an_unrelated_table_is_not_carried_in_silence() -> None:
    employees = [["구분", "2025년"], ["급여", "3,000"]]
    sales = [["과목", "2025년", "2024년"], ["매출액", "1,500", "1,200"]]
    fx = read(word("급여 현황 (단위: 천원)", employees, "요약 손익 (백만원)", sales))
    assert {v.unit for v in fx.values if v.account == "revenue"} == {CurrencyUnit.MILLION_WON}
    fx = read(word("급여 현황 (단위: 천원)", employees, "요약 손익", sales))
    assert told(fx, "단위 표시가 없어", "천원")


def test_unit_written_in_the_row_name() -> None:
    fx = read(xlsx(a=[["과목", "2025년", "2024년"], ["매출액(백만원)", 1500, 1200]]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert {v.unit for v in fx.values} == {CurrencyUnit.MILLION_WON}


def test_unit_column() -> None:
    rows = [["과목", "단위", "2025년", "2024년"], ["매출액", "백만원", 1500, 1200]]
    fx = read(xlsx(a=rows))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert {v.unit for v in fx.values} == {CurrencyUnit.MILLION_WON}


@pytest.mark.parametrize(
    "title",
    ["국내 수출", "제조원가 판매비와관리비", "계획 실적", "당사 경쟁사", "1차년도 2차년도"],
)
def test_heading_without_years_ends_the_earlier_years(title: str) -> None:
    fx = read(pdf(K, "과목 2025년 2024년", "매출채권 210,000 180,000", title, "매출액 700 800"))
    assert not {"2025", "2024"} & set(amounts(fx, "revenue"))
    assert told(fx, title, "직접 입력")


def test_table_name_without_years_keeps_the_years_with_a_warning() -> None:
    lines = [K, *TWO, "비용 내역", "감가상각비 10,000 9,000"]
    fx = read(pdf(*lines))
    assert amounts(fx, "depreciation") == {"2025": 10_000, "2024": 9_000}
    assert told(fx, "비용 내역", "이어 썼습니다")


@pytest.mark.parametrize("mark", ["(단위: %)", "전년대비 증가율(%)"])
def test_percent_table_is_not_money(mark: str) -> None:
    lines = [K, *TWO, "이자비용 3,000", mark, "구분 2025년 2024년", "이자비용 0.2 0.1"]
    fx = read(pdf(*lines))
    assert amounts(fx, "interest_expense") == {}
    assert told(fx, "이자비용 3,000", "직접 입력")  # 읽지 못한 원래 행의 경고도 남는다
    assert not told(fx, "읽지 못합니다")


def test_one_year_statement_with_amount_and_share_columns() -> None:
    balance = ["재무상태표", K, "과목 2025년 2024년", "매출채권 210,000 180,000"]
    lines = ["손익계산서", K, "2025년 1월 1일부터 2025년 12월 31일까지"]
    rows = ["과목 금액 구성비(%)", "매출액 1,500,000 100.0", "매출원가 900,000 60.0"]
    fx = read(pdf(*balance, *lines, *rows))
    assert amounts(fx, "revenue") == {"2025": 1_500_000}
    fx = read(pdf(*balance, "손익계산서", K, *rows))
    assert "2024" not in amounts(fx, "revenue")
    assert fx.warnings


def test_two_accounts_on_one_text_line() -> None:
    lines = ["재무상태표", K, "과목 2025년 2024년", "매출채권 210,000 매입채무 90,000"]
    fx = read(pdf(*lines))
    assert amounts(fx, "receivables") == {} and amounts(fx, "payables") == {}
    assert told(fx, "매출채권 210,000", "이름이 여럿") and told(
        fx, "매입채무 90,000", "이름이 여럿"
    )


def test_growth_heading_with_a_space_is_two_columns() -> None:
    lines = [K, "과목 2025년 2024년 증감 비율", "매출액 1,500,000 1,200,000 300,000 25.0"]
    fx = read(pdf(*lines, "재고자산 150 150 -"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert told(fx, "재고자산 150 150 -")


@pytest.mark.parametrize(
    ("years", "row"),
    [
        ("2025년 2024년 증감률", "150,000 △100"),
        ("2025년 2024년 증감률", "150,000 (100)"),
        ("2025년 2024년 2023년 증감률", "150,000 120,000 25"),
        ("2023년 2024년 2025년 연평균증가율", "100 150 22"),
        ("2025년 2024년 2023년 YoY", "391.2 231.5 68.98"),
    ],
)
def test_whole_number_growth_does_not_become_an_amount(years: str, row: str) -> None:
    fx = read(pdf(K, f"과목 {years}", f"재고자산 {row}"))
    assert amounts(fx, "inventories") == {}
    assert told(fx, "재고자산", "직접 입력")


def test_dash_before_the_note_column_is_reported() -> None:
    lines = [K, "과목 2025년 2024년 증감률 주석", "매출액 1,500,000 1,200,000 25.0 5"]
    fx = read(pdf(*lines, "재고자산 150,000 -"))
    assert told(fx, "재고자산 150,000 -")


def test_loss_label_with_mixed_signs_is_left_out() -> None:
    fx = read(pdf(K, "과목 2025년 2024년", "영업손실 (59,000) 12,000"))
    assert amounts(fx, "operating_income") == {}
    assert told(fx, "영업손실", "어느 해가 손실인지")


@pytest.mark.parametrize("mark", ["1) ", "(1) ", "① "])
def test_numbered_names_are_read_in_text(mark: str) -> None:
    fx = read(pdf(K, "과목 2025년 2024년", f"{mark}매출액 1,500,000 1,200,000"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}


# ----- 회사의 결산값이 아닌 표와 열 ---------------------------------------------------------


@pytest.mark.parametrize("title", ["추정 손익계산서", "5개년 추정 손익", "향후 매출 계획"])
@pytest.mark.parametrize("years", [("2025년", "2024년"), ("2027년", "2026년")])
def test_forecast_statement_is_not_the_base_year(title: str, years: tuple[str, str]) -> None:
    table = [["과목", *years], ["매출액", "1,500", "1,200"]]
    fx = read(ingest(make_docx("재무", [title, "(단위: 백만원)"], table), "사업계획.docx"))
    assert all("추정" in p for p in amounts(fx, "revenue"))
    with pytest.raises(ValueError, match="기간"):
        suggest(fx)


def test_forecast_sheet_does_not_replace_the_actual_year() -> None:
    actual = [WON, ["과목", "2025년", "2024년"], ["매출액", 1500, 1200]]
    plan = [WON, ["과목", "2025년", "2026년"], ["매출액", 1700, 1900]]
    fx = read(xlsx(추정손익=plan, 손익계산서=actual))
    assert suggest(fx).period == "2025" and revenue(fx) == 1500


@KINDS
def test_forecast_heading_covers_every_column_below(kind: str) -> None:
    rows = ["|실적||추정||", "과목|2024년|2025년|2026년|2027년|2028년", "매출액|1|2|3|4|5"]
    fx = read(files(*rows)[kind])
    if kind == "pdf":  # 글줄에서는 묶인 제목이 어느 열까지인지 알 수 없다
        assert not {"2026", "2027", "2028"} & set(amounts(fx, "revenue"))
        assert told(fx, "과목 2024년 2025년", "직접 입력")
        return
    assert list(amounts(fx, "revenue")) == ["2024", "2025", "2026 추정", "2027 추정", "2028 추정"]
    assert suggest(fx).period == "2025"


def test_consolidated_and_separate_sheets_are_not_mixed() -> None:
    rows = [WON, ["과목", "2025년", "2024년"]]
    one = [*rows, ["매출액", 1500, 1200], ["매출원가", 900, 720]]
    other = [*rows, ["매출액", 900, 800], ["감가상각비", 50, 40]]
    fx = read(xlsx(연결손익=one, 별도손익=other))
    assert amounts(fx, "revenue") == {
        "2025 연결": 1500,
        "2024 연결": 1200,
        "2025 별도": 900,
        "2024 별도": 800,
    }
    with pytest.raises(ValueError, match="별도"):
        suggest(fx)


def test_consolidated_and_separate_files_are_not_mixed() -> None:
    def one(basis: str, *row: str) -> FinancialExtract:
        table = [["과목", "2025년", "2024년"], list(row)]
        title = f"{basis} 손익계산서"
        return read(ingest(make_docx("재무", [title, "(단위: 백만원)"], table), "a.docx"))

    merged = merge_extracts([one("연결", "매출액", "15", "12"), one("별도", "매출액", "9", "8")])
    assert set(amounts(merged, "revenue")) == {"2025 연결", "2024 연결", "2025 별도", "2024 별도"}


def test_group_heading_over_repeated_years() -> None:
    rows = [["", "연결", "", "별도", ""], ["과목", "2025년", "2024년", "2025년", "2024년"]]
    fx = read(xlsx(a=[WON, *rows, ["매출액", 15, 12, 9, 8]]))
    assert amounts(fx, "revenue") == {
        "2025 연결": 15,
        "2024 연결": 12,
        "2025 별도": 9,
        "2024 별도": 8,
    }


def test_repeated_years_without_a_heading_are_reported() -> None:
    header = ["과목", "2025년", "2024년", "2025년", "2024년"]
    fx = read(xlsx(a=[WON, header, ["매출액", 15, 12, 9, 8]]))
    assert amounts(fx, "revenue") == {"2025": 15, "2024": 12}
    assert told(fx, "같은 기간이 두 번")


def test_yearly_files_with_written_dates_are_not_taken_for_the_same_year() -> None:
    def one(year: int, *row: str) -> FinancialExtract:
        dates = f"{year}년 1월 1일부터 {year}년 12월 31일까지"
        table = [["과목", "당기", "전기"], list(row)]
        return read(ingest(make_docx("손익계산서", [dates, *WON], table), f"{year}.docx"))

    merged = merge_extracts([one(2024, "매출액", "1,200", "900"), one(2025, "매출액", "15", "12")])
    assert set(amounts(merged, "revenue")) == {"2023", "2024", "2025"}
    assert suggest(merged).period == "2025"
    assert told(merged, "2024 매출액", "두 곳에서 다릅니다")


@pytest.mark.parametrize(
    "part", ["내수", "제품", "평가대상기술", "증가율"], ids=["domestic", "goods", "tech", "growth"]
)
def test_part_of_an_account_is_not_the_total(part: str) -> None:
    rows = [WON, ["과목", "2025년", "2024년"], [f"매출액({part})", 500, 400]]
    fx = read(xlsx(a=rows))
    assert amounts(fx, "revenue") == {} and told(fx, part, "직접 입력")
    for total in ("매출액 계", "매출액(합계)", "매출액"):
        fx = read(xlsx(a=[*rows, [total, 1500, 1200]]))
        assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}


@KINDS
def test_own_column_is_not_replaced_by_the_industry_average(kind: str) -> None:
    rows = [
        "과목|2025년||2024년|",
        "|당사|업종평균|당사|업종평균",
        "매출액|1,500|2,200|1,200|2,000",
    ]
    fx = read(files(*rows)[kind])
    assert amounts(fx, "revenue").get("2025", 1500) == 1500
    assert kind == "pdf" or suggest(fx).period == "2025"


@pytest.mark.parametrize("words", ["국내|해외", "제품|상품"])
def test_parts_under_a_year_are_not_the_whole_year(words: str) -> None:
    fx = read(xlsx(a=[WON, ["과목", "2025년", ""], ["", *words.split("|")], ["매출액", 5, 10]]))
    assert set(amounts(fx, "revenue")) == {f"2025 {w}" for w in words.split("|")}
    with pytest.raises(ValueError, match="기간"):
        suggest(fx)


@pytest.mark.parametrize("total", ["합계", "연간", "계"])
def test_total_beside_half_years_is_the_whole_year(total: str) -> None:
    rows = [["과목", "2025년", "", "", "2024년"], ["", "상반기", "하반기", total, ""]]
    fx = read(xlsx(a=[WON, *rows, ["매출액", 700, 800, 1500, 1200]]))
    assert amounts(fx, "revenue") == {
        "2025 상반기": 700,
        "2025 하반기": 800,
        "2025": 1500,
        "2024": 1200,
    }


def test_costs_written_in_brackets_do_not_make_negative_ratios() -> None:
    rows = [["매출액", 1500, 1200], ["매출원가", "(900)", "(720)"]]
    fx = read(xlsx(a=[WON, ["과목", "2025년", "2024년"], *rows]))
    assert suggest(fx).ratios["cogs_ratio"].value == pytest.approx(0.6)
    assert told(fx, "매출원가 (900) (720)", "양수로")


def test_competitor_table_does_not_supply_our_revenue() -> None:
    header = ["과목", "2025년", "2024년"]
    rival = [["경쟁사 현황"], header, ["매출액", 9000, 8000]]
    fx = read(xlsx(a=[WON, *rival, ["당사 현황"], header, ["매출액", 1500, 1200]]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    rival[0] = ["가나다 주식회사"]
    fx = read(xlsx(a=[WON, *rival, header, ["매출액", 1500, 1200]]))
    assert told(fx, "2025 매출액", "두 곳에서 다릅니다")


@pytest.mark.parametrize(
    "header",
    [
        ["과목", "2025년", "2024년", "과목", "2025년", "2024년"],
        ["자산", "2025년", "2024년", "부채 및 자본", "2025년", "2024년"],
    ],
)
def test_account_form_balance_sheet_reads_both_sides(header: list[str]) -> None:
    rows = [
        ["매출채권", 210, 180, "매입채무", 90, 80],
        ["재고자산", 150, 140, "유동부채", 190, 180],
    ]
    document = xlsx(a=[WON, header, *rows])
    fx = read(document)
    assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}
    assert amounts(fx, "payables") == {"2025": 90, "2024": 80}
    for v in fx.values:
        assert verify_quote(v.row_text, document).status.accepted


def test_transposed_table() -> None:
    document = xlsx(a=[WON, ["연도", "매출액", "매출원가"], [2025, 1500, 900], [2024, 1200, 720]])
    fx = read(document)
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "cogs") == {"2025": 900, "2024": 720}
    assert verify_quote(fx.values[0].row_text, document).status.accepted


def test_amount_and_share_in_one_cell() -> None:
    rows = [["과목", "2025년", "2024년"], ["매출액", "1,500 (100%)", "1,200 (100%)"]]
    assert amounts(read(xlsx(a=[WON, *rows])), "revenue") == {"2025": 1500, "2024": 1200}


def test_unreadable_layout_is_named_truthfully() -> None:
    fx = read(pdf("재무 현황", "매출액 약 천오백 정도이며 2025년 기준"))
    assert not fx.values
    assert told(fx, "재무제표 계정은 있지만")


def test_document_warnings_reach_the_result() -> None:
    document = xlsx(a=[WON, ["과목", "2025년"], ["매출액", 1500]])
    document = document.model_copy(
        update={"warnings": ["'a' 시트: 표시 형식이 금액을 줄여 보입니다"]}
    )
    assert told(read(document), "표시 형식")


@pytest.mark.parametrize("years", [("금기", "전기"), ("최근연도", "직전연도")])
def test_more_words_for_this_year_and_last_year(years: tuple[str, str]) -> None:
    fx = read(xlsx(a=[WON, ["과목", *years], ["매출액", 1500, 1200]]))
    assert amounts(fx, "revenue") == {"당기": 1500, "전기": 1200}


def test_footnote_mark_after_a_year_is_not_a_month() -> None:
    fx = read(xlsx(a=[WON, ["과목", "2025년1)", "2024년2)"], ["매출액", 1500, 1200]]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert suggest(fx).period == "2025"


def test_code_column_before_the_name() -> None:
    fx = read(xlsx(a=[WON, ["코드", "과목", "2025년"], [401, "매출액", 1500]]))
    assert amounts(fx, "revenue") == {"2025": 1500}


def test_turned_to_profit_written_in_the_growth_column() -> None:
    for name in ("전년비(%)", "YoY"):
        header = f"과목 주석 2025년 2024년 {name}"
        fx = read(pdf("(단위: 억원)", header, "당기순이익 7 80.0 (72.5) 흑자전환"))
        assert amounts(fx, "net_income") == {"2025": 80.0, "2024": -72.5}


def test_change_amount_equal_to_this_year_means_a_blank_year() -> None:
    header = "과목 주석 2025년 2024년 2023년 증감 증감률"
    fx = read(pdf("(단위: 억원)", header, "매출채권 26 27.8 24.5 27.8 -"))
    assert amounts(fx, "receivables") == {} and told(fx, "매출채권 26", "직접 입력")


# ----- 표 위아래의 글이 값의 뜻을 바꾸는 경우 -----

FIRST = ["재무상태표", K, "과목 2025년 2024년", "매출채권 210,000 180,000"]
NOW = [["구분", "2025년", "2024년"], ["매출액", "1,500,000", "1,200,000"]]
COGS = ["매출원가", "900,000", "720,000"]


def second(*lines: str) -> FinancialExtract:
    """연도가 2025, 2024 순서인 표 뒤에 이어지는 표."""
    return read(pdf(*FIRST, *lines))


@pytest.mark.parametrize(
    ("heading", "years"),
    [
        ("2024년(9기) 2025년(10기)", ("2024", "2025")),
        ("2024(감사) 2025(미감사)", ("2024", "2025")),
        ("'24 '25", ("2024", "2025")),
        ("’24 ’25", ("2024", "2025")),
        ("2024 결산 2025 가결산", ("2024", "2025 가결산")),
        ("2024년 2025년(가결산)", ("2024", "2025 가결산")),
        ("24.4Q 25.3Q", ("2024 4Q", "2025 3Q")),
        ("3Q24 3Q25", ("2024 3Q", "2025 3Q")),
        ("1H24 1H25", ("2024 상반기", "2025 상반기")),
        ("25.06 24.12", ("2025.06", "2024")),
    ],
)
def test_second_heading_without_a_lead_word(heading: str, years: tuple[str, str]) -> None:
    fx = second(heading, "매출액 1,200,000 1,500,000")
    assert amounts(fx, "revenue") == {years[0]: 1_200_000, years[1]: 1_500_000}


@pytest.mark.parametrize(
    "heading",
    ["1공장 2공장", "SI SM", "B2B B2C", "PC 모바일", "제품매출 상품매출", "24 25", "Y-1 Y"],
)
def test_columns_named_with_digits_or_letters_do_not_keep_the_years(heading: str) -> None:
    fx = second(heading, "매출액 1,000,000 500,000")
    assert not {"2025", "2024"} & set(amounts(fx, "revenue"))
    assert told(fx, heading, "알 수 없어")


@pytest.mark.parametrize(
    "heading", ["2025년(가결산) 2024년", "2025년(10기) 2024년(9기)", "'25 '24"]
)
def test_first_heading_with_marks_after_the_year(heading: str) -> None:
    fx = read(pdf(K, f"과목 {heading}", "매출액 1,500,000 1,200,000"))
    assert amounts(fx, "revenue")["2024"] == 1_200_000
    assert {v.period[:4] for v in fx.values} == {"2025", "2024"}


def test_years_split_by_basis_or_left_unclear() -> None:
    line = "과목 2025년 연결 별도 2024년 연결 별도"
    fx = read(pdf(K, line, "매출액 400,000 300,000 200,000 100,000"))
    assert amounts(fx, "revenue") == {
        "2025 연결": 400_000,
        "2025 별도": 300_000,
        "2024 연결": 200_000,
        "2024 별도": 100_000,
    }
    fx = read(pdf(K, "과목 2023년 2024년 추정 2025년", "매출액 100,000 200,000 300,000"))
    assert not any(v.period.startswith("20") for v in fx.values)
    assert told(fx, "2023년 2024년 추정 2025년")


@pytest.mark.parametrize("header", [["'25", "'24", "'23"], ["’25", "’24", "’23"]])
def test_short_years_in_a_row(header: list[str]) -> None:
    fx = read(xlsx(a=[WON, ["구분", *header], ["매출액", 1500, 1200, 1000]]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200, "2023": 1000}


@pytest.mark.parametrize("loss", ["(-)59,000", "∆59,000", "–59,000", "▽59,000"])
def test_more_ways_to_write_a_negative_amount(loss: str) -> None:
    fx = read(pdf(K, TWO[0], TWO[1], f"영업이익 {loss} 12,000"))
    assert amounts(fx, "operating_income") == {"2025": -59_000, "2024": 12_000}


def test_amounts_broken_at_the_comma() -> None:
    fx = read(pdf(K, TWO[0], "매출액 1 ,520,000 1,210, 000", "매출원가 905, 000 731,000"))
    assert amounts(fx, "revenue") == {"2025": 1_520_000, "2024": 1_210_000}
    assert amounts(fx, "cogs") == {"2025": 905_000, "2024": 731_000}
    for row in ("매출원가 90 0,000 720,000", "매출원가 900.000 720.000", "매출원가 905, 731,000"):
        fx = read(pdf(K, *TWO[:2], row))
        assert not amounts(fx, "cogs") and told(fx, row[:10], "직접 입력")


@pytest.mark.parametrize("mark", ["1)", "주1)", "(1)", " 1)", "*", "(주1)", "(*1)", "†"])
def test_footnote_mark_after_the_name_is_not_an_amount(mark: str) -> None:
    fx = read(pdf(K, *TWO[:2], f"재고자산{mark} 150,000 140,000"))
    assert amounts(fx, "inventories") == {"2025": 150_000, "2024": 140_000}
    fx = read(pdf(K, *TWO[:2], f"재고자산{mark} 150,000"))
    assert not amounts(fx, "inventories") and told(fx, "재고자산", "직접 입력")


def test_small_number_beside_a_large_amount_is_doubted() -> None:
    for row in ("재고자산 5 210,000", "감가상각비 12,000 5"):
        assert told(read(pdf(K, *TWO, row)), row, "주석 번호")
    fx = read(pdf(K, "과목 주석 2025년", "매출액 4 1,500,000", "이자비용 17"))
    assert not amounts(fx, "interest_expense") and told(fx, "이자비용 17")


def test_change_does_not_become_a_blank_year_before_a_note_column() -> None:
    header = "과목 2025 2024 2023 증감액 증감률 주석"
    row = "이자비용 25 18 7 38.9 21"
    fx = read(pdf("(단위: 백만원)", header, "매출액 1,520 1,210 980 310 25.6 4", row))
    assert not amounts(fx, "interest_expense") and told(fx, row)


def test_row_with_an_unknown_mark_is_named() -> None:
    fx = read(pdf(K, *TWO, "감가상각비 A 45,000 40,000"))
    assert not amounts(fx, "depreciation") and told(fx, "감가상각비 A", "직접 입력")


@pytest.mark.parametrize(
    "title",
    ["(매출액 대비 %)", "비중(%)", "(%)", "전년대비 증감 (%)", "백분율 손익계산서", "1인당 생산성"],
)
def test_ratio_table_is_not_money(title: str) -> None:
    rows = ["구분 2025년 2024년", "매출액 100.0 100.0", "매출원가 60.0 60.0"]
    assert not amounts(second(title, *rows), "revenue")
    assert not amounts(second(title, *rows), "cogs")


RIVALS = [
    "[표 5] 주요 경쟁업체 재무현황",
    "<표 3-2> 경쟁사 재무현황",
    "표 5. 경쟁사 요약재무",
    "3.2 경쟁사 현황",
    "경쟁사 (주)다라 재무현황",
    "○ 동종업계 평균 재무",
    "■ 주요 경쟁사 재무 현황은 다음과 같다.",
    "비교기업의 재무현황은 아래와 같습니다.",
    "자회사((주)다라) 요약 재무현황",
    "관계회사 재무현황",
]


@pytest.mark.parametrize("title", RIVALS)
def test_table_of_another_company(title: str) -> None:
    own = [["구분", "2025년", "2024년"], ["매출채권", "210,000", "180,000"]]
    for document in (word(K, own, title, K, NOW), pdf(*FIRST, title, K, *TWO)):
        fx = read(document)
        assert not amounts(fx, "revenue") and amounts(fx, "receivables")
        assert told(fx, "매출액", "회사 자신의 값인지")


@pytest.mark.parametrize(
    "name", ["사업계획", "영업계획", "기타사항", "기타사업부문", "기업계속성", "경쟁사항"]
)
def test_names_that_only_look_like_another_company(name: str) -> None:
    rows: Rows = [["(단위: 천원)"], *NOW]
    for document in (xlsx(**{name: rows}), word(name, K, NOW)):
        fx = read(document)
        assert amounts(fx, "revenue") == BOTH
        assert not told(fx, "회사 자신의 값인지")


def test_another_company_name_is_told() -> None:
    fx = read(word("(주)가나다", K, NOW, "(주)다라 재무현황", K, [NOW[0], COGS]))
    assert told(fx, "(주)다라", "다른 회사")
    fx = read(word("(주)가나다", K, NOW, "(주)가나다 원가", K, [NOW[0], COGS]))
    assert not told(fx, "다른 회사")


@pytest.mark.parametrize("title", ["2.1 A사업부 손익", "대상기술 관련 매출", "제1공장 손익"])
def test_table_of_a_part_of_the_company_is_told(title: str) -> None:
    assert told(read(word(title, K, NOW)), title.split()[-1], "일부의 값")


@pytest.mark.parametrize(
    ("first", "other"),
    [
        ("[표 1] 연결 손익계산서", "[표 2] 별도 재무상태표"),
        ("1.1 연결손익", "1.2 별도 재무상태"),
        ("손익계산서 (연결, K-IFRS)", "재무상태표 (별도, K-IFRS)"),
        ("연결재무제표 기준 (K-IFRS 1109호)", "별도재무제표 기준 (K-IFRS 1109호)"),
    ],
)
def test_basis_in_numbered_titles(first: str, other: str) -> None:
    balance = [NOW[0], ["매출채권", "210,000", "180,000"]]
    fx = read(word(first, K, NOW, other, K, balance))
    assert set(amounts(fx, "revenue")) == {"2025 연결", "2024 연결"}
    assert set(amounts(fx, "receivables")) == {"2025 별도", "2024 별도"}


@pytest.mark.parametrize(
    "line",
    [
        "2025년 1월 1일부터 2025년 9월 30일까지",
        "(2025년 1월 1일부터 2025년 6월 30일까지)",
        "기간: 2025.01.01 - 2025.06.30",
        "[2025년 3분기 누적]",
        "2025년 상반기 실적",
        "요약 손익 (3분기 누적 기준)",
        "손익계산서(2025년 3분기 누계)",
        "2025년 3분기 경영실적",
        "제 10 기 3분기 2025년 1월 1일부터 2025년 9월 30일까지",
    ],
)
def test_part_of_a_year_above_plain_years(line: str) -> None:
    for document in (word(line, K, NOW), xlsx(a=[[line], ["(단위: 천원)"], *NOW])):
        fx = read(document)
        assert "2025" not in amounts(fx, "revenue") and fx.latest_period() is None


def test_full_year_above_plain_years_changes_nothing() -> None:
    line = "2025년 1월 1일부터 2025년 12월 31일까지"
    for title in ("손익분기점 분석", "일반기업회계기준"):
        fx = read(word("손익계산서", line, title, K, NOW))
        assert amounts(fx, "revenue") == BOTH


@pytest.mark.parametrize("name", ["25.3Q", "2025년 3분기", "반기"])
def test_part_of_a_year_in_a_sheet_name(name: str) -> None:
    fx = read(xlsx(**{name: [["(단위: 천원)"], *NOW]}))
    assert "2025" not in amounts(fx, "revenue")


def test_marks_in_a_file_name() -> None:
    data = make_xlsx({"a": [["(단위: 천원)"], *NOW]})
    fx = read(ingest(data, "경쟁사 재무제표.xlsx"))
    assert not fx.values and told(fx, "경쟁사")
    fx = read(ingest(data, "2025년 3분기 손익계산서.xlsx"))
    assert set(amounts(fx, "revenue")) == {"2025 3분기", "2024 3분기"}


def test_note_that_marks_a_year() -> None:
    for note in ("* 2025년은 추정치임", "주) 2025년은 추정치입니다", "※ 2025년: 추정"):
        fx = read(word(K, NOW, note))
        assert amounts(fx, "revenue") == {"2025 추정": 1_500_000, "2024": 1_200_000}
    fx = read(word(K, NOW, "주) 2025년은 1~9월 누적 실적임"))
    assert amounts(fx, "revenue")["2024"] == 1_200_000 and "2025" not in amounts(fx, "revenue")
    starred = [["구분", "2025년*", "2024년"], NOW[1]]
    fx = read(word(K, starred, "* 추정치"))
    assert amounts(fx, "revenue") == {"2025 추정": 1_500_000, "2024": 1_200_000}


def test_note_that_is_not_clear_is_quoted() -> None:
    fx = read(word(K, NOW, "* 일부 금액은 추정치임"))
    assert amounts(fx, "revenue") == BOTH and told(fx, "* 일부 금액은 추정치임")
    fx = read(word(K, NOW, "* 2025년 12월 31일 현재 환율 적용"))
    assert not told(fx, "환율")
    starred = [["구분", "2025년*", "2024년"], NOW[1]]
    assert told(read(word(K, starred)), "2025", "'*' 표시")


def test_second_table_with_an_empty_corner_and_a_code_column() -> None:
    head = ["", "코드", "2025년", "2024년", "2023년"]
    fx = read(
        xlsx(
            a=[
                *THOUSAND_ROW,
                ["과목", "2025년", "2024년", "2023년"],
                ["자산총계", 2000, 1800, 1500],
                ["손익계산서"],
                *THOUSAND_ROW,
                head,
                ["매출액", 100, 1500, 1200, None],
                ["매출원가", 101, 900, 720, 600],
            ]
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "cogs") == {"2025": 900, "2024": 720, "2023": 600}


THOUSAND_ROW: list[list[object]] = [["(단위: 천원)"]]


@pytest.mark.parametrize(
    "below",
    [
        ["", "금액(천원)", "비중(%)", "금액(천원)", "비중(%)"],
        ["", "천원", "%", "천원", "%"],
    ],
)
def test_unit_in_the_second_heading_row(below: list[str]) -> None:
    top = ["구분", "2025년", "", "2024년", ""]
    rows: Rows = [top, below, ["매출액", 1500000, 100.0, 1200000, 100.0]]
    fx = read(xlsx(a=rows, b=[["(단위: 원)"], ["구분", "2025년"], ["평균급여", 50000000]]))
    assert amounts(fx, "revenue") == BOTH
    assert {v.unit for v in fx.values} == {CurrencyUnit.THOUSAND_WON}


def test_two_units_in_one_heading_give_no_unit() -> None:
    head = ["구분", "2025년(천원)", "2024년(백만원)"]
    fx = read(xlsx(a=[head, ["매출액", 1500000, 1200]]))
    assert {v.unit for v in fx.values} == {None} and told(fx, "둘 이상")


def test_group_names_before_the_account() -> None:
    head = ["구분", "항목", "2025년", "2024년"]
    rows = [["손익", "매출액", 1500, 1200], ["", "매출원가", 900, 720]]
    fx = read(xlsx(a=[WON, head, *rows]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "cogs") == {"2025": 900, "2024": 720}
    rows = [["제품가", "매출액", 1500, 1200], ["", "매출원가", 900, 720]]
    fx = read(xlsx(a=[WON, head, *rows]))
    assert not fx.values and told(fx, "제품가", "매출원가")


def test_account_form_balance_with_the_date_above() -> None:
    head = ["자산", "금액", "부채 및 자본", "금액"]
    rows = [["매출채권", 210, "매입채무", 90], ["재고자산", 150, "부채총계", 400]]
    for date in ("2025년 12월 31일 현재", "제10기 2025년 12월 31일 현재"):
        fx = read(xlsx(a=[["재무상태표"], [date], WON, head, *rows]))
        got = {v.account: (v.period, v.value) for v in fx.values}
        assert got == {
            "receivables": ("2025", 210),
            "inventories": ("2025", 150),
            "payables": ("2025", 90),
            "total_liabilities": ("2025", 400),
        }


def test_tax_form_with_a_code_column() -> None:
    fx = read(
        xlsx(
            a=[
                ["표준손익계산서"],
                ["사업연도", "2025.01.01 ~ 2025.12.31", "법인명", "(주)가나다"],
                ["(단위: 원)"],
                ["계정과목", "코드", "금액"],
                ["Ⅰ.매출액", "01", 1500000000],
                ["Ⅱ.매출원가", "35", 900000000],
            ]
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1_500_000_000}
    # '설립연도'는 표의 기간이 아니다
    rows: Rows = [["과목", "당기", "전기"], ["매출액", 1500, 1200], ["설립연도", "2016년"]]
    fx = read(xlsx(a=[WON, *rows, ["과목", "당기", "전기"], ["매출원가", 900, 720]]))
    assert set(amounts(fx, "cogs")) == {"당기", "전기"}


def test_title_repeated_in_a_merged_row() -> None:
    table = [["(주)가나다"] * 3, ["과목", "제 10 기", "제 9 기"], ["매출액", "1,500", "1,200"]]
    fx = read(word("(단위: 백만원)", table))
    assert amounts(fx, "revenue") == {"제10기": 1500, "제9기": 1200}


# ----- 값을 읽은 표의 글 -----


def test_result_carries_the_text_around_the_table() -> None:
    document = word("요약 손익", "(단위: 천원)", [*NOW, COGS], "주) 감사받은 금액임")
    fx = merge_extracts([read(document)])
    (source,) = fx.sources
    assert {v.source for v in fx.values} == {0}
    assert source.caption[0] == "요약 손익" and source.unit == "천원"
    assert source.heading == "구분 2025년 2024년" and source.notes == ["주) 감사받은 금액임"]


def test_tool_result_names_the_table_of_every_suggestion() -> None:
    income = xlsx(
        손익=[["요약 손익"], WON, ["구분", "2025년"], ["매출액", 1500], ["매출원가", 900]]
    )
    balance = pdf(
        "요약 재무상태", *TWO[:1], "매출채권 210 180", "재고자산 150 140", "매입채무 90 80"
    )
    ctx = AgentContext.create("p1", [balance, income])
    tool = ExtractFinancials()
    out = tool.run(tool.Args(document_ids=[income.id, balance.id]), ctx)
    result = json.loads(out.content)
    assert {"statement_unit", "period", "suggestions", "missing", "warnings"} < set(result)
    tables = result["read_under"]
    assert [t["document_id"] for t in tables][:1] == [income.id]
    assert tables[0]["rows"] == ["매출액", "매출원가"] and "요약 손익" in tables[0]["caption"]
    assert tables[0]["heading"] == "구분 2025년"
    assert all(len(text) <= 100 for t in tables for text in t["caption"])


@pytest.mark.parametrize("kind", ["xlsx", "docx", "pdf"])
def test_ordinary_statement_gives_no_warning(kind: str) -> None:
    lines = ["주식회사 가나다", "손익계산서", "제 10 기 2025년 1월 1일부터 2025년 12월 31일까지"]
    lines += ["제 9 기 2024년 1월 1일부터 2024년 12월 31일까지", K]
    rows = [["과목", "제 10 기", "제 9 기"], NOW[1], COGS, ["법인세비용", "30,000", "20,000"]]
    end = "별첨 주석은 본 재무제표의 일부입니다."
    document = {
        "xlsx": xlsx(손익계산서=[*([x] for x in lines), *rows, [end]]),
        "docx": word(*lines, rows, end),
        "pdf": pdf(*lines, *(" ".join(r) for r in rows), end),
    }[kind]
    fx = read(document)
    assert amounts(fx, "revenue") == BOTH and fx.warnings == []


# ----- 앞 표와 이어 읽을 때 -----


@pytest.mark.parametrize(
    "line",
    [
        "(기준일: 2025년 12월 31일)",
        "결산일 12월 31일 12월 31일",
        "회사 설립일 2016.03.02",
        "공장 증설 완료(2025년)",
        "급여",
        "법인세비용 5,6",
    ],
)
def test_harmless_line_between_accounts_gives_no_warning(line: str) -> None:
    fx = read(pdf(K, *TWO[:2], line, TWO[2]))
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 720_000} and fx.warnings == []


def test_closing_date_of_a_half_year_above_the_table() -> None:
    fx = read(pdf("(기준일: 2025년 6월 30일)", K, *TWO))
    assert told(fx, "6월", "한 해 전체의 값이 아니므로")


def test_second_heading_with_a_longer_lead() -> None:
    fx = read(pdf(K, "과목 2025년", "매출채권 210,000", "손익", "주요 계정 2024년", "매출액 1,200"))
    assert amounts(fx, "revenue") == {"2024": 1200}


def test_full_row_whose_amounts_look_like_a_sum() -> None:
    header = "과목 주석 2025년 2024년 2023년 증감액 증감률"
    fx = read(pdf("(단위: 억원)", header, "재고자산 5.8 4.8 5.3 1.0 20.8"))
    assert amounts(fx, "inventories") == {"2025": 5.8, "2024": 4.8, "2023": 5.3}


def test_share_column_before_the_amount_in_text() -> None:
    lines = [
        "과목 2025년 2024년",
        "구성비(%) 금액 구성비(%) 금액",
        "매출원가 38.3 3,933 30.1 2,000",
    ]
    assert amounts(read(pdf(K, *lines)), "cogs") == {"2025": 3933, "2024": 2000}
    fx = read(pdf("손익 구성비(%)", K, TWO[0], "매출원가 38.3 39.0"))
    assert not fx.values and told(fx, "매출원가", "비율")


def test_yearly_rows_named_by_the_term() -> None:
    rows: Rows = [["연도", "매출액", "매출원가"], ["제10기", 1500, 900], ["제9기", 1200, 720]]
    fx = read(xlsx(a=[WON, *rows]))
    assert amounts(fx, "revenue") == {"제10기": 1500, "제9기": 1200}


def test_unit_column_above_another_table_of_the_sheet() -> None:
    rows: Rows = [["과목", "단위", "2025년"], ["매출채권", "백만원", 210], ["손익계산서"]]
    fx = read(xlsx(a=[WON, *rows, WON, ["과목", "2025년"], ["매출액", 1500]]))
    assert amounts(fx, "receivables") == {"2025": 210}
    assert amounts(fx, "revenue") == {"2025": 1500}


def test_market_outlook_above_the_table_does_not_mark_the_years() -> None:
    fx = read(pdf("시장 규모 전망 2024년 2028년", "1. 요약 재무 2025년", K, *TWO))
    assert amounts(fx, "revenue") == BOTH and fx.warnings == []
    fx = read(pdf("추정 손익계산서", K, *TWO))
    assert set(amounts(fx, "revenue")) == {"2025 추정", "2024 추정"}


def test_words_after_the_amounts_do_not_drop_the_row() -> None:
    fx = read(pdf(K, TWO[0], f"{TWO[1]} 2025년 신제품 출시", "기타포괄손익 △2030 △1998", TWO[2]))
    assert amounts(fx, "revenue") == BOTH and fx.warnings == []
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 720_000}


def test_one_year_heading_with_an_empty_first_cell() -> None:
    fx = read(xlsx(a=[WON, ["", "", "제10기(2025년)"], ["매출액", "", 1500]]))
    assert amounts(fx, "revenue") == {"2025": 1500}


def test_code_column_first_with_an_unnamed_account_column() -> None:
    first: Rows = [["과목", "2025년", "2024년"], ["매출채권", 210, 180], ["손익"]]
    second: Rows = [["코드", "", "2024년", "2023년"], [101, "매출원가", 720, 600]]
    fx = read(xlsx(a=[WON, *first, *second]))
    assert amounts(fx, "cogs") == {"2024": 720, "2023": 600}


def test_code_column_in_text_is_not_an_amount() -> None:
    rows = ["매출액 100 5,000 4,000", "매출원가 101 3,000", "재고자산 102", "매출채권 103 700 600"]
    fx = read(pdf(K, "과목 코드 2025년 2024년", *rows))
    assert amounts(fx, "revenue") == {"2025": 5000, "2024": 4000}
    assert amounts(fx, "receivables") == {"2025": 700, "2024": 600}
    assert not amounts(fx, "cogs") and not amounts(fx, "inventories")
    assert told(fx, "매출원가 101", "어느 기간")


@pytest.mark.parametrize("line", ["실적 실적", "종업원 수 25명 21명", "(A) (B)"])
def test_line_right_under_the_heading_gives_no_warning(line: str) -> None:
    fx = read(pdf(K, TWO[0], line, f"{TWO[1]} 2025년 신규 계약 3건", TWO[2]))
    assert amounts(fx, "revenue") == BOTH and fx.warnings == []


# ----- 풀지 못한 표시를 조용히 지나치지 않는다 --------------------------------------------

BACK = ["매출액 1,200,000 1,500,000", "매출원가 720,000 900,000"]
IS: Rows = [["매출액", 1200, 1500], ["매출원가", 720, 900]]
TEXT_IS = [["매출액", "1,200", "1,500"], ["매출원가", "720", "900"]]


@pytest.mark.parametrize(
    "line",
    [
        "구분 24.12 25.12",
        "과목 24.12 25.12 증감",
        "과목 주석 24.12 25.12",
        "구분 2 0 2 4 년 2 0 2 5 년",
        "24' 25'",
    ],
)
def test_short_dates_in_a_later_text_heading_are_read(line: str) -> None:
    fx = read(pdf(K, "과목 2025년 2024년", "매출채권 210,000 180,000", "손익", line, *BACK))
    found = {p[:4]: v for p, v in amounts(fx, "revenue").items()}
    assert found == {"2025": 1_500_000, "2024": 1_200_000}


def test_quoted_dates_never_keep_the_years_above() -> None:
    fx = read(pdf(K, *TWO, '"24.12.31 25.12.31"', "이자비용 2,000 3,000"))
    assert amounts(fx, "interest_expense") != {"2025": 2000, "2024": 3000}


def test_detached_minus_is_a_sign_not_a_zero_year() -> None:
    three = "과목 2025년 2024년 2023년"
    fx = read(pdf(K, "과목 2025년 2024년", "영업이익 - 59,000 - 80,000", "이자비용 - 2,000"))
    assert amounts(fx, "operating_income") == {"2025": -59000, "2024": -80000}
    assert amounts(fx, "interest_expense") == {"2025": 0, "2024": 2000}
    fx = read(pdf(K, f"{three} 증감률(%)", "영업이익 100,000 80,000 - 20,000 25.0"))
    assert not amounts(fx, "operating_income") and told(fx, "영업이익", "음수 표시")
    fx = read(pdf(K, three, "영업이익 - 59,000 80,000"))
    assert told(fx, "영업이익", "0으로 읽었습니다")


@pytest.mark.parametrize("column", ["비 고", "차이", "차 이"])
def test_heading_word_without_amounts_below_keeps_the_rows(column: str) -> None:
    fx = read(pdf(K, f"과 목 2025년 2024년 {column}", *TWO[1:]))
    assert amounts(fx, "revenue") == BOTH and fx.warnings == []


def test_changes_of_balances_are_not_balances() -> None:
    title = "영업활동으로 인한 자산부채의 변동"
    fx = read(pdf(K, *TWO, title, "구분 2025년 2024년", "매출채권 (30,000) (5,000)"))
    assert amounts(fx, "revenue") == BOTH and not amounts(fx, "receivables")
    assert told(fx, "매출채권", "변동액")
    fx = read(pdf(K, *TWO, "매출채권 (30,000) (5,000)"))
    assert told(fx, "매출채권", "음수")


@pytest.mark.parametrize("title", ["운전자본 회전기간", "회전일수(일)", "운전자본"])
def test_turnover_days_are_not_money(title: str) -> None:
    fx = read(pdf(K, *TWO, title, "구분 2025년 2024년", "매출채권 51 54", "재고자산 60 71"))
    assert not amounts(fx, "receivables") or told(fx, "매출채권 51", "매우 작습니다")


def test_repeated_page_heading_does_not_cut_the_statement() -> None:
    top = "기술가치평가 보고서"
    pages = [[top, K, TWO[0], TWO[1]], [top, TWO[2]]]
    fx = read(ingest(make_pdf(pages), "재무제표.pdf"))
    assert amounts(fx, "cogs") == {"2025": 900_000, "2024": 720_000} and fx.warnings == []


@pytest.mark.parametrize("mark", ["추정", "전망", "(추정)", "계획", "1~9월", "3분기누적"])
def test_word_table_with_a_merged_corner_and_marks_below(mark: str) -> None:
    table = [["구분", "2024년", "2025년"], ["구분", "실적", mark], *TEXT_IS]
    s = suggest(read(word("(단위: 백만원)", table)))
    assert s.period == "2024" and s.base_year_revenue and s.base_year_revenue.value == 1200


@pytest.mark.parametrize("words", [["감사", "감사"], ["결산", "결산"], ["확정", "확정"]])
def test_plain_words_below_a_merged_corner_keep_the_years(words: list[str]) -> None:
    fx = read(word("(단위: 백만원)", [["구분", "2024년", "2025년"], ["구분", *words], *TEXT_IS]))
    assert amounts(fx, "revenue") == {"2024": 1200, "2025": 1500} and fx.warnings == []


@pytest.mark.parametrize(
    "mark",
    ["1~9월", "1월~9월", "(1~9월)", "1.1~9.30", "1/1~9/30", "9월까지", "YTD", "Forecast", "F/C"],
)
@pytest.mark.parametrize("label", ["", "회계기간"])
def test_part_year_or_forecast_in_its_own_row(mark: str, label: str) -> None:
    whole = "1.1~12.31" if label else ""
    fx = read(xlsx(a=[WON, ["구분", "2024년", "2025년"], [label, whole, mark], *IS]))
    assert suggest(fx).period == "2024"
    assert revenue(fx) == 1200


@pytest.mark.parametrize(
    "row",
    [
        ["결산구분", "결산", "가결산"],
        ["실적/추정", "실적", "추정"],
        ["개월수", 12, 9],
        ["비고", "확정", "추정"],
    ],
)
@pytest.mark.parametrize("last", [False, True])
def test_labelled_row_tells_what_kind_of_year_it_is(row: list[object], last: bool) -> None:
    body = [*IS, row] if last else [row, *IS]
    fx = read(xlsx(a=[WON, ["구분", "2024년", "2025년"], *body]))
    assert suggest(fx).period == "2024"


@pytest.mark.parametrize("remark", ["추정", "6월말 누적", "9월 누적"])
def test_remark_of_a_yearly_row_belongs_to_that_year(remark: str) -> None:
    head = ["연도", "매출액", "매출원가", "비고"]
    fx = read(xlsx(a=[WON, head, ["2024년", 1200, 720, "결산"], ["2025년", 1500, 900, remark]]))
    assert suggest(fx).period == "2024"


def test_remark_of_an_account_row_names_the_year() -> None:
    head = ["과목", "2024년", "2025년", "비고"]
    fx = read(xlsx(a=[WON, head, [*IS[0], "2025년 9월 누적"], [*IS[1], None]]))
    assert suggest(fx).period == "2024"


def test_unknown_word_below_the_years_is_told() -> None:
    fx = read(xlsx(a=[WON, ["구분", "2024년", "2025년"], ["", "당사", "나라상사"], *IS]))
    assert told(fx, "나라상사", "누구의")


@pytest.mark.parametrize(
    "head",
    [
        ["연도", "매출액(백만원)", "매출원가(백만원)"],
        ["연도", "종업원수", "매출액", "매출원가"],
        ["순번", "연도", "매출액", "매출원가"],
        ["연도", "구분", "매출액", "매출원가"],
    ],
)
def test_yearly_rows_with_units_or_other_columns(head: list[str]) -> None:
    extra = {"종업원수": 20, "순번": 1, "구분": "결산"}
    rows = [
        [{"연도": year}.get(h, extra.get(h, sales if "액" in h else cost)) for h in head]
        for year, sales, cost in (("2024년", 1200, 720), ("2025년", 1500, 900))
    ]
    fx = read(xlsx(a=[*([] if "(" in head[1] else [WON]), head, *rows]))
    assert amounts(fx, "revenue") == {"2024": 1200, "2025": 1500} and revenue(fx) == 1500


UNDATED: Rows = [["과목", "당기", "전기"]]


def test_files_of_different_years_are_not_merged_as_one_year() -> None:
    income = ingest(make_xlsx({"a": [WON, *UNDATED, ["매출액", 1500, 1200]]}), "손익_2025.xlsx")
    balance = ingest(
        make_xlsx({"a": [WON, *UNDATED, ["매출채권", 180, 150]]}), "재무상태표_2024.xlsx"
    )
    fx = merge_extracts([read(income), read(balance)])
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "receivables") == {"2024": 180, "2023": 150}
    assert told(fx, "파일들의 이름", "2024, 2025")


def test_files_of_different_companies_are_told() -> None:
    first = xlsx(a=[["(주)가나다"], WON, ["과목", "2025년"], ["매출액", 1500]])
    other = xlsx(a=[["(주)라마바"], WON, ["과목", "2025년"], ["매출채권", 210]])
    assert told(merge_extracts([read(first), read(other)]), "회사 이름", "가나다, 라마바")
    assert not told(merge_extracts([read(first), read(first)]), "회사 이름")


FOREIGN = ["주요 거래처 재무현황", "기술도입기업 재무현황", "피어그룹 재무현황", "유사상장기업"]
FOREIGN += ["중소기업 평균", "미국법인 재무현황", "합작법인 재무현황"]
STRANGE = [
    "한빛테크 재무현황",
    "합병 전 재무현황",
    "시나리오 1 (낙관)",
    "벤치마크 기업",
    "Pro-forma",
]


@pytest.mark.parametrize("caption", FOREIGN + STRANGE)
def test_caption_of_another_company_or_condition(caption: str) -> None:
    other: Rows = [[caption], WON, ["과목", "2025년"], ["매출채권", 210]]
    fx = read(xlsx(a=[WON, ["과목", "2025년"], ["매출액", 1500], [], *other]))
    assert "nwc_ratio" not in suggest(fx).ratios
    assert "2025" not in amounts(fx, "receivables") or told(fx, caption[:4], "확인하세요")


@pytest.mark.parametrize(
    "caption", ["요약 재무상태표", "3. 재무 분석", "최근 3개년 재무현황", "당사 재무 현황"]
)
def test_ordinary_caption_gives_no_warning(caption: str) -> None:
    other: Rows = [[caption], WON, ["과목", "2025년"], ["매출채권", 210]]
    fx = read(xlsx(a=[WON, ["과목", "2025년"], ["매출액", 1500], [], *other]))
    assert amounts(fx, "receivables") == {"2025": 210} and fx.warnings == []


def test_month_in_a_sheet_or_file_name() -> None:
    rows: Rows = [WON, ["과목", "2025년", "2024년"], ["매출액", 1500, 1200]]
    for name in ("2025년 9월", "25.9월"):
        assert "2025" not in amounts(read(xlsx(**{name: rows})), "revenue")
    for name in ("2025년 9월말 재무제표.xlsx", "손익계산서(2025.1~9).xlsx"):
        assert "2025" not in amounts(read(ingest(make_xlsx({"a": rows}), name)), "revenue")
    for name in ("재무제표 2026.3월 제출.xlsx", "재무제표_2025.xlsx"):
        fx = read(ingest(make_xlsx({"a": rows}), name))
        assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200} and fx.warnings == []


def test_year_in_a_sheet_name_dates_its_columns() -> None:
    one: Rows = [WON, ["과목", "금액"], ["매출액", 1500]]
    two: Rows = [WON, ["과목", "금액"], ["매출액", 1200]]
    fx = read(xlsx(**{"2025": one, "2024": two}))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    fx = read(xlsx(**{"손익(25년)": [WON, *UNDATED, ["매출액", 1500, 1200]]}))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}


@pytest.mark.parametrize(
    "name", ["ㆍ매출액", "[매출액]", "- 매출액", "①매출액", "Ⅰ 매출액", "1-1. 매출액", "A. 매출액"]
)
def test_bullets_and_numbers_before_the_name(name: str) -> None:
    fx = read(xlsx(a=[WON, ["과목", "2025년"], [name, 1500], ["총자산", 3000]]))
    assert amounts(fx, "revenue") == {"2025": 1500}
    assert amounts(fx, "total_assets") == {"2025": 3000}


def test_part_of_an_account_is_left_out_with_a_warning() -> None:
    fx = read(xlsx(a=[WON, ["과목", "2025년"], ["매출액", 1500], ["외상매출금", 210]]))
    assert not amounts(fx, "receivables") and told(fx, "외상매출금", "매출채권의 전부")


def test_later_table_without_a_unit_does_not_take_the_unit_above() -> None:
    later: Rows = [["재무상태"], ["과목", "2025년"], ["매출채권", 210_000_000]]
    fx = read(xlsx(a=[WON, ["과목", "2025년"], ["매출액", 1500], [], *later]))
    assert fx.warnings


# ----- 다른 표의 제목과 표시가 새지 않는가 -------------------------------------------------

YEARS: Sequence[object] = ["구분", "2025년", "2024년"]
INCOME: Rows = [WON, YEARS, ["매출액", 1500, 1200], ["매출원가", 900, 720]]
BALANCE: Rows = [WON, YEARS, ["매출채권", 210, 180], ["재고자산", 150, 140]]


@pytest.mark.parametrize(
    "heading",
    [
        ["1분기", "2분기", "3분기"],
        ["계획", "실적", "달성률"],
        ["상반기", "하반기"],
        ["10월", "11월", "12월"],
        ["추정", "실적"],
        ["3개월", "누적"],
    ],
)
@pytest.mark.parametrize("title", [[["2025년 분기별 실적"]], []])
def test_later_heading_does_not_relabel_the_table_above(heading: list[str], title: Rows) -> None:
    later: Rows = [[], *title, ["구분", *heading], ["매출액", *[310] * len(heading)]]
    fx = read(xlsx(a=[["손익계산서"], *INCOME, *later]))
    assert amounts(fx, "cogs") == {"2025": 900, "2024": 720}
    assert amounts(fx, "revenue")["2025"] == 1500 and amounts(fx, "revenue")["2024"] == 1200


CASH: Rows = [WON, YEARS, ["영업활동현금흐름", 200, 180]]
FORECAST: Rows = [WON, ["구분", "2026년", "2027년"], ["매출액", 1800, 2000]]
QUARTERS: Rows = [WON, ["구분", "1분기", "2분기"], ["매출액", 300, 350]]


@pytest.mark.parametrize(
    ("caption", "table"),
    [
        ("현금흐름표", CASH),
        ("추정 손익계산서", FORECAST),
        ("2025년 분기별 실적", QUARTERS),
        ("경쟁사 재무현황", INCOME),
    ],
)
@pytest.mark.parametrize("own", ["재무상태", "요약재무", "당사 재무상태", "재무상태표"])
def test_section_mark_ends_at_the_next_statement(caption: str, table: Rows, own: str) -> None:
    fx = read(xlsx(a=[[caption], *table, [], [own], *BALANCE]))
    assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}
    if "경쟁사" in caption and not own.startswith("당사"):
        assert told(
            fx, "경쟁사 재무현황", own, "아래에도 걸리면"
        )  # 번호가 없어 끝난 곳이 분명하지 않다
    else:
        assert not told(fx, "아래에도 걸리면")


def test_section_mark_ends_at_the_next_number() -> None:
    other: Rows = [WON, YEARS, ["매출액", 90, 80]]
    fx = read(
        xlsx(
            a=[
                ["1. 자회사 재무현황"],
                *other,
                [],
                ["2. 손익계산서"],
                *INCOME,
                [],
                ["3. 재무상태표"],
                *BALANCE,
            ]
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}


def test_section_mark_covers_the_smaller_sections_below_it() -> None:
    for first, a, b in (("1. ", "가. ", "나. "), ("2. ", "(1) ", "(2) "), ("", "", "")):
        name = f"{first}경쟁사 재무현황"
        rows = [[name], [f"{a}손익계산서"], *INCOME, [], [f"{b}재무상태표"], *BALANCE]
        assert read(xlsx(a=rows)).values == []


# ----- 영문 단위 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("written", "unit"),
    [
        ("(Unit: KRW million)", CurrencyUnit.MILLION_WON),
        ("(단위: KRW mn)", CurrencyUnit.MILLION_WON),
        ("(in millions of KRW)", CurrencyUnit.MILLION_WON),
        ("(Unit: million won)", CurrencyUnit.MILLION_WON),
        ("(단위: 백만원 / Unit: KRW million)", CurrencyUnit.MILLION_WON),
        ("(Unit: KRW thousand)", CurrencyUnit.THOUSAND_WON),
        ("(Unit: thousand KRW)", CurrencyUnit.THOUSAND_WON),
        ("(단위: KRW K)", CurrencyUnit.THOUSAND_WON),
        ("(단위: KRW)", CurrencyUnit.WON),
        ("(단위: KRW billion)", None),
        ("(단위: USD million)", None),
    ],
)
def test_english_unit_keeps_its_scale(written: str, unit: CurrencyUnit | None) -> None:
    fx = read(xlsx(a=[["손익계산서"], [written], ["구분", "2025년"], ["매출액", 1500]]))
    assert [v.unit for v in fx.values] == [unit]
    assert bool(fx.warnings) == (unit is None)


# ----- 표 이름의 달과 분기 --------------------------------------------------------------

PART_YEAR = [
    "손익계산서(1~9월)",
    "2025년 9월 경영실적 보고",
    "'25.9월 손익현황",
    "9월말 손익현황",
    "재무현황(25.9월말)",
    "손익 현황 (2025.01~09)",
    "손익현황(2025.1.~9.)",
    "2025.1.1~2025.9.30 손익",
    "손익 2025.01 - 2025.09",
    "2025 1H 실적",
    "2025년 10월 월차결산",
    "월차 손익계산서 (2025년 10월)",
    "재무상태표 (6월말 기준)",
]
FULL_YEAR = [
    "2025년 연간 실적",
    "2025년 12월 결산",
    "2025년 결산 (12월말)",
    "손익 현황 (2025.01~12)",
    "2025.1.1~2025.12.31 손익",
    "2025년 1~4분기 손익",
    "손익계산서 (2025.12.31)",
    "표 3-2 재무현황",
]


@pytest.mark.parametrize("title", PART_YEAR)
def test_part_year_title_marks_plain_years(title: str) -> None:
    fx = read(xlsx(a=[[title], *INCOME]))
    assert amounts(fx, "revenue") and "2025" not in amounts(fx, "revenue")
    fx = read(pdf(title, "(단위: 백만원)", "구분 2025년 2024년", "매출액 1,500 1,200"))
    assert "2025" not in amounts(fx, "revenue")


@pytest.mark.parametrize("title", FULL_YEAR)
def test_full_year_title_changes_nothing(title: str) -> None:
    fx = read(xlsx(a=[[title], *INCOME]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200} and fx.warnings == []


@pytest.mark.parametrize(
    "title",
    [
        "판매비와관리비 명세서",
        "판매비와 일반관리비 명세서",
        "용역원가명세서",
        "공사원가명세서",
        "표준재무제표증명",
        "회계감사 재무제표",
        "매출채권 및 재고 현황",
        "채권 채무 현황",
        "수익구조",
        "재무제표 요약본",
        "손익 주석",
        "신규 거래처 현황",
    ],
)
def test_ordinary_schedule_title_gives_no_warning(title: str) -> None:
    later: Rows = [[title], WON, YEARS, ["급여", 100, 90], ["감가상각비", 45, 40]]
    fx = read(xlsx(a=[["손익계산서"], *INCOME, [], *later]))
    assert amounts(fx, "depreciation") == {"2025": 45, "2024": 40} and fx.warnings == []


# ----- PDF 글줄의 두 줄 증감 제목 ---------------------------------------------------------


@pytest.mark.parametrize(
    "heading",
    [
        ["과목 주석 2025년 2024년 증감", "금액 %"],
        ["과목 주석 2025년 2024년 증감", "(금액) (비율)"],
        ["과목 주석 2025년 2024년 전기대비 증감", "증감액 증감률"],
        ["증감", "과목 주석 2025년 2024년", "금액 비율"],
        ["과목 주석 제10기 제9기 증감", "(2025년) (2024년) 금액 비율"],
    ],
)
def test_two_line_change_heading_in_pdf_text(heading: list[str]) -> None:
    fx = read(
        pdf(
            "(단위: 억원)",
            *heading,
            "매출액 20 128.4 110.8 17.6 15.9",
            "매출원가 21 93.6 86.0 7.6 8.8",
            "영업이익 14.8 △33.3 48.1 흑자전환",
            "감가상각비 95.5 95.5 - -",
        )
    )
    assert amounts(fx, "revenue") == {"2025": 128.4, "2024": 110.8}
    assert amounts(fx, "operating_income") == {"2025": 14.8, "2024": -33.3}
    assert amounts(fx, "depreciation") == {"2025": 95.5, "2024": 95.5}
    assert fx.warnings == []


def test_change_amount_does_not_fill_a_blank_year() -> None:
    fx = read(
        pdf(
            "(단위: 천원)",
            "과목 2025년 2024년 증감",
            "금액 비율",
            "매출액 1,500,000 1,200,000 300,000 25.0",
            "이자비용 3,000 3,000 100.0",
            "영업이익 90,000 △90,000 △100.0",
        )
    )
    assert not amounts(fx, "operating_income") and told(fx, "영업이익", "증감액이 그 자리에")
    assert not amounts(fx, "interest_expense") and told(fx, "이자비용", "증감액이 그 자리에")


def test_short_row_is_refused_when_full_rows_have_more_numbers() -> None:
    lines = ["(단위: 천원)", "구분 2025년 2024년"]
    full = ["매출액 1,500,000 100.0 1,200,000 100.0", "영업이익 80,000 5.3 90,000 7.5"]
    fx = read(pdf(*lines, "실적 % 실적 %", *full, "이자비용 3,000 0.2"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert not amounts(fx, "interest_expense") and told(fx, "이자비용", "쓰지 않았습니다")
    fx = read(pdf(*lines, *full, "이자비용 3,000 2,000"))
    assert not amounts(fx, "interest_expense") and told(fx, "이자비용", "제목에 없는 숫자가 더")


def test_remark_column_with_note_numbers() -> None:
    fx = read(
        pdf(
            "(단위: 천원)",
            "과목 2025년 2024년 비고",
            "매출액 5,073,317 5,056,135 15",
            "감가상각비 1,024,925 12",
            "매출원가 3,073,317 3,056,135",
        )
    )
    assert amounts(fx, "cogs") == {"2025": 3_073_317, "2024": 3_056_135}
    assert not amounts(fx, "depreciation") and told(fx, "감가상각비", "주석 번호")
    fx = read(
        pdf(
            "(단위: 억원)",
            "과목 비고 2025년 2024년 2023년 증감률(%)",
            "매출액 9 39.9 43.8 29.3 △8.9",
            "당기순이익 29 38.9 △84.4 39.8 흑자전환",
        )
    )
    assert amounts(fx, "net_income") == {"2025": 38.9, "2024": -84.4, "2023": 39.8}


def test_detached_minus_that_also_fits_as_zero_is_told() -> None:
    fx = read(
        pdf(
            "(단위: 천원)",
            "과목 주석 2025년 2024년 2023년 증감률(%)",
            "자본총계 1,115,770 - 1,137,330 - 1,158,974 흑자전환",
        )
    )
    assert not fx.values or told(fx, "자본총계", "음수 표시")


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("1,500,000(100.0%)", "1,200,000(100.0%)"),
        ("1,500,000(100)", "1,200,000(100)"),
        ("1,500,000천원", "1,200,000천원"),
    ],
)
def test_share_or_unit_attached_to_the_amount(first: str, second: str) -> None:
    fx = read(pdf("(단위: 천원)", "구분 2025년 2024년", f"매출액 {first} {second}"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}
    assert {v.unit for v in fx.values} == {CurrencyUnit.THOUSAND_WON} and fx.warnings == []
    fx = read(pdf("(단위: 천원)", "구분 2025년 2024년", "매출액 1,500,000(2,000) 1,200,000(3,000)"))
    assert told(fx, "매출액", "쓰지 않았습니다")


# ----- 나란한 표, 여러 회사의 시트와 파일, 나뉜 열 ----------------------------------------------


@pytest.mark.parametrize(
    ("other", "refused"), [("경쟁사", True), ("동종업계 평균", True), ("(주)한빛전자", False)]
)
def test_side_by_side_tables_keep_their_own_captions(other: str, refused: bool) -> None:
    fx = read(
        xlsx(
            a=[
                ["(주)가나다", None, None, None, other, None, None],
                [*WON, None, None, None, *WON, None, None],
                ["과목", "2025년", "2024년", None, "과목", "2025년", "2024년"],
                ["매출액", 1500, 1200, None, "매출채권", 210, 180],
                ["매출원가", 900, 720, None, "재고자산", 150, 140],
            ]
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert bool(amounts(fx, "receivables")) != refused and told(fx, other[:3])
    fx = read(
        pdf(
            f"(주)가나다 {other}",
            "(단위: 백만원)",
            "과목 2025년 2024년 과목 2025년 2024년",
            "매출액 1,500 1,200 매출채권 210 180",
        )
    )
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert bool(amounts(fx, "receivables")) != refused and told(fx, other[:3])


def test_sheets_and_files_named_after_different_companies() -> None:
    fx = read(xlsx(**{"가나다": INCOME, "한빛전자": BALANCE}))
    assert told(fx, "시트 이름", "가나다", "한빛전자")
    assert read(xlsx(**{"손익계산서": INCOME, "가나다 재무상태표": BALANCE})).warnings == []
    names = ["가나다 손익계산서.xlsx", "한빛전자 재무상태표.xlsx"]
    files = [
        read(ingest(make_xlsx({"a": r}), n)) for r, n in zip([INCOME, BALANCE], names, strict=True)
    ]
    assert told(merge_extracts(files), "파일 이름", "가나다", "한빛전자")


def test_two_accounting_standards_under_a_year_are_told() -> None:
    head: Rows = [WON, ["구분", "2025년", None, "2024년", None]]
    kinds = [None, "K-IFRS", "K-GAAP", "K-IFRS", "K-GAAP"]
    fx = read(xlsx(a=[*head, kinds, ["매출액", 1500, 1600, 1200, 1300]]))
    assert told(fx, "두 회계기준")


@pytest.mark.parametrize("total", ["합계", "계", "소계"])
def test_total_row_under_a_group_named_after_the_account(total: str) -> None:
    rows: Rows = [
        WON,
        ["구분", None, "2025년", "2024년"],
        ["매출액", "내수", 500, 400],
        [None, "수출", 1000, 800],
        [None, total, 1500, 1200],
        ["매출원가", None, 900, 720],
    ]
    fx = read(xlsx(a=rows))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "cogs") == {"2025": 900, "2024": 720}
    assert bool(fx.warnings) == (total == "소계")


def test_year_in_a_file_name_dates_one_amount_column() -> None:
    files = [
        read(
            ingest(
                make_xlsx({"Sheet1": [WON, ["과목", "금액"], ["매출액", n]]}),
                f"손익계산서_{y}.xlsx",
            )
        )
        for y, n in ((2024, 1200), (2025, 1500))
    ]
    fx = merge_extracts(files)
    assert amounts(fx, "revenue") == {"2024": 1200, "2025": 1500}
    assert told(fx, "파일 이름의 2025년")
    two: Rows = [WON, ["과목", "금액", "금액"], ["매출액", 1500, 1200]]
    fx = read(ingest(make_xlsx({"a": two}), "손익계산서_2025.xlsx"))
    assert "2025" not in amounts(fx, "revenue")


def test_estimate_mark_written_in_the_number_format() -> None:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for row in (WON, ["과목", 2025, 2026], ["매출액", 1500, 2000]):
        sheet.append(row)
    sheet["B2"].number_format, sheet["C2"].number_format = '0"년"', '0"E"'
    sheet["C3"].number_format = '#,##0"원"'
    data = io.BytesIO()
    book.save(data)
    fx = read(ingest(data.getvalue(), "재무제표.xlsx"))
    found = amounts(fx, "revenue")
    assert found["2025"] == 1500 and "2026" not in found and 2000 in found.values()


def test_amount_row_with_a_dash_is_not_a_dated_title() -> None:
    """'25.6 - 25.6'을 2025년 6월의 기간으로 읽으면 그 아래 값이 모두 한 달의 값이 된다."""
    fx = read(
        pdf(
            "(단위: 억원)",
            "과목 2025년 2024년 증감액 증감률",
            "매출액 128.4 110.8 17.6 15.9",
            "비유동자산 25.6 - 25.6 -",
            "자산총계 90.4 80.4 10.0 12.4",
        )
    )
    assert amounts(fx, "total_assets") == {"2025": 90.4, "2024": 80.4}


def test_long_lines_of_numbers_are_read_in_time() -> None:
    """각주와 낱말을 찾는 정규식이 긴 줄에서 끝없이 되짚지 않아야 한다."""
    dates = " ".join(f"20{y}.12.31" for y in range(10, 50))
    lines = ["(단위: 천원)", f"결산일 {dates} 가", "매출영업이익손실" * 12 + "힣 현황"]
    fx = read(pdf(*lines, "과목 2025년 2024년", "매출액 1,500,000 1,200,000"))
    assert amounts(fx, "revenue") == {"2025": 1_500_000, "2024": 1_200_000}


# ----- 단락 제목의 표시는 그 단락이 끝날 때까지 걸린다 -------------------------------------

_YEARS = ["구분", "2025년", "2024년"]
_OWN: Rows = [WON, _YEARS, ["매출액", 1500, 1200]]
_OTHERS: Rows = [WON, _YEARS, ["당기순이익", 600, 500]]
_OTHER_DEBT: Rows = [WON, _YEARS, ["매입채무", 990, 980]]
_OWN_ASSETS: Rows = [WON, _YEARS, ["자산총계", 2000, 1800]]
_BETWEEN: dict[str, Rows] = {
    "바로 아래": [],
    "문장": [["한빛전자는 2010년에 설립된 센서 전문기업이다."]],
    "회사 소개 표": [["회사명", "한빛전자"], ["대표자", "김철수"]],
}
_NUMBERINGS = [
    ("1. ", "2. ", "가. ", "나. ", "3. "),
    ("Ⅰ. ", "Ⅱ. ", "1. ", "2. ", "Ⅲ. "),
    ("제1장 ", "제2장 ", "1. ", "2. ", "제3장 "),
    ("1. ", "2. ", "2.1 ", "2.2 ", "3. "),
    ("가. ", "나. ", "1) ", "2) ", "다. "),
]


def _as_pdf(rows: Rows) -> Document:
    return pdf(*(" ".join(f"{c:,}" if isinstance(c, int) else str(c) for c in r) for r in rows))


@pytest.mark.parametrize("between", _BETWEEN)
@pytest.mark.parametrize("numbers", _NUMBERINGS, ids=lambda n: "".join(n[1:3]))
@pytest.mark.parametrize(
    "chapter", ["경쟁사 현황", "자회사 현황", "추정 재무제표", "2025년 3분기 실적", "상반기 결산"]
)
def test_chapter_mark_lasts_until_the_next_chapter(
    chapter: str, numbers: tuple[str, ...], between: str
) -> None:
    first, second, sub1, sub2, third = numbers
    rows: Rows = [
        *([f"{first}손익계산서"], *_OWN),
        *([f"{second}{chapter}"], *_BETWEEN[between]),
        *([f"{sub1}재무현황"], *_OTHERS),
        *([f"{sub2}재무상태표"], *_OTHER_DEBT),
        *([f"{third}재무상태표"], *_OWN_ASSETS),
    ]
    for document in (xlsx(a=rows), _as_pdf(rows)):
        fx = read(document)
        assert "2025" not in amounts(fx, "net_income") and "2025" not in amounts(fx, "payables")
        assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
        assert amounts(fx, "total_assets") == {"2025": 2000, "2024": 1800}
        assert fx.warnings


def test_cash_flow_chapter_covers_its_sections_and_not_the_next_chapter() -> None:
    rows: Rows = [
        *(["1. 현금흐름표"], ["가. 영업활동"], WON, _YEARS, ["매출채권", 30, 20]),
        *(["나. 투자활동"], WON, _YEARS, ["재고자산", 10, 20]),
        *(["2. 재무상태"], WON, _YEARS, ["매출채권", 210, 180]),
    ]
    for document in (xlsx(a=rows), _as_pdf(rows)):
        fx = read(document)
        assert amounts(fx, "receivables") == {"2025": 210, "2024": 180}
        assert not amounts(fx, "inventories") and told(fx, "변동액을 적은")


def test_own_title_inside_a_competitor_chapter_is_read() -> None:
    rows: Rows = [
        *(["1. 경쟁사 비교"], ["가. 당사 재무현황"], *_OWN),
        *(["나. 재무상태표"], *_OTHER_DEBT, ["2. 재무상태표"], *_OWN_ASSETS),
    ]
    fx = read(xlsx(a=rows))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert amounts(fx, "total_assets") == {"2025": 2000, "2024": 1800}
    assert not amounts(fx, "payables")


def test_unnumbered_chapter_mark_is_told_when_its_end_is_unclear() -> None:
    for chapter in ("경쟁사 현황", "2025년 3분기 실적"):
        rows: Rows = [["손익계산서"], *_OWN, [chapter], ["개요를 적는다."], ["재무현황"], *_OTHERS]
        fx = read(xlsx(a=rows))
        assert "2025" not in amounts(fx, "net_income") or told(fx, chapter)


@pytest.mark.parametrize("mark", ["", "□ "])
@pytest.mark.parametrize("name", ["투자 계획", "향후 계획", "자금 계획"])
def test_plan_section_does_not_make_the_next_statement_a_forecast(name: str, mark: str) -> None:
    rows: Rows = [
        *([f"{mark}{name}"], ["시설투자를 확대할 예정이다."], [f"{mark}손익계산서"], *_OWN),
        *([f"{mark}재무상태표"], *_OWN_ASSETS),
    ]
    for document in (xlsx(a=rows), _as_pdf(rows)):
        fx = read(document)
        assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
        assert amounts(fx, "total_assets") == {"2025": 2000, "2024": 1800}


# ----- 달이 적힌 줄이 모두 표의 기간은 아니다 --------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "2025년 9월 유상증자 실시",
        "2025년 9월 신공장 가동",
        "2025년 5월 법인 전환",
        "연구기간 : 2025.04 ~ 2025.12",
        "사업기간: 2025년 4월 ~ 2025년 12월",
        "상시 종업원 23명(2025년 9월)",
    ],
)
def test_history_line_does_not_date_the_statements_below(line: str) -> None:
    fx = read(xlsx(a=[["1. 개요"], [line], ["2. 재무현황"], *_OWN]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200} and fx.warnings == []
    fx = read(xlsx(a=[[line], *_OWN]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}


def test_unclear_month_line_is_quoted_and_the_years_are_kept() -> None:
    line = "2025년 9월 매출 100억 돌파"
    fx = read(xlsx(a=[[line], *_OWN]))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200} and told(fx, line)
    fx = read(xlsx(a=[["1. 개요"], [line], ["2. 손익계산서"], *_OWN]))
    assert not told(fx, line)


# ----- 단위와 PDF 글줄의 제목 -------------------------------------------------------


@pytest.mark.parametrize(
    "unit",
    [
        "(단위: 백만원, 주당이익: 원)",
        "(단위: 백만원, 주당순이익 원)",
        "(단위: 백만원, 단 주당손익은 원)",
        "(단위: 백만원, 1주당 원)",
        "(단위: KRW, 백만원)",
        "(단위: ₩, 백만원)",
        "(단위: KRW/백만원)",
    ],
)
def test_main_unit_beside_a_per_share_unit_or_a_currency(unit: str) -> None:
    other: Rows = [["주석"], ["(단위: 천원)"], _YEARS, ["감가상각비", 77, 71]]
    fx = read(xlsx(a=[["손익계산서"], [unit], _YEARS, ["매출액", 1500, 1200], *other]))
    assert revenue(fx) == 1500


@pytest.mark.parametrize("lead", ["계 정 과 목", "계 정 명", "계 정"])
@pytest.mark.parametrize("years", ["2025년 2024년", "2025 2024", "FY2025 FY2024"])
def test_letter_spaced_account_heading(lead: str, years: str) -> None:
    fx = read(pdf("손익계산서", "(단위: 백만원)", f"{lead} {years}", "매출액 1,500 1,200"))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}


@pytest.mark.parametrize("rate", ["YoY", "전년대비", "전년비", "전기대비", "% 증감"])
def test_rate_in_a_blank_year_is_refused_under_every_heading(rate: str) -> None:
    full = ["매출액 150,000 120,000 25", "매출원가 90,000 72,000 25"]
    head = ("(단위: 백만원)", f"과목 2025년 2024년 {rate}")
    for row in ("이자비용 3,000 100", "이자비용 3,000 △100", "이자비용 3,000 25"):
        fx = read(pdf(*head, *full, row))
        assert amounts(fx, "revenue") == {"2025": 150_000, "2024": 120_000}
        assert not amounts(fx, "interest_expense") and told(fx, row)


def test_note_number_and_a_full_decrease_are_not_two_years() -> None:
    row = "감가상각비 13 18,288 △100.0%"
    head = ("(단위: 백만원)", "과목 주석 2025년 2024년 전년대비")
    fx = read(pdf(*head, "매출액 4 150,000 120,000 25.0%", row))
    assert "2025" not in amounts(fx, "depreciation") and told(fx, row)


def test_small_number_beside_a_remark_column_is_told() -> None:
    row = "이자비용 320 21"
    lines = ["매출액 15,000 12,000 주5", "매출원가 9,000 7,200", row]
    assert told(read(pdf("(단위: 백만원)", "과목 2025년 2024년 비고", *lines)), row)


@pytest.mark.parametrize(
    "heads",
    [
        ("구분 2024년 2025년 2026년", "(실적) (실적) (추정)"),
        ("실적 실적 추정", "구분 2024년 2025년 2026년"),
        ("구분 2024년 2025년 2026년", "결산 결산 계획"),
    ],
)
def test_actual_and_estimate_line_beside_the_years(heads: tuple[str, str]) -> None:
    fx = read(pdf("(단위: 백만원)", *heads, "매출액 1,200 1,500 1,900"))
    found = amounts(fx, "revenue")
    assert found["2024"] == 1200 and found["2025"] == 1500 and "2026" not in found
    assert 1900 in found.values()


@pytest.mark.parametrize(
    "heads",
    [
        ("2025년", "구분 1분기 2분기 3분기 4분기 연간"),
        ("구분 2025년", "1분기 2분기 3분기 4분기 합계"),
        ("구분 1분기 2분기 3분기 4분기 2025년",),
        ("구분 1Q 2Q 3Q 4Q 2025",),
    ],
)
def test_quarters_with_a_year_total(heads: tuple[str, ...]) -> None:
    fx = read(pdf("(단위: 백만원)", *heads, "매출액 300 350 400 450 1,500"))
    found = amounts(fx, "revenue")
    assert found["2025"] == 1500 and sorted(found.values()) == [300, 350, 400, 450, 1500]


@pytest.mark.parametrize(
    "lines",
    [
        ("회사명 (주)가나다", "손익계산서", "회사명 : (주)가나다"),
        ("우리는 주식회사 가나다의 재무제표를 감사하였습니다.", "주식회사 가나다", "손익계산서"),
        ("NICE평가정보 재무제표",),
    ],
)
def test_ordinary_lines_give_no_doubt(lines: tuple[str, ...]) -> None:
    table = ("(단위: 백만원)", "과목 2025년 2024년")
    end = "별첨 주석은 본 재무제표의 일부입니다."
    first = (*lines, *table, "매출액 1,500 1,200", end)
    fx = read(pdf(*first, "재무상태표", *table, "자산총계 2,000 1,800", end))
    assert amounts(fx, "revenue") == {"2025": 1500, "2024": 1200}
    assert not told(fx, "가정") and not told(fx, "회사") and not told(fx, "일부")


HEAD = ("구분", "2025년", "2024년")
SALES = ("매출액", "1,500,000", "1,200,000")
OTHER = (HEAD, ("감가상각비", "77,000", "71,000"))
PLAIN = {"2025": 1500000, "2024": 1200000}


def lines_and_rows(kind: str, *rows: str | tuple[str, ...]) -> Document:
    """같은 내용을 글줄로 된 PDF나 칸이 있는 시트로 만든다."""
    cells = [(r,) if isinstance(r, str) else r for r in rows]
    if kind == "pdf":
        return pdf(*(" ".join(c for c in row if c) for row in cells))
    return xlsx(Sheet1=[list(row) for row in cells])


KINDS = pytest.mark.parametrize("kind", ["xlsx", "pdf"])


@pytest.mark.parametrize("unit", [("", "(단위: 천원)"), ("(단위: 천원)", ""), ("", "단위 : 천원")])
@pytest.mark.parametrize(
    "title", ["추정 재무제표", "2025년 3분기 재무현황", "5. 추정 손익", "2025년 상반기 손익계산서"]
)
def test_title_with_the_unit_in_the_same_row(title: str, unit: tuple[str, str]) -> None:
    fx = read(xlsx(Sheet1=[[title, *unit], list(HEAD), list(SALES)]))
    found = amounts(fx, "revenue")
    assert sorted(found.values()) == [1200000, 1500000] and "2025" not in found
    rows = [[title.replace("추정", "경쟁사"), *unit], list(HEAD), list(SALES)]
    if "추정" in title:
        assert not amounts(read(xlsx(Sheet1=rows)), "revenue")


@KINDS
@pytest.mark.parametrize(
    "title",
    [
        "재무현황 - 추정",
        "가나다(주) 재무제표 - 2025년 3분기",
        "추정 재무제표 1",
        "재무현황(25.09)",
        "재무현황 2025.09",
        "25.09 손익현황",
        "재무현황 (기준일: 2025.09.30)",
        "요약 재무현황 (2025.09)",
        "추정 재무제표(2024~2025)",
    ],
)
def test_marks_at_the_end_of_a_title(kind: str, title: str) -> None:
    fx = read(lines_and_rows(kind, title, "(단위: 천원)", HEAD, SALES))
    found = amounts(fx, "revenue")
    assert 1500000 in found.values() and "2025" not in found


@KINDS
@pytest.mark.parametrize("title", ["경쟁사 현황 - 한빛전자", "5. 경쟁사 현황 1", "경쟁사 현황 ①"])
def test_other_company_in_a_title_with_a_dash_or_a_number(kind: str, title: str) -> None:
    own = ("4. 재무현황", "(단위: 천원)", HEAD, SALES)
    fx = read(lines_and_rows(kind, *own, title, "(단위: 천원)", *OTHER))
    assert amounts(fx, "revenue") == PLAIN and not amounts(fx, "depreciation")


@KINDS
@pytest.mark.parametrize("chapter", ["3. 사업계획", "Ⅲ. 사업화 계획", "□ 사업계획", "사업계획"])
@pytest.mark.parametrize("between", ["당사는 매출 확대를 기대하고 있다.", "아래 표와 같다."])
def test_plan_chapter_lasts_through_sentences(kind: str, chapter: str, between: str) -> None:
    head = ("구분", "2025년", "2026년")
    rows = (chapter, between, "가. 손익계산서", "(단위: 천원)", head, SALES)
    fx = read(lines_and_rows(kind, *rows))
    assert told(fx, "계획") and "2026" not in amounts(fx, "revenue")


@KINDS
@pytest.mark.parametrize("chapter", ["4. 재무계획", "4. 자금 계획", "Ⅴ. 재무추정", "□ 추정"])
@pytest.mark.parametrize(
    "title", ["가. 최근 2개년 재무현황", "가. 과거 실적", "가. 당사 재무현황", "가. 결산 현황"]
)
def test_actual_heading_in_a_forecast_chapter(kind: str, chapter: str, title: str) -> None:
    fx = read(lines_and_rows(kind, chapter, title, "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN
    neutral = read(lines_and_rows(kind, chapter, "가. 손익계산서", "(단위: 천원)", HEAD, SALES))
    # 끝난 해만 적힌 표이면 값은 두고 장의 이름을 알린다. 끝나지 않은 해가 있으면 추정한 값이다
    assert amounts(neutral, "revenue") == PLAIN
    assert told(neutral, chapter.split(" ", 1)[1], "추정하거나 계획한 값")
    head = ("구분", "2099년", "2025년")
    later = read(lines_and_rows(kind, chapter, title, "(단위: 천원)", head, SALES))
    assert not {"2099", "2025"} & set(amounts(later, "revenue"))
    assert told(later, chapter.split(" ", 1)[1], "끝난 해의 값도")


@KINDS
@pytest.mark.parametrize("mark", ["- ", "• ", "· ", ""])
def test_later_tables_of_a_forecast_chapter_keep_the_mark(kind: str, mark: str) -> None:
    first = (f"{mark}비용 현황", "(단위: 천원)", *OTHER)
    second = (f"{mark}손익 현황", "(단위: 천원)", HEAD, SALES)
    after = ("□ 재무상태표", "(단위: 천원)", HEAD, ("자산총계", "2,500,000", "2,300,000"))
    fx = read(lines_and_rows(kind, "□ 추정 재무제표", *first, *second, *after))
    assert "2025" not in amounts(fx, "revenue") and "2025" not in amounts(fx, "depreciation")
    assert told(fx, "추정 재무제표") and amounts(fx, "total_assets")["2025"] == 2500000


@KINDS
@pytest.mark.parametrize(
    "title",
    [
        "[붙임 1] 재무제표",
        "별첨 1. 재무제표",
        "※ 별첨: 재무제표",
        "부록",
        "참고자료",
        "표준재무제표증명",
        "<표 2> 당사 재무현황",
        "(1) 당사 재무현황",
        "당사",
    ],
)
@pytest.mark.parametrize("chapter", ["5. 매출 추정", "5. 경쟁사 현황"])
def test_titles_that_end_the_marks(kind: str, chapter: str, title: str) -> None:
    before = (chapter, "(단위: 천원)", *OTHER)
    fx = read(lines_and_rows(kind, *before, title, "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN and "2025" not in amounts(fx, "depreciation")


@KINDS
@pytest.mark.parametrize(
    "heads",
    [
        ("제2장 재무추정", "제1절 비용 추정", "제2절 원가 추정", "제3장 재무현황"),
        ("2. 경쟁사 현황", "가. 한빛전자", "나. 두리정밀", "2. 재무현황"),
        ("□ 재무추정", "○ 비용 추정", "○ 원가 추정", "□ 재무현황"),
    ],
)
def test_heading_of_the_same_or_a_higher_level(kind: str, heads: tuple[str, ...]) -> None:
    chapter, one, two, own = heads
    table = ("(단위: 천원)", *OTHER)
    rows = (chapter, one, *table, two, *table, own, "(단위: 천원)", HEAD, SALES)
    fx = read(lines_and_rows(kind, *rows))
    assert amounts(fx, "revenue") == PLAIN and "2025" not in amounts(fx, "depreciation")


@KINDS
@pytest.mark.parametrize("fact", ["○ 주요 경쟁사 : 한빛전자", "- 자회사 : 한빛테크"])
@pytest.mark.parametrize("title", ["□ 재무현황", "□ 손익계산서"])
def test_fact_line_is_not_a_mark(kind: str, fact: str, title: str) -> None:
    before = ("□ 회사 개요", "- 설립일 : 2015.03.02", fact)
    fx = read(lines_and_rows(kind, *before, title, "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN and not told(fx, "표시 아래에")


@KINDS
@pytest.mark.parametrize("title", ["재무현황", "요약 재무현황", "손익계산서"])
@pytest.mark.parametrize("section", ["2) 경쟁사 현황", "경쟁사 현황"])
def test_own_statement_after_a_list_of_competitors(kind: str, section: str, title: str) -> None:
    names = (("기업명", "주요제품", "소재지"), ("한빛전자", "센서", "대전"))
    fx = read(lines_and_rows(kind, section, *names, title, "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN and told(fx, "경쟁사 현황")


@KINDS
@pytest.mark.parametrize(
    "line",
    [
        "향후 3년간 매출 100억원 예상",
        "2026년 추정 매출액 20억원",
        "· 2027년 매출 50억원 달성 목표",
        "- 추정 기간 : 5년",
        "시장규모 3,900억원(2025년 추정)",
    ],
)
@pytest.mark.parametrize("title", ["손익계산서", ""])
def test_line_with_a_forecast_is_not_a_title(kind: str, line: str, title: str) -> None:
    named = (title,) if title else ()
    fx = read(lines_and_rows(kind, "회사 개요", line, *named, "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN


@pytest.mark.parametrize("copied", [False, True])
@pytest.mark.parametrize(
    "names", [("계획", "실적"), ("실적", "목표"), ("추정", "실적"), ("예산", "결산")]
)
def test_plan_rows_below_an_account(names: tuple[str, str], copied: bool) -> None:
    rows: list[list[str]] = [["(단위: 천원)"], ["구분", "", "2025년", "2024년"]]
    for account, amount in (("매출액", 1500), ("매출원가", 900)):
        for n, name in enumerate(names):
            size = amount if name in ("실적", "결산") else amount + 300
            first = account if copied or n == 0 else ""
            rows.append([first, name, f"{size:,},000", f"{size - 100:,},000"])
    fx = read(xlsx(Sheet1=rows))
    assert amounts(fx, "revenue") == {"2025": 1500000, "2024": 1400000}
    assert amounts(fx, "cogs") == {"2025": 900000, "2024": 800000}


@pytest.mark.parametrize("last", ["연간", ""])
def test_half_year_rows_below_an_account(last: str) -> None:
    rows = [["(단위: 천원)"], ["구분", "", "2025년", "2024년"]]
    rows += [["매출액", "상반기", "600,000", "500,000"], ["", "하반기", "900,000", "700,000"]]
    rows += [["", last, "1,500,000", "1,200,000"]] if last else []
    fx = read(xlsx(Sheet1=rows))
    assert amounts(fx, "revenue") == (PLAIN if last else {}) and (last or told(fx, "상반기"))


@KINDS
@pytest.mark.parametrize(
    "title",
    ["1. 수요기업 재무현황", "공동연구기관 재무현황", "특수관계자와의 거래", "주요 거래처 현황"],
)
@pytest.mark.parametrize("first", [True, False])
def test_table_of_another_party_is_told(kind: str, title: str, first: bool) -> None:
    table = (title, "(단위: 천원)", HEAD, ("매출채권", "5,000", "4,000"))
    own = ("2. 재무현황", "(단위: 천원)", HEAD, SALES)
    fx = read(lines_and_rows(kind, *((*table, *own) if first else (*own, *table))))
    assert amounts(fx, "revenue") == PLAIN and told(fx, title.split(". ")[-1])


def test_short_names_of_equity_and_net_income() -> None:
    rows = (HEAD, SALES, ("순이익", "130,000", "90,000"), ("자기자본", "1,300,000", "1,150,000"))
    fx = read(lines_and_rows("pdf", "(단위: 천원)", *rows))
    assert amounts(fx, "net_income")["2025"] == 130000
    assert amounts(fx, "total_equity")["2025"] == 1300000


@pytest.mark.parametrize(
    ("head", "full", "row"),
    [
        ("구분 2025년 2024년 증감", "매출액 152.3 121.8 25.0", "감가상각비 4.5 100.0"),
        (
            "구분 2025년 증감 2024년 증감 2023년",
            "매출액 152.3 25.0 121.8 21.3 100.4",
            "감가상각비 4.5 12.5 4.0 100.0",
        ),
        (
            "구분 주석 2025년 2024년 2023년 증감액 증감",
            "매출액 4 152.3 121.8 100.4 30.5 25.0",
            "감가상각비 7 45.0 40.0 5.0 12.5",
        ),
    ],
)
def test_rate_or_change_in_the_place_of_a_blank_year(head: str, full: str, row: str) -> None:
    fx = read(pdf("(단위: 억원)", head, full, row))
    assert amounts(fx, "revenue")["2025"] == 152.3
    assert not amounts(fx, "depreciation") and told(fx, row)


@pytest.mark.parametrize(
    ("first", "row"),
    [
        ("판매비와", "관리비 400,000 330,000"),
        ("감가상각비", "45,000 40,000"),
        ("계속영업", "영업이익 9,000 1,000"),
        ("비", "유동자산 1,800,000 1,700,000"),
    ],
)
def test_name_broken_over_two_lines_is_refused(first: str, row: str) -> None:
    fx = read(pdf("(단위: 천원)", " ".join(HEAD), " ".join(SALES), first, row))
    assert {v.account for v in fx.values} == {"revenue"} and told(fx, row)


@KINDS
@pytest.mark.parametrize("between", ["(단위: 천원)", "제10기 2025.01.01 ~ 2025.12.31"])
def test_years_of_a_staff_table_are_not_the_years_of_the_statement(kind: str, between: str) -> None:
    staff = ("2. 인력 현황", ("구분", "2024년", "2023년"), ("연구직", "10", "8"))
    head = ("과목", "당기", "전기")
    fx = read(lines_and_rows(kind, *staff, "3. 재무현황", between, "(단위: 천원)", head, SALES))
    assert "2023" not in amounts(fx, "revenue")
    terms = {"당기": 1500000, "전기": 1200000}  # 해를 알 수 없으면 적힌 이름 그대로 둔다
    assert amounts(fx, "revenue") == (PLAIN if "2025" in between else terms)


@KINDS
@pytest.mark.parametrize(
    "above",
    [
        (("구분", "1분기", "2분기", "3분기"), ("수주액", "100", "200", "300")),
        (("제품", "2025년(E)", "2024년"), ("센서", "500", "400")),
        (("항목", "현재", "목표"), ("정밀도", "90", "95")),
        (("구분", "2025년", "2024년", "업종평균"), ("부채비율", "92.3", "100.0", "120.5")),
    ],
)
def test_columns_of_the_table_above_do_not_reach_the_statement(
    kind: str, above: tuple[tuple[str, ...], ...]
) -> None:
    rows = ("1. 주요 지표", *above, "2. 재무현황", "(단위: 천원)", HEAD, SALES)
    assert amounts(read(lines_and_rows(kind, *rows)), "revenue") == PLAIN


@pytest.mark.parametrize(
    "above",
    [
        ("2. 주주 현황", "주주명 주식수 지분율", "홍길동 60,000 60.0%"),
        (
            "2. 재무비율 분석",
            "구분 2025년 2024년",
            "부채비율 92.3% 100.0%",
            "유동비율 140.0% 133.3%",
        ),
    ],
)
def test_small_statement_after_a_table_of_rates(above: tuple[str, ...]) -> None:
    rows = ("과목 2023년 2024년 2025년", "매출액 9.4 22.8 25.3", "영업이익 1.0 2.0 2.9")
    fx = read(pdf("1. 회사 개요", *above, "3. 재무제표", "(단위: 억원)", *rows))
    assert amounts(fx, "revenue") == {"2023": 9.4, "2024": 22.8, "2025": 25.3}


@KINDS
@pytest.mark.parametrize(
    "title",
    ["- 2025년 상반기 실적", "① 2025년 추정 손익계산서", "2024~2025년 자회사 손익계산서"],
)
def test_title_that_starts_with_a_bullet_and_a_year(kind: str, title: str) -> None:
    fx = read(lines_and_rows(kind, title, "(단위: 천원)", HEAD, SALES))
    assert "2025" not in amounts(fx, "revenue")


@KINDS
@pytest.mark.parametrize("title", ["손익계산서(2024~2025)", "2024~2025년 요약 손익계산서"])
def test_range_of_years_in_a_title_is_not_a_part_of_a_year(kind: str, title: str) -> None:
    fx = read(lines_and_rows(kind, title, "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN


@KINDS
def test_month_in_only_one_column_is_a_part_of_a_year(kind: str) -> None:
    head, row = ("구분", "2023년", "2024년", "2025년 9월"), ("매출액", "1,000", "1,200", "700")
    fx = read(lines_and_rows(kind, "(단위: 천원)", head, row))
    found = amounts(fx, "revenue")
    assert "2025" not in found and found["2023"] == 1000 and found["2024"] == 1200


@KINDS
@pytest.mark.parametrize("title", ["가. 당사 손익계산서", "가. 영업실적", "[별첨] 손익계산서"])
def test_unclosed_years_in_a_forecast_chapter_are_forecasts(kind: str, title: str) -> None:
    head, row = ("구분", "2025년", "2099년"), ("매출액", "2,000,000", "2,400,000")
    fx = read(lines_and_rows(kind, "5. 추정 재무제표", title, "(단위: 천원)", head, row))
    assert not {"2025", "2099"} & set(amounts(fx, "revenue"))


@KINDS
def test_mixed_chapter_keeps_the_closed_years(kind: str) -> None:
    rows = ("5. 재무현황 및 전망", "가. 재무현황", "(단위: 천원)", HEAD, SALES)
    assert amounts(read(lines_and_rows(kind, *rows)), "revenue") == PLAIN


@KINDS
def test_plain_word_recent_does_not_hide_the_forecast_chapter(kind: str) -> None:
    line = "아래 표는 최근 2년간의 주요 수치를 정리한 것이다."
    rows = ("5. 재무추정", line, "가. 손익계산서", "(단위: 천원)", HEAD, SALES)
    fx = read(lines_and_rows(kind, *rows))
    assert "2025" not in amounts(fx, "revenue") or told(fx, "재무추정")


@KINDS
def test_sentence_about_a_plan_does_not_mark_the_statement(kind: str) -> None:
    line = "향후 투자 계획은 다음 장에서 설명한다."
    fx = read(lines_and_rows(kind, line, "손익계산서", "(단위: 천원)", HEAD, SALES))
    assert amounts(fx, "revenue") == PLAIN


@KINDS
def test_comparison_with_the_applicant_is_still_the_competitor(kind: str) -> None:
    title = "가. 당사와의 비교"
    fx = read(lines_and_rows(kind, "5. 경쟁사 현황", title, "(단위: 천원)", HEAD, SALES))
    assert not amounts(fx, "revenue") and fx.warnings


@KINDS
def test_own_statement_after_a_competitor_statement_wins(kind: str) -> None:
    rival = ("경쟁사 현황", "한빛전자", "회사 개요", ("구분", "내용"), ("설립일", "2010.1.1"))
    sold = ("매출액", "7,700,000", "7,100,000")
    rows = (
        *rival,
        "손익계산서",
        "(단위: 천원)",
        HEAD,
        sold,
        "재무현황",
        "(단위: 천원)",
        HEAD,
        SALES,
    )
    fx = read(lines_and_rows(kind, *rows))
    assert amounts(fx, "revenue") == PLAIN and fx.warnings


@KINDS
@pytest.mark.parametrize("chapter", ["Ⅳ. 재무계획", "4. 매출액 추정"])
def test_mark_on_the_last_column_leaves_the_closed_years(kind: str, chapter: str) -> None:
    head, row = ("구분", "2024년", "2025년", "2099년(E)"), ("매출액", "1,200", "1,500", "1,900")
    found = amounts(read(lines_and_rows(kind, chapter, "(단위: 천원)", head, row)), "revenue")
    assert found["2024"] == 1200 and found["2025"] == 1500 and "2099" not in found


def test_bulleted_fact_with_an_amount_is_not_a_title() -> None:
    line = "- 2025년 상반기 매출 700,000천원 달성"
    fx = read(pdf(line, "손익계산서", "(단위: 천원)", " ".join(HEAD), " ".join(SALES)))
    assert amounts(fx, "revenue") == PLAIN
