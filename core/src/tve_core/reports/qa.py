"""보고서 QA 검사기 (결정론적).

오류(error)가 하나라도 있으면 발행할 수 없다. 경고(warning)는 평가자가 확인하고 넘어갈 수 있다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field
from tve_engine.models import ValuationInput, ValuationResult, VerificationStatus

from ..evidence.models import Reliability, SourceType
from .builder import input_hash
from .models import ReportDraft, Sentence
from .placeholders import PLACEHOLDER, Resolver, UnresolvedPlaceholderError
from .spec import ReportSpec

if TYPE_CHECKING:  # engagement가 reports.models를 쓰므로 순환을 피한다
    from ..engagement import Assessor, Engagement


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Issue(BaseModel):
    severity: Severity
    code: str
    message: str
    section_id: str | None = None
    sentence_id: str | None = None


class QaReport(BaseModel):
    issues: list[Issue] = Field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.WARNING]

    @property
    def passed(self) -> bool:
        return not self.errors

    def codes(self) -> set[str]:
        return {i.code for i in self.issues}

    def add(
        self,
        severity: Severity,
        code: str,
        message: str,
        section_id: str | None = None,
        sentence_id: str | None = None,
    ) -> None:
        self.issues.append(
            Issue(
                severity=severity,
                code=code,
                message=message,
                section_id=section_id,
                sentence_id=sentence_id,
            )
        )


_ALLOWED_NUMBER_CONTEXT = re.compile(
    r"제\s*\d+\s*(?:항|조|기|호|차)|(?<!\d)(?:19|20)\d{2}(?:년|\.)?"
)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _digits(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def check_report(
    draft: ReportDraft,
    spec: ReportSpec,
    inp: ValuationInput,
    result: ValuationResult,
    *,
    for_issue: bool = False,
    extra_meta: dict[str, str] | None = None,
    engagement: Engagement | None = None,
    assessors: Sequence[Assessor] | None = None,
) -> QaReport:
    qa = QaReport()
    add = qa.add

    resolver = Resolver(inp, result, spec.clauses, spec.validity, extra_meta, draft=draft)

    # 1. 입력·결과가 초안 이후 바뀌었는지
    if draft.input_hash != input_hash(inp):
        add(
            Severity.ERROR,
            "STALE_INPUT",
            "보고서 초안 이후 평가 입력이 바뀌었습니다. 초안을 다시 만드세요",
        )
    if abs(draft.tech_value - result.tech_value) > 1e-6:
        add(Severity.ERROR, "STALE_VALUE", "보고서의 기술가치와 현재 엔진 결과가 다릅니다")

    if result.concluded_value <= 0:
        add(
            Severity.WARNING,
            "NON_POSITIVE_VALUE",
            "최종 평가액이 0 이하입니다. 발행하기 전에 결론 방식과 가정을 확인하세요",
        )

    # 2. 필수 섹션·문구
    present = {s.id: s for s in draft.sections}
    for sec in spec.sections:
        if not sec.required or not sec.applies(result):
            continue
        s = present.get(sec.id)
        if s is None:
            add(Severity.ERROR, "MISSING_SECTION", f"필수 섹션 '{sec.title}'이 없습니다", sec.id)
            continue
        content = [x for x in s.sentences if x.origin != "template"]
        if sec.kind == "narrative" and not content:
            add(
                Severity.ERROR,
                "EMPTY_SECTION",
                f"'{sec.title}' 섹션이 비어 있습니다 (평가자 작성 필요)",
                sec.id,
            )
        if sec.kind in ("tables", "appendix") and not s.tables:
            add(Severity.ERROR, "EMPTY_SECTION", f"'{sec.title}' 섹션에 표가 없습니다", sec.id)

    for clause_id, clause_text in spec.clauses.items():
        holders = [(s, x) for s, x in draft.sentences() if x.clause == clause_id]
        if not holders:
            add(Severity.ERROR, "MISSING_CLAUSE", f"필수 문구 '{clause_id}'가 없습니다")
            continue
        expected = resolver.resolve(clause_text)
        for s, x in holders:
            try:
                actual = resolver.resolve(x.text)
            except UnresolvedPlaceholderError:
                continue  # 아래 자리표시자 검사에서 잡는다
            if actual.strip() != expected.strip():
                add(
                    Severity.ERROR,
                    "CLAUSE_ALTERED",
                    f"필수 문구 '{clause_id}'가 바뀌었습니다",
                    s.id,
                    x.id,
                )

    # 3. 문장별 검사
    for s, x in draft.sentences():
        missing = resolver.unresolved(x.text)
        if missing:
            add(
                Severity.ERROR,
                "UNRESOLVED_PLACEHOLDER",
                f"해석할 수 없는 자리표시자: {missing}",
                s.id,
                x.id,
            )
        _check_numbers(x, draft, qa, s.id)
        _check_evidence(x, draft, qa, s.id)

    # 4. 표 정합성
    for s in draft.sections:
        for t in s.tables:
            if t.id == "cashflow":
                _check_cashflow(t.rows, result, qa, s.id)

    # 5. 근거 신뢰도
    for sec_id in ("market", "business"):
        if sec_id not in present:
            continue
        cited = {
            e for x in present[sec_id].sentences for e in x.evidence_ids if e in draft.evidence
        }
        if cited and all(draft.evidence[e].reliability == Reliability.C for e in cited):
            add(
                Severity.WARNING,
                "LOW_RELIABILITY",
                "근거가 모두 C등급(의뢰기업 자료·언론 등)입니다",
                sec_id,
            )

    # 6. 산식 검증 상태 공개
    unverified = [
        a
        for a in result.assumptions
        if a.status in (VerificationStatus.UNVERIFIED, VerificationStatus.EXAMPLE)
    ]
    has_table = any(t.id == "assumptions" for s in draft.sections for t in s.tables)
    if unverified:
        add(
            Severity.WARNING,
            "UNVERIFIED_ASSUMPTIONS",
            f"원문 확인 전 산식·처리 방식 {len(unverified)}건이 쓰였습니다",
        )
        if not has_table:
            add(Severity.ERROR, "MISSING_DISCLOSURE", "검증 상태 표(부록)가 없습니다")
    examples = [r for r in result.references if r.status == VerificationStatus.EXAMPLE]
    if examples:
        add(
            Severity.ERROR,
            "EXAMPLE_REFERENCE",
            f"예시 기준표를 썼습니다: {[r.id for r in examples]}",
        )

    # 7. 보수성 점검 (IP 담보: 부실률 상승 → 낙관적 가정 경고)
    _check_conservatism(spec, inp, result, qa)
    if spec.purpose == "in_kind_contribution":
        _check_in_kind(inp, result, extra_meta or {}, qa)

    # 8. 평가자 검토
    for s in draft.sections:
        if s.requires_evaluator and not s.approved:
            sev = Severity.ERROR if for_issue else Severity.WARNING
            add(sev, "EVALUATOR_REVIEW", f"'{s.title}'은 평가자 검토·승인이 필요합니다", s.id)

    # 9. 보고서 필수 기재사항 (운영지침 제71조, 실무가이드 <표 7>)
    if engagement is not None:
        for code, level, label in engagement.missing():
            add(
                Severity(level),
                code,
                f"보고서 필수 기재사항 '{label}'이 비어 있습니다 (프로젝트 화면의 평가 기본사항)",
            )
    if assessors is not None:
        if not assessors:
            add(Severity.WARNING, "REQ_QUALIFICATION", "평가자의 적격성 표에 평가자가 없습니다")
        for a in assessors:
            if not a.qualification:
                add(
                    Severity.WARNING,
                    "REQ_QUALIFICATION",
                    f"평가자 {a.name}의 자격·경력이 등록되지 않았습니다 (내 계정 화면)",
                )
        if not (extra_meta or {}).get("institution_head"):
            add(
                Severity.WARNING,
                "REQ_INSTITUTION_HEAD",
                "기술평가기관장 성명이 등록되지 않아 서명란이 비어 있습니다 (관리자 화면)",
            )

    if "미확인" in draft.form_status:
        add(Severity.INFO, "FORM_UNVERIFIED", f"보고서 양식: {draft.form_status}")
    return qa


def _check_numbers(x: Sentence, draft: ReportDraft, qa: QaReport, sec: str) -> None:
    text = _ALLOWED_NUMBER_CONTEXT.sub("", PLACEHOLDER.sub("", x.text))
    found = _digits(text)
    if not found:
        return
    quoted: set[str] = set()
    for eid in x.evidence_ids:
        ev = draft.evidence.get(eid)
        if ev is not None:
            quoted |= _digits(ev.quote or "")
    stray = sorted(found - quoted)
    if stray:
        # 평가자가 직접 쓴 문장(제한조건 포함)의 숫자는 경고만 한다
        typed = x.origin == "evaluator" or x.id.startswith("lim")
        sev = Severity.WARNING if typed else Severity.ERROR
        qa.add(
            sev,
            "RAW_NUMBER",
            f"근거 인용에 없는 숫자: {stray} (자리표시자나 원문 숫자만 허용)",
            sec,
            x.id,
        )


def _check_evidence(x: Sentence, draft: ReportDraft, qa: QaReport, sec: str) -> None:
    if x.origin == "template":
        return
    if not x.evidence_ids:
        sev = Severity.INFO if x.origin == "evaluator" else Severity.ERROR
        qa.add(sev, "MISSING_EVIDENCE", "근거가 없는 문장입니다", sec, x.id)
        return
    for eid in x.evidence_ids:
        ev = draft.evidence.get(eid)
        if ev is None:
            qa.add(Severity.ERROR, "UNKNOWN_EVIDENCE", f"알 수 없는 근거 ID: {eid}", sec, x.id)
        elif ev.source_type in (SourceType.DOCUMENT, SourceType.WEB) and not ev.verified:
            qa.add(
                Severity.ERROR,
                "UNVERIFIED_EVIDENCE",
                f"인용 검증을 통과하지 못한 근거: {eid}",
                sec,
                x.id,
            )


def _num(cell: str) -> float | None:
    try:
        return float(cell.replace(",", ""))
    except ValueError:
        return None


def _rounding(cell: str) -> float:
    """표시 반올림으로 생길 수 있는 차이: 칸에 적힌 마지막 자리의 절반.

    자릿수는 통화 단위를 따른다(억원은 셋째 자리). 칸에서 읽으므로 자릿수를 바꾸기 전에 만든
    초안도 그대로 맞춰 본다. 소수점이 없는 칸은 첫째 자리까지로 본다.
    """
    decimals = len(cell.partition(".")[2])
    return 0.5 / 10.0 ** max(decimals, 1)


def _check_cashflow(rows: list[list[str]], result: ValuationResult, qa: QaReport, sec: str) -> None:
    pv_row = next((r for r in rows if r and r[0] == "현재가치"), None)
    if pv_row is None:
        qa.add(Severity.ERROR, "TABLE_MISMATCH", "현금흐름표에 현재가치 행이 없습니다", sec)
        return
    cells = [_num(c) for c in pv_row[1:-1]]
    total = _num(pv_row[-1])
    if len(cells) != len(result.table) or any(c is None for c in cells) or total is None:
        qa.add(
            Severity.ERROR,
            "TABLE_MISMATCH",
            "현금흐름표의 기간 수나 값 형식이 엔진 결과와 다릅니다",
            sec,
        )
        return
    tolerance = _rounding(pv_row[-1])
    rounding = tolerance * (len(cells) + 1)
    if (
        abs(sum(c for c in cells if c is not None) - total) > rounding
        or abs(total - result.tech_value) > tolerance + 1e-9
    ):
        qa.add(
            Severity.ERROR,
            "TABLE_MISMATCH",
            "현금흐름표 현재가치 합계가 기술가치와 맞지 않습니다",
            sec,
        )


def _from_first_positive(values: Sequence[float]) -> Sequence[float]:
    start = next((i for i, v in enumerate(values) if v > 0), len(values))
    return values[start:]


def _check_conservatism(
    spec: ReportSpec, inp: ValuationInput, result: ValuationResult, qa: QaReport
) -> None:
    rules = spec.conservatism
    # 준비기간이나 매출이 아직 없는 기술은 첫 해가 0이다: 매출이 처음 생긴 해부터 잰다
    revenues = _from_first_positive([r.revenue for r in result.table if r.period.length == 1])
    if len(revenues) >= 2:
        cagr = (revenues[-1] / revenues[0]) ** (1 / (len(revenues) - 1)) - 1
        if cagr > rules.max_revenue_cagr:
            qa.add(
                Severity.WARNING,
                "CONSERVATISM",
                f"추정 매출 연평균 성장률 {cagr:.1%}가 "
                f"기준 {rules.max_revenue_cagr:.0%}를 넘습니다",
                "business",
            )
    shares = _from_first_positive(inp.revenue.market_share[: len(result.table)])
    if inp.revenue.method == "market_share" and len(shares) >= 2:
        multiple = shares[-1] / shares[0]
        if multiple > rules.max_share_multiple:
            qa.add(
                Severity.WARNING,
                "CONSERVATISM",
                f"점유율이 추정 기간에 {multiple:.1f}배로 늘어납니다",
                "market",
            )
    if result.contribution.value > rules.max_contribution:
        qa.add(
            Severity.WARNING,
            "CONSERVATISM",
            f"기술기여도 {result.contribution.value:.1%}가 "
            f"기준 {rules.max_contribution:.0%}를 넘습니다",
            "valuation",
        )


def _check_in_kind(
    inp: ValuationInput, result: ValuationResult, meta: dict[str, str], qa: QaReport
) -> None:
    """현물출자: 평가 자격(R-IK-1)과 과대평가 방지 점검(R-IK-3) 결과를 QA에 반영한다."""
    if not meta.get("in_kind_basis"):
        qa.add(
            Severity.ERROR,
            "IK_QUALIFICATION",
            "현물출자 평가를 감정으로 볼 자격이 등록되어 있지 않습니다 "
            "(기술이전법 제35조 기술평가기관·기술진흥원, "
            "벤처기업 출자는 벤처기업법 시행령 제4조 기관)",
        )
    if result.in_kind is None:
        qa.add(Severity.ERROR, "IK_MISSING", "현물출자 정보(in_kind: 출자 가액 등)가 없습니다")
        return
    severity = {"error": Severity.ERROR, "warning": Severity.WARNING, "info": Severity.INFO}
    for c in result.in_kind.checks:
        qa.add(severity[c.severity], c.code, c.message)
