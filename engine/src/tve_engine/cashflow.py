"""매출 추정, 법인세, 연도별 현금흐름."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from .models import CurrencyUnit, Period, RatioSeries, RevenueInput, TaxInput, YearRow
from .reference import ReferenceStore
from .trace import Recorder


def expand_series(name: str, series: RatioSeries, n: int) -> list[float]:
    """값 하나면 n기간에 복제하고, 목록이면 앞에서 n개를 쓴다."""
    if isinstance(series, list):
        if len(series) < n:
            raise ValueError(f"{name}: 추정 기간 {n}개보다 값이 적습니다 ({len(series)}개)")
        return [float(v) for v in series[:n]]
    return [float(series)] * n


def resolve_revenue(inp: RevenueInput, periods: Sequence[Period], rec: Recorder) -> list[float]:
    n = len(periods)
    if inp.method == "explicit":
        if len(inp.values) < n:
            raise ValueError(
                f"revenue.values: 추정 기간 {n}개보다 값이 적습니다 ({len(inp.values)}개)"
            )
        if len(inp.values) > n:
            rec.warn(f"경제적 수명 이후의 매출 추정 {len(inp.values) - n}개는 계산에 쓰지 않습니다")
        revenue = [float(v) for v in inp.values[:n]]
        formula = "직접 입력"
    elif inp.method == "growth":
        rates = expand_series("revenue.growth_rates", inp.growth_rates, n)
        revenue = []
        previous = inp.base_year_revenue
        for rate in rates:
            previous = previous * (1 + rate)
            revenue.append(previous)
        formula = "전년 매출 × (1 + 성장률)"
    else:
        sizes = expand_series("revenue.market_size", inp.market_size, n)
        shares = expand_series("revenue.market_share", inp.market_share, n)
        revenue = [size * share for size, share in zip(sizes, shares, strict=True)]
        formula = "시장 규모 × 점유율"

    for period, value in zip(periods, revenue, strict=True):
        rec.step(
            f"revenue[{period.year}]",
            f"{period.year}년 매출",
            value,
            "금액",
            formula=formula,
            source=inp.source,
        )
    return revenue


@dataclass(frozen=True)
class TaxSchedule:
    method: Literal["flat", "progressive"]
    flat_rate: float | None
    # (하한, 상한 또는 None, 세율) — 금액은 평가 통화 단위로 환산한 값
    brackets: tuple[tuple[float, float | None, float], ...]
    local_multiplier: float

    def tax(self, ebit: float) -> float:
        if ebit <= 0:
            return 0.0
        if self.method == "flat":
            assert self.flat_rate is not None
            return ebit * self.flat_rate
        total = 0.0
        for lower, upper, rate in self.brackets:
            top = ebit if upper is None else min(ebit, upper)
            total += rate * max(0.0, top - lower)
        return total * self.local_multiplier

    def period_tax(self, amount: float, length: float) -> float:
        """1년 미만 기간의 세금: 연간 금액으로 세율 구간을 정한 뒤 기간 비율을 곱한다.

        기술요소법은 연간 EBIT에 세금을 매긴 뒤 기간 길이를 곱하므로, 로열티공제법·rNPV도
        같은 방식을 따른다 (누진 구간에서 짧은 기간의 세율이 낮아지는 왜곡을 막는다).
        """
        if length <= 0:
            return 0.0
        return self.tax(amount / length) * length


def resolve_tax(
    inp: TaxInput,
    unit: CurrencyUnit,
    store: ReferenceStore,
    rec: Recorder,
    years: Sequence[int] = (),
) -> TaxSchedule:
    if inp.method == "flat":
        assert inp.rate is not None
        rec.assume("tax.flat_floor")
        rec.step("tax.rate", "법인세 실효세율 (지방소득세 포함)", inp.rate, "비율")
        return TaxSchedule("flat", inp.rate, (), 1.0)

    if inp.table:
        table = store.get(inp.table)
        rec.reference(table.usage())
        uncovered = [y for y in years if not table.covers(y)]
        if uncovered:
            rec.warn(
                f"세율표 {table.id}의 적용 기간이 추정 연도 {uncovered[0]}~{uncovered[-1]}를 "
                "포함하지 않습니다. 해당 연도 세율표를 쓰세요"
            )
        raw = [
            (
                float(b["lower_won"]),
                None if b["upper_won"] is None else float(b["upper_won"]),
                float(b["rate"]),
            )
            for b in table.data["brackets"]
        ]
    else:
        raw = [(b.lower_won, b.upper_won, b.rate) for b in inp.brackets]

    _check_brackets(raw)
    scale = unit.won_multiplier
    brackets = tuple(
        (lower / scale, None if upper is None else upper / scale, rate)
        for lower, upper, rate in raw
    )
    rec.assume("tax.progressive_on_ebit")
    rec.step("tax.local_multiplier", "지방소득세 배수", inp.local_tax_multiplier, "배")
    return TaxSchedule("progressive", None, brackets, inp.local_tax_multiplier)


def _check_brackets(raw: Sequence[tuple[float, float | None, float]]) -> None:
    if not raw:
        raise ValueError("법인세 구간이 비어 있습니다")
    if raw[0][0] != 0:
        raise ValueError("첫 법인세 구간의 하한은 0이어야 합니다")
    for (_, upper, _), (lower, _, _) in pairwise(raw):
        if upper is None or upper != lower:
            raise ValueError(
                "법인세 구간은 빈틈 없이 이어져야 합니다 (앞 구간 상한 = 다음 구간 하한)"
            )
    if raw[-1][1] is not None:
        raise ValueError("마지막 법인세 구간의 상한은 비워 두어야 합니다 (무한대)")


@dataclass(frozen=True)
class OperatingRatios:
    cogs: tuple[float, ...]
    sga: tuple[float, ...]
    depreciation: tuple[float, ...]
    capex: tuple[float, ...]
    nwc: tuple[float, ...]
    investment_recovery: bool = True
    # 매출이 0인 기간에 운전자본 잔액을 유지한다 (OperatingInput.nwc_idle="hold")
    nwc_hold: bool = False
    # 업종 평균 방식(가이드 p.95): 자본적지출 = (매출ₜ − 매출ₜ₋₁) × 유·무형자산 비중ₜ + 감가상각비ₜ
    asset_intensity: tuple[float, ...] | None = None


def investment_recovery(cum_capex: float, cum_dep: float, cum_dnwc: float) -> float:
    """투자액 회수 = (자본적지출 누계 − 감가상각비 누계) + 순운전자본 증가 누계 (가이드 p.96).

    추정 기간 전부터 있던 자산의 감가상각으로 감가상각 누계가 자본적지출 누계보다 크면
    회수할 장부가액이 없으므로 자산 부분은 0으로 둔다 (구현상 가정).
    """
    return max(0.0, cum_capex - cum_dep) + cum_dnwc


def compute_rows(
    periods: Sequence[Period],
    revenue: Sequence[float],
    base_year_revenue: float,
    ratios: OperatingRatios,
    tax: TaxSchedule,
    contribution: float,
    discount_rate: float,
) -> list[YearRow]:
    rows: list[YearRow] = []
    previous_nwc = base_year_revenue * ratios.nwc[0]
    previous_revenue = base_year_revenue
    cum_capex = cum_dep = cum_dnwc = 0.0
    last = len(periods) - 1
    for i, period in enumerate(periods):
        rev = revenue[i]
        cogs = rev * ratios.cogs[i]
        sga = rev * ratios.sga[i]
        ebit = rev - cogs - sga
        tax_amount = tax.tax(ebit)
        nopat = ebit - tax_amount
        depreciation = rev * ratios.depreciation[i]
        if ratios.asset_intensity is not None:
            capex = (rev - previous_revenue) * ratios.asset_intensity[i] + depreciation
        else:
            capex = rev * ratios.capex[i]
        previous_revenue = rev
        nwc = previous_nwc if ratios.nwc_hold and rev == 0 else rev * ratios.nwc[i]
        delta_nwc = nwc - previous_nwc
        previous_nwc = nwc
        fcf_annual = nopat + depreciation - capex - delta_nwc
        cum_capex += capex * period.length
        cum_dep += depreciation * period.length
        cum_dnwc += delta_nwc * period.length
        recovery = (
            investment_recovery(cum_capex, cum_dep, cum_dnwc)
            if ratios.investment_recovery and i == last
            else 0.0
        )
        fcf_period = fcf_annual * period.length + recovery
        tech_fcf = fcf_period * contribution
        discount_factor = (1 + discount_rate) ** -period.timing
        # 투자액 회수는 추정기간 말에 생긴다: 기중 할인이어도 기간 말 시점으로 할인한다
        recovery_factor = (1 + discount_rate) ** -period.end_timing
        business_pv = (fcf_period - recovery) * discount_factor + recovery * recovery_factor
        rows.append(
            YearRow(
                period=period,
                revenue=rev,
                cogs=cogs,
                sga=sga,
                ebit=ebit,
                tax=tax_amount,
                nopat=nopat,
                depreciation=depreciation,
                capex=capex,
                nwc=nwc,
                delta_nwc=delta_nwc,
                fcf_annual=fcf_annual,
                investment_recovery=recovery,
                fcf_period=fcf_period,
                tech_fcf=tech_fcf,
                discount_factor=discount_factor,
                business_pv=business_pv,
                tech_pv=business_pv * contribution,
            )
        )
    return rows
