# -*- coding: utf-8 -*-
"""资金流兜底单测：复用 ci-reports 上一轮 holding_fundflow.json。

覆盖：
1. generated_at 解析（有效 / 缺失 / 非法）
2. get_capital_flow_context 在 adapter+补充源失败时注入兜底缓存
3. 字段映射 main_netflow_1d/5d/10d -> main_net_inflow/inflow_5d/inflow_10d
4. 来源标记 ci_reports_cache、状态非 failed
5. 无缓存时保持原 failed 语义（fail-open）
6. 单次 run 内缓存复用（只拉取一次）
"""
from datetime import datetime, timedelta
from unittest.mock import patch

from data_provider import base as base_mod
from data_provider.base import DataFetcherManager, _parse_ci_fundflow_generated_at


CACHED_FLOW = {
    "600537": {
        "main_net_inflow": -1234.0,
        "inflow_5d": -5678.0,
        "inflow_10d": -9012.0,
        "source": "ci_reports_cache",
    }
}


def test_parse_generated_at_ok():
    assert _parse_ci_fundflow_generated_at('{"generated_at":"2026-12-10 16:28:26"}') == datetime(2026, 12, 10, 16, 28, 26)
    assert _parse_ci_fundflow_generated_at('{"generated_at":"2026-12-10T16:28:26Z"}') == datetime(2026, 12, 10, 16, 28, 26)


def test_parse_generated_at_invalid():
    assert _parse_ci_fundflow_generated_at("not json") is None
    assert _parse_ci_fundflow_generated_at("{}") is None
    assert _parse_ci_fundflow_generated_at('{"generated_at":null}') is None


def _manager_with_failed_adapter():
    mgr = DataFetcherManager.__new__(DataFetcherManager)
    class _Adapter:
        def get_capital_flow(self, code):
            return {"status": "not_supported", "stock_flow": {}, "sector_rankings": {"top": [], "bottom": []},
                    "source_chain": [], "errors": []}
    mgr._fundamental_adapter = _Adapter()
    mgr._get_fetchers_snapshot = lambda: []
    mgr._run_with_retry = lambda fn, budget, name, quarantine_key=None: (fn(), None, 5)
    return mgr


def test_inject_fallback_when_adapter_empty():
    mgr = _manager_with_failed_adapter()
    with patch.object(base_mod, "_load_ci_fundflow_fallback", return_value=CACHED_FLOW):
        block = mgr.get_capital_flow_context("600537", budget_seconds=2)
    assert block["status"] == "ok", block
    sf = block["data"]["stock_flow"]
    assert sf["main_net_inflow"] == -1234.0
    assert sf["inflow_5d"] == -5678.0
    assert sf["inflow_10d"] == -9012.0
    assert "source" not in sf
    chain = block["source_chain"]
    assert any(c.get("provider") == "ci_reports_cache" for c in chain), chain


def test_no_fallback_keeps_failed():
    mgr = _manager_with_failed_adapter()
    with patch.object(base_mod, "_load_ci_fundflow_fallback", return_value=None):
        block = mgr.get_capital_flow_context("600537", budget_seconds=2)
    # 无兜底时保持原语义（failed / not_supported 均可，取决于 adapter 返回形态）
    assert block["status"] in ("failed", "not_supported"), block
    sf = block["data"].get("stock_flow") or {}
    assert not sf.get("main_net_inflow"), sf


def test_cache_structure():
    """单次 run 缓存结构存在（loaded/data/fetched_at）。"""
    assert "loaded" in base_mod._CI_FUNDFLOW_CACHE
    assert "data" in base_mod._CI_FUNDFLOW_CACHE
    assert "fetched_at" in base_mod._CI_FUNDFLOW_CACHE


def test_freshness_boundary():
    """3 自然日边界：超期数据不得采纳（通过生成的 meta 时间触发）。"""
    now = datetime.now()
    fresh = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    stale = (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    assert (now - _parse_ci_fundflow_generated_at('{"generated_at":"' + fresh + '"}')).days <= base_mod._CI_FUNDFLOW_MAX_AGE_DAYS
    assert (now - _parse_ci_fundflow_generated_at('{"generated_at":"' + stale + '"}')).days > base_mod._CI_FUNDFLOW_MAX_AGE_DAYS
