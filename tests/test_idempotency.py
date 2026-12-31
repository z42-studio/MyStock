"""Idempotency & atomicity tests for MyStock (ledger, backtest, sentiment sync, sw sync)."""

from __future__ import annotations

from unittest.mock import patch

import duckdb
import pandas as pd
import pytest

from core.db import get_connection, init_tables
from core.sentiment_sync import _insert, _sync_dt
from core.sw_sync import sync_industry
from core.swing_backtest import run_walk_forward_backtest
from core.swing_ledger import record_buy_fill, record_sell_fill


def test_ledger_buy_sell_idempotent_with_attached_vault(tmp_path):
    """Verify transactional BUY/SELL and duplicate trade_id idempotency on file-backed vault DB."""
    db_path = str(tmp_path / "tdx.db")
    con = get_connection(db_path)
    try:
        init_tables(con)
        r1 = record_buy_fill(
            con,
            trade_date="2026-04-10",
            symbol="sh600001",
            name="测试股",
            shares=1000,
            actual_fill_price=10.0,
            init_stop_bfq=9.3,
            trade_id="OS-20260410-sh600001",
            entry_strategy="ma_volume",
            theme_stage_group="STARTUP_FERMENT",
            role_group="CORE",
        )
        assert not r1.get("skipped_duplicate")

        # Duplicate click with same trade_id must be skipped without doubling shares
        r2 = record_buy_fill(
            con,
            trade_date="2026-04-10",
            symbol="sh600001",
            name="测试股",
            shares=1000,
            actual_fill_price=10.0,
            init_stop_bfq=9.3,
            trade_id="OS-20260410-sh600001",
        )
        assert r2.get("skipped_duplicate") is True
        pos = con.execute("SELECT shares FROM portfolio_positions WHERE symbol = 'sh600001'").fetchone()
        assert pos == (1000,)
        cnt = con.execute("SELECT COUNT(*) FROM trades_ledger WHERE side = 'BUY'").fetchone()[0]
        assert cnt == 1

        # Sell with deterministic trade_id, then retry same trade_id
        s1 = record_sell_fill(
            con,
            trade_date="2026-04-15",
            symbol="sh600001",
            shares=1000,
            actual_fill_price=11.0,
            trade_id="UI-S-20260415-sh600001-1000-11.0000",
        )
        assert not s1.get("skipped_duplicate")
        s2 = record_sell_fill(
            con,
            trade_date="2026-04-15",
            symbol="sh600001",
            shares=1000,
            actual_fill_price=11.0,
            trade_id="UI-S-20260415-sh600001-1000-11.0000",
        )
        assert s2.get("skipped_duplicate") is True
        sell_cnt = con.execute("SELECT COUNT(*) FROM trades_ledger WHERE side = 'SELL'").fetchone()[0]
        assert sell_cnt == 1
    finally:
        con.close()


def test_backtest_scoped_delete_and_empty_cleanup():
    """Subset strategy re-run preserves other strategies; empty result clears stale rows in scope."""
    con = duckdb.connect(":memory:")
    init_tables(con)

    # Pre-seed two strategies under price_only
    con.execute("""
        INSERT INTO strategy_eval_summary (
            eval_mode, split_tag, strategy, pattern_family, bucket_filter,
            signals_cnt, filled_trades, unfillable_cnt, unfillable_rate_pct,
            skipped_gap_cnt, win_rate_pct, payoff_ratio, expectancy_r,
            max_consec_losses, avg_hold_days, split_date, updated_at
        ) VALUES
            ('price_only', 'ALL', 'ma_volume', 'PULLBACK', 'ALL', 10, 10, 0, 0.0, 0, 50.0, 1.5, 0.25, 2, 5.0, DATE '2026-01-01', CURRENT_TIMESTAMP),
            ('price_only', 'ALL', 'rps_breakout', 'BREAKOUT', 'ALL', 10, 10, 0, 0.0, 0, 50.0, 1.5, 0.25, 2, 5.0, DATE '2026-01-01', CURRENT_TIMESTAMP)
    """)

    # Re-run ONLY ma_volume with 0 signals -> should clear ma_volume but preserve rps_breakout
    summary_df, trades = run_walk_forward_backtest(
        con,
        mode="price_only",
        strategies=["ma_volume"],
        save_summary=True,
    )
    assert summary_df.empty and trades == []
    remaining = [
        r[0]
        for r in con.execute(
            "SELECT strategy FROM strategy_eval_summary WHERE eval_mode = 'price_only' ORDER BY strategy"
        ).fetchall()
    ]
    assert remaining == ["rps_breakout"]

    # Re-run all strategies (strategies=None) with 0 signals -> should clear rps_breakout too
    run_walk_forward_backtest(con, mode="price_only", strategies=None, save_summary=True)
    cnt = con.execute("SELECT COUNT(*) FROM strategy_eval_summary WHERE eval_mode = 'price_only'").fetchone()[0]
    assert cnt == 0
    con.close()


def test_sentiment_sync_null_vs_empty_pool_and_dedup():
    """data:null preserves stale rows; data:{pool:[]} clears stale rows; duplicate symbols deduped."""
    con = duckdb.connect(":memory:")
    init_tables(con)

    # Seed 2 rows with duplicate symbol -> dedup keeps 1 row without PK error
    df_dup = pd.DataFrame([
        {
            "trade_date": "2026-04-10", "symbol": "sh600001", "name": "A1", "close": 10.0,
            "pct_change": -10.0, "amount": 1e8, "floatmv": 1e9, "turnover": 5.0,
            "seal_amount": 1e7, "last_seal_time": "14:50:00", "consecutive_dt": 1,
            "open_count": 0, "industry": "IT",
        },
        {
            "trade_date": "2026-04-10", "symbol": "sh600001", "name": "A2", "close": 10.0,
            "pct_change": -10.0, "amount": 1e8, "floatmv": 1e9, "turnover": 5.0,
            "seal_amount": 1e7, "last_seal_time": "14:55:00", "consecutive_dt": 1,
            "open_count": 0, "industry": "IT",
        },
    ])
    n = _insert(con, "dt_pool_daily", df_dup, "20260410")
    assert n == 1
    assert con.execute("SELECT name FROM dt_pool_daily").fetchone() == ("A2",)

    # Expired history (data: null -> _fetch_em_pool returns None): MUST preserve existing row
    with patch("core.sentiment_sync._fetch_em_pool", return_value=None):
        assert _sync_dt(con, "20260410") == 0
    assert con.execute("SELECT COUNT(*) FROM dt_pool_daily").fetchone()[0] == 1

    # Valid empty pool (data: {"pool": []} -> _fetch_em_pool returns []): MUST clear stale intraday row
    with patch("core.sentiment_sync._fetch_em_pool", return_value=[]):
        assert _sync_dt(con, "20260410") == 0
    assert con.execute("SELECT COUNT(*) FROM dt_pool_daily").fetchone()[0] == 0
    con.close()


def test_sw_sync_preserves_existing_on_partial_failure():
    """Partial board fetch failure (<80% success) must NOT wipe industry_member."""
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("INSERT INTO industry_member VALUES ('sh600001', '老行业'), ('sz000001', '老行业')")

    boards = [(f"BK000{i}", f"行业{i}") for i in range(5)]

    def _flaky_constituents(board_code: str):
        if board_code == "BK0000":
            return ["600001"]
        raise RuntimeError("rate limited")

    with (
        patch("core.sw_sync.fetch_industry_boards", return_value=boards),
        patch("core.sw_sync.fetch_board_constituents", side_effect=_flaky_constituents),
    ):
        written = sync_industry(con, sleep=0.0)
        assert written == 0

    # Existing mappings must still be intact
    rows = con.execute("SELECT symbol FROM industry_member ORDER BY symbol").fetchall()
    assert rows == [("sh600001",), ("sz000001",)]
    con.close()
