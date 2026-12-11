# -*- coding: utf-8 -*-
"""ideal_buy 强制补齐单测：模型未输出时用 MA5/支撑位回填数值。"""

from src.analyzer import AnalysisResult, validate_sniper_price_sanity


def _result(*, decision_type: str = "buy", with_ideal: bool = False, ideal_raw=None) -> AnalysisResult:
    sp = {}
    if with_ideal:
        sp["ideal_buy"] = "13.00"
    if ideal_raw is not None:
        sp["ideal_buy"] = ideal_raw
    return AnalysisResult(
        code="600537",
        name="绿发电力",
        sentiment_score=70,
        trend_prediction="看多",
        operation_advice="买入" if decision_type == "buy" else "观望",
        decision_type=decision_type,
        report_language="zh",
        current_price=12.5,
        dashboard={
            "core_conclusion": {"one_sentence": "测试"},
            "battle_plan": {"sniper_points": sp},
            "data_perspective": {
                "price_position": {
                    "current_price": 12.5,
                    "support_level": 11.0,
                    "resistance_level": 14.0,
                }
            },
        },
    )


def _ctx(ma5=12.2):
    return {"trend_result": {"ma5": ma5}, "realtime": {"price": 12.5}}


def test_backfill_ideal_buy_buy_decision():
    r = _result(decision_type="buy", with_ideal=False)
    validate_sniper_price_sanity(r, _ctx(ma5=12.2), emit_log=False)
    sp = r.dashboard["battle_plan"]["sniper_points"]
    assert sp.get("ideal_buy") == "12.20", sp
    sanity = r.dashboard["data_perspective"]["price_sanity"]
    assert sanity["ideal_buy"] == 12.2
    assert sanity.get("ideal_buy_fallback") is True


def test_backfill_ideal_buy_watch_decision():
    """观察结论同样强制补齐 ideal_buy。"""
    r = _result(decision_type="hold", with_ideal=False)
    validate_sniper_price_sanity(r, _ctx(ma5=12.2), emit_log=False)
    sp = r.dashboard["battle_plan"]["sniper_points"]
    assert sp.get("ideal_buy") == "12.20", sp


def test_backfill_uses_support_when_no_ma5():
    r = _result(decision_type="buy", with_ideal=False)
    validate_sniper_price_sanity(r, {"realtime": {"price": 12.5}}, emit_log=False)
    sp = r.dashboard["battle_plan"]["sniper_points"]
    assert sp.get("ideal_buy") == "11.00", sp  # support_level


def test_existing_ideal_buy_not_overwritten():
    r = _result(decision_type="buy", with_ideal=True)
    validate_sniper_price_sanity(r, _ctx(ma5=12.2), emit_log=False)
    sp = r.dashboard["battle_plan"]["sniper_points"]
    assert sp.get("ideal_buy") == "13.00", sp


def test_no_dashboard_is_noop():
    r = _result(decision_type="buy", with_ideal=False)
    r.dashboard = None
    warnings = validate_sniper_price_sanity(r, _ctx(ma5=12.2), emit_log=False)
    assert isinstance(warnings, list)


def test_invalid_raw_ideal_buy_is_not_backfilled():
    """模型输出了但无法解析的无效价格（溢出/无命名参考）应保留 None，供既有校验表达无效语义。"""
    for raw in (10 ** 400, "10% above MA60", "10% above resistance"):
        r = _result(decision_type="buy", ideal_raw=raw)
        validate_sniper_price_sanity(r, _ctx(ma5=12.2), emit_log=False)
        sanity = r.dashboard["data_perspective"]["price_sanity"]
        assert sanity["ideal_buy"] is None, raw
        assert sanity.get("ideal_buy_fallback") is not True, raw


def test_sell_decision_never_backfills_ideal_buy():
    """卖出结论不应被回填理想买入价。"""
    r = _result(decision_type="sell", with_ideal=False)
    validate_sniper_price_sanity(r, _ctx(ma5=12.2), emit_log=False)
    sp = r.dashboard["battle_plan"]["sniper_points"]
    assert sp.get("ideal_buy") is None, sp
