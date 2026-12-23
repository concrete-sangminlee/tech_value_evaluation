"""평가 입력 화면의 폼 해석 (YAML 없이 입력하기, Phase C C2). 정의는 `form_spec`에 있다.

화면은 이 정의로 그리고, 제출된 폼은 이 정의로 엔진 입력(dict)에 반영한다. 검증은 엔진의
입력 모델(pydantic)이 그대로 맡는다. 비율 필드는 화면에서 %로 입력받아 0~1로 저장한다.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from markupsafe import Markup, escape
from tve_engine.money import format_money

from .form_spec import (
    MARKET_FACTORS,
    MAX_SERIES,
    SECTIONS,
    Field,
    Section,
    Sheet,
    _clean,
)


def sections_for(purpose: str) -> list[Section]:
    return [s for s in SECTIONS if not s.purposes or purpose in s.purposes]


# ---------------------------------------------------------------------------
# dict 경로 도우미
# ---------------------------------------------------------------------------


def get_path(data: Mapping[str, Any], path: str, default: Any = None) -> Any:
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return default
        node = node[part]
    return node


def set_path(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def del_path(data: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    node: Any = data
    for part in parts[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            return
    if isinstance(node, dict):
        node.pop(parts[-1], None)


OPTIONAL_BLOCKS = ("royalty", "rnpv", "cost", "market")  # 체크해서 켜는 평가방법
# 결론 가중치를 줄 수 있는 엔진 방법: (방법 이름, 켜는 블록. None이면 늘 있음)
ENGINE_METHODS = (
    ("기술요소법", None),
    ("로열티공제법", "royalty"),
    ("rNPV", "rnpv"),
    ("원가접근법", "cost"),
    ("시장접근법", "market"),
)


def visible(f: Field | Section | Sheet, draft: Mapping[str, Any]) -> bool:
    if isinstance(f, Section):
        return True
    paths = [p for p, _, _ in f.paths] if isinstance(f, Sheet) else [f.path]
    for block in OPTIONAL_BLOCKS:
        if any(p.startswith(f"{block}.") for p in paths) and not isinstance(draft.get(block), dict):
            return False  # 로열티공제법·rNPV를 켜지 않은 평가
    return all(str(get_path(draft, p)) in vals for p, vals in f.show.items())


def _block_of(paths: list[str]) -> str | None:
    return next((b for b in OPTIONAL_BLOCKS if any(p.startswith(f"{b}.") for p in paths)), None)


def view_draft(draft: Mapping[str, Any]) -> dict[str, Any]:
    """화면용 사본: 켜지 않은 평가방법 블록은 기본 초안으로 채워 숨긴 칸도 그릴 수 있게 한다."""
    view = copy.deepcopy(dict(draft))
    for block in OPTIONAL_BLOCKS:
        if not isinstance(view.get(block), dict):
            view[block] = copy.deepcopy(TEMPLATES[block])
    return view


def rule_attrs(
    draft: Mapping[str, Any],
    *,
    block: str | None = None,
    show: Mapping[str, tuple[str, ...]] | None = None,
) -> Markup:
    """표시 조건을 data-show로 싣는다 (static/inputs.js가 저장 없이 바로 보이고 숨긴다)."""
    show = dict(show or {})
    if block is None and not show:
        return Markup("")
    view = view_draft(draft)
    rule = {
        "block": block,
        "on": block is not None and isinstance(draft.get(block), dict),
        "show": {p: list(v) for p, v in show.items()},
        "now": {p: str(get_path(view, p)) for p in show},
    }
    visible_now = (block is None or isinstance(draft.get(block), dict)) and all(
        str(get_path(draft, p)) in v for p, v in show.items()
    )
    attrs = f'data-show="{escape(json.dumps(rule, ensure_ascii=False))}"'
    return Markup(attrs if visible_now else attrs + " hidden")


def show_attrs(f: Field | Sheet, draft: Mapping[str, Any]) -> Markup:
    paths = [p for p, _, _ in f.paths] if isinstance(f, Sheet) else [f.path]
    return rule_attrs(draft, block=_block_of(paths), show=f.show)


def period_count(draft: Mapping[str, Any]) -> int:
    """연도별 입력 칸 수: 기존 값 길이, 수명 추정치 중 큰 값 (최소 5, 최대 20)."""
    lengths = [5]
    for path in (
        "revenue.values",
        "revenue.growth_rates",
        "revenue.market_size",
        "revenue.market_share",
        "operating.cogs_ratio",
    ):
        v = get_path(draft, path)
        if isinstance(v, list):
            lengths.append(len(v))
    life = get_path(draft, "economic_life.final_years") or get_path(draft, "economic_life.years")
    if life is None:
        life = get_path(draft, "economic_life.tct.q3")
    if isinstance(life, int | float):
        lengths.append(int(life) + 1)
    return min(max(lengths), MAX_SERIES)


# ---------------------------------------------------------------------------
# 표시 값
# ---------------------------------------------------------------------------


def _fmt(value: Any, percent: bool) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        # 자릿수를 줄이지 않는다: 화면 값이 그대로 다시 저장되므로 반올림하면 입력이 바뀐다
        v = Decimal(repr(value))
        text = format(v * 100 if percent else v, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    return str(value)


def num(value: Any, percent: bool = False) -> str:
    """입력표 칸에 보일 숫자. 저장된 값과 정확히 같은 값으로 되돌아온다."""
    return _fmt(value, percent)


def display_value(f: Field, draft: Mapping[str, Any]) -> Any:
    value = get_path(draft, f.path)
    if f.kind == "series":
        n = period_count(draft)
        if isinstance(value, list):
            cells = [_fmt(v, f.percent_series) for v in value]
        elif value is None:
            cells = []
        else:
            cells = [_fmt(value, f.percent_series)]  # 단일 값 → 첫 칸
        return cells + [""] * (n - len(cells))
    if f.kind == "checkbox":
        if f.path == "sensitivity":
            return value is not None
        return bool(value) if value is not None else f.path == "operating.investment_recovery"
    return _fmt(value, f.kind == "percent")


def sheet_scores(sheet: Sheet, draft: Mapping[str, Any]) -> list[float | int | None]:
    scores: list[float | int | None] = [None] * len(sheet.items)
    for path, start, end in sheet.paths:
        values = get_path(draft, path) or []
        for i, v in enumerate(values[: end - start]):
            scores[start + i] = _clean(float(v))
    return scores


def sheet_weights(sheet: Sheet, draft: Mapping[str, Any]) -> list[float]:
    if sheet.id == "life":
        w = get_path(draft, "economic_life.factor_weights") or []
        if len(w) == len(sheet.items):
            return [float(x) for x in w]
        if get_path(draft, "economic_life.factor_scores"):
            return [1.0] * len(sheet.items)  # 점수만 저장된 입력은 엔진이 동일 가중으로 계산한다
    return [i.weight for i in sheet.items]


def equal_weights_note(sheet: Sheet, draft: Mapping[str, Any]) -> str | None:
    """가중치가 모두 같은 입력이면 그 사실과 표 17의 가중치를 알린다 (제목은 표 17이다)."""
    if not sheet.weights or not get_path(draft, "economic_life.factor_scores"):
        return None
    if len(set(sheet_weights(sheet, draft))) != 1:
        return None
    guide = ", ".join(num(i.weight) for i in sheet.items)
    return (
        "지금 저장된 입력은 모든 항목을 같은 비중으로 계산합니다. 실무가이드 표 17의 가중치는 "
        f"위에서부터 {guide}입니다. 표 17대로 계산하려면 가중치 칸을 이 값으로 바꿔 저장하세요."
    )


def money(value: float, unit: str) -> str:
    """화면에 보일 금액. 보고서와 같은 자릿수로 쓴다."""
    return format_money(value, unit)


# ---------------------------------------------------------------------------
# 폼 해석
# ---------------------------------------------------------------------------


class FormError(ValueError):
    pass


MAX_NUMBER = Decimal(10) ** 15  # 오타(1e300 등)로 계산이 넘치지 않게


def _number(raw: str, label: str, *, percent: bool = False) -> float:
    """숫자 해석. percent면 %를 비율로 정확히 바꾼다 (5.2 → 0.052, 부동소수 오차 없이)."""
    text = raw.replace(",", "").replace("%", "").strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise FormError(f"{label}: 숫자가 아닙니다 ({raw})") from None
    if not value.is_finite():
        raise FormError(f"{label}: 숫자가 아닙니다 ({raw})")
    if abs(value) > MAX_NUMBER:
        raise FormError(f"{label}: 값이 너무 큽니다 ({raw}). 금액 단위를 확인하세요")
    return float(value / 100 if percent else value)


def section_state(
    section: Section, draft: Mapping[str, Any], notes: Mapping[str, Any]
) -> dict[str, Any]:
    """섹션이 보여 주는 저장 값. 화면을 연 뒤 다른 사람이 바꿨는지 비교하는 데 쓴다."""
    paths = [f.path for f in section.fields]
    paths += [path for sheet in section.sheets for path, _, _ in sheet.paths]
    paths += [SPECIAL_PATHS[s] for s in section.special]
    state = {p: get_path(draft, p) for p in paths}
    return {"input": state, "notes": {s.id: notes.get(s.id) for s in section.sheets}}


def _strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, Mapping):
        return [s for v in node.values() for s in _strings(v)]
    return [s for v in node for s in _strings(v)] if isinstance(node, list) else []


def _one_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", "").strip()


def _keep_line_breaks(stored: Any, draft: dict[str, Any]) -> dict[str, Any]:
    """한 줄 칸은 브라우저가 줄바꿈을 지우고 보낸다. 글자가 그대로면 저장된 글을 유지한다."""
    originals = {_one_line(s): s for s in _strings(stored) if "\n" in s}

    def fix(node: Any) -> Any:
        if isinstance(node, str):
            return originals.get(_one_line(node), node)
        if isinstance(node, dict):
            return {k: fix(v) for k, v in node.items()}
        return [fix(v) for v in node] if isinstance(node, list) else node

    fixed: dict[str, Any] = fix(draft) if originals else draft
    return fixed


def apply_section(
    section: Section,
    draft: dict[str, Any],
    notes: dict[str, Any],
    form: Mapping[str, str],
    getlist: Callable[[str], list[str]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """섹션 폼 값을 입력 초안·근거 메모에 반영한 새 사본을 돌려준다. 형식 오류는 FormError."""
    stored = draft
    shown = copy.deepcopy(draft)  # 화면을 그릴 때의 상태: 보이지 않던 칸은 건드리지 않는다
    draft = copy.deepcopy(draft)
    notes = copy.deepcopy(notes)
    if section.id in OPTIONAL_BLOCKS and not _toggle(section, shown, draft, form):
        return draft, notes
    # 선택 칸(방법·모델 등)을 먼저 반영한다: 화면에서 바로 바꾼 표시 조건을 같은 저장에서 따른다
    for _ in range(3):
        before = copy.deepcopy(draft)
        for f in section.fields:
            if f.kind == "select" and visible(f, draft):
                _apply_field(f, draft, form, getlist)
        if draft == before:
            break
    shown = copy.deepcopy(draft)
    for f in section.fields:
        if not visible(f, shown):
            continue  # 숨은 칸 값은 반영하지 않는다
        _apply_field(f, draft, form, getlist)
    for sheet in section.sheets:
        if visible(sheet, shown):
            _apply_sheet(sheet, draft, notes, form)
    for special in section.special:
        SPECIALS[special](draft, form)
    _post_process(section, draft)
    return _keep_line_breaks(stored, draft), notes


# 목적이 기술이전이 아닌 평가에서 로열티공제법을 켤 때의 초안 (IP 담보: 모델 Ⅱ)
ROYALTY_MODEL2_TEMPLATE: dict[str, Any] = {
    "model": "model_2",
    "base_rate": {
        "method": "industry_stats",
        "industry": {"industry_code": None, "q1": None, "median": None, "q3": None},
        "point": "median",
    },
    "adjustment2": {"scores": []},
    "ip_validity": {"scores": []},
}


RNPV_TEMPLATE: dict[str, Any] = {"variant": "general", "stages": []}
COST_TEMPLATE: dict[str, Any] = {"method": "historical", "items": []}
MARKET_TEMPLATE: dict[str, Any] = {"comparables": []}  # 대표값·조정 방식은 기관 기본값
TEMPLATES = {
    "royalty": ROYALTY_MODEL2_TEMPLATE,
    "rnpv": RNPV_TEMPLATE,
    "cost": COST_TEMPLATE,
    "market": MARKET_TEMPLATE,
}


def _toggle(
    section: Section, shown: Mapping[str, Any], draft: dict[str, Any], form: Mapping[str, str]
) -> bool:
    """'로열티공제법·rNPV 적용' 체크. 끄면 그 블록을 지우고 False(나머지 칸 무시)를 돌려준다."""
    block = section.id
    toggle = next((f for f in section.fields if f.path == block), None)
    if toggle is None or not visible(toggle, shown):
        return True
    if form.get(block) not in ("on", "true", "1"):
        draft.pop(block, None)
        return False
    if not isinstance(draft.get(block), dict):
        draft[block] = copy.deepcopy(TEMPLATES[block])
    return True


def _apply_field(
    f: Field, draft: dict[str, Any], form: Mapping[str, str], getlist: Callable[[str], list[str]]
) -> None:
    if f.path in OPTIONAL_BLOCKS:
        return  # _toggle에서 처리
    if f.kind == "checkbox":
        checked = form.get(f.path) in ("on", "true", "1")
        if f.path == "sensitivity":
            if checked and get_path(draft, "sensitivity") is None:
                draft["sensitivity"] = {}
            elif not checked:
                draft["sensitivity"] = None
            return
        set_path(draft, f.path, checked)
        return
    if f.kind == "series":
        if f.path not in form:  # 화면에 표시되지 않은 칸은 그대로 둔다
            return
        raws = getlist(f.path)
        values: list[float] = []
        for i, raw in enumerate(raws):
            if raw.strip() == "":
                continue
            if len(values) != i:
                raise FormError(f"{f.label}: {i + 1}번째 칸 앞에 빈 칸이 있습니다")
            values.append(_clean(_number(raw, f.label, percent=f.percent_series)))
        if f.scalar_ok and len(values) == 1:
            set_path(draft, f.path, values[0])
        else:
            set_path(draft, f.path, values)
        return
    if f.path not in form:
        return
    raw = str(form[f.path]).strip()
    if raw == "":
        del_path(draft, f.path)  # 비우면 키를 지워 입력 모델의 기본값이 적용되게 한다
        return
    if f.kind in ("number", "percent"):
        set_path(draft, f.path, _clean(_number(raw, f.label, percent=f.kind == "percent")))
    else:
        set_path(draft, f.path, raw)


def _apply_sheet(
    sheet: Sheet, draft: dict[str, Any], notes: dict[str, Any], form: Mapping[str, str]
) -> None:
    scores: list[float | int | None] = []
    memos: dict[str, str] = {}
    allowed = sheet.values
    for i, item in enumerate(sheet.items):
        raw = form.get(f"sheet.{sheet.id}.{i}", "")
        if raw == "":
            scores.append(None)
        else:
            v = _clean(_number(raw, item.name))
            if v not in allowed:
                raise FormError(f"{item.name}: {sheet.low}~{sheet.high}점이어야 합니다")
            scores.append(v)
        memo = form.get(f"memo.{sheet.id}.{i}", "").strip()
        if memo:
            memos[str(i)] = memo
    notes[sheet.id] = memos
    filled = [s for s in scores if s is not None]
    if filled and len(filled) != len(scores):
        missing = [sheet.items[i].name for i, s in enumerate(scores) if s is None]
        raise FormError(f"{sheet.title}: 점수가 빠진 항목이 있습니다 ({', '.join(missing[:5])})")
    for path, start, end in sheet.paths:
        set_path(draft, path, [s for s in scores[start:end] if s is not None])
    if sheet.weights:
        weights = []
        for i, item in enumerate(sheet.items):
            raw = form.get(f"weight.{sheet.id}.{i}", "")
            weights.append(_number(raw, f"{item.name} 가중치") if raw else item.weight)
        path = "economic_life.factor_weights"
        if filled:
            # 빈 목록은 동일 가중이라는 뜻이다. 이미 비어 있고 모두 1이면 입력을 바꾸지 않는다
            if not get_path(draft, path) and set(weights) == {1.0}:
                weights = []
        elif weights == [i.weight for i in sheet.items]:
            weights = []
        set_path(draft, path, weights)


def _rows(form: Mapping[str, str], prefix: str) -> list[int]:
    """폼에 실제로 있는 줄 번호. 줄 수를 미리 정하면 넘친 줄이 저장할 때 사라진다."""
    pattern = re.compile(rf"{re.escape(prefix)}\.(\d{{1,4}})\.")
    return sorted({int(m[1]) for k in form if (m := pattern.match(k))})


def _cells(form: Mapping[str, str], prefix: str, *names: str) -> dict[str, str]:
    return {n: str(form.get(f"{prefix}.{n}", "")).strip() for n in names}


def _required(raw: str, label: str, *, percent: bool = False) -> float:
    """꼭 필요한 숫자. 빈칸을 0으로 보면 평가액이 조용히 바뀌므로 알린다."""
    if not raw:
        raise FormError(f"{label}: 값을 넣으세요 (줄을 지우려면 그 줄의 칸을 모두 비우세요)")
    return _clean(_number(raw, label, percent=percent))


def _composition(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    table = []
    for c in _rows(form, "comp"):
        head = _cells(form, f"comp.{c}", "name", "weight")
        label = head["name"] or f"구성기술 {c + 1}"
        elements = []
        for e in _rows(form, f"comp.{c}.el"):
            el = _cells(form, f"comp.{c}.el.{e}", "name", "weight")
            target = form.get(f"comp.{c}.el.{e}.target") == "on"
            if not (any(el.values()) or target):
                continue
            ename = el["name"] or f"요소기술 {e + 1}"
            weight = _required(el["weight"], f"{label} {ename} 비중", percent=True)
            elements.append({"name": ename, "weight": weight, "target": target})
        if not (any(head.values()) or elements):
            continue
        weight = _required(head["weight"], f"{label} 비중", percent=True)
        table.append({"name": label, "weight": weight, "elements": elements})
    set_path(draft, "contribution.tech_share_table", table)
    if table:  # 표가 있으면 엔진이 기술의 비중을 계산한다
        set_path(draft, "contribution.tech_share", None)


def _by_name(rows: Any) -> dict[str, dict[str, Any]]:
    return {str(r.get("name")): r for r in rows or [] if isinstance(r, dict)}


def _comparables(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    if not isinstance(draft.get("royalty"), dict):
        return
    before = _by_name(get_path(draft, "royalty.base_rate.comparables"))
    rows = []
    for i in _rows(form, "cmp"):
        cell = _cells(form, f"cmp.{i}", "name", "rate", "source")
        if not any(cell.values()):
            continue
        label = cell["name"] or f"거래사례 {i + 1}"
        row: dict[str, Any] = {
            "name": label,
            "rate": _required(cell["rate"], f"{label} 로열티율", percent=True),
            "adopted": form.get(f"cmp.{i}.adopted") == "on",
            "source": cell["source"] or None,
        }
        old = before.get(form.get(f"cmp.{i}.orig", label)) or {}
        if old.get("note"):  # 화면에 없는 메모는 그대로 둔다
            row["note"] = old["note"]
        rows.append(row)
    set_path(draft, "royalty.base_rate.comparables", rows)


CASH_KINDS = {"front": "front_payments", "cost": "development_costs"}


def _rnpv_rows(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    """개발 단계 표와 Front 수입·기술개발비용 표."""
    r = draft.get("rnpv")
    if not isinstance(r, dict):
        return
    stages = []
    for i in _rows(form, "stg"):
        cell = _cells(form, f"stg.{i}", "name", "years", "rate", "source")
        if not any(cell.values()):
            continue
        label = cell["name"] or f"{i + 1}단계"
        n = _required(cell["years"], f"{label} 기간")
        if n != int(n) or n < 1:
            raise FormError(f"{label} 기간: 1 이상의 정수(년)로 입력하세요")
        stages.append(
            {
                "name": label,
                "years": int(n),
                "success_rate": _required(cell["rate"], f"{label} 성공확률", percent=True),
                "source": cell["source"] or None,
            }
        )
    r["stages"] = stages
    if r.get("variant", "general") == "general":
        return  # 일반 rNPV에서는 현금 항목 표가 숨겨져 있다 (_post_process가 지운다)
    cash: dict[str, list[dict[str, Any]]] = {v: [] for v in CASH_KINDS.values()}
    for i in _rows(form, "rcf"):
        cell = _cells(form, f"rcf.{i}", "period", "amount", "label")
        kind = form.get(f"rcf.{i}.kind", "").strip()
        if not any(cell.values()):
            continue
        if kind not in CASH_KINDS:
            raise FormError(f"현금 항목 {i + 1}: 종류(Front 수입·기술개발비용)를 고르세요")
        p = _required(cell["period"], f"현금 항목 {i + 1} 기간")
        if p != int(p) or p < 1:
            raise FormError(f"현금 항목 {i + 1} 기간: 1 이상의 정수(몇 번째 해)로 입력하세요")
        amount = _required(cell["amount"], f"현금 항목 {i + 1} 금액")
        cash[CASH_KINDS[kind]].append(
            {"period": int(p), "amount": amount, "label": cell["label"] or None}
        )
    r.update(cash)


def _year(raw: str, label: str) -> int:
    y = _number(raw, label)
    if y != int(y):
        raise FormError(f"{label}: 정수로 입력하세요")
    return int(y)


def _cost_rows(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    """원가 항목 표."""
    c = draft.get("cost")
    if not isinstance(c, dict):
        return
    items = []
    for i in _rows(form, "cst"):
        cell = _cells(form, f"cst.{i}", "name", "amount", "share", "restatement", "year", "source")
        if not any(cell.values()):
            continue
        label = cell["name"] or f"항목 {i + 1}"
        item: dict[str, Any] = {
            "name": label,
            "amount": _required(cell["amount"], f"{label} 금액"),
        }
        if cell["share"]:
            item["target_share"] = _number(cell["share"], f"{label} 대상기술 비중", percent=True)
        if cell["restatement"]:
            item["restatement"] = _clean(_number(cell["restatement"], f"{label} 환산 배수"))
        if cell["year"]:
            item["year"] = _year(cell["year"], f"{label} 투입 연도")
        if cell["source"]:
            item["source"] = cell["source"]
        items.append(item)
    c["items"] = items


def market_basis(row: Mapping[str, Any] | None) -> str:
    """거래사례의 근거 칸에 보일 값: 화면에 있는 요소의 근거, 시점수정 근거, 메모 중 처음 것."""
    if not row:
        return ""
    reasons = [
        a.get("rationale")
        for a in row.get("adjustments") or []
        if isinstance(a, Mapping) and a.get("factor") in MARKET_FACTORS
    ]
    return next((str(x) for x in (*reasons, row.get("time_basis"), row.get("note")) if x), "")


def market_other_bases(row: Mapping[str, Any] | None) -> bool:
    """근거 칸에 보이지 않는 다른 근거가 있는지 (엔진 입력으로 요소마다 따로 적은 경우)."""
    if not row:
        return False
    reasons = [a.get("rationale") for a in row.get("adjustments") or [] if isinstance(a, Mapping)]
    return len({x for x in (*reasons, row.get("time_basis"), row.get("note")) if x}) > 1


def _market_rows(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    """거래사례 표. 화면에 없는 값(다른 비교 요소, 요소별 근거, 메모)은 그대로 둔다."""
    m = draft.get("market")
    if not isinstance(m, dict):
        return
    before = _by_name(m.get("comparables"))
    factors = [f"f{j}" for j in range(len(MARKET_FACTORS))]
    rows = []
    for i in _rows(form, "mkt"):
        cell = _cells(form, f"mkt.{i}", "name", "price", "year", "time", "source", "basis")
        ratios = _cells(form, f"mkt.{i}", *factors)
        if not (any(cell.values()) or any(ratios.values())):
            continue
        label = cell["name"] or f"거래사례 {i + 1}"
        old = before.get(form.get(f"mkt.{i}.orig", label)) or {}
        shown, basis = market_basis(old), cell["basis"]

        def reason(saved: Any, shown: str = shown, basis: str = basis) -> str | None:
            """화면의 근거 칸이 보여 준 근거만 새 값으로 바꾸고, 따로 적힌 근거는 둔다."""
            if saved and (saved != shown or basis == shown):
                return str(saved)
            return basis or None

        adopted = form.get(f"mkt.{i}.adopted") == "on"
        row: dict[str, Any] = {
            "name": label,
            "price": _required(cell["price"], f"{label} 거래금액"),
            "adopted": adopted,
            "source": cell["source"] or None,
        }
        if cell["year"]:
            row["year"] = _year(cell["year"], f"{label} 거래연도")
        if cell["time"]:
            row["time_factor"] = _clean(_number(cell["time"], f"{label} 시점수정 배수"))
            if row["time_factor"] != 1:
                row["time_basis"] = reason(old.get("time_basis"))
        saved = [a for a in old.get("adjustments") or [] if isinstance(a, dict)]
        by_factor = {str(a.get("factor")): a for a in saved}  # 저장된 순서를 지킨다
        for key, factor in zip(factors, MARKET_FACTORS, strict=True):
            if not ratios[key]:
                by_factor.pop(factor, None)
                continue
            by_factor[factor] = {
                "factor": factor,
                "ratio": _clean(_number(ratios[key], f"{label} {factor} 조정 비율")),
                "rationale": reason((by_factor.get(factor) or {}).get("rationale")),
            }
        row["adjustments"] = list(by_factor.values())
        if not adopted:
            row["note"] = reason(old.get("note"))
        elif old.get("adopted", True) and old.get("note"):
            row["note"] = reason(old["note"])
        rows.append(row)
    m["comparables"] = rows


def _peer_rows(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    """유사기업 표 (기업·연도별 한 줄). 비어 있으면 유사기업 자료를 지운다."""
    companies: dict[str, dict[str, Any]] = {}
    before = _by_name(get_path(draft, "operating.peers.companies"))
    for i in _rows(form, "peer"):
        cell = _cells(form, f"peer.{i}", "name", "year", "cogs", "sga", "source")
        if not any(cell.values()):
            continue
        name, year, cogs, sga = cell["name"], cell["year"], cell["cogs"], cell["sga"]
        if not name or not year:
            raise FormError(f"유사기업 {i + 1}번째 줄: 기업명과 연도를 함께 넣으세요")
        y = _year(year, f"{name} 연도")
        if not (cogs or sga):
            raise FormError(f"{name} {y}: 매출원가율이나 판관비율을 넣으세요")
        entry: dict[str, Any] = {"year": y}
        if cogs:
            entry["cogs_ratio"] = _number(cogs, f"{name} {y} 매출원가율", percent=True)
        if sga:
            entry["sga_ratio"] = _number(sga, f"{name} {y} 판관비율", percent=True)
        company = companies.setdefault(name, {"name": name, "years": [], "source": None})
        company["years"].append(entry)
        if cell["source"]:
            company["source"] = cell["source"]
        old = before.get(form.get(f"peer.{i}.orig", name)) or {}
        if old.get("note"):  # 화면에 없는 메모는 그대로 둔다
            company["note"] = old["note"]
    if not companies:
        op = draft.get("operating")
        if isinstance(op, dict):
            op.pop("peers", None)
        return
    peers = get_path(draft, "operating.peers")
    if not isinstance(peers, dict):
        peers = {}
        set_path(draft, "operating.peers", peers)
    if not peers.get("weighting"):
        peers.pop("weighting", None)  # 고르지 않으면 기관 기본값 (calc_defaults)
    peers["companies"] = list(companies.values())
    peers["apply"] = [k for k in ("cogs_ratio", "sga_ratio") if form.get(f"peer.apply.{k}") == "on"]


def _external(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    rows = []
    weights: dict[str, float] = {}
    for name, _ in ENGINE_METHODS:
        raw = form.get(f"w.{name}", "").strip()
        if raw:
            weights[name] = _number(raw, f"{name} 가중치")
    for i in _rows(form, "ext"):
        name = form.get(f"ext.{i}.method", "").strip()
        value = form.get(f"ext.{i}.value", "").strip()
        w = form.get(f"ext.{i}.weight", "").strip()
        rationale = form.get(f"ext.{i}.rationale", "").strip()
        if not name:
            if value or w or rationale:
                raise FormError(f"외부 방법 {i + 1}: 방법 이름을 넣으세요")
            continue
        if not value:  # 빈칸을 0원으로 보면 결론과 하한이 조용히 바뀐다
            raise FormError(f"외부 방법 '{name}': 결과 금액을 넣으세요")
        row: dict[str, Any] = {"method": name, "value": _number(value, name)}
        if rationale:
            row["rationale"] = rationale
        rows.append(row)
        if w:
            weights[name] = _number(w, f"{name} 가중치")
    set_path(draft, "conclusion.external", rows)
    set_path(draft, "conclusion.weights", weights)


def scenario_quick_fields(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """시나리오 덮어쓰기 중 화면에서 바로 고칠 수 있는 값 (나머지는 '그 밖의 변경'으로 표시)."""
    out: dict[str, Any] = {"rate": None, "life": None, "industry": None, "other": []}
    dr = overrides.get("discount_rate")
    if isinstance(dr, Mapping) and set(dr) <= {"method", "rate"} and dr.get("method") == "direct":
        out["rate"] = dr.get("rate")
    elif dr is not None:
        out["other"].append("discount_rate")
    el = overrides.get("economic_life")
    if isinstance(el, Mapping) and set(el) == {"final_years"}:
        out["life"] = el["final_years"]
    elif el is not None:
        out["other"].append("economic_life")
    co = overrides.get("contribution")
    if (
        isinstance(co, Mapping)
        and set(co) == {"industry_factor"}
        and set(co["industry_factor"]) == {"value"}
    ):
        out["industry"] = co["industry_factor"]["value"]
    elif co is not None:
        out["other"].append("contribution")
    out["other"] += [
        k for k in overrides if k not in ("discount_rate", "economic_life", "contribution")
    ]
    return out


def _scenarios(draft: dict[str, Any], form: Mapping[str, str]) -> None:
    existing = {s.get("name"): s for s in draft.get("scenarios") or [] if isinstance(s, dict)}
    rows = []
    for i in _rows(form, "sc"):
        cell = _cells(form, f"sc.{i}", "name", "description", "rate", "life", "industry")
        name = cell["name"]
        if not name:
            if any(cell.values()):
                raise FormError(f"시나리오 {i + 1}: 이름을 넣으세요")
            continue
        before = existing.get(form.get(f"sc.{i}.orig", name)) or {}
        overrides: dict[str, Any] = copy.deepcopy(before.get("overrides") or {})
        quick = scenario_quick_fields(overrides)
        # 화면에서 고칠 수 있는 값만 다시 쓰고, 화면 밖의 변경은 그대로 둔다
        rate = form.get(f"sc.{i}.rate", "").strip()
        if "discount_rate" not in quick["other"]:
            overrides.pop("discount_rate", None)
            if rate:
                overrides["discount_rate"] = {
                    "method": "direct",
                    "rate": _number(rate, "할인율", percent=True),
                }
        life = form.get(f"sc.{i}.life", "").strip()
        if "economic_life" not in quick["other"]:
            overrides.pop("economic_life", None)
            if life:
                overrides["economic_life"] = {"final_years": _number(life, "수명")}
        industry = form.get(f"sc.{i}.industry", "").strip()
        if "contribution" not in quick["other"]:
            overrides.pop("contribution", None)
            if industry:
                overrides["contribution"] = {
                    "industry_factor": {"value": _number(industry, "산업기술요소", percent=True)}
                }
        rows.append(
            {
                "name": name,
                "description": form.get(f"sc.{i}.description", "").strip() or None,
                "overrides": overrides,
            }
        )
    draft["scenarios"] = rows


SPECIALS: dict[str, Callable[[dict[str, Any], Mapping[str, str]], None]] = {
    "rnpv_rows": _rnpv_rows,
    "cost_rows": _cost_rows,
    "market_rows": _market_rows,
    "peer_rows": _peer_rows,
    "composition": _composition,
    "comparables": _comparables,
    "external": _external,
    "scenarios": _scenarios,
}


# 표마다 읽고 쓰는 저장 경로 (section_state)
SPECIAL_PATHS = {
    "rnpv_rows": "rnpv",
    "cost_rows": "cost",
    "market_rows": "market",
    "peer_rows": "operating.peers",
    "composition": "contribution.tech_share_table",
    "comparables": "royalty.base_rate.comparables",
    "external": "conclusion",
    "scenarios": "scenarios",
}


def _post_process(section: Section, draft: dict[str, Any]) -> None:
    """방식 선택에 따라 엔진이 거부하는 반대쪽 값을 정리한다."""
    if section.id == "contribution":
        ts = get_path(draft, "contribution.tech_strength") or {}
        if ts.get("technical_scores"):
            ts["value"] = None
    if section.id == "discount":
        b = get_path(draft, "discount_rate.buildup")
        if isinstance(b, dict) and b.get("tech_risk_method") == "scores":
            b["tech_risk_premium"] = None
        if get_path(draft, "discount_rate.method") == "direct":
            set_path(draft, "discount_rate.buildup", None)
        elif isinstance(b, dict) and b.get("debt_spread") is not None:
            b["company_size"] = b.get("company_size")
    if section.id in ("operating", "peers"):
        op = draft.get("operating")
        peers = op.get("peers") if isinstance(op, dict) else None
        if isinstance(op, dict) and isinstance(peers, dict):
            for key in peers.get("apply") or []:
                op.pop(key, None)  # 유사기업 평균으로 대신하는 비율 (엔진이 둘 다 넣으면 거부)
    if section.id == "operating":
        op = draft.get("operating")
        if isinstance(op, dict):
            if op.get("capex_method") == "industry_average":
                op["capex_ratio"] = 0.0  # 업종 평균 방식에서는 쓰지 않는다 (엔진이 거부)
            else:
                op.pop("asset_intensity", None)
                op.pop("capex_rationale", None)
    if section.id == "conclusion":
        c = draft.get("conclusion")
        if isinstance(c, dict) and not any(
            c.get(k) for k in ("method", "rationale", "selected", "value", "external", "weights")
        ):
            draft.pop("conclusion")  # 비어 있으면 결론 없음 (선택 항목)
    if section.id == "royalty" and isinstance(draft.get("royalty"), dict):
        _royalty_post(draft["royalty"])
    if section.id == "rnpv" and isinstance(draft.get("rnpv"), dict):
        r = draft["rnpv"]
        if r.get("variant", "general") == "general":
            for key in ("royalty_rate", *CASH_KINDS.values()):
                r.pop(key, None)  # 일반 rNPV에는 없는 입력 (엔진이 거부)
    if section.id == "cost" and isinstance(draft.get("cost"), dict):
        c = draft["cost"]
        for key in ("opportunity_cost", "functional_obsolescence", "economic_obsolescence"):
            adj = c.get(key)
            if isinstance(adj, dict) and not any(v is not None for v in adj.values()):
                c.pop(key)  # 비어 있으면 반영하지 않음
    if section.id == "revenue":
        method = get_path(draft, "revenue.method")
        for key, keep in (
            ("values", "explicit"),
            ("growth_rates", "growth"),
            ("market_size", "market_share"),
            ("market_share", "market_share"),
        ):
            if method != keep:
                set_path(draft, f"revenue.{key}", [])


def _royalty_post(r: dict[str, Any]) -> None:
    """모델에 맞지 않는 반대쪽 입력을 지운다 (엔진은 섞어 넣으면 거부한다)."""
    base = r.get("base_rate")
    if isinstance(base, dict):
        industry = base.get("industry")
        # 거래사례를 고르면 업종 통계 칸이 숨겨져 빈 값만 남는다: 빈 블록은 지운다
        if isinstance(industry, dict) and all(v in (None, "") for v in industry.values()):
            base.pop("industry")
    if r.get("model", "model_1") == "model_1":
        r.pop("adjustment2", None)
        r.pop("ip_validity", None)
        adj = r.get("adjustment")
        if isinstance(adj, dict) and adj.get("scores"):
            adj["value"] = None
        return
    r.pop("adjustment", None)
    r.pop("pioneering_rate", None)
    r.pop("pioneering_reason", None)
    a2 = r.setdefault("adjustment2", {})
    if a2.get("rational_rate") is not None:
        a2.pop("scores", None)  # 직접 입력이 점수보다 우선
    elif not a2.get("scores"):
        a2.pop("scores", None)
    ipv = r.get("ip_validity")
    if isinstance(ipv, dict):
        if ipv.get("scores"):
            ipv.pop("value", None)
        elif ipv.get("value") is None:
            r.pop("ip_validity")  # 유효성 미반영 (엔진이 경고)


def section_errors(section: Section, errors: list[str]) -> list[str]:
    prefixes = section.error_prefixes
    return [e for e in errors if e.split(":", 1)[0].startswith(prefixes)] if prefixes else []
