"""평가기관 정보와 평가 자격 (docs/domain/purposes.md §3, R-IK-1·R-IK-4).

현물출자 평가는 법률 특례가 있는 기관이 평가해야 '공인된 감정인의 감정'으로 인정된다
(상업등기선례 제2-15호). 기관이 가진 자격을 관리자가 등록하고, 평가 목적별로 자격을 확인한다.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator

from .reportno import DEFAULT_FORMAT
from .reportno import validate as validate_report_no


class Qualification(StrEnum):
    TECH_TRANSFER_ACT = "tech_transfer_act_35"
    TECH_PROMOTION_AGENCY = "tech_promotion_agency"
    VENTURE_ACT = "venture_act_decree_4"
    INVENTION_ACT = "invention_act_28"

    @property
    def label(self) -> str:
        return {
            "tech_transfer_act_35": "기술이전법 제35조 기술평가기관",
            "tech_promotion_agency": "기술진흥원 (기술이전법 제23조①)",
            "venture_act_decree_4": "벤처기업법 시행령 제4조 기술평가기관",
            "invention_act_28": "발명진흥법 제28조 평가기관 (IP 담보)",
        }[self.value]

    @property
    def basis(self) -> str:
        """현물출자 감정 간주 근거 문구."""
        return {
            "tech_transfer_act_35": "「기술의 이전 및 사업화 촉진에 관한 법률」 제23조제1항",
            "tech_promotion_agency": "「기술의 이전 및 사업화 촉진에 관한 법률」 제23조제1항",
            "venture_act_decree_4": "「벤처기업육성에 관한 특별법」 제6조제2항",
            "invention_act_28": "",
        }[self.value]


class InstitutionProfile(BaseModel):
    name: str = ""
    head: str = Field(default="", description="기술평가기관장 성명 (보고서 서명란)")
    qualifications: list[Qualification] = Field(default_factory=list)
    designation: str | None = Field(default=None, description="지정 번호·고시")
    valid_until: date | None = Field(default=None, description="지정 유효기간 (있으면)")
    report_no_format: str = Field(
        default=DEFAULT_FORMAT, description="보고서 번호 형식 (reportno.py 자리표시자)"
    )

    @field_validator("report_no_format", mode="before")
    @classmethod
    def _check_report_no(cls, v: object) -> str:
        return validate_report_no(str(v or ""))

    def active(self, on: date) -> list[Qualification]:
        if self.valid_until is not None and on > self.valid_until:
            return []
        return list(self.qualifications)

    def in_kind_qualification(
        self, on: date, *, venture_company: bool = False
    ) -> Qualification | None:
        """현물출자 평가에 쓰는 자격 하나: 기술이전법 기관 우선, 벤처기업 출자는 벤처기업법 기관."""
        quals = self.active(on)
        for q in (Qualification.TECH_TRANSFER_ACT, Qualification.TECH_PROMOTION_AGENCY):
            if q in quals:
                return q
        if venture_company and Qualification.VENTURE_ACT in quals:
            return Qualification.VENTURE_ACT
        return None

    def in_kind_basis(
        self, on: date, *, venture_company: bool = False, holding_company: bool = False
    ) -> str | None:
        """현물출자 평가를 감정으로 볼 법적 근거. 자격이 없으면 None.

        - 기술이전법 제35조 기술평가기관·기술진흥원: 제23조① (기술지주회사 출자는 제21조의3⑥ 준용)
        - 벤처기업법 시행령 제4조 기관: 벤처기업 출자에 한해 제6조②
        """
        q = self.in_kind_qualification(on, venture_company=venture_company)
        if q is None:
            return None
        text = q.basis
        if holding_company and q is not Qualification.VENTURE_ACT:
            text += " (같은 법 제21조의3제6항·제21조의4제3항 준용)"
        return text
