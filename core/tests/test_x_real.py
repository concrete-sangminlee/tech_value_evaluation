"""실제 감사보고서와 사업보고서에서 만난 모양. 회사와 금액은 모두 지어낸 것이다."""

from __future__ import annotations

import pytest

from tests.test_x_fin import amounts, pdf, read, suggest, told
from tve_core.documents import ingest
from tve_core.documents.parsers import _FILLED_GAP, _hidden_spaces
from tve_core.documents.safety import UnreadableDocumentError
from tve_core.financials import FinancialExtract
from tve_core.financials.accounts import with_particle

from .builders import make_hwpx, make_pdf, make_xlsx

HEAD = "과 목 주석 제 5(당) 기 제 4(전) 기"
SPAN = (
    "제 5(당) 기 2025년 1월 1일부터 2025년 12월 31일까지",
    "제 4(전) 기 2024년 1월 1일부터 2024년 12월 31일까지",
)
INCOME = (
    "Ⅰ. 매출액 22,23 9,000,000,000 8,000,000,000",
    "Ⅱ. 매출원가 27,30 (6,000,000,000) (5,500,000,000)",
    "Ⅲ. 매출총이익 3,000,000,000 2,500,000,000",
    "Ⅳ. 판매비와관리비 24,27 (1,000,000,000) (900,000,000)",
    "Ⅴ. 영업이익 2,000,000,000 1,600,000,000",
)
BALANCE = (
    "Ⅰ. 유동자산 4,000,000,000 3,500,000,000",
    "자 산 총 계 9,000,000,000 8,000,000,000",
    "Ⅰ. 유동부채 2,000,000,000 1,900,000,000",
    "부 채 총 계 5,000,000,000 4,500,000,000",
    "자 본 총 계 4,000,000,000 3,500,000,000",
)


def note(n: int, *rows: str) -> tuple[str, ...]:
    return (f"{n}. 주석 {n}", "(단위: 천원)", "구 분 당기 전기", *rows)


def report(*notes: str, company: str = "주식회사 가나다") -> FinancialExtract:
    """주석이 많은 감사보고서."""
    many = [line for n in range(1, 17) for line in note(n, f"이자비용 {n},000 {n},100")]
    unit = f"{company} (단위: 원)"
    return read(
        pdf(
            "재 무 상 태 표",
            "제 5(당) 기 2025년 12월 31일 현재",
            "제 4(전) 기 2024년 12월 31일 현재",
            *(unit, HEAD, *BALANCE),
            "포 괄 손 익 계 산 서",
            *(*SPAN, unit, HEAD, *INCOME),
            *(*many, *notes),
        )
    )


def test_cost_in_a_note_does_not_replace_the_statement() -> None:
    fx = report(
        "상기의 손익은 다음의 항목으로 인식하였습니다.", *note(30, "매출원가 72,966 62,006")
    )
    cost = fx.get("cogs", "2025")
    assert cost is not None and cost.value == 6_000_000_000
    assert suggest(fx).ratios["cogs_ratio"].value == pytest.approx(6 / 9)


def test_parentheses_need_no_warning_when_the_profit_adds_up() -> None:
    assert not told(report(), "양수로 읽었습니다")


def test_cost_missing_in_the_statement_is_not_filled_from_a_note() -> None:
    rows = [r for r in INCOME if "매출원가" not in r]
    lines = ("손익계산서", *SPAN, "(단위: 원)", HEAD, *rows)
    fx = read(
        pdf(*lines, "30. 퇴직급여", "(단위: 천원)", "구 분 당기 전기", "매출원가 72,966 62,006")
    )
    assert not amounts(fx, "cogs") and told(fx, "매출원가", "일부")


def test_depreciation_of_the_whole_company_is_used() -> None:
    share = ("28. 판매비와관리비", *note(28, "감가상각비 317,745 316,494")[1:])
    whole = ("29. 비용의 성격별 분류", *note(29, "감가상각비 988,734 926,215")[1:])
    fx = report(*share, *whole)
    assert amounts(fx, "depreciation") == {"2025": 988734, "2024": 926215}


def test_only_a_share_of_depreciation_is_told() -> None:
    fx = report("28. 판매비와관리비", *note(28, "감가상각비 317,745 316,494")[1:])
    assert amounts(fx, "depreciation")["2025"] == 317745
    assert told(fx, "감가상각비", "든 몫만")


def test_years_of_the_notes_come_from_the_statement() -> None:
    assert set(report().periods) == {"2025", "2024"}


def test_statement_of_a_company_and_its_subsidiaries_is_its_own() -> None:
    fx = report(company="가나다 주식회사와 그 종속기업")
    assert amounts(fx, "revenue")["2025"] == 9_000_000_000


def test_wrapped_row_of_investments_is_not_a_title() -> None:
    rows = (*BALANCE[:1], "8. 종속기업, 공동기업 및", "13 27,711,998 26,011,646", "관계기업투자")
    fx = read(pdf("재무상태표", "(단위: 원)", "과목 주석 2025년 2024년", *rows, *BALANCE[1:]))
    assert amounts(fx, "total_equity")["2025"] == 4_000_000_000


def test_statement_after_the_consolidated_one_is_separate() -> None:
    lines = ("(단위: 원)", "과목 2025년 2024년")
    own = ("매출액 5,000,000,000 4,000,000,000", "영업이익 900,000,000 800,000,000")
    both = ("2-2. 연결 손익계산서", "연결 손익계산서", *lines, *INCOME[::4])
    fx = read(pdf("2. 연결재무제표", *both, "4. 재무제표", "4-2. 손익계산서", *lines, *own))
    found = amounts(fx, "revenue")
    assert found["2025 연결"] == 9_000_000_000 and found["2025 별도"] == 5_000_000_000


def test_company_without_subsidiaries_has_no_consolidated_values() -> None:
    lines = ("4-2. 손익계산서", "(단위: 원)", "과목 2025년 2024년", *INCOME[::4])
    fx = read(pdf("2. 연결재무제표", "- 해당사항 없음", "4. 재무제표", *lines))
    assert set(fx.periods) == {"2025", "2024"}


def test_index_line_is_not_a_title() -> None:
    lines = ("손익계산서", "(단위: 원)", "과목 2025년 2024년", *INCOME[::4])
    fx = read(pdf("1. 계열회사 현황(상세)" + "." * 30 + "26", *lines))
    assert amounts(fx, "revenue")["2025"] == 9_000_000_000 and not told(fx, "계열회사")


def test_balance_sheet_goes_on_to_the_next_page_with_its_unit() -> None:
    head = "구분 주석 2025년 2024년"
    first = ("재무상태표", "(단위: 원)", head, *BALANCE[:4])
    second = ("자본", head, BALANCE[4])
    income = ("손익계산서", "(단위: 천원)", head, "매출액 9,000,000 8,000,000")
    fx = read(ingest(make_pdf([list(first), list(second), list(income)]), "재무제표.pdf"))
    equity = fx.get("total_equity", "2025")
    assert equity is not None and equity.unit is not None and equity.unit.value == "원"


def test_assets_and_liabilities_side_by_side() -> None:
    fx = read(
        pdf(
            "제 50 기 결 산 공 고",
            "재 무 상 태 표",
            "2025년 12월 31일 현재 (단위: 원)",
            "계 정 과 목 금 액 계 정 과 목 금 액",
            "자 산 부 채",
            "Ⅰ 유 동 자 산 141,456,426,751 Ⅰ 유 동 부 채 88,072,268,135",
            "2.매 출 채 권 807,566,453 3.미 지 급 비 용 2,520,459,641",
            "5.선 급 금 32,688,208",
            "2.장 기 투 자 증 권 33,137,272,219 부 채 총 계 176,392,649,550",
            "자 본 총 계 749,806,307,884",
            "자 산 총 계 926,198,957,434 부 채 와 자 본 총 계 926,198,957,434",
            "위와같이 공고함. 2026 年 3 月 31 日",
        )
    )
    read_values = {v.account: v.value for v in fx.values}
    assert read_values["current_assets"] == 141456426751
    assert read_values["current_liabilities"] == 88072268135
    assert read_values["receivables"] == 807566453
    assert read_values["total_assets"] == 926198957434
    assert read_values["total_liabilities"] == 176392649550
    assert read_values["total_equity"] == 749806307884


@pytest.mark.parametrize(
    ("drawn", "plain"),
    [
        ("Ⅰ.…유…동…자…산 2,418 2,246", "Ⅰ. 유 동 자 산 2,418 2,246"),
        ("과………목 2024년 2023년", "과 목 2024년 2023년"),
        ("매출이 늘었다…", "매출이 늘었다…"),
    ],
)
def test_gaps_drawn_with_dots(drawn: str, plain: str) -> None:
    assert _FILLED_GAP.sub(" ", drawn) == plain


def test_basis_written_without_a_space_after_summary() -> None:
    head = ("(단위: 원)", "과목 2025년 2024년")
    own = ("매출액 5,000,000,000 4,000,000,000", "영업이익 900,000,000 800,000,000")
    both = ("가. 요약연결재무정보", *head, *INCOME[::4], "나. 요약별도재무정보", *head, *own)
    found = amounts(read(pdf("1. 요약재무정보", *both)), "revenue")
    assert found["2025 연결"] == 9_000_000_000 and found["2025 별도"] == 5_000_000_000


@pytest.mark.parametrize("cut", [2, 3, 4])
@pytest.mark.parametrize("again", [True, False])
@pytest.mark.parametrize("title", ["손익계산서", "1. 회사 개요"])
def test_income_statement_goes_on_to_the_next_page(cut: int, again: bool, title: str) -> None:
    head = [title, "손익계산서", "(단위: 원)", "과목 2025년 2024년"]
    rows = [r.replace(" 22,23", "").replace(" 27,30", "").replace(" 24,27", "") for r in INCOME]
    second = [*(["- 7 -", head[-1]] if again else ["- 7 -"]), *rows[cut:]]
    fx = read(ingest(make_pdf([[*head, *rows[:cut]], second]), "재무제표.pdf"))
    assert amounts(fx, "operating_income")["2025"] == 2_000_000_000
    assert amounts(fx, "sga")["2025"] == 1_000_000_000


def test_side_by_side_in_a_text_file() -> None:
    rows = ("재무상태표", "2025년 12월 31일 현재,(단위: 천원)", "과목,금액,과목,금액")
    body = ('유동자산,"500,000",유동부채,"300,000"', '자산총계,"900,000",부채총계,"400,000"')
    fx = read(ingest("\n".join((*rows, *body)).encode(), "재무상태표.csv"))
    assert amounts(fx, "current_liabilities") == {"2025": 300000}
    assert amounts(fx, "total_liabilities") == {"2025": 400000}


def scaled_sheet(unit: str, number_format: str) -> FinancialExtract:
    """셀에는 원 단위로 저장하고 서식으로 줄여 보인 엑셀."""
    import io

    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    rows: list[list[object]] = [
        ["연결손익계산서"],
        [unit],
        ["구분", 2025, 2024],
        ["매출액", 7_669_524_617_938, 7_864_033_123_456],
        ["영업이익", 771_082_697_170, 495_278_000_000],
    ]
    for row in rows:
        sheet.append(row)
    for row_cells in sheet.iter_rows(min_row=4, min_col=2):
        for cell in row_cells:
            cell.number_format = number_format
    buffer = io.BytesIO()
    book.save(buffer)
    return read(ingest(buffer.getvalue(), "실적.xlsx"))


def test_amounts_are_read_as_the_sheet_shows_them() -> None:
    fx = scaled_sheet("(단위: 백만원)", "#,##0,,")
    assert amounts(fx, "revenue") == {"2025": 7669525, "2024": 7864033}
    found = suggest(fx).base_year_revenue
    assert found is not None and found.value == pytest.approx(7669525)
    assert not told(fx, "줄어 보입니다")


def test_shown_scale_that_differs_from_the_unit_is_told() -> None:
    fx = scaled_sheet("(단위: 원)", "#,##0,,")
    assert amounts(fx, "revenue")["2025"] == 7_669_524_617_938 and told(fx, "줄어 보입니다")


def test_two_periods_in_one_line() -> None:
    line = "당기(제17기)\t2024년 12월 31일 현재 전기(제16기)\t2023년 12월 31일 현재"
    head = ["과\t목", "제 17(당) 기", "", "제 16(전) 기", ""]
    rows = [head, ["Ⅰ. 유동자산", "", "33,170,374", "", "32,703,240"]]
    data = make_hwpx(["1. 재 무 상 태 표", line, "(단위:  원)"], rows)
    fx = read(ingest(data, "재무상태표.hwpx"))
    assert amounts(fx, "current_assets") == {"2024": 33170374, "2023": 32703240}


def test_sum_that_does_not_add_up_is_told() -> None:
    rows = ("매출액 23,961,422 21,255,000", "매출원가 2,363,092 19,854,000")
    fx = read(
        pdf(
            "손익계산서",
            "(단위: 천원)",
            "과목 2018년 2017년",
            *rows,
            "매출총이익 1,598,330 1,401,000",
        )
    )
    assert told(fx, "2018 매출액 23,961,422", "오타") and not told(fx, "2017 매출액")


def test_space_drawn_over_a_digit() -> None:
    def char(text: str, x0: float, x1: float) -> dict[str, object]:
        return {"text": text, "x0": x0, "x1": x1, "top": 255.7}

    chars = [char("3", 318.7, 323.4), char(" ", 318.8, 321.2), char("1", 323.5, 328.2)]
    apart = [char("3", 100.0, 104.7), char(" ", 104.7, 107.1), char("1", 140.0, 144.7)]
    assert _hidden_spaces(chars) == {(318.8, 255.7)} and not _hidden_spaces(apart)


def test_encrypted_hwpx_says_what_to_do() -> None:
    import io
    import zipfile

    buffer = io.BytesIO(make_hwpx(["재무상태표"]))
    with zipfile.ZipFile(buffer, "a") as archive:
        archive.writestr("META-INF/manifest.xml", "<m><e><encryption-data/></e></m>")
    with pytest.raises(UnreadableDocumentError, match="배포용"):
        ingest(buffer.getvalue(), "결산.hwpx")


def test_statement_and_group_in_the_first_columns() -> None:
    head = "구분,과목대분류,과목중분류,2022년,2021년"
    rows = (
        "재무상태표,자산,I. 유동자산,1730650,1514570",
        "재무상태표,자산,자산총계,12080000,9895740",
    )
    fx = read(ingest("\n".join(("(단위: 천원)", head, *rows)).encode(), "재무제표.csv"))
    assert amounts(fx, "current_assets") == {"2022": 1730650, "2021": 1514570}
    assert amounts(fx, "total_assets")["2022"] == 12080000


def test_particles_follow_the_last_letter() -> None:
    assert with_particle("매출원가", "을", "를") == "매출원가를"
    assert with_particle("영업이익", "을", "를") == "영업이익을"


@pytest.mark.parametrize(
    "line", ["손익계산서 (계속)", "(앞 쪽에서 계속)", "(주) 감사받지 않은 재무제표임"]
)
def test_line_inside_the_statement_does_not_end_it(line: str) -> None:
    rows = [r.replace(" 22,23", "").replace(" 27,30", "").replace(" 24,27", "") for r in INCOME]
    fx = read(pdf("손익계산서", "(단위: 원)", "과목 2025년 2024년", *rows[:3], line, *rows[3:]))
    assert amounts(fx, "operating_income")["2025"] == 2_000_000_000


def test_table_after_a_competitor_title_does_not_go_on_from_the_statement() -> None:
    head = ("(단위: 천원)", ["구분", "2025년", "2024년"])
    own = (["매출액", "1,500", "1,200"], ["매출원가", "900", "720"], ["영업이익", "200", "150"])
    names = ("경쟁사 현황", ["기업명", "주요제품", "설립"], ["한빛전자", "센서", "2010"])
    other = ("재무현황", *head, ["당기순이익", "600", "500"])
    rows = [[r] if isinstance(r, str) else r for r in ("손익계산서", *head, *own, *names, *other)]
    fx = read(ingest(make_xlsx({"Sheet1": rows}), "자료.xlsx"))
    assert not amounts(fx, "net_income") and amounts(fx, "revenue")["2025"] == 1500
