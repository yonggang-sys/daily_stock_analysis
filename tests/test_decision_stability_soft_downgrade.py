# -*- coding: utf-8 -*-
"""软降权单测：资金流缺失但腾讯实时量价可用时，保留买入结论与评分，仅降一档置信度。"""

from src.analyzer import AnalysisResult, stabilize_decision_with_structure


def _buy_result(score: int = 82, confidence: str = "高") -> AnalysisResult:
    return AnalysisResult(
        code="600537",
        name="绿发电力",
        sentiment_score=score,
        trend_prediction="强烈看多",
        operation_advice="买入",
        decision_type="buy",
        confidence_level=confidence,
        report_language="zh",
        current_price=12.5,
        dashboard={
            "core_conclusion": {"one_sentence": "强多头"},
            "data_perspective": {
                "price_position": {"current_price": 12.5, "support_level": 11.0, "resistance_level": 14.0}
            },
        },
    )


def _failed_flow() -> dict:
    return {"capital_flow": {"status": "failed", "data": {"stock_flow": {}}}}


def _realtime_ok() -> dict:
    return {"volume_ratio": 1.8, "turnover_rate": 3.2, "price": 12.5}


def test_soft_downgrade_preserves_buy_and_score():
    r = _buy_result(score=82, confidence="高")
    stabilize_decision_with_structure(r, None, _failed_flow(), realtime_data=_realtime_ok())
    assert r.decision_type == "buy"
    assert r.operation_advice == "买入"
    assert r.sentiment_score == 82
    assert r.confidence_level == "中"
    stability = r.dashboard["decision_stability"]
    assert stability.get("soft_downgrade") is True
    assert "资金流源受限" in str(r.risk_warning)


def test_soft_downgrade_notch_mapping():
    for before, after in (("高", "中"), ("中", "低"), ("低", "低")):
        r = _buy_result(score=75, confidence=before)
        stabilize_decision_with_structure(r, None, _failed_flow(), realtime_data=_realtime_ok())
        assert r.confidence_level == after, (before, r.confidence_level)


def test_no_realtime_keeps_hard_downgrade():
    """无量比/换手率仍走原一刀切降级（未传 realtime_data）。"""
    r = _buy_result(score=82, confidence="高")
    stabilize_decision_with_structure(r, None, _failed_flow())
    assert r.decision_type == "hold"
    assert r.sentiment_score <= 59


def test_partial_realtime_keeps_hard_downgrade():
    """只有量比、缺换手率 -> 视为量价不可用，仍一刀切。"""
    r = _buy_result(score=82, confidence="高")
    stabilize_decision_with_structure(r, None, _failed_flow(), realtime_data={"volume_ratio": 1.8})
    assert r.decision_type == "hold"


def test_na_realtime_keeps_hard_downgrade():
    """量比为 N/A -> 视为不可用。"""
    r = _buy_result(score=82, confidence="高")
    stabilize_decision_with_structure(r, None, _failed_flow(), realtime_data={"volume_ratio": "N/A", "turnover_rate": 2.1})
    assert r.decision_type == "hold"


def test_soft_downgrade_no_duplicate_risk_note():
    r = _buy_result(score=70, confidence="中")
    r.risk_warning = "已有风险提示"
    stabilize_decision_with_structure(r, None, _failed_flow(), realtime_data=_realtime_ok())
    stabilize_decision_with_structure(r, None, _failed_flow(), realtime_data=_realtime_ok())
    assert r.risk_warning.count("资金流源受限") == 1
