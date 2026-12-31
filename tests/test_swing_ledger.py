"""PR-5 Tests: Real trade ledger fills, slippage bps attribution, realized R,
-8% drawdown halving circuit breaker, and QMT bridge auction limit-band filtering."""

from __future__ import annotations

import duckdb
import pandas as pd
import pytest

from cli.run_qmt_bridge import evaluate_auction_orders, to_xt_code
from core.db import init_tables
from core.swing_ledger import (
    compute_ledger_attribution,
    record_buy_fill,
    record_sell_fill,
    snapshot_daily_nav,
    update_position_stop,
)


def test_ledger_buy_sell_slippage_realized_r_and_drawdown_halver():
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_kline_daily (symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, amount DOUBLE, volume BIGINT, date DATE);
        INSERT INTO raw_kline_daily VALUES
            ('sh603169', 10.0, 10.5, 9.9, 10.2, 1e8, 100000, '2026-06-01'),
            ('sh603169', 11.5, 11.8, 11.2, 11.6, 1e8, 100000, '2026-06-05');
    """)

    # 1. Buy 10000 shares @ 10.05 (planned 10.00 -> +50 bps adverse buy slippage), stop 9.35 -> 1R = 7000 yuan
    b = record_buy_fill(
        con,
        trade_date="2026-06-01",
        symbol="sh603169",
        name="兰石重装",
        shares=10_000,
        actual_fill_price=10.05,
        planned_price=10.00,
        init_stop_bfq=9.35,
        primary_theme="可控核聚变",
        entry_strategy="pocket_pivot",
    )
    assert b["slippage_bps"] == pytest.approx(50.0)
    assert b["risk_1r_yuan"] == pytest.approx(7000.0)

    # Update stop to breakeven
    update_position_stop(con, "sh603169", 10.10, is_leader_mode=True, updated_date="2026-06-03")
    pos_row = con.execute("SELECT current_stop_bfq, is_leader_mode FROM portfolio_positions WHERE symbol='sh603169'").fetchone()
    assert pos_row == (pytest.approx(10.10), True)

    # NAV snapshot on peak day (equity = 400k cash + 102k mv = 502k)
    nav1 = snapshot_daily_nav(con, "2026-06-01", cash_yuan=400_000.0)
    assert nav1["equity_yuan"] == pytest.approx(502_000.0)
    assert nav1["drawdown_pct"] == 0.0

    # 2. Sell @ 11.45 (planned 11.50 -> +43.48 bps adverse sell slippage) -> ~ +13,890 net pnl -> ~ +1.98R
    s = record_sell_fill(
        con,
        trade_date="2026-06-05",
        symbol="sh603169",
        shares=10_000,
        actual_fill_price=11.45,
        planned_price=11.50,
        exit_reason="TRAILING_MA10",
    )
    assert s["slippage_bps"] == pytest.approx(43.48, abs=0.1)
    assert s["realized_pnl_yuan"] > 13_500.0
    assert s["realized_r"] > 1.9
    assert con.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 0

    # 3. Simulate -9% NAV drawdown -> triggers drawdown_halved == True!
    nav2 = snapshot_daily_nav(con, "2026-06-10", cash_yuan=455_000.0)
    assert nav2["drawdown_pct"] <= -0.09
    attr = compute_ledger_attribution(con, as_of_date="2026-06-10", account_equity=500_000.0, drawdown_threshold=0.08)
    assert attr["closed_trades"] == 1
    assert attr["win_rate_pct"] == 100.0
    assert attr["drawdown_halved"] is True


def test_qmt_bridge_auction_limit_band_filtering():
    assert to_xt_code("sh603169") == "603169.SH"
    assert to_xt_code("sz300308") == "300308.SZ"
    assert to_xt_code("bj920001") == "920001.BJ"

    orders = pd.DataFrame([
        # BUY inside band [9.70, 10.35] -> SUBMIT
        {"order_side": "BUY", "symbol": "sh603169", "shares": 1000, "ref_close_bfq": 10.0, "limit_low_bfq": 9.70, "limit_high_bfq": 10.35, "action_reason": "OFFENSE+pocket_pivot"},
        # BUY gapped up +5% (10.50 > 10.35) -> SKIP_OUT_OF_BAND
        {"order_side": "BUY", "symbol": "sz300308", "shares": 500, "ref_close_bfq": 10.0, "limit_low_bfq": 9.70, "limit_high_bfq": 10.35, "action_reason": "OFFENSE+rps_pullback"},
        # SELL -> SUBMIT at protective limit_low_bfq
        {"order_side": "SELL", "symbol": "sz000001", "shares": 2000, "ref_close_bfq": 12.0, "limit_low_bfq": 10.80, "limit_high_bfq": 12.24, "action_reason": "STOP_LOSS"},
        # UPDATE_STOP -> NOTE_ONLY
        {"order_side": "UPDATE_STOP", "symbol": "sh600519", "shares": 100, "ref_close_bfq": 1500.0, "limit_low_bfq": None, "limit_high_bfq": None, "action_reason": "RAISE_TO_BREAKEVEN"},
    ])
    decisions = evaluate_auction_orders(
        orders,
        {"603169.SH": 10.15, "300308.SZ": 10.50, "000001.SZ": 11.80},
    )
    by_sym = {d["symbol"]: d for d in decisions}
    assert by_sym["sh603169"]["decision"] == "SUBMIT"
    assert by_sym["sz300308"]["decision"] == "SKIP_OUT_OF_BAND"
    assert by_sym["sz000001"]["decision"] == "SUBMIT" and by_sym["sz000001"]["order_price"] == 10.80
    assert by_sym["sh600519"]["decision"] == "NOTE_ONLY"


def test_ledger_idempotent_trade_id_and_ex_div_sell_pnl():
    con = duckdb.connect(":memory:")
    init_tables(con)

    # Buy with entry_hfq_factor = 1.0, duplicate trade_id must be skipped without doubling shares
    r1 = record_buy_fill(
        con, trade_date="2026-12-01", symbol="sh603169", name="兰石重装",
        shares=1000, actual_fill_price=20.0, init_stop_bfq=18.6,
        entry_hfq_factor=1.0, trade_id="QMT-20261201-B-603169.SH-1001",
    )
    r1_dup = record_buy_fill(
        con, trade_date="2026-12-01", symbol="sh603169", name="兰石重装",
        shares=1000, actual_fill_price=20.0, init_stop_bfq=18.6,
        entry_hfq_factor=1.0, trade_id="QMT-20261201-B-603169.SH-1001",
    )
    assert r1_dup.get("skipped_duplicate") is True
    sh = con.execute("SELECT shares FROM portfolio_positions WHERE symbol = 'sh603169'").fetchone()[0]
    assert sh == 1000

    # Simulate 10送10 ex-dividend (hfq_factor doubles 1.0 -> 2.0, unadjusted price halves 20 -> 10.5 = +5% gain!)
    s1 = record_sell_fill(
        con, trade_date="2026-12-10", symbol="sh603169",
        shares=1000, actual_fill_price=10.5, exit_hfq_factor=2.0,
        trade_id="QMT-20261210-S-603169.SH-2001",
    )
    assert s1["realized_pnl_yuan"] > 450.0, f"Ex-div sell should be profitable, got {s1}"
    s1_dup = record_sell_fill(
        con, trade_date="2026-12-10", symbol="sh603169",
        shares=1000, actual_fill_price=10.5, exit_hfq_factor=2.0,
        trade_id="QMT-20261210-S-603169.SH-2001",
    )
    assert s1_dup.get("skipped_duplicate") is True
    con.close()


def test_ledger_3d_attribution_passthrough_buy_to_sell():
    """验证 BUY -> portfolio_positions -> SELL 全链路透传 strategy/primary_theme/theme_stage_group/role_group 及三维归因聚合。"""
    from core.swing_ledger import compute_ledger_attribution_3d

    con = duckdb.connect(":memory:")
    init_tables(con)

    # 第 1 笔：盈利 +2R（ma_volume / STARTUP_FERMENT / CORE）
    record_buy_fill(
        con,
        trade_date="2026-06-01",
        symbol="sh600001",
        name="龙头A",
        shares=1000,
        actual_fill_price=10.0,
        init_stop_bfq=9.0,
        primary_theme="商业航天",
        entry_strategy="ma_volume",
        theme_stage_group="STARTUP_FERMENT",
        role_group="CORE",
    )
    pos_row = con.execute(
        "SELECT strategy, primary_theme, theme_stage_group, role_group FROM portfolio_positions WHERE symbol = 'sh600001'"
    ).fetchone()
    assert pos_row == ("ma_volume", "商业航天", "STARTUP_FERMENT", "CORE")

    record_sell_fill(
        con,
        trade_date="2026-06-05",
        symbol="sh600001",
        shares=1000,
        actual_fill_price=12.0,
        exit_reason="TRAILING_MA10",
    )
    sell_row = con.execute(
        "SELECT strategy, primary_theme, theme_stage_group, role_group FROM trades_ledger WHERE side = 'SELL' AND symbol = 'sh600001'"
    ).fetchone()
    assert sell_row == ("ma_volume", "商业航天", "STARTUP_FERMENT", "CORE")

    # 第 2 笔：亏损 -1R（vcp_contraction / DIVERGENCE / PIONEER）
    record_buy_fill(
        con,
        trade_date="2026-06-02",
        symbol="sz000002",
        name="先锋B",
        shares=1000,
        actual_fill_price=20.0,
        init_stop_bfq=19.0,
        primary_theme="可控核聚变",
        entry_strategy="vcp_contraction",
        theme_stage_group="DIVERGENCE",
        role_group="PIONEER",
    )
    record_sell_fill(
        con,
        trade_date="2026-06-06",
        symbol="sz000002",
        shares=1000,
        actual_fill_price=19.0,
        exit_reason="STOP_LOSS",
    )

    attr_3d = compute_ledger_attribution_3d(con)
    assert len(attr_3d) == 2
    assert list(attr_3d["strategy"]) == ["ma_volume", "vcp_contraction"]
    top = attr_3d.iloc[0]
    assert top["theme_stage_group"] == "STARTUP_FERMENT"
    assert top["role_group"] == "CORE"
    assert int(top["filled_trades"]) == 1
    assert top["win_rate_pct"] == pytest.approx(100.0)
    assert top["expectancy_r"] > 1.5

    bot = attr_3d.iloc[1]
    assert bot["theme_stage_group"] == "DIVERGENCE"
    assert bot["role_group"] == "PIONEER"
    assert bot["expectancy_r"] < -0.9
    con.close()

