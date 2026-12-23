"""수식을 보존한 엑셀 내보내기.

값이 아니라 수식으로 내보내서, 평가자가 엑셀에서 입력값을 바꾸면 결과가 다시 계산되게 한다.
추정 기간의 개수(열 개수)만 구조로 고정되고, 나머지 계산은 모두 수식이다.
엔진 결과와 엑셀 재계산 결과가 같은지는 테스트(tests/test_xlsx.py)로 확인한다.

시트 구성: 요약 / 입력 / 계산 / 민감도 / 가정·경고
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .models import (
    ConclusionResult,
    CurrencyUnit,
    Methodology,
    MethodOutcome,
    OneWaySensitivity,
    SensitivityResult,
    ValuationInput,
    ValuationResult,
)
from .money import money_decimals
from .rnpv import LAUNCH
from .valuation import Evaluation, Resolved

SUMMARY, INPUT, CALC, SENSITIVITY, NOTES = "요약", "입력", "계산", "민감도", "가정·경고"
ROYALTY = "로열티공제법"
RNPV = "rNPV"
COST = "원가접근법"
MARKET = "시장접근법"
FIRST_PERIOD_COL = 3  # C열부터 추정 기간

INPUT_FILL = PatternFill("solid", fgColor="FFF4CC")
HEADER_FONT = Font(bold=True)
TITLE_FONT = Font(bold=True, size=13)

FMT_RATIO = "0.00%"
FMT_FACTOR = "0.000000"
FMT_MONEY = "#,##0.00"
FMT_YEARS = "0.00"


IN_KIND = "현물출자"
PURPOSE_LABELS = {
    "ip_collateral": "IP 담보",
    "tech_transfer": "기술이전",
    "in_kind_contribution": "현물출자",
}
METHODOLOGY_LABELS = {
    "kr-guide-2021": "2021 기술가치평가 실무가이드",
    "kr-guide-2014": "2014 기술가치평가 실무가이드",
}
STATUS_LABELS = {
    "verified": "원문 대조 완료",
    "secondary": "2차 자료로 확인",
    "unverified": "확인 필요",
    "example": "예시값 (사용 금지)",
}
CONCLUSION_LABELS = {"weighted": "가중평균", "selected": "방법 채택", "manual": "평가자 결정"}
SEVERITY_LABELS = {"error": "오류", "warning": "주의", "info": "참고"}


def ref(sheet: str, col: int, row: int) -> str:
    return f"'{sheet}'!${get_column_letter(col)}${row}"


def local(col: int, row: int) -> str:
    return f"{get_column_letter(col)}{row}"


class _KeyValues:
    """입력 시트의 라벨-값 영역 (A: 라벨, B: 값, C: 단위, D: 비고)."""

    def __init__(self, ws: Worksheet, row: int) -> None:
        self.ws = ws
        self.row = row

    def section(self, title: str) -> None:
        self.row += 1
        self.ws.cell(self.row, 1, title).font = HEADER_FONT
        self.row += 1

    def put(
        self,
        label: str,
        value: float | int | str,
        *,
        unit: str = "",
        fmt: str | None = None,
        note: str | None = None,
        is_input: bool = True,
    ) -> str:
        ws, r = self.ws, self.row
        ws.cell(r, 1, label)
        cell = ws.cell(r, 2, value)
        if fmt:
            cell.number_format = fmt
        if is_input and not (isinstance(value, str) and value.startswith("=")):
            cell.fill = INPUT_FILL
        ws.cell(r, 3, unit)
        if note:
            ws.cell(r, 4, note)
        self.row += 1
        return ref(INPUT, 2, r)


def export_xlsx(evaluation: Evaluation, path: str | Path) -> Path:
    inp, resolved, result = evaluation.input, evaluation.resolved, evaluation.result
    wb = Workbook()
    summary = wb.active
    assert summary is not None
    summary.title = SUMMARY
    ws_in = wb.create_sheet(INPUT)
    ws_calc = wb.create_sheet(CALC)
    ws_sens = wb.create_sheet(SENSITIVITY)
    ws_notes = wb.create_sheet(NOTES)

    refs = _write_inputs(ws_in, inp, resolved, result)
    totals = _write_calc(ws_calc, inp, resolved, refs)
    sheets = [summary, ws_in, ws_calc, ws_sens, ws_notes]
    if result.royalty is not None:
        ws_roy = wb.create_sheet(ROYALTY, 3)
        totals["royalty_value"] = _write_royalty(ws_roy, inp, result, refs, totals)
        sheets.append(ws_roy)
    if result.rnpv is not None:
        ws_rnpv = wb.create_sheet(RNPV, 3 + (result.royalty is not None))
        totals["rnpv_value"] = _write_rnpv(ws_rnpv, inp, result, refs, totals)
        sheets.append(ws_rnpv)
    if result.cost is not None:
        ws_cost = wb.create_sheet(COST, len(wb.sheetnames) - 2)
        totals["cost_value"] = _write_cost(ws_cost, inp, result)
        sheets.append(ws_cost)
    if result.market is not None:
        ws_mkt = wb.create_sheet(MARKET, len(wb.sheetnames) - 2)
        totals["market_value"] = _write_market(ws_mkt, inp, result)
        sheets.append(ws_mkt)
    # 외부 방법 값 칸을 현물출자 시트의 수식도 참조하므로 요약을 먼저 쓴다
    _write_summary(summary, inp, result, refs, totals)
    if result.in_kind is not None:
        ws_ik = wb.create_sheet(IN_KIND, len(wb.sheetnames) - 2)
        _write_in_kind(ws_ik, inp, result, totals)
        sheets.append(ws_ik)
    _write_sensitivity(ws_sens, result)
    _write_notes(ws_notes, result)

    for ws in sheets:
        ws.column_dimensions["A"].width = 34
        ws.column_dimensions["B"].width = 16
        ws.column_dimensions["D"].width = 16

    _apply_money_decimals(wb, inp.meta.currency_unit)
    _neutralize_user_formulas(wb, inp, result)
    # openpyxl은 수식의 계산값을 저장하지 않는다: 열 때 다시 계산하게 해 빈 셀이 보이지 않게 한다
    wb.calculation.fullCalcOnLoad = True
    out = Path(path)
    wb.save(out)
    return out


def _apply_money_decimals(wb: Workbook, unit: CurrencyUnit) -> None:
    """금액 칸의 자릿수가 보고서보다 적지 않게 한다 (억원은 소수 셋째 자리)."""
    if money_decimals(unit) <= 2:
        return
    fmt = "#,##0." + "0" * money_decimals(unit)
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.number_format == FMT_MONEY:
                    cell.number_format = fmt


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def _neutralize_user_formulas(wb: Workbook, inp: ValuationInput, result: ValuationResult) -> None:
    """수식 주입 방지: 평가명·메모 등 사용자 문자열이 '='로 시작하면 엑셀이 수식으로 읽는다.

    엔진이 만든 수식은 그대로 두고, 사용자 문자열에서 온 칸만 텍스트로 바꾼다.
    """
    risky = {
        s
        for s in _strings([inp.model_dump(mode="json"), result.model_dump(mode="json")])
        if s.lstrip().startswith("=")
    }
    if not risky:
        return
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if (
                    cell.data_type == "f"
                    and isinstance(value, str)
                    and any(value.startswith(s.lstrip()) for s in risky)
                ):
                    cell.data_type = "s"


# ---------------------------------------------------------------------------
# 입력 시트
# ---------------------------------------------------------------------------


def _write_inputs(
    ws: Worksheet, inp: ValuationInput, resolved: Resolved, result: ValuationResult
) -> dict[str, object]:
    unit = inp.meta.currency_unit.value
    ws.cell(1, 1, "입력값 — 노란 칸은 입력, 흰 칸은 수식").font = TITLE_FONT
    kv = _KeyValues(ws, 1)
    refs: dict[str, object] = {}

    kv.section("평가 정보")
    kv.put("평가명", inp.meta.name, is_input=False)
    kv.put("평가기준일", inp.meta.valuation_date.isoformat(), is_input=False)
    kv.put("금액 단위", unit, is_input=False)
    kv.put("방법론", inp.meta.methodology.value, is_input=False)

    kv.section("경제적 수명·할인 시점")
    life = result.economic_life
    refs["life"] = kv.put(
        "현금흐름 추정기간 (경제적 수명 + 사업화 준비기간)"
        if life.lead_years
        else "경제적 수명 (확정)",
        life.years + life.lead_years,
        unit="년",
        fmt=FMT_YEARS,
        note=(
            f"계산값 {life.computed_years:.4f}년"
            + (", 평가자 합의값" if life.evaluator_override else "")
            + f", 처리 방식 {life.rounding}"
        ),
    )
    refs["mid_year"] = kv.put(
        "기중 할인 여부 (1=기중, 0=기말)", 1 if inp.discounting.convention == "mid_year" else 0
    )
    refs["offset"] = kv.put(
        "평가기준일 → 첫 추정연도 시작",
        inp.meta.discount_offset,
        unit="년",
        fmt=FMT_YEARS,
        note="연말 기준일이면 0. 할인 시점에 더한다",
    )
    refs["rounding"] = life.rounding

    kv.section("기술기여도")
    industry = inp.contribution.industry_factor
    if industry.value is not None:
        industry_ref = kv.put("산업기술요소", industry.value, unit="비율", fmt=FMT_FACTOR)
    else:
        mi = kv.put(
            "최대실현 무형자산가치비율", industry.max_intangible_ratio or 0.0, fmt=FMT_FACTOR
        )
        at = kv.put("평균기술자산비율", industry.avg_tech_asset_ratio or 0.0, fmt=FMT_FACTOR)
        industry_ref = kv.put("산업기술요소", f"={mi}*{at}", unit="비율", fmt=FMT_FACTOR)

    strength_input = inp.contribution.tech_strength
    if strength_input.value is not None:
        strength_ref = kv.put("개별기술강도", strength_input.value, unit="비율", fmt=FMT_FACTOR)
    else:
        score_ranges = []
        for label, scores in (
            ("기술성 점수 (1~5점)", strength_input.technical_scores),
            ("사업성 점수 (1~5점)", strength_input.business_scores),
        ):
            r = kv.row
            ws.cell(r, 1, label)
            for i, s in enumerate(scores):
                c = ws.cell(r, 2 + i, s)
                c.fill = INPUT_FILL
            score_ranges.append(f"'{INPUT}'!$B${r}:${get_column_letter(1 + len(scores))}${r}")
            kv.row += 1
        total = "+".join(f"SUM({rng})" for rng in score_ranges)
        strength_ref = kv.put(
            "개별기술강도", f"=({total})/100", unit="비율", fmt=FMT_FACTOR, is_input=False
        )

    if inp.meta.methodology == Methodology.KR_GUIDE_2021:
        share_ref = kv.put(
            "기술의 비중", inp.contribution.tech_share or 0.0, unit="비율", fmt=FMT_FACTOR
        )
        refs["contribution"] = kv.put(
            "기술기여도",
            f"={industry_ref}*{share_ref}*{strength_ref}",
            unit="비율",
            fmt=FMT_FACTOR,
            note="산업기술요소 × 기술의 비중 × 개별기술강도",
        )
    else:
        refs["contribution"] = kv.put(
            "기술기여도",
            f"={industry_ref}*{strength_ref}",
            unit="비율",
            fmt=FMT_FACTOR,
            note="산업기술요소 × 개별기술강도",
        )

    kv.section("할인율")
    dr = inp.discount_rate
    if dr.method == "direct":
        refs["rate"] = kv.put("할인율", dr.rate or 0.0, unit="비율", fmt=FMT_RATIO)
    else:
        b = dr.buildup
        assert b is not None
        disc = result.discount_rate
        rf = kv.put("무위험이자율", b.risk_free_rate, fmt=FMT_RATIO)
        beta = kv.put("베타", b.beta, fmt="0.000")
        mrp = kv.put("시장위험프리미엄", b.market_risk_premium, fmt=FMT_RATIO)
        capm = kv.put("CAPM 자기자본비용", f"={rf}+{beta}*{mrp}", fmt=FMT_RATIO)
        size = kv.put("규모 프리미엄", b.size_premium, fmt=FMT_RATIO)
        tech = kv.put("기술사업화 위험프리미엄", b.tech_risk_premium, fmt=FMT_RATIO)
        on_equity = kv.put(
            "위험프리미엄 위치 (1=자기자본, 0=WACC)",
            1 if b.tech_risk_premium_target == "equity" else 0,
        )
        ke = kv.put("자기자본비용", f"={capm}+{size}+{tech}*{on_equity}", fmt=FMT_RATIO)
        base_kd = kv.put("기준 차입금리", b.base_cost_of_debt, fmt=FMT_RATIO)
        spread = kv.put(
            "추가위험 스프레드",
            disc.debt_spread or 0.0,
            fmt=FMT_RATIO,
            note=None
            if b.debt_spread is not None
            else f"기준표 {b.spread_table} ({b.company_size})",
        )
        tax_rate = kv.put("한계세율", b.marginal_tax_rate, fmt=FMT_RATIO)
        kd = kv.put("세후 타인자본비용", f"=({base_kd}+{spread})*(1-{tax_rate})", fmt=FMT_RATIO)
        debt = kv.put("타인자본 비중", b.debt_ratio, fmt=FMT_RATIO)
        wacc = kv.put("WACC", f"=(1-{debt})*{ke}+{debt}*{kd}", fmt=FMT_RATIO)
        refs["rate"] = kv.put("할인율", f"={wacc}+{tech}*(1-{on_equity})", fmt=FMT_RATIO)

    kv.section("법인세")
    tax = resolved.tax
    if tax.method == "flat":
        refs["tax"] = (
            "flat",
            kv.put("실효세율 (지방소득세 포함)", tax.flat_rate or 0.0, fmt=FMT_RATIO),
        )
    else:
        ws.cell(kv.row, 1, f"과세표준 구간 ({unit})").font = HEADER_FONT
        ws.cell(kv.row, 2, "하한")
        ws.cell(kv.row, 3, "상한")
        ws.cell(kv.row, 4, "세율")
        kv.row += 1
        brackets = []
        for lower, upper, rate in tax.brackets:
            r = kv.row
            for col, value in ((2, lower), (3, upper), (4, rate)):
                if value is not None:
                    c = ws.cell(r, col, value)
                    c.fill = INPUT_FILL
            ws.cell(r, 4).number_format = FMT_RATIO
            brackets.append(
                (ref(INPUT, 2, r), None if upper is None else ref(INPUT, 3, r), ref(INPUT, 4, r))
            )
            kv.row += 1
        multiplier = kv.put("지방소득세 배수", tax.local_multiplier, fmt="0.00")
        refs["tax"] = ("progressive", brackets, multiplier)

    kv.section("매출·영업 가정")
    refs["base_revenue"] = kv.put(
        "직전 연도 매출", inp.revenue.base_year_revenue, unit=unit, fmt=FMT_MONEY
    )
    refs["per_year"] = _write_year_inputs(ws, kv.row + 1, inp, resolved, refs)
    return refs


def _write_year_inputs(
    ws: Worksheet, row: int, inp: ValuationInput, resolved: Resolved, refs: dict[str, object]
) -> dict[str, list[str]]:
    periods = resolved.periods
    ws.cell(row, 1, "연도별 가정").font = HEADER_FONT
    for i, p in enumerate(periods):
        ws.cell(row, FIRST_PERIOD_COL + i, p.year).font = HEADER_FONT
    row += 1
    out: dict[str, list[str]] = {}

    def series_row(key: str, label: str, values: list[float], fmt: str) -> list[str]:
        nonlocal row
        ws.cell(row, 1, label)
        cells = []
        for i, v in enumerate(values):
            c = ws.cell(row, FIRST_PERIOD_COL + i, v)
            c.number_format = fmt
            c.fill = INPUT_FILL
            cells.append(ref(INPUT, FIRST_PERIOD_COL + i, row))
        out[key] = cells
        row += 1
        return cells

    def formula_row(key: str, label: str, formulas: list[str], fmt: str) -> None:
        nonlocal row
        ws.cell(row, 1, label)
        cells = []
        for i, f in enumerate(formulas):
            c = ws.cell(row, FIRST_PERIOD_COL + i, f)
            c.number_format = fmt
            cells.append(ref(INPUT, FIRST_PERIOD_COL + i, row))
        out[key] = cells
        row += 1

    n = len(periods)
    rev = inp.revenue
    if rev.method == "explicit":
        series_row("revenue", "매출", list(resolved.revenue), FMT_MONEY)
    elif rev.method == "growth":
        growth = series_row("growth", "매출 성장률", rev.growth_rates[:n], FMT_RATIO)
        base = str(refs["base_revenue"])
        formulas = []
        for i in range(n):
            prev = base if i == 0 else local(FIRST_PERIOD_COL + i - 1, row)
            formulas.append(f"={prev}*(1+{growth[i]})")
        formula_row("revenue", "매출", formulas, FMT_MONEY)
    else:
        size = series_row("market_size", "시장 규모", rev.market_size[:n], FMT_MONEY)
        share = series_row("market_share", "점유율", rev.market_share[:n], FMT_RATIO)
        formula_row("revenue", "매출", [f"={size[i]}*{share[i]}" for i in range(n)], FMT_MONEY)

    r = resolved.ratios
    series_row("cogs", "매출원가율", list(r.cogs), FMT_RATIO)
    series_row("sga", "판관비율", list(r.sga), FMT_RATIO)
    series_row("depreciation", "감가상각비율", list(r.depreciation), FMT_RATIO)
    if r.asset_intensity is not None:
        # 업종 평균 방식 (가이드 p.95): 자본적지출 = 매출 증가 × 유·무형자산 비중 + 감가상각비
        series_row(
            "asset_intensity", "유·무형자산 비중 (업종 평균)", list(r.asset_intensity), FMT_RATIO
        )
    else:
        series_row("capex", "자본적지출 비율", list(r.capex), FMT_RATIO)
    series_row("nwc", "순운전자본 비율", list(r.nwc), FMT_RATIO)
    return out


# ---------------------------------------------------------------------------
# 계산 시트
# ---------------------------------------------------------------------------


def _write_calc(
    ws: Worksheet, inp: ValuationInput, resolved: Resolved, refs: dict[str, object]
) -> dict[str, str]:
    unit = inp.meta.currency_unit.value
    ws.cell(1, 1, "계산 — 모든 칸이 수식입니다 (입력 시트를 바꾸면 다시 계산됨)").font = TITLE_FONT
    per_year = refs["per_year"]
    assert isinstance(per_year, dict)
    periods = resolved.periods
    n = len(periods)
    cols = [FIRST_PERIOD_COL + i for i in range(n)]
    rounding = refs["rounding"]

    header = 3
    ws.cell(header, 1, "항목").font = HEADER_FONT
    ws.cell(header, 2, "단위").font = HEADER_FONT
    for i, p in enumerate(periods):
        ws.cell(header, cols[i], p.year).font = HEADER_FONT

    rows: dict[str, int] = {}
    order = [
        ("start", "기간 시작 (년)", "년", FMT_YEARS),
        ("length", "기간 길이 (년)", "년", FMT_YEARS),
        ("timing", "할인 시점 (년)", "년", FMT_YEARS),
        ("revenue", "매출", unit, FMT_MONEY),
        ("cogs", "매출원가", unit, FMT_MONEY),
        ("sga", "판매비와관리비", unit, FMT_MONEY),
        ("ebit", "영업이익", unit, FMT_MONEY),
        ("tax", "법인세", unit, FMT_MONEY),
        ("nopat", "세후 영업이익", unit, FMT_MONEY),
        ("depreciation", "감가상각비", unit, FMT_MONEY),
        ("capex", "자본적지출", unit, FMT_MONEY),
        ("nwc", "순운전자본", unit, FMT_MONEY),
        ("delta_nwc", "순운전자본 증가", unit, FMT_MONEY),
        ("fcf_annual", "연간 FCF", unit, FMT_MONEY),
        ("recovery", "투자액 회수", unit, FMT_MONEY),
        ("fcf_period", "기간 FCF", unit, FMT_MONEY),
        ("contribution", "기술기여도", "비율", FMT_FACTOR),
        ("tech_fcf", "기술 현금흐름", unit, FMT_MONEY),
        ("discount_factor", "할인계수", "배", FMT_FACTOR),
        ("business_pv", "사업 현금흐름 현재가치", unit, FMT_MONEY),
        ("tech_pv", "기술 현금흐름 현재가치", unit, FMT_MONEY),
    ]
    for k, (key, label, u, _) in enumerate(order, start=1):
        rows[key] = header + k
        ws.cell(rows[key], 1, label)
        ws.cell(rows[key], 2, u)

    def c(key: str, i: int) -> str:
        return local(cols[i], rows[key])

    life, mid, rate, contribution, offset = (
        refs["life"],
        refs["mid_year"],
        refs["rate"],
        refs["contribution"],
        refs["offset"],
    )
    tax_spec = refs["tax"]
    assert isinstance(tax_spec, tuple)

    for i, p in enumerate(periods):
        formulas: dict[str, str | float] = {}
        formulas["start"] = p.start
        # 수명 칸을 바꾸면 기간 길이가 따라 바뀐다 (처리 방식별: 비례·반올림·내림).
        # 열 개수는 엔진이 확정한 기간 수로 고정이라, 수명을 늘려도 열이 생기지는 않는다
        horizon = {
            "prorate": f"{life}",
            "round": f"ROUND({life},0)",
            "floor": f"ROUNDDOWN({life}+0.000000001,0)",
        }[str(rounding)]
        formulas["length"] = f"=MAX(0,MIN(1,{horizon}-{c('start', i)}))"
        formulas["timing"] = f"={offset}+{c('start', i)}+{c('length', i)}*IF({mid}=1,0.5,1)"
        formulas["revenue"] = f"={per_year['revenue'][i]}"
        formulas["cogs"] = f"={c('revenue', i)}*{per_year['cogs'][i]}"
        formulas["sga"] = f"={c('revenue', i)}*{per_year['sga'][i]}"
        formulas["ebit"] = f"={c('revenue', i)}-{c('cogs', i)}-{c('sga', i)}"
        formulas["tax"] = _tax_formula(tax_spec, c("ebit", i))
        formulas["nopat"] = f"={c('ebit', i)}-{c('tax', i)}"
        formulas["depreciation"] = f"={c('revenue', i)}*{per_year['depreciation'][i]}"
        if "asset_intensity" in per_year:
            prev_revenue = refs["base_revenue"] if i == 0 else c("revenue", i - 1)
            formulas["capex"] = (
                f"=({c('revenue', i)}-{prev_revenue})*{per_year['asset_intensity'][i]}"
                f"+{c('depreciation', i)}"
            )
        else:
            formulas["capex"] = f"={c('revenue', i)}*{per_year['capex'][i]}"
        formulas["nwc"] = f"={c('revenue', i)}*{per_year['nwc'][i]}"
        if resolved.ratios.nwc_hold:
            # 매출이 0인 기간은 직전 잔액 유지 (엔진 OperatingInput.nwc_idle="hold")
            prev_nwc = f"{refs['base_revenue']}*{per_year['nwc'][0]}" if i == 0 else c("nwc", i - 1)
            formulas["nwc"] = (
                f"=IF({c('revenue', i)}=0,{prev_nwc},{c('revenue', i)}*{per_year['nwc'][i]})"
            )
        if i == 0:
            formulas["delta_nwc"] = f"={c('nwc', 0)}-{refs['base_revenue']}*{per_year['nwc'][0]}"
        else:
            formulas["delta_nwc"] = f"={c('nwc', i)}-{c('nwc', i - 1)}"
        formulas["fcf_annual"] = (
            f"={c('nopat', i)}+{c('depreciation', i)}-{c('capex', i)}-{c('delta_nwc', i)}"
        )
        if i == n - 1 and inp.operating.investment_recovery:
            first, last_c = get_column_letter(cols[0]), get_column_letter(cols[i])

            def span(key: str, first: str = first, last_c: str = last_c) -> str:
                return f"{first}{rows[key]}:{last_c}{rows[key]}"

            lengths = span("length")
            formulas["recovery"] = (
                f"=MAX(0,SUMPRODUCT({span('capex')},{lengths})-SUMPRODUCT({span('depreciation')},"
                f"{lengths}))+SUMPRODUCT({span('delta_nwc')},{lengths})"
            )
        else:
            formulas["recovery"] = 0.0
        formulas["fcf_period"] = f"={c('fcf_annual', i)}*{c('length', i)}+{c('recovery', i)}"
        formulas["contribution"] = f"={contribution}"
        formulas["tech_fcf"] = f"={c('fcf_period', i)}*{c('contribution', i)}"
        formulas["discount_factor"] = f"=1/(1+{rate})^{c('timing', i)}"
        # 투자액 회수는 기간 말 시점으로 할인한다 (기중 할인에서도)
        formulas["business_pv"] = (
            f"=({c('fcf_period', i)}-{c('recovery', i)})*{c('discount_factor', i)}"
            f"+{c('recovery', i)}/(1+{rate})^({offset}+{c('start', i)}+{c('length', i)})"
        )
        formulas["tech_pv"] = f"={c('business_pv', i)}*{c('contribution', i)}"
        for key, _, _, fmt in order:
            cell = ws.cell(rows[key], cols[i], formulas[key])
            cell.number_format = fmt

    last = len(order) + header + 2
    first_col, last_col = get_column_letter(cols[0]), get_column_letter(cols[-1])
    ws.cell(last, 1, "기술가치").font = HEADER_FONT
    ws.cell(last, 2, unit)
    tv = ws.cell(
        last, FIRST_PERIOD_COL, f"=SUM({first_col}{rows['tech_pv']}:{last_col}{rows['tech_pv']})"
    )
    tv.number_format, tv.font = FMT_MONEY, HEADER_FONT
    ws.cell(last + 1, 1, "사업가치 (참고: 기술기여도 적용 전)")
    ws.cell(last + 1, 2, unit)
    bv = ws.cell(
        last + 1,
        FIRST_PERIOD_COL,
        f"=SUM({first_col}{rows['business_pv']}:{last_col}{rows['business_pv']})",
    )
    bv.number_format = FMT_MONEY
    ws.cell(last + 3, 1, "주의: 추정 기간 수(열 개수)는 엔진이 확정한 경제적 수명으로 고정됩니다.")

    totals = {
        "tech_value": ref(CALC, FIRST_PERIOD_COL, last),
        "business_value": ref(CALC, FIRST_PERIOD_COL, last + 1),
    }
    for key, r in rows.items():
        totals[f"row:{key}"] = str(r)
    return totals


def _write_royalty(
    ws: Worksheet,
    inp: ValuationInput,
    result: ValuationResult,
    refs: dict[str, object],
    totals: dict[str, str],
) -> str:
    """로열티공제법 시트. 매출·기간 길이·할인계수는 계산 시트를 참조한다."""
    royalty = result.royalty
    assert royalty is not None
    unit = inp.meta.currency_unit.value
    model2 = royalty.model == "model_2"
    title = "로열티공제법 모델 Ⅱ" if model2 else "로열티공제법 모델 Ⅰ"
    ws.cell(1, 1, f"{title} — 노란 칸은 입력, 나머지는 수식").font = TITLE_FONT
    labels: list[tuple[str, object, str, bool]]
    if model2:
        assert royalty.rational_rate is not None and royalty.ip_validity is not None
        labels = [
            ("합리적 로열티율", royalty.rational_rate, FMT_FACTOR, True),
            ("지식재산 보호비중", royalty.tech_share, FMT_RATIO, True),
            ("지식재산 유효성", royalty.ip_validity, FMT_RATIO, True),
            ("기준 로열티율 (참고)", royalty.base_rate, FMT_RATIO, False),
            ("최종 로열티율", "=B3*B4", FMT_FACTOR, False),
        ]
    else:
        labels = [
            ("기준 로열티율", royalty.base_rate, FMT_RATIO, True),
            ("기술의 비중", royalty.tech_share, FMT_RATIO, True),
            ("조정계수1", royalty.adjustment_factor, FMT_FACTOR, True),
            ("개척률", royalty.pioneering_rate, FMT_RATIO, True),
            ("최종 로열티율", "=B3*B4*B5*B6", FMT_FACTOR, False),
        ]
    for r, (label, value, fmt, is_input) in enumerate(labels, start=3):
        ws.cell(r, 1, label)
        cell = ws.cell(r, 2, value)
        cell.number_format = fmt
        if is_input:
            cell.fill = INPUT_FILL
    final = "$B$7"

    header = 9
    ws.cell(header, 1, "항목").font = HEADER_FONT
    ws.cell(header, 2, "단위").font = HEADER_FONT
    order = [
        ("revenue", "매출", unit),
        ("royalty", "로열티 수입", unit),
        ("tax", "법인세", unit),
        ("after_tax", "세후 로열티 수입", unit),
        ("discount_factor", "할인계수", "배"),
        ("pv", "세후 로열티 수입 현재가치", unit),
    ]
    rows = {key: header + i for i, (key, _, _) in enumerate(order, start=1)}
    for key, label, u in order:
        ws.cell(rows[key], 1, label)
        ws.cell(rows[key], 2, u)
    tax_spec = refs["tax"]
    assert isinstance(tax_spec, tuple)
    n = len(royalty.table)
    for i, row in enumerate(royalty.table):
        col = FIRST_PERIOD_COL + i
        ws.cell(header, col, row.period.year).font = HEADER_FONT

        def calc_ref(key: str, col: int = col) -> str:
            return f"'{CALC}'!{local(col, int(totals[f'row:{key}']))}"

        def here(key: str, col: int = col) -> str:
            return local(col, rows[key])

        formulas = {
            "revenue": f"={calc_ref('revenue')}",
            "royalty": f"={here('revenue')}*{final}*{calc_ref('length')}",
            "tax": _period_tax_formula(tax_spec, here("royalty"), calc_ref("length")),
            "after_tax": f"={here('royalty')}-{here('tax')}",
            "discount_factor": f"={calc_ref('discount_factor')}",
            "pv": f"={here('after_tax')}*{here('discount_factor')}",
        }
        for key, _, _ in order:
            cell = ws.cell(rows[key], col, formulas[key])
            cell.number_format = FMT_FACTOR if key == "discount_factor" else FMT_MONEY
    total_row = rows["pv"] + 2
    first_col = get_column_letter(FIRST_PERIOD_COL)
    last_col = get_column_letter(FIRST_PERIOD_COL + n - 1)
    pv_sum = f"SUM({first_col}{rows['pv']}:{last_col}{rows['pv']})"
    if model2:
        ws.cell(total_row, 1, "로열티 수입의 현재가치 합계")
        ws.cell(total_row, 2, unit)
        ws.cell(total_row, FIRST_PERIOD_COL, f"={pv_sum}").number_format = FMT_MONEY
        total_row += 1
        pv_sum = f"{local(FIRST_PERIOD_COL, total_row - 1)}*$B$5"
    ws.cell(total_row, 1, f"기술가치 ({title})").font = HEADER_FONT
    ws.cell(total_row, 2, unit)
    total = ws.cell(total_row, FIRST_PERIOD_COL, f"={pv_sum}")
    total.number_format, total.font = FMT_MONEY, HEADER_FONT
    return ref(ROYALTY, FIRST_PERIOD_COL, total_row)


def _write_rnpv(
    ws: Worksheet,
    inp: ValuationInput,
    result: ValuationResult,
    refs: dict[str, object],
    totals: dict[str, str],
) -> str:
    """rNPV 시트. 단계별 성공확률을 바꾸면 연도별 신약 승인확률과 위험조정 가치가 다시 계산된다."""
    rnpv, spec = result.rnpv, inp.rnpv
    assert rnpv is not None and spec is not None
    unit = inp.meta.currency_unit.value
    royalty_variant = rnpv.variant == "royalty"
    title = "로열티 기반 rNPV" if royalty_variant else "rNPV"
    ws.cell(1, 1, f"{title} — 노란 칸은 입력, 나머지는 수식").font = TITLE_FONT
    ws.cell(3, 1, "개발 단계").font = HEADER_FONT
    ws.cell(3, 2, "성공확률").font = HEADER_FONT
    ws.cell(3, 3, "기간(년)").font = HEADER_FONT
    stage_rows: list[int] = []
    for i, stage in enumerate(spec.stages):
        r = 4 + i
        ws.cell(r, 1, stage.name)
        cell = ws.cell(r, 2, stage.success_rate)
        cell.number_format, cell.fill = FMT_RATIO, INPUT_FILL
        years = ws.cell(r, 3, stage.years)
        years.fill = INPUT_FILL  # 기간을 바꾸면 연도별 단계·승인확률이 따라 바뀐다
        stage_rows.append(r)
    r = 4 + len(spec.stages)
    ws.cell(r, 1, "출시까지 누적 성공확률")
    ws.cell(r, 2, "=" + "*".join(f"B{x}" for x in stage_rows)).number_format = FMT_RATIO
    rate_cell = None
    if royalty_variant:
        assert rnpv.royalty_rate is not None
        r += 1
        ws.cell(r, 1, "경상로열티율")
        cell = ws.cell(r, 2, rnpv.royalty_rate)
        cell.number_format, cell.fill = FMT_FACTOR, INPUT_FILL
        rate_cell = f"$B${r}"

    header = r + 2
    ws.cell(header, 1, "항목").font = HEADER_FONT
    ws.cell(header, 2, "단위").font = HEADER_FONT
    order: list[tuple[str, str, str]] = [
        ("elapsed", "개발 시작 후 경과 (년)", "년"),
        ("stage", "개발 단계", ""),
    ]
    if royalty_variant:
        order += [
            ("revenue", "매출", unit),
            ("running", "경상로열티", unit),
            ("front", "Front 수입", unit),
            ("cost", "기술개발비용", unit),
            ("pre_tax", "세전 현금흐름", unit),
            ("tax", "법인세", unit),
            ("cash", "세후 현금흐름", unit),
            ("discount_factor", "할인계수", "배"),
            ("pv", "현재가치", unit),
        ]
    else:
        order += [("pv", "기술 현금흐름 현재가치", unit)]
    order += [
        ("probability", "신약 승인확률", "비율"),
        ("risk_pv", "위험조정 현재가치", unit),
    ]
    rows = {key: header + i for i, (key, _, _) in enumerate(order, start=1)}
    for key, label, u in order:
        ws.cell(rows[key], 1, label)
        ws.cell(rows[key], 2, u)
    tax_spec = refs["tax"]
    assert isinstance(tax_spec, tuple)
    for i, row in enumerate(rnpv.table):
        col = FIRST_PERIOD_COL + i
        ws.cell(header, col, row.period.year).font = HEADER_FONT

        def calc_ref(key: str, col: int = col) -> str:
            return f"'{CALC}'!{local(col, int(totals[f'row:{key}']))}"

        def here(key: str, col: int = col) -> str:
            return local(col, rows[key])

        # 단계 k가 끝나는 시점 = 기간 칸(C열) 누계. 그 전에 끝난 단계의 성공확률을 곱한다
        first = stage_rows[0]
        elapsed = here("elapsed")

        def end_of(x: int, first: int = first) -> str:
            return f"SUM($C${first}:$C${x})"

        probability = "=" + "*".join(f"IF({end_of(x)}<={elapsed},$B${x},1)" for x in stage_rows)
        stage_label = f'"{LAUNCH}"'
        for x in reversed(stage_rows):
            stage_label = f"IF({elapsed}<{end_of(x)},$A${x},{stage_label})"
        formulas: dict[str, object] = {
            "elapsed": i,
            "stage": f"={stage_label}",
            "probability": probability,
        }
        if royalty_variant:
            front = ws.cell(rows["front"], col, row.front)
            cost = ws.cell(rows["cost"], col, row.development_cost)
            front.fill = cost.fill = INPUT_FILL
            front.number_format = cost.number_format = FMT_MONEY
            formulas.update(
                {
                    "revenue": f"={calc_ref('revenue')}",
                    "running": f"={here('revenue')}*{rate_cell}*{calc_ref('length')}",
                    "pre_tax": f"={here('running')}+{here('front')}-{here('cost')}",
                    "tax": _period_tax_formula(tax_spec, here("pre_tax"), calc_ref("length")),
                    "cash": f"={here('pre_tax')}-{here('tax')}",
                    "discount_factor": f"={calc_ref('discount_factor')}",
                    "pv": f"={here('cash')}*{here('discount_factor')}",
                }
            )
        else:
            formulas["pv"] = f"={calc_ref('tech_pv')}"
        formulas["risk_pv"] = f"={here('pv')}*{here('probability')}"
        for key, value in formulas.items():
            cell = ws.cell(rows[key], col, value)
            if key == "discount_factor":
                cell.number_format = FMT_FACTOR
            elif key == "probability":
                cell.number_format = FMT_RATIO
            elif key != "stage":
                cell.number_format = FMT_MONEY
    n = len(rnpv.table)
    first_col = get_column_letter(FIRST_PERIOD_COL)
    last_col = get_column_letter(FIRST_PERIOD_COL + n - 1)
    total_row = rows["risk_pv"] + 2
    ws.cell(total_row, 1, "승인확률 적용 전 현재가치 합계")
    ws.cell(total_row, 2, unit)
    ws.cell(
        total_row, FIRST_PERIOD_COL, f"=SUM({first_col}{rows['pv']}:{last_col}{rows['pv']})"
    ).number_format = FMT_MONEY
    total_row += 1
    ws.cell(total_row, 1, f"기술가치 ({title})").font = HEADER_FONT
    ws.cell(total_row, 2, unit)
    total = ws.cell(
        total_row,
        FIRST_PERIOD_COL,
        f"=SUM({first_col}{rows['risk_pv']}:{last_col}{rows['risk_pv']})",
    )
    total.number_format, total.font = FMT_MONEY, HEADER_FONT
    return ref(RNPV, FIRST_PERIOD_COL, total_row)


def _write_cost(ws: Worksheet, inp: ValuationInput, result: ValuationResult) -> str:
    """원가접근법 시트. 항목 금액·비중·환산 배수와 조정 입력을 바꾸면 다시 계산된다."""
    cost, spec = result.cost, inp.cost
    assert cost is not None and spec is not None
    from .cost import METHOD_LABEL

    unit = inp.meta.currency_unit.value
    ws.cell(1, 1, f"원가접근법 ({METHOD_LABEL[cost.method]}) — 노란 칸은 입력").font = TITLE_FONT
    for c, h in enumerate(("항목", "금액", "대상기술 비중", "환산 배수", "원가"), start=1):
        ws.cell(3, c, h).font = HEADER_FONT
    first = 4
    for i, item in enumerate(spec.items):
        r = first + i
        ws.cell(r, 1, item.name)
        for c, (v, fmt) in enumerate(
            (
                (item.amount, FMT_MONEY),
                (item.target_share, FMT_RATIO),
                (item.restatement, "0.0000"),
            ),
            start=2,
        ):
            cell = ws.cell(r, c, v)
            cell.number_format, cell.fill = fmt, INPUT_FILL
        ws.cell(r, 5, f"=B{r}*C{r}*D{r}").number_format = FMT_MONEY
    last = first + len(spec.items) - 1
    r = last + 2
    ws.cell(r, 1, "원가").font = HEADER_FONT
    ws.cell(r, 5, f"=SUM(E{first}:E{last})").number_format = FMT_MONEY
    base = base_cell = f"$E${r}"
    sequential = spec.obsolescence_order == "sequential"
    rows: dict[str, int] = {}
    for key, label, adj in (
        ("opportunity", "기회비용", spec.opportunity_cost),
        ("functional", "기능적 진부화", spec.functional_obsolescence),
        ("economic", "경제적 진부화", spec.economic_obsolescence),
    ):
        r += 1
        rows[key] = r
        ws.cell(r, 1, label)
        formula: object = 0
        # 순차 차감: 경제적 진부화는 기능적 진부화를 뺀 원가에 적용한다 (엔진 cost.after_functional)
        if key == "economic" and sequential:
            base = f"MAX(0,{base_cell}-$E${rows['functional']})"
        if adj is not None and adj.amount is not None:
            cell = ws.cell(r, 2, adj.amount)
            cell.number_format, cell.fill = FMT_MONEY, INPUT_FILL
            formula = f"=B{r}"
        elif adj is not None and adj.rate is not None:
            cell = ws.cell(r, 3, adj.rate)
            cell.number_format, cell.fill = FMT_RATIO, INPUT_FILL
            if adj.years is not None:
                yc = ws.cell(r, 4, adj.years)
                yc.fill = INPUT_FILL
                formula = f"={base}*((1+C{r})^D{r}-1)"
            else:
                formula = f"={base}*C{r}"
        elif adj is not None and adj.elapsed_years is not None:
            assert adj.useful_life_years is not None
            for c, v in ((3, adj.elapsed_years), (4, adj.useful_life_years)):
                ws.cell(r, c, v).fill = INPUT_FILL
            formula = f"={base}*MIN(C{r}/D{r},1)"
        ws.cell(r, 5, formula).number_format = FMT_MONEY
    r += 2
    ws.cell(r, 1, "기술가치 (원가접근법)").font = HEADER_FONT
    ws.cell(r, 2, unit)
    total = ws.cell(
        r,
        5,
        f"=MAX(0,{base_cell}+E{rows['opportunity']}-E{rows['functional']}-E{rows['economic']})",
    )
    total.number_format, total.font = FMT_MONEY, HEADER_FONT
    ws.cell(r + 2, 1, cost.limitation)
    return ref(COST, 5, r)


def _write_market(ws: Worksheet, inp: ValuationInput, result: ValuationResult) -> str:
    """시장접근법 시트. 거래금액·시점수정·조정 비율을 바꾸면 다시 계산된다 (채택 여부는 고정)."""
    market, spec = result.market, inp.market
    assert market is not None and spec is not None
    unit = inp.meta.currency_unit.value
    ws.cell(1, 1, "시장접근법 (거래사례비교법) — 노란 칸은 입력").font = TITLE_FONT
    headers = (
        "거래사례",
        "거래금액",
        "시점수정 배수",
        "조정 배수" if spec.adjustment == "add" else "조정 비율 곱",
        "조정가액",
        "채택",
        "거래연도",
        "채택 조정가액",
    )
    for c, h in enumerate(headers, start=1):
        ws.cell(3, c, h).font = HEADER_FONT
    first = 4
    detail = first + len(spec.comparables) + 2
    ws.cell(detail, 1, "비교 요소별 조정 (대상기술 ÷ 사례기술)").font = HEADER_FONT
    for c, h in enumerate(("거래사례", "비교 요소", "조정 비율", "근거"), start=1):
        ws.cell(detail + 1, c, h).font = HEADER_FONT
    d = detail + 2
    adopted: list[str] = []
    for i, case in enumerate(spec.comparables):
        r = first + i
        ws.cell(r, 1, case.name)
        for c, (v, fmt) in enumerate(((case.price, FMT_MONEY), (case.time_factor, "0.0000")), 2):
            cell = ws.cell(r, c, v)
            cell.number_format, cell.fill = fmt, INPUT_FILL
        cells = []
        for adj in case.adjustments:
            ws.cell(d, 1, case.name)
            ws.cell(d, 2, adj.factor)
            cell = ws.cell(d, 3, adj.ratio)
            cell.number_format, cell.fill = "0.0000", INPUT_FILL
            ws.cell(d, 4, adj.rationale or "")
            cells.append(f"C{d}")
            d += 1
        if not cells:
            factor: object = 1
        elif spec.adjustment == "multiply":
            factor = "=" + "*".join(cells)
        else:
            factor = "=1+" + "+".join(f"({x}-1)" for x in cells)
        ws.cell(r, 4, factor).number_format = "0.0000"
        ws.cell(r, 5, f"=B{r}*C{r}*D{r}").number_format = FMT_MONEY
        ws.cell(r, 6, "예" if case.adopted else "아니오")
        if case.year is not None:
            ws.cell(r, 7, case.year)
        if case.adopted:
            adopted.append(f"E{r}")
            ws.cell(r, 8, f"=E{r}").number_format = FMT_MONEY
    last = first + len(spec.comparables) - 1
    rng = f"H{first}:H{last}"
    r = d + 1
    n = len(adopted)
    if market.aggregation == "median":
        # MEDIAN 대신 SMALL: 채택 사례 수가 정해져 있으므로 가운데 순위를 고정해 쓴다
        k = (n + 1) // 2
        formula = f"=SMALL({rng},{k})" if n % 2 else f"=(SMALL({rng},{k})+SMALL({rng},{k + 1}))/2"
        label = "중앙값"
    else:
        formula, label = f"=AVERAGE({rng})", "산술평균"
    ws.cell(r, 1, "기술가치 (시장접근법)").font = HEADER_FONT
    ws.cell(r, 2, unit)
    ws.cell(r, 4, f"채택 사례 {label}")
    total = ws.cell(r, 5, formula)
    total.number_format, total.font = FMT_MONEY, HEADER_FONT
    ws.cell(r + 2, 1, market.limitation)
    return ref(MARKET, 5, r)


def _tax_formula(spec: tuple[object, ...], ebit: str) -> str:
    if spec[0] == "flat":
        return f"=MAX(0,{ebit})*{spec[1]}"
    _, brackets, multiplier = spec
    assert isinstance(brackets, list)
    parts = []
    for lower, upper, rate in brackets:
        top = ebit if upper is None else f"MIN({ebit},{upper})"
        parts.append(f"{rate}*MAX(0,{top}-{lower})")
    return f"=({'+'.join(parts)})*{multiplier}"


def _period_tax_formula(spec: tuple[object, ...], amount: str, length: str) -> str:
    """연간 금액으로 세율 구간을 정하고 기간 비율을 곱한다 (엔진 ``TaxSchedule.period_tax``)."""
    annual = f"IF({length}>0,{amount}/{length},0)"
    return f"=({_tax_formula(spec, annual)[1:]})*{length}"


# ---------------------------------------------------------------------------
# 요약·민감도·가정
# ---------------------------------------------------------------------------


def _write_summary(
    ws: Worksheet,
    inp: ValuationInput,
    result: ValuationResult,
    refs: dict[str, object],
    totals: dict[str, str],
) -> None:
    unit = inp.meta.currency_unit.value
    ws.cell(1, 1, f"기술가치평가 요약 — {inp.meta.name}").font = TITLE_FONT
    lead = result.economic_life.lead_years  # 입력 칸은 준비기간을 더한 추정기간이다
    first = 3
    recalculated_row, engine_row = first + 3, first + 4
    rows: list[tuple[str, object, str, str | None]] = [
        ("평가기준일", inp.meta.valuation_date.isoformat(), "", None),
        ("평가 목적", PURPOSE_LABELS.get(inp.meta.purpose.value, inp.meta.purpose.value), "", None),
        (
            "방법론",
            METHODOLOGY_LABELS.get(inp.meta.methodology.value, inp.meta.methodology.value),
            "",
            None,
        ),
        ("기술가치 — 기술요소법 (엑셀 재계산)", f"={totals['tech_value']}", unit, FMT_MONEY),
        ("기술가치 — 기술요소법 (엔진 계산값)", result.tech_value, unit, FMT_MONEY),
        ("차이 (재계산 − 엔진)", f"=B{recalculated_row}-B{engine_row}", unit, "0.000000"),
        ("사업가치 (참고)", f"={totals['business_value']}", unit, FMT_MONEY),
        ("기술기여도", f"={refs['contribution']}", "비율", FMT_FACTOR),
        ("할인율", f"={refs['rate']}", "비율", FMT_RATIO),
        ("경제적 수명", f"={refs['life']}" + (f"-{lead}" if lead else ""), "년", FMT_YEARS),
        ("엔진 버전", result.engine_version, "", None),
    ]
    if "royalty_value" in totals:
        rows.append(
            (
                "기술가치 — 로열티공제법 (엑셀 재계산)",
                f"={totals['royalty_value']}",
                unit,
                FMT_MONEY,
            )
        )
    if "rnpv_value" in totals:
        rows.append(("기술가치 — rNPV (엑셀 재계산)", f"={totals['rnpv_value']}", unit, FMT_MONEY))
    if "cost_value" in totals:
        rows.append(
            ("기술가치 — 원가접근법 (엑셀 재계산)", f"={totals['cost_value']}", unit, FMT_MONEY)
        )
    if "market_value" in totals:
        rows.append(
            ("기술가치 — 시장접근법 (엑셀 재계산)", f"={totals['market_value']}", unit, FMT_MONEY)
        )
    if result.conclusion is not None:
        c = result.conclusion
        for o in c.outcomes:
            if o.method not in METHOD_TOTALS:  # 결론 수식이 이 칸을 참조한다
                totals[_external_key(o.method)] = f"'{SUMMARY}'!$B${first + len(rows)}"
                rows.append((f"기술가치 — {o.method} (외부 입력값)", o.value, unit, FMT_MONEY))
        rows.append(
            (
                "최종 평가액 (복수 방법 결론, 엑셀 재계산)",
                _conclusion_formula(c, totals),
                unit,
                FMT_MONEY,
            )
        )
        rows.append(("최종 평가액 (엔진 계산값)", c.value, unit, FMT_MONEY))
        rows.append(("결론 방식", CONCLUSION_LABELS.get(c.method, c.method), "", None))
        for o in c.outcomes:
            if o.weight is not None:
                rows.append((f"가중치 — {o.method}", o.weight, "비율", FMT_RATIO))
    elif len(totals.keys() & METHOD_TOTALS.values()) > 1:
        # 보고서 개요와 같이: 결론 방식이 없으면 기술요소법 값이 최종 평가액이다
        rows.append(
            (
                "최종 평가액 (결론 방식 미정: 기술요소법 값)",
                f"={totals['tech_value']}",
                unit,
                FMT_MONEY,
            )
        )
    for i, (label, value, u, fmt) in enumerate(rows, start=first):
        ws.cell(i, 1, label)
        cell = ws.cell(i, 2, value)
        if fmt:
            cell.number_format = fmt
        ws.cell(i, 3, u)
    ws.cell(recalculated_row, 1).font = HEADER_FONT
    ws.cell(recalculated_row, 2).font = HEADER_FONT
    if result.warnings:
        r = first + len(rows) + 2
        ws.cell(r, 1, "경고").font = HEADER_FONT
        for j, w in enumerate(result.warnings, start=1):
            ws.cell(r + j, 1, w).alignment = Alignment(wrap_text=False)


METHOD_TOTALS = {
    "기술요소법": "tech_value",
    "로열티공제법": "royalty_value",
    "rNPV": "rnpv_value",
    "원가접근법": "cost_value",
    "시장접근법": "market_value",
}


def _external_key(method: str) -> str:
    return f"external:{method}"


def _conclusion_formula(c: ConclusionResult, totals: dict[str, str]) -> object:
    """결론값: 엔진 방법은 각 시트의 재계산 셀을, 외부 방법은 요약 시트의 입력값 칸을 쓴다
    (칸이 없으면 값, 평가자 결정은 값)."""

    def term(o: MethodOutcome) -> str:
        key = METHOD_TOTALS.get(o.method, _external_key(o.method))
        return totals[key] if key in totals else repr(o.value)

    if c.method == "manual":
        return c.value
    if c.method == "selected":
        chosen = next(o for o in c.outcomes if o.weight)
        return f"={term(chosen)}"
    parts = [f"{term(o)}*{o.weight!r}" for o in c.outcomes if o.weight]
    return "=" + ("+".join(parts) or "0")


def _write_one_way(ws: Worksheet, r: int, table: OneWaySensitivity) -> int:
    ws.cell(
        r, 1, f"{table.label} ({'변화폭' if table.shift_kind == 'delta' else '배수'})"
    ).font = HEADER_FONT
    r += 1
    ws.cell(r, 1, "변화")
    ws.cell(r, 2, "파라미터 값")
    ws.cell(r, 3, "기술가치")
    r += 1
    shift_fmt = {
        "multiplier": '"×"0.00',
        "economic_life": '+0.0"년";-0.0"년";0"년"',
    }.get(table.shift_kind if table.shift_kind == "multiplier" else table.parameter, "+0.00%")
    value_fmt = {
        "economic_life": FMT_YEARS,
        "revenue": FMT_MONEY,
    }.get(table.parameter, FMT_RATIO)
    for point in table.points:
        ws.cell(r, 1, point.shift).number_format = shift_fmt
        ws.cell(r, 2, point.parameter_value).number_format = value_fmt
        v = ws.cell(r, 3, point.tech_value if point.tech_value is not None else "계산 불가")
        v.number_format = FMT_MONEY
        r += 1
    return r + 1


def _write_sensitivity(ws: Worksheet, result: ValuationResult) -> None:
    """방법별 민감도 (엔진 계산값). 기술요소법 다음에 로열티공제법 민감도를 둔다."""
    ws.cell(1, 1, "민감도 분석 — 기술요소법 (엔진 계산값)").font = TITLE_FONT
    r = 3
    if result.sensitivity is None:
        ws.cell(r, 1, "민감도 분석을 요청하지 않았습니다 (입력의 sensitivity 항목)")
        r += 2
    else:
        for table in result.sensitivity.one_way:
            r = _write_one_way(ws, r, table)
        r = _write_two_way(ws, r, result.sensitivity)
    if result.royalty is not None and result.royalty.sensitivity:
        ws.cell(r, 1, "민감도 분석 — 로열티공제법 (엔진 계산값)").font = TITLE_FONT
        r += 2
        for table in result.royalty.sensitivity:
            r = _write_one_way(ws, r, table)


def _write_two_way(ws: Worksheet, r: int, sensitivity: SensitivityResult) -> int:
    two = sensitivity.two_way
    if two:
        ws.cell(r, 1, "할인율 변화(행) × 기술기여도 배수(열)").font = HEADER_FONT
        r += 1
        for j, m in enumerate(two.column_shifts):
            head = ws.cell(r, 2 + j, m)
            head.font, head.number_format = HEADER_FONT, '"×"0.00'
        for i, d in enumerate(two.row_shifts):
            head = ws.cell(r + 1 + i, 1, d)
            head.font, head.number_format = HEADER_FONT, "+0.00%"
            for j, value in enumerate(two.values[i]):
                cell = ws.cell(r + 1 + i, 2 + j, value if value is not None else "계산 불가")
                cell.number_format = FMT_MONEY
        r += len(two.row_shifts) + 2
    return r


def _write_in_kind(
    ws: Worksheet, inp: ValuationInput, result: ValuationResult, totals: dict[str, str]
) -> None:
    """현물출자: 출자 가액과 평가액·보수적 하한 비교, 과대평가 방지 점검."""
    ik = result.in_kind
    assert ik is not None
    unit = inp.meta.currency_unit.value
    ws.cell(1, 1, "현물출자 — 출자 가액과 평가액 비교").font = TITLE_FONT
    concluded = (
        _conclusion_formula(result.conclusion, totals)
        if result.conclusion is not None
        else f"={totals['tech_value']}"
    )
    rows: list[tuple[str, object, str, str | None]] = [
        ("출자 가액", ik.contribution_amount, unit, FMT_MONEY),
        ("평가액 (최종, 엑셀 재계산)", concluded, unit, FMT_MONEY),
        ("보수적 하한 (엔진 계산값)", ik.conservative_value, unit, FMT_MONEY),
        ("보수적 하한 근거", ik.conservative_basis, "", None),
        ("평가액 ÷ 출자 가액", "=B4/B3", "배", "0.00"),
        ("보수적 하한 ÷ 출자 가액", "=B5/B3", "배", "0.00"),
    ]
    if ik.price_per_share is not None:
        won = ik.price_per_share * inp.meta.currency_unit.won_multiplier
        rows.append(("주당 출자 가액", won, "원", "#,##0"))
    for i, (label, value, u, fmt) in enumerate(rows, start=3):
        ws.cell(i, 1, label)
        cell = ws.cell(i, 2, value)
        if fmt:
            cell.number_format = fmt
        ws.cell(i, 3, u)
    ws.cell(3, 2).fill = INPUT_FILL
    r = 3 + len(rows) + 1
    ws.cell(r, 1, "과대평가 방지 점검").font = HEADER_FONT
    if not ik.checks:
        ws.cell(r + 1, 1, "통과: 출자 가액이 보수적 하한 이내이며 필수 분석을 모두 갖췄습니다")
    for j, check in enumerate(ik.checks, start=1):
        ws.cell(r + j, 1, check.message)
        ws.cell(r + j, 2, SEVERITY_LABELS.get(check.severity, check.severity))
    ws.column_dimensions["A"].width = 60


def _write_notes(ws: Worksheet, result: ValuationResult) -> None:
    ws.cell(1, 1, "가정·기준표·경고").font = TITLE_FONT
    r = 3
    ws.cell(r, 1, "사용한 산식·처리 방식").font = HEADER_FONT
    ws.cell(r, 2, "검증 상태").font = HEADER_FONT
    for a in result.assumptions:
        r += 1
        ws.cell(r, 1, a.description)
        ws.cell(r, 2, STATUS_LABELS.get(a.status.value, a.status.value))
    r += 2
    ws.cell(r, 1, "사용한 기준표").font = HEADER_FONT
    for ref_usage in result.references:
        r += 1
        ws.cell(r, 1, f"{ref_usage.title} ({ref_usage.id} v{ref_usage.version})")
        ws.cell(r, 2, STATUS_LABELS.get(ref_usage.status.value, ref_usage.status.value))
        ws.cell(r, 3, ref_usage.source)
    r += 2
    ws.cell(r, 1, "경고").font = HEADER_FONT
    for w in result.warnings:
        r += 1
        ws.cell(r, 1, w)
    ws.column_dimensions["A"].width = 90
