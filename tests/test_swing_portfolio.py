"""PR-4 Tests: Macro exposure cap, ATR constant-1R sizing, 35% theme/industry cap,
drawdown halver, small-sample break_risk guard, and ex-dividend stop adjustment."""

from __future__ import annotations

import duckdb
import pytest

from core.db import init_tables
from core.swing_portfolio import (
    compute_regime_exposure_cap,
    evaluate_open_positions,
    size_new_candidates,
)


def test_atr_constant_1r_sizing_high_vol_vs_low_vol():
    """高波动创业板票 (ATR=8%) 与低波动主板中军 (ATR=2.5%) 分得股数均严格满足单笔止损风险 <= 1.0% 且贴近 1R。"""
    equity = 1_000_000.0
    cands = [
        # High-vol ChiNext: price=20, ATR=1.6 (8%) -> stop_dist = min(3.2, 1.4) = 1.4 (7% cap!)
        # 1% equity = 10,000 -> 10000 / 1.4 = 7142 -> 7100 shares (mv=142,000 = 14.2% <= 25%)
        {
            "symbol": "sz300308", "name": "高波创业板", "strategy": "pocket_pivot",
            "primary_theme": "光通信", "industry_name": "通信设备",
            "action_bucket": "OFFENSE", "dragon_role": "CAPACITY_CORE",
            "close_bfq": 20.0, "atr14_bfq": 1.60, "expected_r": 0.45,
        },
        # Low-vol Mainboard: price=20, ATR=0.50 (2.5%) -> stop_dist = min(1.0, 1.4) = 1.0 (5%)
        # 1% equity = 10,000 -> 10000 / 1.0 = 10000 shares (mv=200,000 = 20.0% <= 25%)
        {
            "symbol": "sh600001", "name": "低波主板中军", "strategy": "rps_pullback",
            "primary_theme": "核聚变", "industry_name": "电力设备",
            "action_bucket": "OFFENSE", "dragon_role": "TREND_CORE",
            "close_bfq": 20.0, "atr14_bfq": 0.50, "expected_r": 0.40,
        },
    ]
    orders = size_new_candidates(
        cands,
        account_equity=equity,
        max_total_exposure=0.80,
        unit_risk_pct=0.010,
    )
    assert len(orders) == 2
    by_sym = {o["symbol"]: o for o in orders}
    assert by_sym["sz300308"]["shares"] == 7100
    assert by_sym["sh600001"]["shares"] == 10000
    # Both have planned risk ~ 1.0% of equity!
    assert by_sym["sz300308"]["planned_risk_pct"] == pytest.approx(0.994, abs=0.01)
    assert by_sym["sh600001"]["planned_risk_pct"] == pytest.approx(1.000, abs=0.01)


def test_single_theme_35pct_cap_trims_or_blocks_third_stock():
    """同主线 3 只候选股：前 2 只已占 35% 以内，第 3 只被 35% 主线上限精确削减或拦截。"""
    equity = 1_000_000.0
    cands = [
        {
            "symbol": f"sh60000{i}", "name": f"核聚变{i}", "strategy": "pocket_pivot",
            "primary_theme": "可控核聚变", "industry_name": f"行业{i}",
            "action_bucket": "OFFENSE", "dragon_role": "TREND_CORE",
            "close_bfq": 20.0, "atr14_bfq": 0.50, "expected_r": 0.50 - i * 0.05,
        }
        for i in range(1, 4)
    ]
    # Each stock wants 200,000 (20%): stock1=200k, stock2 trimmed to 150k (total 350k = 35%), stock3 blocked!
    orders = size_new_candidates(
        cands,
        account_equity=equity,
        max_total_exposure=0.90,
        unit_risk_pct=0.010,
        single_theme_cap_pct=0.35,
    )
    assert len(orders) == 2
    total_theme_mv = sum(o["shares"] * o["ref_close_bfq"] for o in orders)
    assert total_theme_mv == pytest.approx(350_000.0)
    assert orders[0]["shares"] == 10000
    assert orders[1]["shares"] == 7500


def test_regime_exposure_cap_small_sample_guard_and_drawdown_halving():
    # Small sample (break_count=2, ratio=1.0) MUST NOT falsely trigger nuclear 0% lock
    reg_small = compute_regime_exposure_cap("neutral", break_count=2, break_risk_ratio=1.0)
    assert reg_small["max_total_exposure"] == pytest.approx(0.80)

    # Real nuclear break wave (break_count=8, ratio=0.75) MUST lock exposure to 0%
    reg_nuke = compute_regime_exposure_cap("neutral", break_count=8, break_risk_ratio=0.75)
    assert reg_nuke["max_total_exposure"] == 0.0 and reg_nuke["unit_risk_pct"] == 0.0

    # Overheat forbids BREAKOUT, allows PULLBACK only
    reg_hot = compute_regime_exposure_cap("overheat")
    assert reg_hot["allow_families"] == {"PULLBACK"}

    # Drawdown halver cuts risk & shares in half
    cands = [{
        "symbol": "sh600001", "name": "中军", "strategy": "rps_pullback",
        "primary_theme": "AI算力", "industry_name": "电子",
        "action_bucket": "OFFENSE", "close_bfq": 20.0, "atr14_bfq": 0.50, "expected_r": 0.4,
    }]
    ord_norm = size_new_candidates(cands, account_equity=1e6, max_total_exposure=0.8, unit_risk_pct=0.01, drawdown_halved=False)
    ord_half = size_new_candidates(cands, account_equity=1e6, max_total_exposure=0.8, unit_risk_pct=0.01, drawdown_halved=True)
    assert ord_half[0]["shares"] == ord_norm[0]["shares"] // 2


def test_ex_dividend_factor_adjustment_prevents_false_stop_out():
    """持仓期间 10 送 10 除权（不复权价腰斩、hfq_factor 翻倍）不应误触发止损。"""
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_kline_daily (symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, amount DOUBLE, volume BIGINT, date DATE);
        CREATE VIEW v_stock_qfq AS
        SELECT symbol, date,
               open * CASE WHEN date >= DATE '2026-06-02' THEN 2.0 ELSE 1.0 END AS open,
               high * CASE WHEN date >= DATE '2026-06-02' THEN 2.0 ELSE 1.0 END AS high,
               low  * CASE WHEN date >= DATE '2026-06-02' THEN 2.0 ELSE 1.0 END AS low,
               close* CASE WHEN date >= DATE '2026-06-02' THEN 2.0 ELSE 1.0 END AS close,
               CASE WHEN date >= DATE '2026-06-02' THEN 2.0 ELSE 1.0 END AS hfq_factor
        FROM raw_kline_daily;
        INSERT INTO raw_kline_daily VALUES
            ('sh600001', 20.0, 20.5, 19.8, 20.2, 1e8, 100000, '2026-06-01'),
            ('sh600001', 10.2, 10.6, 10.1, 10.5, 1e8, 200000, '2026-06-02');
        INSERT INTO portfolio_positions VALUES (
            'sh600001', '除权股', '光通信', '通信', '2026-06-01', 20.0, 1.0, 1000,
            18.6, 18.6, 1400.0, 20.2, 0, FALSE, 'pocket_pivot', '2026-06-01', '{}'
        );
    """)
    orders, kept = evaluate_open_positions(con, "2026-06-02")
    # Must NOT emit SELL! Should emit UPDATE_STOP adjusting 18.6 -> 9.30
    assert all(o["order_side"] != "SELL" for o in orders)
    assert len(kept) == 1
    assert any(o["order_side"] == "UPDATE_STOP" and o["stop_price_bfq"] == pytest.approx(9.30) for o in orders)


def test_stateless_hold_days_time_stop_and_20cm_sell_limit_down():
    """验证 evaluate_open_positions 即使 holding_days 未手工递增也能精确算出 5 日 TIME_STOP 且 20cm 保护跌停价为 -20%。"""
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_kline_daily (symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, amount DOUBLE, volume BIGINT, date DATE);
        CREATE VIEW v_stock_qfq AS
        SELECT symbol, date, open, high, low, close, 1.0 AS hfq_factor FROM raw_kline_daily;
    """)
    # 6 bars (entry 2026-06-01 + 5 subsequent flat days -> elapsed_bars == 5, peak < +5%, close <= +1.5%)
    for i, d_s in enumerate(["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04", "2026-06-05", "2026-06-08"]):
        con.execute("INSERT INTO raw_kline_daily VALUES ('sz300308', 100.0, 101.0, 99.0, 100.0, 5e8, 50000, ?)", [d_s])
    # Also insert a 2nd position that spiked +15% mid-hold (day 2 close=115) then pulled back to 108 on day 3
    for d_s, cl in [("2026-06-01", 100.0), ("2026-06-02", 115.0), ("2026-06-03", 108.0), ("2026-06-04", 108.0), ("2026-06-05", 108.0), ("2026-06-08", 108.0)]:
        con.execute("INSERT INTO raw_kline_daily VALUES ('sh600001', ?, ?, ?, ?, 5e8, 50000, ?)", [cl, cl + 1, cl - 1, cl, d_s])

    con.execute("""
        INSERT INTO portfolio_positions VALUES
            ('sz300308', '创业板滞涨', '光通信', '通信', '2026-06-01', 100.0, 1.0, 500, 93.0, 93.0, 3500.0, 100.0, 0, FALSE, 'pocket_pivot', '2026-06-01', '{}'),
            ('sh600001', '中段冲高股', '核聚变', '电力', '2026-06-01', 100.0, 1.0, 500, 93.0, 93.0, 3500.0, 100.0, 0, FALSE, 'pocket_pivot', '2026-06-01', '{}')
    """)
    orders, kept = evaluate_open_positions(con, "2026-06-08")
    by_sym = {o["symbol"]: o for o in orders}
    # sz300308 triggers TIME_STOP and gets exact 20cm protective limit_low_bfq == 80.0!
    assert by_sym["sz300308"]["order_side"] == "SELL"
    assert by_sym["sz300308"]["action_reason"] == "TIME_STOP"
    assert by_sym["sz300308"]["limit_low_bfq"] == pytest.approx(80.0)
    # sh600001 detected mid-hold 115.0 (+15%) peak from bars -> raises stop to 100.50 breakeven!
    assert by_sym["sh600001"]["order_side"] == "UPDATE_STOP"
    assert "RAISE_TO_BREAKEVEN" in by_sym["sh600001"]["action_reason"]
    assert by_sym["sh600001"]["stop_price_bfq"] == pytest.approx(100.50)


def test_size_new_candidates_deterministic_and_theme_priority():
    """同分候选股打乱输入顺序后多次调用必须 100% 确定一致，且有主线题材 / dragon_action_score > 0 优先于无题材票。"""
    import random

    base_cands = [
        # 无题材、无 dragon_action_score（缺失默认 0.0）
        {
            "symbol": "sh600010", "name": "无题材A", "strategy": "pocket_pivot",
            "primary_theme": "", "industry_name": "机械",
            "action_bucket": "UNMAPPED", "dragon_action_score": None,
            "close_bfq": 20.0, "atr14_bfq": 0.60, "expected_r": 0.30,
        },
        {
            "symbol": "sh600002", "name": "无题材B", "strategy": "pocket_pivot",
            "primary_theme": "", "industry_name": "化工",
            "action_bucket": "UNMAPPED", "dragon_action_score": None,
            "close_bfq": 20.0, "atr14_bfq": 0.60, "expected_r": 0.30,
        },
        # 同 expected_r，但有主线题材且 dragon_action_score=0.0（应压过无题材票）
        {
            "symbol": "sz300099", "name": "题材零分", "strategy": "pocket_pivot",
            "primary_theme": "低空经济", "industry_name": "军工",
            "action_bucket": "OFFENSE", "dragon_action_score": 0.0,
            "close_bfq": 20.0, "atr14_bfq": 0.60, "expected_r": 0.30,
        },
        # 同 expected_r，有主线题材且 dragon_action_score=0.4（缺失默认值改为 0.0 后，0.4 > 0.0 必排第一）
        {
            "symbol": "sz300308", "name": "主线核心", "strategy": "pocket_pivot",
            "primary_theme": "光通信", "industry_name": "通信",
            "action_bucket": "OFFENSE", "dragon_action_score": 0.4,
            "close_bfq": 20.0, "atr14_bfq": 0.60, "expected_r": 0.30,
        },
        # 同 expected_r、无题材，symbol 更小，用于验证 symbol 升序 tie-breaker
        {
            "symbol": "sh600001", "name": "无题材C", "strategy": "rps_pullback",
            "primary_theme": "", "industry_name": "电力",
            "action_bucket": "UNMAPPED", "dragon_action_score": None,
            "close_bfq": 20.0, "atr14_bfq": 0.60, "expected_r": 0.30,
        },
        # 同 expected_r、无题材，超出 max_positions=4 时应稳定被截断
        {
            "symbol": "sz002999", "name": "无题材D", "strategy": "pocket_pivot",
            "primary_theme": "", "industry_name": "医药",
            "action_bucket": "UNMAPPED", "dragon_action_score": None,
            "close_bfq": 20.0, "atr14_bfq": 0.60, "expected_r": 0.30,
        },
    ]

    expected_order = ["sz300308", "sz300099", "sh600001", "sh600002"]
    rng = random.Random(42)
    for _ in range(15):
        shuffled = list(base_cands)
        rng.shuffle(shuffled)
        orders = size_new_candidates(
            shuffled,
            account_equity=1_000_000.0,
            max_total_exposure=0.90,
            unit_risk_pct=0.010,
            max_positions=4,
        )
        assert [o["symbol"] for o in orders] == expected_order
        assert [o["priority_rank"] for o in orders] == [1, 2, 3, 4]


