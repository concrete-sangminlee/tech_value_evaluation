"""결재선 (Phase M): 프로젝트별 검토자·승인자 지정과 기관 결재 정책.

- 기관 결재 정책(``ApprovalPolicy``): 검토 승인에 필요한 검토자 수(복수 검토)와
  결재선 지정 필수 여부.
- 프로젝트 결재선(``ApprovalLine``): 지정 검토자(들)와 승인자. 지정되면 그 사람만 결재한다.
- 검토 서명(``SignOff``): 검토자 한 명의 검토 승인. 정책의 인원만큼 같은 보고서 내용(해시)에
  서명이 모이면 검토 단계가 통과된다. 보고서가 바뀌면 이전 서명은 세지 않는다.

순수 함수만 둔다 (저장·권한 확인은 service.reports).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

MAX_REVIEWERS = 3


class ApprovalPolicy(BaseModel):
    reviews_required: int = Field(
        default=1, ge=1, le=MAX_REVIEWERS, description="검토 승인에 필요한 검토자 수"
    )
    line_required: bool = Field(
        default=False, description="검토 전에 결재선(검토자·승인자)을 지정해야 하는가"
    )


class SignOff(BaseModel):
    by: str
    at: datetime
    report_sha256: str
    counts: dict[str, int] = Field(default_factory=dict)  # 점검표 판정 수 (적합·보완·해당 없음)


class ApprovalLine(BaseModel):
    reviewers: list[str] = Field(default_factory=list)
    approver: str | None = None
    set_by: str | None = None
    set_at: datetime | None = None
    signoffs: list[SignOff] = Field(default_factory=list)

    @property
    def designated(self) -> bool:
        return bool(self.reviewers or self.approver)

    def people(self) -> set[str]:
        return {*self.reviewers, *([self.approver] if self.approver else [])}

    def may_review(self, username: str) -> bool:
        return not self.reviewers or username in self.reviewers

    def may_approve(self, username: str) -> bool:
        return self.approver is None or username == self.approver

    def valid_signoffs(self, report_sha: str | None) -> list[SignOff]:
        """지금 보고서 내용에 대한, 지금 결재선의 검토자 서명 (사람마다 마지막 하나)."""
        latest: dict[str, SignOff] = {}
        for so in self.signoffs:
            if so.report_sha256 == report_sha and self.may_review(so.by):
                latest[so.by] = so
        return sorted(latest.values(), key=lambda so: so.at)

    def signed(self, username: str, report_sha: str | None) -> bool:
        return any(so.by == username for so in self.valid_signoffs(report_sha))


def check_line(
    policy: ApprovalPolicy,
    reviewers: list[str],
    approver: str | None,
    *,
    authors: set[str],
) -> list[str]:
    """결재선 지정의 규칙 위반 목록 (역할·활성 확인은 호출하는 쪽에서 한다)."""
    problems: list[str] = []
    if len(reviewers) != len(set(reviewers)):
        problems.append("같은 검토자를 두 번 넣었습니다")
    if len(reviewers) > MAX_REVIEWERS:
        problems.append(f"검토자는 {MAX_REVIEWERS}명까지 지정할 수 있습니다")
    if reviewers and len(set(reviewers)) < policy.reviews_required:
        problems.append(
            f"기관 결재 정책상 검토자 {policy.reviews_required}명이 필요합니다 "
            f"(지정 {len(set(reviewers))}명)"
        )
    if policy.line_required and (not reviewers or not approver):
        problems.append("기관 결재 정책상 검토자와 승인자를 모두 지정해야 합니다")
    if approver and approver in reviewers:
        problems.append("검토자와 승인자는 다른 사람이어야 합니다 (직무 분리)")
    clash = sorted(authors & {*reviewers, *([approver] if approver else [])})
    if clash:
        problems.append(
            "이 평가를 작성·수정한 사람은 결재선에 넣을 수 없습니다 (직무 분리): "
            + ", ".join(clash)
        )
    return problems
