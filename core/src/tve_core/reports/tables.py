"""엔진 결과·입력·근거에서 보고서 표를 만든다 (결정론적, LLM 없음)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tve_engine.models import TraceStep, ValuationInput, ValuationResult, VerificationStatus
from tve_engine.money import format_money

from ..evidence.models import Evidence, SourceType
from .models import TableBlock

STATUS_LABEL = {
    VerificationStatus.VERIFIED: "원문 확인",
    VerificationStatus.SECONDARY: "2차 자료 확인",
    VerificationStatus.UNVERIFIED: "확인 필요",
    VerificationStatus.EXAMPLE: "예시값",
}
SOURCE_LABEL = {
    SourceType.DOCUMENT: "제출 문서",
    SourceType.WEB: "웹",
    SourceType.DATABASE: "공공 DB",
    SourceType.EVALUATOR: "평가자 의견",
}


def money_in(inp: ValuationInput) -> Callable[[float], str]:
    """평가 통화 단위에 맞는 자릿수로 금액을 쓰는 함수 (단위 이름은 표 제목·비고에 있다)."""
    unit = inp.meta.currency_unit
    return lambda v: format_money(v, unit)


def pct(v: float) -> str:
    return f"{v * 100:.2f}%"


def _step_value(step: TraceStep, money: Callable[[float], str]) -> str:
    if step.unit == "비율":
        return pct(step.value)
    if step.unit == "년":
        return f"{step.value:.2f}"
    if step.unit == "배":
        return f"{step.value:.4f}"
    if step.unit == "점":
        return f"{step.value:g}"
    if step.unit.startswith("지수"):
        return f"{step.value:.4f}"
    if step.unit == "금액":
        return money(step.value)
    return f"{step.value:,.1f}"


def _trace_table(
    table_id: str,
    title: str,
    inp: ValuationInput,
    result: ValuationResult,
    prefix: str,
    exclude: tuple[str, ...] = (),
) -> TableBlock:
    """계산 추적에서 prefix로 시작하는 단계를 표로 만든다. exclude로 시작하는 단계는 뺀다."""
    money = money_in(inp)
    steps = [s for s in result.trace if s.key.startswith(prefix) and not s.key.startswith(exclude)]
    rows = [
        [s.label, _step_value(s, money), s.formula or ""]
        for s in steps
        if not s.key.startswith(f"{prefix}tct.")
    ]
    tct = [s for s in steps if s.key.startswith(f"{prefix}tct.")]
    rows = [[s.label, _step_value(s, money), "기준값"] for s in tct] + rows
    return TableBlock(id=table_id, title=title, columns=["항목", "값", "산식·비고"], rows=rows)


def life_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    t = _trace_table("life", "경제적 수명 산정", inp, result, "life.")
    if result.economic_life.evaluator_override:
        t.note = "확정 수명은 평가자 합의값이다."
    return t


def discount_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    return _trace_table("discount", "할인율 산정", inp, result, "discount.")


def contribution_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    return _trace_table("contribution", "기술기여도 산정", inp, result, "contribution.")


def cashflow_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    unit = inp.meta.currency_unit.value
    years = [str(r.period.year) for r in result.table]
    lines: list[tuple[str, Callable[..., str], bool]] = [
        ("매출", lambda r: money(r.revenue), True),
        ("영업이익", lambda r: money(r.ebit), True),
        ("법인세", lambda r: money(r.tax), True),
        ("기간 FCF", lambda r: money(r.fcf_period), True),
        ("기술 현금흐름", lambda r: money(r.tech_fcf), True),
        ("할인계수", lambda r: f"{r.discount_factor:.4f}", False),
        ("현재가치", lambda r: money(r.tech_pv), True),
    ]
    rows = []
    for label, fn, summable in lines:
        total = ""
        if label == "현재가치":
            total = money(result.tech_value)
        rows.append([label, *[fn(r) for r in result.table], total if summable else ""])
    lengths = [r.period.length for r in result.table]
    note = f"금액 단위: {unit}."
    if any(x != 1 for x in lengths):
        note += " 마지막 기간은 경제적 수명의 소수 부분만큼 비례 배분했다."
    last = result.table[-1]
    if last.investment_recovery and last.period.end_timing != last.period.timing:
        note += (
            f" 기중 할인이지만 {last.period.year}년의 투자액 회수는 기간 말 시점으로 할인하므로, "
            "그 해 현재가치는 기술 현금흐름에 표의 할인계수를 곱한 값과 다르다."
        )
    return TableBlock(
        id="cashflow",
        title="추정 현금흐름과 현재가치",
        columns=["항목", *years, "합계"],
        rows=rows,
        note=note,
    )


def market_size_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    years = [str(r.period.year) for r in result.table]
    n = len(years)
    rev = inp.revenue
    rows = []
    if rev.method == "market_share":
        rows.append(["시장 규모", *[money(v) for v in rev.market_size[:n]]])
        rows.append(["점유율", *[pct(v) for v in rev.market_share[:n]]])
    rows.append(["추정 매출", *[money(r.revenue) for r in result.table]])
    return TableBlock(
        id="market_size",
        title="시장 규모와 추정 매출",
        columns=["항목", *years],
        rows=rows,
        note=f"금액 단위: {inp.meta.currency_unit.value}.",
        source="input",
    )


def revenue_costs_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    years = [str(r.period.year) for r in result.table]
    rows = [
        ["매출", *[money(r.revenue) for r in result.table]],
        ["매출원가", *[money(r.cogs) for r in result.table]],
        ["판매비와관리비", *[money(r.sga) for r in result.table]],
        ["영업이익", *[money(r.ebit) for r in result.table]],
    ]
    return TableBlock(
        id="revenue_costs",
        title="추정 손익",
        columns=["항목", *years],
        rows=rows,
        note=f"금액 단위: {inp.meta.currency_unit.value}.",
    )


UNAVAILABLE = "계산 불가"
UNAVAILABLE_NOTE = (
    "'계산 불가'는 해당 조건에서 할인율이 0 이하 또는 100% 이상이 되거나, 기술기여도가 100%를 "
    "넘거나, 경제적 수명이 남지 않거나, 늘어난 연도의 추정값이 입력되지 않아 가치를 구할 수 없는 "
    "경우이다."
)


def shift_text(parameter: str, kind: str, shift: float) -> str:
    """민감도 변화폭 표기: 할인율 ±%p, 수명 ±년, 배수 ×."""
    if kind == "multiplier":
        return f"×{shift:g}"
    if parameter == "economic_life":
        return f"{shift:+g}년"
    return f"{shift * 100:+.2f}%p"


def _notes(*parts: str | None) -> str | None:
    text = " ".join(p for p in parts if p)
    return text or None


def _life_cap_note(result: ValuationResult) -> str | None:
    """늘린 수명이 법적 상한에 걸려 그만큼 늘지 않은 민감도 행을 밝힌다."""
    base = result.economic_life.years
    capped = [
        (shift_text(t.parameter, t.shift_kind, p.shift), p.parameter_value)
        for t in (result.sensitivity.one_way if result.sensitivity else [])
        if t.parameter == "economic_life"
        for p in t.points
        if p.tech_value is not None
        and p.parameter_value is not None
        and p.parameter_value < base + p.shift - 1e-9
    ]
    if not capped:
        return None
    return (
        f"경제적 수명 {', '.join(shift for shift, _ in capped)}은 법적 잔존기간으로 제한되어 "
        f"{capped[0][1]:.2f}년으로 계산한 값이다."
    )


def sensitivity_one_way(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    rows = []
    if result.sensitivity:
        for t in result.sensitivity.one_way:
            for p in t.points:
                rows.append(
                    [
                        t.label,
                        shift_text(t.parameter, t.shift_kind, p.shift),
                        money(p.tech_value) if p.tech_value is not None else UNAVAILABLE,
                    ]
                )
    missing = any(r[-1] == UNAVAILABLE for r in rows)
    return TableBlock(
        id="sensitivity_one_way",
        title=f"민감도 분석 — 기술요소법 (1차원, 단위: {inp.meta.currency_unit.value})",
        columns=["가정", "변화", "기술가치"],
        rows=rows,
        note=_notes(
            None if rows else "민감도 분석을 실행하지 않았다.",
            _life_cap_note(result),
            UNAVAILABLE_NOTE if missing else None,
        ),
    )


def sensitivity_two_way(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    two = result.sensitivity.two_way if result.sensitivity else None
    if two is None:
        return TableBlock(
            id="sensitivity_two_way",
            title="민감도 분석 (할인율 × 기술기여도)",
            columns=["-"],
            rows=[],
            note="2차원 민감도 분석을 실행하지 않았다.",
        )
    base = result.discount_rate.rate
    rows = [
        [pct(base + d), *[money(v) if v is not None else UNAVAILABLE for v in row]]
        for d, row in zip(two.row_shifts, two.values, strict=True)
    ]
    missing = any(UNAVAILABLE in r for r in rows)
    return TableBlock(
        id="sensitivity_two_way",
        title=(
            f"민감도 분석 — 기술요소법 (할인율 × 기술기여도, 단위: {inp.meta.currency_unit.value})"
        ),
        columns=["할인율 / 기여도 배수", *[f"×{m:g}" for m in two.column_shifts]],
        rows=rows,
        note=UNAVAILABLE_NOTE if missing else None,
    )


def assumptions_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    rows = [[a.description, STATUS_LABEL[a.status]] for a in result.assumptions]
    rows += [
        [f"기준표: {r.title} ({r.id} v{r.version})", STATUS_LABEL[r.status]]
        for r in result.references
    ]
    return TableBlock(
        id="assumptions",
        title="사용한 산식·기준표와 검증 상태",
        columns=["내용", "검증 상태"],
        rows=rows,
        source="assumptions",
        note="'확인 필요' 항목은 실무가이드 원문 대조와 자문 검토 전이다.",
    )


def evidence_table(evidence: list[tuple[int, Evidence]]) -> TableBlock:
    rows = []
    for number, e in evidence:
        where = e.title or e.document_id or e.url or e.database or ""
        locator = e.anchor.locator if e.anchor else (e.query or "")
        when = e.retrieved_at.date().isoformat() if e.retrieved_at else ""
        rows.append(
            [
                f"[{number}]",
                SOURCE_LABEL[e.source_type],
                e.reliability.value,
                where,
                locator,
                when,
                (e.quote or e.note or "")[:200],
            ]
        )
    return TableBlock(
        id="evidence",
        title="근거 목록",
        columns=["번호", "출처 유형", "신뢰도", "출처", "위치·질의", "조회일", "인용"],
        rows=rows,
        source="evidence",
        note=None
        if rows
        else "본문에서 인용한 근거 문서가 없다. 수치는 평가자 입력값과 위 기준표로 산출하였다.",
    )


def _require_royalty(result: ValuationResult) -> None:
    if result.royalty is None:
        raise ValueError("로열티공제법 결과가 없습니다. 평가 입력에 royalty를 넣으세요")


def royalty_rate_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_royalty(result)
    # 연도별 수입·현재가치는 현금흐름 표에 있다. 거래 이름에도 '2023년'이 들어갈 수 있어 키로 고른다
    yearly = ("royalty.income[", "royalty.pv[")
    return _trace_table("royalty_rate", "로열티율 산정", inp, result, "royalty.", exclude=yearly)


def royalty_cashflow_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    _require_royalty(result)
    assert result.royalty is not None
    rows = [
        [
            str(r.period.year),
            money(r.revenue),
            money(r.royalty),
            money(r.tax),
            money(r.after_tax),
            f"{r.discount_factor:.4f}",
            money(r.pv),
        ]
        for r in result.royalty.table
    ]
    roy = result.royalty
    if roy.model == "model_2" and roy.pv_total is not None and roy.ip_validity is not None:
        rows.append(["현재가치 합계", "", "", "", "", "", money(roy.pv_total)])
        rows.append(["지식재산 유효성", "", "", "", "", "", f"{roy.ip_validity:.1%}"])
        rows.append(["기술가치", "", "", "", "", "", money(roy.value)])
    else:
        rows.append(["합계", "", "", "", "", "", money(roy.value)])
    return TableBlock(
        id="royalty_cashflow",
        title=f"로열티 수입과 현재가치 (단위: {inp.meta.currency_unit.value})",
        columns=["연도", "매출액", "로열티 수입", "법인세", "세후 로열티", "할인계수", "현재가치"],
        rows=rows,
        source="engine",
    )


def royalty_sensitivity_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    _require_royalty(result)
    assert result.royalty is not None
    rows = []
    for s in result.royalty.sensitivity:
        for p in s.points:
            rows.append(
                [
                    s.label,
                    shift_text(s.parameter, s.shift_kind, p.shift),
                    pct(p.parameter_value) if p.parameter_value is not None else "",
                    money(p.tech_value) if p.tech_value is not None else UNAVAILABLE,
                ]
            )
    return TableBlock(
        id="royalty_sensitivity",
        title=f"민감도 분석 — 로열티공제법 (단위: {inp.meta.currency_unit.value})",
        columns=["변수", "변화", "적용 값", "기술가치"],
        rows=rows,
        source="engine",
    )


def _require_rnpv(result: ValuationResult) -> None:
    if result.rnpv is None:
        raise ValueError("rNPV 결과가 없습니다. 평가 입력에 rnpv를 넣으세요")


def rnpv_probability_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    """개발 단계별 성공확률과 누적 성공확률."""
    _require_rnpv(result)
    assert result.rnpv is not None and inp.rnpv is not None
    rows = [
        [s.name, f"{s.years}년", pct(s.success_rate), s.source or inp.rnpv.probability_source or ""]
        for s in inp.rnpv.stages
    ]
    rows.append(["출시까지 누적 성공확률", "", pct(result.rnpv.cumulative_probability), ""])
    return TableBlock(
        id="rnpv_probability",
        title="개발 단계별 성공확률",
        columns=["단계", "기간", "성공확률", "출처"],
        rows=rows,
    )


def rnpv_cashflow_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    _require_rnpv(result)
    rnpv = result.rnpv
    assert rnpv is not None
    unit = inp.meta.currency_unit.value
    if rnpv.variant == "royalty":
        columns = [
            "연도", "단계", "경상로열티", "Front", "개발비용", "법인세", "현재가치",
            "승인확률", "위험조정 현재가치",
        ]  # fmt: skip
        rows = [
            [
                str(r.period.year),
                r.stage,
                money(r.running_royalty),
                money(r.front),
                money(r.development_cost),
                money(r.tax),
                money(r.pv),
                pct(r.approval_probability),
                money(r.risk_adjusted_pv),
            ]
            for r in rnpv.table
        ]
    else:
        columns = ["연도", "단계", "기술 현금흐름", "현재가치", "승인확률", "위험조정 현재가치"]
        rows = [
            [
                str(r.period.year),
                r.stage,
                money(r.cash_flow),
                money(r.pv),
                pct(r.approval_probability),
                money(r.risk_adjusted_pv),
            ]
            for r in rnpv.table
        ]
    pad = [""] * (len(columns) - 2)
    rows.append(["합계", *pad, money(rnpv.value)])
    return TableBlock(
        id="rnpv_cashflow",
        title=f"위험조정 현재가치 (단위: {unit})",
        columns=columns,
        rows=rows,
        source="engine",
    )


def cost_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    if result.cost is None:
        raise ValueError("원가접근법 결과가 없습니다. 평가 입력에 cost를 넣으세요")
    c = result.cost
    rows = [
        [i.name, money(i.amount), pct(i.target_share), f"{i.restatement:g}", money(i.cost)]
        for i in c.items
    ]
    rows += [
        ["원가", "", "", "", money(c.cost_base)],
        ["(+) 기회비용", "", "", "", money(c.opportunity_cost)],
        ["(−) 기능적 진부화", "", "", "", money(c.functional_obsolescence)],
        ["(−) 경제적 진부화", "", "", "", money(c.economic_obsolescence)],
        ["기술가치", "", "", "", money(c.value)],
    ]
    return TableBlock(
        id="cost",
        title=f"원가접근법 산정 (단위: {inp.meta.currency_unit.value})",
        columns=["항목", "금액", "대상기술 비중", "환산 배수", "원가"],
        rows=rows,
        source="engine",
    )


def market_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    if result.market is None:
        raise ValueError("시장접근법 결과가 없습니다. 평가 입력에 market을 넣으세요")
    m, spec = result.market, inp.market
    assert spec is not None
    rows = []
    for case, given in zip(m.comparables, spec.comparables, strict=True):
        detail = ", ".join(f"{a.factor} {a.ratio:g}" for a in given.adjustments) or "—"
        rows.append(
            [
                case.name + ("" if case.adopted else " (불채택)"),
                str(case.year) if case.year is not None else "—",
                money(case.price),
                f"{case.time_factor:g}",
                detail,
                f"{case.adjustment:.4f}",
                money(case.adjusted),
            ]
        )
    label = "중앙값" if m.aggregation == "median" else "산술평균"
    rows.append(
        [f"기술가치 (채택 {m.adopted_count}건 {label})", "", "", "", "", "", money(m.value)]
    )
    return TableBlock(
        id="market",
        title=f"거래사례비교법 산정 (단위: {inp.meta.currency_unit.value})",
        columns=[
            "거래사례",
            "거래연도",
            "거래금액",
            "시점수정",
            "비교 요소별 조정",
            "조정 배수" if m.adjustment == "add" else "조정 비율",
            "조정가액",
        ],
        rows=rows,
        source="engine",
    )


def peers_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    if result.peers is None or inp.operating.peers is None:
        raise ValueError("유사기업 재무정보가 없습니다. 평가 입력에 operating.peers를 넣으세요")
    rows = []
    for c in inp.operating.peers.companies:
        for y in sorted(c.years, key=lambda y: y.year):
            rows.append(
                [
                    c.name,
                    str(y.year),
                    pct(y.cogs_ratio) if y.cogs_ratio is not None else "—",
                    pct(y.sga_ratio) if y.sga_ratio is not None else "—",
                    c.source or "",
                ]
            )
    by_key = {a.key: a for a in result.peers.averages}
    label = "최근 연도 가중평균" if result.peers.weighting == "recent" else "단순평균"
    rows.append(
        [
            f"평균 ({label})",
            "",
            *(
                pct(by_key[k].value) + (" (적용)" if by_key[k].applied else "")
                if k in by_key
                else "—"
                for k in ("cogs_ratio", "sga_ratio")
            ),
            "",
        ]
    )
    return TableBlock(
        id="peers",
        title="유사기업 재무정보",
        columns=["기업", "연도", "매출원가율", "판관비율", "출처"],
        rows=rows,
        source="engine",
    )


def conclusion_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    if result.conclusion is None:
        raise ValueError("복수 방법 결론이 없습니다. 평가 입력에 conclusion을 넣으세요")
    c = result.conclusion
    labels = {"weighted": "가중", "selected": "채택", "manual": "평가자 결정"}
    rows = [
        [o.method, money(o.value), pct(o.weight) if o.weight is not None else ""]
        for o in c.outcomes
    ]
    external = inp.conclusion.external if inp.conclusion is not None else []
    basis = "".join(
        f" / {m.method} 산정 근거: {why}" for m in external if (why := (m.rationale or "").strip())
    )
    rows.append([f"최종 평가액 ({labels[c.method]})", money(c.value), ""])
    rows.append(["범위", f"{money(c.low)} ~ {money(c.high)}", ""])
    return TableBlock(
        id="conclusion",
        title="평가방법별 결과와 결론",
        columns=["평가방법", "기술가치", "가중치"],
        rows=rows,
        source="engine",
        note=f"결론 근거: {c.rationale}{basis}",
    )


def _require_in_kind(result: ValuationResult) -> None:
    if result.in_kind is None:
        raise ValueError("현물출자 정보가 없습니다. 평가 입력에 in_kind를 넣으세요")


def in_kind_summary_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    _require_in_kind(result)
    ik, ikin = result.in_kind, inp.in_kind
    assert ik is not None and ikin is not None
    route = {
        "establishment": "회사 설립 (상법 제299조의2)",
        "new_shares": "신주발행 (상법 제422조)",
    }
    rows = [
        ["출자 방식", route[ikin.route]],
        ["출자자", ikin.contributor or ""],
        ["출자 대상 회사", ikin.company or ""],
        ["출자 가액", money(ik.contribution_amount)],
        ["평가액 (최종)", money(ik.concluded_value)],
        ["보수적 하한", f"{money(ik.conservative_value)} ({ik.conservative_basis})"],
        ["평가액 ÷ 출자 가액", f"{ik.coverage:.2f}배"],
        ["보수적 하한 ÷ 출자 가액", f"{ik.conservative_coverage:.2f}배"],
    ]
    if ik.price_per_share is not None:
        # 주당 가액은 평가 단위(백만원 등)로 나타내면 0.0이 되므로 원 단위로 쓴다
        won = ik.price_per_share * inp.meta.currency_unit.won_multiplier
        rows.append(["주당 출자 가액", f"{won:,.0f}원"])
    return TableBlock(
        id="in_kind_summary",
        title=f"출자 가액과 평가액 비교 (단위: {inp.meta.currency_unit.value})",
        columns=["항목", "내용"],
        rows=rows,
        source="engine",
        note="보수적 하한: 방법별 결과·민감도·시나리오 결과 중 가장 낮은 값",
    )


def in_kind_checks_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_in_kind(result)
    assert result.in_kind is not None
    label = {"error": "오류", "warning": "주의", "info": "참고"}
    rows = [[label[c.severity], c.message] for c in result.in_kind.checks]
    if not rows:
        rows = [["통과", "출자 가액이 보수적 하한 이내이며 필수 분석을 모두 갖췄습니다"]]
    return TableBlock(
        id="in_kind_checks",
        title="과대평가 방지 점검",
        columns=["판정", "내용"],
        rows=rows,
        source="engine",
    )


SCENARIO_LABELS = {
    "discount_rate.rate": ("할인율", "pct"),
    "discount_rate.buildup.tech_risk_premium": ("기술사업화 위험프리미엄", "pct"),
    "discount_rate.buildup.tech_risk_scores": ("기술사업화 위험 평가 점수", "list"),
    "economic_life.years": ("경제적 수명", "years"),
    "economic_life.final_years": ("경제적 수명 (확정)", "years"),
    "contribution.tech_share": ("기술의 비중", "pct"),
    "contribution.tech_strength.value": ("개별기술강도", "pct"),
    "contribution.industry_factor.value": ("산업기술요소", "pct"),
    "revenue.values": ("추정 매출", "list"),
    "revenue.growth_rates": ("매출 성장률", "pcts"),
    "revenue.market_share": ("시장점유율", "pcts"),
    "operating.cogs_ratio": ("매출원가율", "pcts"),
    "operating.sga_ratio": ("판관비율", "pcts"),
}


def _flatten(prefix: str, value: Any) -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        out: list[tuple[str, Any]] = []
        for k, v in value.items():
            out += _flatten(f"{prefix}.{k}" if prefix else k, v)
        return out
    return [(prefix, value)]


def _scenario_value(kind: str, value: Any) -> str:
    values = value if isinstance(value, list) else [value]
    if kind in ("pct", "pcts") and all(isinstance(v, int | float) for v in values):
        return ", ".join(pct(v) for v in values)
    if kind == "years" and isinstance(value, int | float):
        return f"{value:g}년"
    return ", ".join(f"{v:g}" if isinstance(v, int | float) else str(v) for v in values)


def scenario_changes(overrides: dict[str, Any]) -> str:
    """시나리오가 실제로 바꾼 가정 (입력에서 자동으로 만든다: 설명 문구와 어긋나지 않게)."""
    parts = []
    for path, value in _flatten("", overrides):
        label, kind = SCENARIO_LABELS.get(path, (path, "raw"))
        parts.append(f"{label} {_scenario_value(kind, value)}")
    return "; ".join(parts) or "기준과 같음"


def scenarios_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    money = money_in(inp)
    overrides = {sc.name: sc.overrides for sc in inp.scenarios}
    rows = [
        [
            sc.name,
            scenario_changes(overrides.get(sc.name, {})),
            sc.description or "",
            money(sc.tech_value),
            f"{sc.economic_life:.2f}",
            pct(sc.discount_rate),
            pct(sc.contribution),
        ]
        for sc in result.scenarios
    ]
    return TableBlock(
        id="scenarios",
        title=f"시나리오 분석 (기술요소법, 단위: {inp.meta.currency_unit.value})",
        columns=["시나리오", "바꾼 가정", "설명", "기술가치", "수명(년)", "할인율", "기술기여도"],
        rows=rows,
        source="engine",
        note=None if rows else "시나리오 분석을 하지 않았다.",
    )


BUILDERS: dict[str, Callable[[ValuationInput, ValuationResult], TableBlock]] = {
    "life": life_table,
    "discount": discount_table,
    "contribution": contribution_table,
    "cashflow": cashflow_table,
    "market_size": market_size_table,
    "revenue_costs": revenue_costs_table,
    "sensitivity_one_way": sensitivity_one_way,
    "sensitivity_two_way": sensitivity_two_way,
    "assumptions": assumptions_table,
    "royalty_rate": royalty_rate_table,
    "royalty_cashflow": royalty_cashflow_table,
    "royalty_sensitivity": royalty_sensitivity_table,
    "rnpv_probability": rnpv_probability_table,
    "rnpv_cashflow": rnpv_cashflow_table,
    "cost": cost_table,
    "market": market_table,
    "peers": peers_table,
    "conclusion": conclusion_table,
    "in_kind_summary": in_kind_summary_table,
    "in_kind_checks": in_kind_checks_table,
    "scenarios": scenarios_table,
}
