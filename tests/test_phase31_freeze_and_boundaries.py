from dataclasses import dataclass

from src.build_static_site import _render_13f_stock_card
from src.pool_aggregation import (
    annotate_similar_prev_cusips,
    apply_pool_wide_event_protection,
    issuer_name_similarity,
)
from src.changes import HoldingChangeRecord


@dataclass
class _Snap:
    cusip: str
    name_of_issuer: str
    shares: float
    title_of_class: str = "COM"
    put_call: str = ""


def _rec(inst, cusip, name, change_type, prev_sh=0, curr_sh=0, title="COM"):
    return HoldingChangeRecord(
        institution=inst,
        cusip=cusip,
        name_of_issuer=name,
        change_type=change_type,
        prev_shares=prev_sh,
        curr_shares=curr_sh,
        shares_diff=curr_sh - prev_sh,
        shares_change_pct=0.0,
        prev_weight=0.0,
        curr_weight=0.0,
        weight_diff=0.0,
        prev_value_usd=0.0,
        curr_value_usd=0.0,
        title_of_class=title,
    )


def test_01_set_replaced_overlap_79_80_81_boundary():
    """79%/80%/81% 경계 시험: 80% 미만은 미탐지, 80% 및 81%는 CUSIP_SET_REPLACED 탐지."""
    for pct, expected in [(79, False), (80, True), (81, True)]:
        recs = []
        for i in range(100):
            inst = f"INST_{i:03d}"
            if i < pct:
                recs.append(_rec(inst, "OLD000001", "BOUNDARY ALPHA", "NOT_IN_LATEST_REPORT", prev_sh=100 + i, curr_sh=0))
                recs.append(_rec(inst, "NEW000001", "BOUNDARY ALPHABETIC", "NEW", prev_sh=0, curr_sh=100 + i * 2))
            else:
                recs.append(_rec(inst, "OLD000001", "BOUNDARY ALPHA", "MAINTAINED", prev_sh=100 + i, curr_sh=100 + i))

        protected, stats = apply_pool_wide_event_protection(recs, allow_adr_common=False)
        flags = {r.event_flag for r in protected if r.event_flag}
        if expected:
            assert "CUSIP_SET_REPLACED" in flags, f"pct={pct} should trigger CUSIP_SET_REPLACED"
            assert stats["set_replaced_pairs_count"] == 1
        else:
            assert "CUSIP_SET_REPLACED" not in flags, f"pct={pct} should NOT trigger CUSIP_SET_REPLACED"
            assert stats["set_replaced_pairs_count"] == 0


def test_02_teva_vs_atea_rejected_by_core_name_similarity():
    """TEVA PHARMACEUTICAL vs ATEA PHARMACEUTICALS처럼 산업군 일반어만 겹치는 오매칭이 거부된다."""
    assert issuer_name_similarity("TEVA PHARMACEUTICAL INDS LTD", "ATEA PHARMACEUTICALS INC") == 0.0

    # 1:1 CHANGE/소프트 플래그에서도 차단되는지 검증
    recs = [
        _rec("INST_A", "881624209", "TEVA PHARMACEUTICAL INDS LTD", "NOT_IN_LATEST_REPORT", prev_sh=5000, curr_sh=0, title="SPONSORED ADS"),
        _rec("INST_A", "04683R106", "ATEA PHARMACEUTICALS INC", "NEW", prev_sh=0, curr_sh=5000, title="COM"),
    ]
    protected, stats = apply_pool_wide_event_protection(recs, allow_adr_common=False)
    assert stats["cusip_change_pairs_count"] == 0
    assert all(r.event_flag is None for r in protected)

    # 소프트 플래그(annotate_similar_prev_cusips)에서도 차단
    items = [{"cusip": "04683R106", "name_of_issuer": "ATEA PHARMACEUTICALS INC", "institutions_new": ["INST_A"]}]
    prev_snap = {"INST_A": [_Snap("881624209", "TEVA PHARMACEUTICAL INDS LTD", 5000, "SPONSORED ADS")]}
    curr_snap = {"INST_A": [_Snap("04683R106", "ATEA PHARMACEUTICALS INC", 5000, "COM")]}
    annotate_similar_prev_cusips(items, prev_snap, curr_snap)
    assert "soft_similar_prev_cusip" not in items[0]


def test_03_adr_common_transition_positive_and_negative():
    """예탁증서 <-> 보통주 전환 규칙: allow_adr_common=True일 때만 80%+ 동반 교체를 잡고, 부분 잔류·펀드는 차단한다."""
    # 양성: 5곳 모두 ADR(SPONSORED ADS)에서 보통주(SHS)로 동반 교체 (수량 비율은 상이)
    recs_pos = []
    for i, mult in enumerate([0.9, 1.0, 1.1, 1.4, 2.0]):
        inst = f"INST_{i}"
        recs_pos.append(_rec(inst, "881624209", "TEVA PHARMACEUTICAL INDS LTD", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0, title="SPONSORED ADS"))
        recs_pos.append(_rec(inst, "M8769Q102", "TEVA PHARMACEUTICAL INDS LTD", "NEW", prev_sh=0, curr_sh=int(1000 * mult), title="SHS"))

    _, stats_off = apply_pool_wide_event_protection(recs_pos, allow_adr_common=False)
    assert stats_off["set_replaced_pairs_count"] == 0

    _, stats_on = apply_pool_wide_event_protection(recs_pos, allow_adr_common=True)
    assert stats_on["set_replaced_pairs_count"] == 1
    assert len(stats_on["set_replaced_adr_pairs"]) == 1

    # 음성 1: 5곳 중 2곳이 구 ADR을 계속 보유(60% 교체) -> 차단
    recs_neg_partial = []
    for i in range(5):
        inst = f"INST_{i}"
        if i < 3:
            recs_neg_partial.append(_rec(inst, "881624209", "TEVA PHARMACEUTICAL INDS LTD", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0, title="SPONSORED ADS"))
            recs_neg_partial.append(_rec(inst, "M8769Q102", "TEVA PHARMACEUTICAL INDS LTD", "NEW", prev_sh=0, curr_sh=1000, title="SHS"))
        else:
            recs_neg_partial.append(_rec(inst, "881624209", "TEVA PHARMACEUTICAL INDS LTD", "MAINTAINED", prev_sh=1000, curr_sh=1000, title="SPONSORED ADS"))

    _, stats_neg = apply_pool_wide_event_protection(recs_neg_partial, allow_adr_common=True)
    assert stats_neg["set_replaced_pairs_count"] == 0


def test_04_sec_13f_list_replaced_off_and_new_to_list_on():
    """카드 렌더링에서 '13(f) 목록에서 교체됨'은 제거되고, 'NEW_TO_LIST' 공식 목록 표시만 유지된다."""
    item = {
        "cusip": "M8769Q102",
        "name_of_issuer": "TEVA PHARMACEUTICAL INDS LTD",
        "net_score": 7,
        "new_count": 7,
        "inc_count": 0,
        "dec_count": 0,
        "not_in_report_count": 0,
        "total_active_holders": 7,
        "institutions_new": ["A", "B"],
        "is_new_to_sec_list": True,
        "sec_list_replaced_from": "881624209",
    }
    html = _render_13f_stock_card(item, 19)
    assert "NEW_TO_LIST" in html
    assert "13(f) 목록에서 교체됨" not in html
