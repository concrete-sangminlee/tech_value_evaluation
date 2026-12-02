"""보고서 생성: 사양, 초안(문장·표), DOCX 렌더링, QA 검사."""

from .builder import build_report, input_hash
from .models import ReportDraft, SectionDraft, Sentence, TableBlock
from .qa import Issue, QaReport, Severity, check_report
from .render import render_docx
from .spec import ReportSpec

__all__ = [
    "Issue",
    "QaReport",
    "ReportDraft",
    "ReportSpec",
    "SectionDraft",
    "Sentence",
    "Severity",
    "TableBlock",
    "build_report",
    "check_report",
    "input_hash",
    "render_docx",
]
