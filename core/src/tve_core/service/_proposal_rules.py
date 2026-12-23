"""제안 값을 평가 입력에 넣고 빼는 규칙 (순수 함수).

제안마다 그 값을 쓰는 산정 방식이 정해져 있다. 방식을 고르는 것은 평가자의 판단이므로 여기서
바꾸지 않고, 지금 방식에서 쓰이지 않는다는 사실을 알린다. 수용하기 전 값은 제안 기록에 남겨
거절할 때 되돌린다.
"""

from __future__ import annotations

import copy
from typing import Any, NamedTuple

from tve_engine.models import CurrencyUnit

from ..agents.proposals import Proposal

UNITS = frozenset(u.value for u in CurrencyUnit)
MONEY_KEYS = frozenset({"revenue.base_year_revenue", "revenue.values", "revenue.market_size"})


class Need(NamedTuple):
    """``prefix``로 시작하는 값은 ``path``가 ``allowed`` 중 하나일 때만 계산에 쓰인다."""

    prefix: str
    path: str
    allowed: tuple[str, ...]
    label: str
    default: str | None = None  # 입력에 없을 때 엔진이 쓰는 값
    strict: bool = False  # 다른 방식에서는 엔진이 이 값을 아예 받지 않는다


_REVENUE = "revenue.method"
_LIFE = "economic_life.method"
_TCT = ("tct_adjusted", "tct_model1")
_WACC = "discount_rate.method"
_RISK = "discount_rate.buildup.tech_risk_method"
_BASE = "royalty.base_rate.method"
_MODEL = "royalty.model"
_MODEL_1 = "로열티공제법 모델을 '모델 Ⅰ'"
_MODEL_2 = "로열티공제법 모델을 '모델 Ⅱ'"

NEEDS: tuple[Need, ...] = (
    Need("revenue.values", _REVENUE, ("explicit",), "매출 추정 방식을 '연도별 직접 입력'"),
    Need("revenue.growth_rates", _REVENUE, ("growth",), "매출 추정 방식을 '직전 연도 × 성장률'"),
    Need("revenue.market_", _REVENUE, ("market_share",), "매출 추정 방식을 '시장 규모 × 점유율'"),
    Need(
        "operating.capex_ratio",
        "operating.capex_method",
        ("ratio",),
        "자본적지출 추정을 '직접 추정'",
        default="ratio",
    ),
    Need("economic_life.tct.", _LIFE, _TCT, "경제적 수명 방식을 'TCT + 영향요인'"),
    Need("economic_life.factor_scores", _LIFE, _TCT, "경제적 수명 방식을 'TCT + 영향요인'"),
    Need("economic_life.elapsed_since", _LIFE, _TCT, "경제적 수명 방식을 'TCT + 영향요인'"),
    Need("discount_rate.buildup.", _WACC, ("wacc_buildup",), "할인율 방식을 'WACC 빌드업'"),
    Need(
        "discount_rate.buildup.tech_risk_premium",
        _RISK,
        ("direct",),
        "기술사업화 위험프리미엄을 '직접 입력'",
        default="direct",
    ),
    Need(
        "discount_rate.buildup.tech_risk_scores",
        _RISK,
        ("scores",),
        "기술사업화 위험프리미엄을 '평가표로 계산'",
        default="direct",
    ),
    Need(
        "royalty.base_rate.operating_margin",
        _BASE,
        ("rule_of_thumb",),
        "기준 로열티율 방법을 '③ 상관행법'",
    ),
    Need(
        "royalty.base_rate.industry.",
        _BASE,
        ("industry_stats",),
        "기준 로열티율 방법을 '② 업종별 통계'",
    ),
    Need("royalty.adjustment.", _MODEL, ("model_1",), _MODEL_1, "model_1", strict=True),
    Need("royalty.pioneering_rate", _MODEL, ("model_1",), _MODEL_1, "model_1", strict=True),
    Need("royalty.adjustment2.", _MODEL, ("model_2",), _MODEL_2, "model_1", strict=True),
    Need("royalty.ip_validity.", _MODEL, ("model_2",), _MODEL_2, "model_1", strict=True),
)

# 함께 넣을 수 없는 다른 방식의 값: 제안을 수용하면 비운다
EXCLUSIVE: dict[str, tuple[str, ...]] = {
    "contribution.industry_factor.value": (
        "contribution.industry_factor.max_intangible_ratio",
        "contribution.industry_factor.avg_tech_asset_ratio",
    ),
    "contribution.tech_strength.technical_scores": ("contribution.tech_strength.value",),
    "contribution.tech_strength.business_scores": ("contribution.tech_strength.value",),
    "royalty.adjustment.scores": ("royalty.adjustment.value",),
    "royalty.adjustment2.scores": ("royalty.adjustment2.rational_rate",),
    "royalty.ip_validity.scores": ("royalty.ip_validity.value",),
}


def get(draft: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(draft, dict):
            return None
        draft = draft.get(part)
    return draft


def same(a: Any, b: Any) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, int | float) and isinstance(b, int | float):
        return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))
    return bool(a == b)


def unmet(draft: dict[str, Any], key: str) -> Need | None:
    """이 값이 지금 방식에서 쓰이지 않으면 필요한 방식을 돌려준다."""
    for need in NEEDS:
        if not key.startswith(need.prefix):
            continue
        if (get(draft, need.path) or need.default) in need.allowed:
            continue
        if need.path == _BASE and get(draft, _MODEL) == "model_2" and ".industry." in key:
            continue  # 모델 Ⅱ는 방법과 관계없이 업종별 통계 사이를 보간한다
        return need
    return None


def unit_problem(draft: dict[str, Any], p: Proposal) -> str | None:
    """금액 제안의 단위가 평가 금액 단위와 다르면 그 설명. 숫자만 옮기면 자릿수가 틀린다."""
    unit = get(draft, "meta.currency_unit")
    if p.key not in MONEY_KEYS or not unit or p.unit not in UNITS or p.unit == unit:
        return None
    return f"제안 단위({p.unit})가 평가 금액 단위({unit})와 다릅니다"


def notes(draft: dict[str, Any], p: Proposal) -> list[str]:
    """제안 목록에 함께 보일 안내."""
    if p.status not in ("proposed", "accepted"):
        return []
    out = []
    need = unmet(draft, p.key)
    if p.key.startswith("royalty.") and not get(draft, "royalty"):
        out.append("로열티공제법을 켜야 쓰이는 값입니다. 쓰려면 입력 화면에서 먼저 켜세요")
    elif need is not None:
        out.append(f"지금 방식에서는 계산에 쓰이지 않습니다. 쓰려면 {need.label}(으)로 고르세요")
    problem = unit_problem(draft, p)
    if problem:
        out.append(problem)
    return out


def put(draft: dict[str, Any], key: str, value: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """값을 넣은 새 입력과, 되돌릴 때 쓸 수용 전 상태."""
    out = copy.deepcopy(draft)
    cleared = {}
    for path in EXCLUSIVE.get(key, ()):
        old = get(out, path)
        if old is not None:
            cleared[path] = old
            _set(out, path, None)
    parent, _, leaf = key.rpartition(".")
    undo = {"had": leaf in (get(out, parent) or {}), "before": get(out, key), "cleared": cleared}
    undo["created"] = _set(out, key, copy.deepcopy(value))
    return out, undo


def take_back(draft: dict[str, Any], key: str, undo: dict[str, Any]) -> dict[str, Any]:
    """제안을 수용하기 전 값으로 되돌린 새 입력. 그 사이 평가자가 바꾼 다른 값은 그대로 둔다."""
    out = copy.deepcopy(draft)
    if undo.get("had"):
        _set(out, key, undo.get("before"))
    else:
        *parents, leaf = key.split(".")
        node = get(out, ".".join(parents))
        if isinstance(node, dict):
            node.pop(leaf, None)
        for path in reversed(undo.get("created") or []):  # 제안 때문에 생긴 빈 묶음을 지운다
            *up, name = path.split(".")
            holder = get(out, ".".join(up)) if up else out
            if isinstance(holder, dict) and holder.get(name) == {}:
                del holder[name]
    for path, value in (undo.get("cleared") or {}).items():
        if get(out, path) is None:
            _set(out, path, value)
    return out


def _set(draft: dict[str, Any], path: str, value: Any) -> list[str]:
    """값을 넣는다. 없던 상위 묶음은 만들고 그 경로 목록을 돌려준다."""
    *parents, leaf = path.split(".")
    node, created = draft, []
    for i, part in enumerate(parents):
        if not isinstance(node.get(part), dict):
            node[part] = {}
            created.append(".".join(parents[: i + 1]))
        node = node[part]
    node[leaf] = value
    return created
