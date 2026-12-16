"""Phase Q: 자문 답에 따라 고르는 계산 방식 (준비기간 운전자본)."""

from __future__ import annotations

import math

from tve_engine import evaluate

from .conftest import make_input


def _prep(mode: str):  # type: ignore[no-untyped-def]
    return evaluate(
        make_input(
            {
                "economic_life": {"years": 3, "commercialization_lead_years": 2},
                "revenue": {"values": [0, 0, 100, 120, 130]},
                "operating": {"nwc_ratio": 0.15, "nwc_idle": mode},
            }
        )
    )


def test_nwc_idle_release_and_hold() -> None:
    release, hold = _prep("release"), _prep("hold")
    base_nwc = release.table[0].nwc - release.table[0].delta_nwc  # 기준연도 잔액
    assert base_nwc > 0
    # release: 준비기간 첫해에 잔액이 0이 되어 환입(음의 증가)
    assert release.table[0].nwc == 0
    assert math.isclose(release.table[0].delta_nwc, -base_nwc)
    # hold: 준비기간 동안 잔액 유지, 매출이 생기는 해에 차이만 투입
    assert [round(r.nwc, 9) for r in hold.table[:2]] == [round(base_nwc, 9)] * 2
    assert hold.table[0].delta_nwc == 0 and hold.table[1].delta_nwc == 0
    assert math.isclose(hold.table[2].delta_nwc, 100 * 0.15 - base_nwc)
    assert "nwc.idle_release" in {a.id for a in release.assumptions}
    assert "nwc.idle_hold" in {a.id for a in hold.assumptions}
    assert release.tech_value != hold.tech_value


def test_idle_assumption_only_when_relevant() -> None:
    r = evaluate(make_input({"operating": {"nwc_ratio": 0.1}}))
    ids = {a.id for a in r.assumptions}
    assert "nwc.idle_release" not in ids and "nwc.idle_hold" not in ids
