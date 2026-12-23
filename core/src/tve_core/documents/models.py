"""문서·블록·앵커 모델.

모든 텍스트 블록은 원문 위치(앵커)를 가진다. 근거는 앵커로 원문의 정확한 위치를 가리킨다.

앵커 locator 형식:
    PDF        p.3:l12        (3쪽 12번째 줄),  p.3:t1r4 (3쪽 1번 표 4행)
    DOCX       para:12,       table:2/r3,  header:1/para:1,  footnote:2/para:1
    XLSX       sheet:손익계산서!A5:D5,  sheet:구버전 (숨은 시트)!A5:D5
    HWPX       sec:0/para:7,  sec:0/table:1/r2,  sec:0/para:7/footnote:1/para:1
    TXT, CSV   line:42

글상자·콘텐츠 컨트롤·표 안의 표는 자기가 놓인 곳을 앞에 붙인다 (table:1/r2/table:1/r1).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..security import DataClass

# 숨은 시트에서 읽은 블록은 위치의 시트 이름 끝에 이 표시가 붙는다
HIDDEN_SHEET_MARK = "(숨은 시트)"


class FileFormat(StrEnum):
    PDF = "pdf"
    DOCX = "docx"
    XLSX = "xlsx"
    HWPX = "hwpx"
    HWP = "hwp"
    TXT = "txt"
    UNKNOWN = "unknown"


class DocumentType(StrEnum):
    FINANCIAL_STATEMENT = "financial_statement"
    BUSINESS_PLAN = "business_plan"
    TECH_DESCRIPTION = "tech_description"
    PATENT = "patent"
    MARKET_REPORT = "market_report"
    OTHER = "other"

    @property
    def label(self) -> str:
        return {
            "financial_statement": "재무제표",
            "business_plan": "사업계획서",
            "tech_description": "기술설명서",
            "patent": "특허 공보",
            "market_report": "시장 자료",
            "other": "기타",
        }[self.value]


class Anchor(BaseModel):
    model_config = ConfigDict(frozen=True)

    page: int | None = None
    locator: str

    def __str__(self) -> str:
        return self.locator


class Block(BaseModel):
    model_config = ConfigDict(frozen=True)

    index: int
    kind: Literal["text", "heading", "table_row"]
    text: str
    anchor: Anchor
    cells: tuple[str, ...] | None = None


class Document(BaseModel):
    id: str
    filename: str
    format: FileFormat
    sha256: str
    size: int
    data_class: DataClass = DataClass.C3
    doc_type: DocumentType = DocumentType.OTHER
    type_confidence: float = 0.0
    type_signals: list[str] = Field(default_factory=list)
    pages: int | None = None
    blocks: list[Block] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def text(self) -> str:
        return "\n".join(b.text for b in self.blocks if b.text)

    def page_numbers(self) -> list[int | None]:
        seen: list[int | None] = []
        for b in self.blocks:
            if b.anchor.page not in seen:
                seen.append(b.anchor.page)
        return seen

    def blocks_on_page(self, page: int | None) -> list[Block]:
        return [b for b in self.blocks if b.anchor.page == page]

    def block(self, index: int) -> Block:
        return self.blocks[index]


class ParsedContent(BaseModel):
    """파서 출력. 블록 index는 파이프라인이 다시 매긴다."""

    blocks: list[Block] = Field(default_factory=list)
    pages: int | None = None
    warnings: list[str] = Field(default_factory=list)
