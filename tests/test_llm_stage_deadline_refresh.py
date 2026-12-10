# -*- coding: utf-8 -*-
"""Tests for the LLM-stage deadline refresh (2026-12-10 per-stock budget split).

The whole-stock deadline starts at dispatch and used to cover data fetch +
news + LLM in one budget. When data sources retry, the LLM stage was left with
too little time and got cancelled right as the model began answering. These
tests pin the two required behaviours:

1. Refreshing the deadline before it expires lets a long LLM stage finish.
2. The watchdog still cancels a stock that hangs past the refreshed deadline.
"""

from __future__ import annotations

import time

from src.core.pipeline import _DaemonThreadStockExecutor
from src.core.stock_execution_context import (
    StockCancellationToken,
    get_current_stock_cancellation,
)


def test_token_refresh_deadline_extends_budget() -> None:
    token = StockCancellationToken(deadline=time.monotonic() + 1)
    assert 0 < token.remaining_seconds() <= 1
    token.refresh_deadline(90)
    assert 88 < token.remaining_seconds() <= 90
    assert not token.is_cancelled()


def test_token_refresh_ignores_cancelled_and_invalid() -> None:
    token = StockCancellationToken(deadline=time.monotonic() + 5)
    token.refresh_deadline(None)
    token.refresh_deadline(0)
    token.refresh_deadline("not-a-number")
    assert 3 < token.remaining_seconds() <= 5

    token.request_cancel()
    assert token.is_cancelled()
    token.refresh_deadline(120)
    # Already-cancelled token refuses a new deadline (remaining still the old one).
    assert 3 < token.remaining_seconds() <= 5


def test_refresh_before_deadline_lets_llm_stage_finish() -> None:
    """Real-world timing: fetch 0.15s within a 0.4s budget, then refresh to 0.5s for LLM."""

    def work(_code: str) -> str:
        time.sleep(0.15)  # simulated data fetch
        tok = get_current_stock_cancellation()
        assert tok is not None
        tok.refresh_deadline(0.5)  # LLM stage budget
        time.sleep(0.35)  # simulated LLM call
        return "done"

    executor = _DaemonThreadStockExecutor(timeout_seconds=0.4, max_workers=1)
    future = executor.submit(work, "TEST")
    assert future.result(timeout=3) == "done"


def test_watchdog_still_cancels_after_refresh() -> None:
    """A stock hanging past the refreshed LLM budget must still be cancelled."""

    def work(_code: str) -> str:
        time.sleep(0.15)
        tok = get_current_stock_cancellation()
        assert tok is not None
        tok.refresh_deadline(0.2)  # new budget ends ~0.35s after dispatch
        time.sleep(2.0)  # hang well past it
        return "should-not-happen"

    executor = _DaemonThreadStockExecutor(timeout_seconds=0.4, max_workers=1)
    future = executor.submit(work, "TEST2")
    assert future.result(timeout=3) is None
