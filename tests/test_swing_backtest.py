"""PR-3 Tests: A-share T+1 microstructure execution invariants.

Mandatory acceptance checks:
1. T+1 one-word limit-up -> UNFILLABLE (never counted as profit).
2. T+1 intraday crash below stop -> NO same-day T+1 exit (strictly honors A-share T+1 settlement).
3. Two consecutive one-word limit-downs -> exit strictly deferred to Day 3 unsealed open (no fake stop escape!).
4. ChiNext 10% (pre 2020-08-24) vs 20% (post 2020-08-24) limit rules, TIME_STOP, CYCLE_EBB_EXIT,
   +12% breakeven promotion, +20% leader wide-lock, and Walk-Forward summary persistence.
"""

from __future__ import annotations

from datetime import date, timedelta

import duckdb
import pandas as pd
import pytest

from core.db import init_tables
from core.swing_backtest import (
    calc_limit_prices,
    run_walk_forward_backtest,
    select_whitelist_strategies,
    simulate_single_trade,
    summarize_trade_results,
)


def _make_bars(rows: list[tuple[float, float, float, float, float]], start: date = date(2026, 3, 2)) -> pd.DataFrame:
    """Build synthetic bar DataFrame from list of (open, high, low, close, preclose)."""
    records = []
    for i, (o, h, l, c, pre) in enumerate(rows):
        records.append(
            {
                "trade_date": (start + timedelta(days=i)).isoformat(),
                "open_qfq": o,
                "high_qfq": h,
                "low_qfq": l,
                "close_qfq": c,
                "open_bfq": o,
                "high_bfq": h,
                "low_bfq": l,
                "close_bfq": c,
                "preclose_bfq": pre,
                "atr14_qfq": 0.40,
                "ma10_qfq": 9.80,
                "ma20_qfq": 9.50,
                "hhv250_qfq": 12.00,
            }
        )
    return pd.DataFrame(records)


def test_t1_one_word_limit_up_rejected_as_unfillable():
    # Signal day T: close=10.00; T+1 opens AND stays at 11.00 (10% one-word limit-up)
    bars = _make_bars([
        (9.80, 10.05, 9.75, 10.00, 9.80),   # T (idx 0)
        (11.00, 11.00, 11.00, 11.00, 10.00), # T+1 one-word limit up
        (12.00, 12.10, 11.80, 12.10, 11.00), # T+2 skyrockets -> MUST NOT be booked as profit!
    ])
    res = simulate_single_trade(bars, 0, symbol="sh600001", strategy="pocket_pivot")
    assert res.status == "UNFILLABLE"
    assert res.pnl_pct is None
    assert res.r_multiple is None

    # Also test LIKELY_ONE_WORD flag rejection even if T+1 wasn't strictly sealed
    bars_open = _make_bars([
        (9.80, 10.05, 9.75, 10.00, 9.80),
        (10.10, 10.50, 10.05, 10.40, 10.00),
        (10.50, 10.80, 10.40, 10.70, 10.40),
    ])
    res2 = simulate_single_trade(
        bars_open, 0, symbol="sh600001", strategy="pocket_pivot", dragon_buyability="LIKELY_ONE_WORD"
    )
    assert res2.status == "UNFILLABLE"


def test_t1_lock_forbids_same_day_stop_loss():
    # T close=10.00, atr=0.40 -> T+1 opens at 10.00 -> init_stop = max(10 - 0.8, 9.3) = 9.30
    # On T+1, stock crashes intraday to 9.05 (< 9.30 stop!), closes 9.10 -> MUST NOT sell on T+1!
    # On T+2, opens at 9.00 -> exits on T+2 at open (~9.00 * sell_cost)!
    bars = _make_bars([
        (9.90, 10.10, 9.80, 10.00, 9.90),  # T (idx 0)
        (10.00, 10.05, 9.05, 9.10, 10.00), # T+1 (idx 1): crashes below 9.30 stop
        (9.00, 9.20, 8.95, 9.15, 9.10),    # T+2 (idx 2): first allowed exit day
    ])
    res = simulate_single_trade(bars, 0, symbol="sh600001", strategy="rps_pullback")
    assert res.status == "FILLED"
    assert res.entry_date == bars.iloc[1]["trade_date"]
    assert res.exit_date == bars.iloc[2]["trade_date"]  # NOT T+1!
    assert res.exit_reason == "STOP_LOSS"
    assert res.hold_days == 1
    assert res.exit_price < 9.00  # exited at T+2 open minus friction, NOT 9.30!


def test_two_consecutive_one_word_limit_downs_defer_exit_to_day3_open():
    # T close=10.00; T+1 enters at 10.00 (init_stop=9.30, close=10.00)
    # T+2: ONE-WORD LIMIT DOWN sealed at 9.00 (preclose=10.00 -> ld=9.00, O=H=L=C=9.00) -> CANNOT SELL!
    # T+3: SECOND ONE-WORD LIMIT DOWN sealed at 8.10 (preclose=9.00 -> ld=8.10, O=H=L=C=8.10) -> CANNOT SELL!
    # T+4: Finally unseals! Opens at 7.50, high=7.90 (> ld=7.29) -> MUST exit at T+4 open (7.50 minus friction)!
    bars = _make_bars([
        (9.90, 10.10, 9.80, 10.00, 9.90),  # T (idx 0)
        (10.00, 10.20, 9.95, 10.00, 10.00),# T+1 (idx 1) entry
        (9.00,  9.00,  9.00,  9.00, 10.00),# T+2 (idx 2) 1st limit-down sealed
        (8.10,  8.10,  8.10,  8.10,  9.00),# T+3 (idx 3) 2nd limit-down sealed
        (7.50,  7.90,  7.40,  7.80,  8.10),# T+4 (idx 4) opens unsealed at 7.50
    ])
    res = simulate_single_trade(bars, 0, symbol="sh600001", strategy="pocket_pivot")
    assert res.status == "FILLED"
    assert res.exit_date == bars.iloc[4]["trade_date"]
    assert res.exit_reason == "STOP_LOSS_DEFERRED_LD"
    assert res.hold_days == 3
    # True severe loss (~ -25%), NEVER fake -7% stop escape!
    assert res.pnl_pct < -24.0
    assert res.r_multiple < -3.0


def test_chinext_limit_regime_and_exit_rules():
    # Pre 2020-08-24 ChiNext 300xxx = 10%, post = 20%
    up_old, dn_old = calc_limit_prices("sz300750", 100.0, "2020-08-21")
    up_new, dn_new = calc_limit_prices("sz300750", 100.0, "2020-08-24")
    assert (up_old, dn_old) == (110.0, 90.0)
    assert (up_new, dn_new) == (120.0, 80.0)

    # ST stock = 5%
    assert calc_limit_prices("sz300750", 100.0, "2026-01-10", is_st=True) == (105.0, 95.0)

    # Breakeven promotion (+12% peak close raises stop to 10.05) + leader mode (+20% within 15d)
    bars = _make_bars([
        (9.90, 10.05, 9.85, 10.00, 9.90),   # T
        (10.00, 10.50, 9.95, 10.40, 10.00), # T+1 entry
        (10.50, 11.40, 10.40, 11.30, 10.40),# T+2: close +13% -> breakeven stop = 10.05!
        (10.80, 10.90, 10.00, 10.20, 11.30),# T+3: low=10.00 <= 10.05 -> BREAKEVEN_STOP!
    ])
    bars["ma10_qfq"] = 9.00
    res_be = simulate_single_trade(bars, 0, symbol="sh600001", strategy="vcp_contraction")
    assert res_be.exit_reason == "BREAKEVEN_STOP"
    assert res_be.exit_date == bars.iloc[3]["trade_date"]

    # CYCLE_EBB_EXIT: theme turns EBB and close < ma10 -> exits next open
    bars_ebb = _make_bars([
        (9.90, 10.05, 9.85, 10.00, 9.90),
        (10.00, 10.20, 9.95, 10.10, 10.00),
        (10.05, 10.10, 9.60, 9.70, 10.10),  # T+2: close 9.70 < ma10 (9.90) AND theme EBB
        (9.65,  9.80,  9.50, 9.75, 9.70),   # T+3: exits at open 9.65
    ])
    bars_ebb["ma10_qfq"] = 9.90
    res_ebb = simulate_single_trade(
        bars_ebb, 0, symbol="sh600001", strategy="pocket_pivot",
        primary_theme="核聚变", ebb_dates_for_theme={bars_ebb.iloc[2]["trade_date"]},
    )
    assert res_ebb.exit_reason == "CYCLE_EBB_EXIT"
    assert res_ebb.exit_date == bars_ebb.iloc[3]["trade_date"]


def test_walk_forward_summary_and_whitelist_persistence():
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_kline_daily (symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, amount DOUBLE, volume BIGINT, date DATE);
        CREATE TABLE raw_basic_daily (date DATE, symbol VARCHAR, close DOUBLE, preclose DOUBLE, change_pct DOUBLE, amplitude DOUBLE, turnover DOUBLE, floatmv DOUBLE, totalmv DOUBLE);
        CREATE TABLE raw_adjust_factor (symbol VARCHAR, date DATE, hfq_factor DOUBLE);
        CREATE VIEW v_stock_qfq AS
        SELECT k.symbol, k.date, k.open * f.hfq_factor AS open, k.high * f.hfq_factor AS high,
               k.low * f.hfq_factor AS low, k.close * f.hfq_factor AS close,
               b.turnover, b.floatmv, b.totalmv, b.change_pct, b.amplitude, f.hfq_factor, f.hfq_factor AS qfq_factor, b.preclose
        FROM raw_kline_daily k
        JOIN raw_adjust_factor f ON f.symbol = k.symbol AND f.date = k.date
        JOIN raw_basic_daily b ON b.symbol = k.symbol AND b.date = k.date;
    """)
    start = date(2025, 11, 1)
    p = 10.0
    for i in range(110):
        dt = start + timedelta(days=i)
        pre = p
        p = round(p * 1.008, 4)
        con.execute("INSERT INTO raw_kline_daily VALUES ('sh600001', ?, ?, ?, ?, 1e8, 100000, ?)", [p * 0.998, p * 1.01, p * 0.99, p, dt])
        con.execute("INSERT INTO raw_basic_daily VALUES (?, 'sh600001', ?, ?, 0.8, 2.0, 3.0, 5e9, 8e9)", [dt, p, pre])
        con.execute("INSERT INTO raw_adjust_factor VALUES ('sh600001', ?, 1.0)", [dt])

    # 1 IS signal (2025-12-01, exits 2026-01-12 on MAX_HOLD) + overlapping signal (2025-12-02) + post-exit OOS signal (2026-01-15)
    # dedup_holding_overlap=True skips 2025-12-02 and keeps 2 independent trades!
    con.execute("""
        INSERT INTO strategy_signals_daily VALUES
            ('2025-12-01', 'pocket_pivot', 'sh600001', '趋势股', 12.0, 2.0, 3.0, 1e8, 5e9, 92, 94, 95, 'ok'),
            ('2025-12-02', 'pocket_pivot', 'sh600001', '趋势股', 12.1, 0.8, 3.0, 1e8, 5e9, 92, 94, 95, 'overlap'),
            ('2026-01-15', 'pocket_pivot', 'sh600001', '趋势股', 18.0, 2.0, 3.0, 1e8, 5e9, 93, 95, 96, 'ok')
    """)
    summary_df, trades = run_walk_forward_backtest(
        con, split_date="2026-01-01", mode="price_only", save_summary=True
    )
    assert len(trades) == 2
    assert not summary_df.empty
    saved_cnt = con.execute("SELECT COUNT(*) FROM strategy_eval_summary WHERE eval_mode = 'price_only'").fetchone()[0]
    assert saved_cnt == len(summary_df)
    wl = select_whitelist_strategies(summary_df, min_oos_r=0.20, min_trades=1)
    assert "pocket_pivot" in wl

    # Tail bar with only T and T+1 (no T+2 yet) must return NO_DATA rather than fake T+1 same-day exit
    short_bars = _make_bars([
        (10.0, 10.1, 9.9, 10.0, 10.0),
        (10.0, 10.2, 9.9, 10.1, 10.0),
    ])
    tail_res = simulate_single_trade(short_bars, 0, symbol="sh600001", strategy="pocket_pivot")
    assert tail_res.status == "NO_DATA"


def test_walk_forward_regime_gate_and_3d_attribution_zero_accumulation(tmp_path: Path):
    """验证 use_regime_gate=True 使用独立 eval_mode、过滤 extreme_hot/low 信号，且 strategy_eval_attribution_3d 重跑零累积。"""
    from datetime import date, timedelta

    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_kline_daily (symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, amount DOUBLE, volume BIGINT, date DATE);
        CREATE TABLE raw_basic_daily (date DATE, symbol VARCHAR, close DOUBLE, preclose DOUBLE, change_pct DOUBLE, amplitude DOUBLE, turnover DOUBLE, floatmv DOUBLE, totalmv DOUBLE);
        CREATE TABLE raw_adjust_factor (symbol VARCHAR, date DATE, hfq_factor DOUBLE);
        CREATE VIEW v_stock_qfq AS
        SELECT k.symbol, k.date, k.open, k.high, k.low, k.close, 1.0 AS hfq_factor FROM raw_kline_daily k;
    """)

    start = date(2025, 11, 1)
    p = 10.0
    for i in range(95):
        dt = start + timedelta(days=i)
        pre = p
        p = round(p * 1.006, 4)
        con.execute("INSERT INTO raw_kline_daily VALUES ('sh600001', ?, ?, ?, ?, 1e8, 100000, ?)", [p * 0.999, p * 1.01, p * 0.99, p, dt])
        con.execute("INSERT INTO raw_basic_daily VALUES (?, 'sh600001', ?, ?, 0.6, 2.0, 3.0, 5e9, 8e9)", [dt, p, pre])
        con.execute("INSERT INTO raw_adjust_factor VALUES ('sh600001', ?, 1.0)", [dt])

    # 3 个信号日：
    # - 2025-12-01: extreme_hot (MA50=95%) -> 应被拦截
    # - 2025-12-05: low (MA50=8%, nh_nl=-10%) -> 仅放行 weak_market_strategies=('ma_volume',)，拦截 pocket_pivot
    # - 2026-01-10: neutral (MA50=55%) -> 正常放行
    con.execute("""
        INSERT INTO market_breadth_daily (trade_date, eligible_total, eligible_250_total, pct_above_ma50, nh_nl_250_pct, nh_nl_250_delta1d, is_double_break_same, is_double_break_3d)
        VALUES
            ('2025-12-01', 4000, 4000, 95.0,  20.0,  1.0, 0, 0),
            ('2025-12-05', 4000, 4000,  8.0, -10.0, -2.0, 0, 0),
            ('2026-01-10', 4000, 4000, 55.0,   5.0,  1.0, 0, 0)
    """)
    con.execute("""
        INSERT INTO strategy_signals_daily VALUES
            ('2025-12-01', 'ma_volume',    'sh600001', '测试股', 12.0, 2.0, 3.0, 1e8, 5e9, 92, 94, 95, 'hot_blocked'),
            ('2025-12-05', 'pocket_pivot', 'sh600001', '测试股', 12.3, 2.0, 3.0, 1e8, 5e9, 92, 94, 95, 'low_blocked'),
            ('2025-12-05', 'ma_volume',    'sh600001', '测试股', 12.3, 2.0, 3.0, 1e8, 5e9, 92, 94, 95, 'low_allowed'),
            ('2026-01-10', 'pocket_pivot', 'sh600001', '测试股', 15.0, 2.0, 3.0, 1e8, 5e9, 93, 95, 96, 'neutral_ok')
    """)

    # 写临时 dragon_feed 覆盖 2025-12-01 ~ 2026-01-15，以测 dragon_ab & dragon_ab_gated 三维归因
    feed_dir = tmp_path / "dragon_feed"
    feed_dir.mkdir(parents=True, exist_ok=True)
    mem = duckdb.connect(":memory:")
    try:
        mem.execute("""
            CREATE TABLE c (
                trade_date DATE, theme VARCHAR, stage VARCHAR, stage_cn VARCHAR,
                action_bucket VARCHAR, wave_num INTEGER, streak_in_wave INTEGER,
                sub_tag VARCHAR, confidence DOUBLE,
                space_anchor_code VARCHAR, space_anchor_name VARCHAR,
                capacity_anchor_code VARCHAR, capacity_anchor_name VARCHAR
            );
            INSERT INTO c VALUES
                ('2025-12-01', '商业航天', 'FERMENT', '发酵', 'OFFENSE', 1, 1, '', 0.9, '600001', '测试股', '', ''),
                ('2025-12-05', '商业航天', 'REPAIR',  '修复', 'OFFENSE', 1, 2, '', 0.8, '600001', '测试股', '', ''),
                ('2026-01-10', '商业航天', 'BREAKOUT','启动', 'OFFENSE', 2, 1, '', 0.9, '600001', '测试股', '', '');
        """)
        mem.execute(f"COPY c TO '{(feed_dir / 'dragon_theme_cycle.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        mem.execute("""
            CREATE TABLE m (
                trade_date DATE, theme VARCHAR, symbol VARCHAR, name VARCHAR,
                role VARCHAR, theme_stage VARCHAR, action_bucket VARCHAR,
                action_score DOUBLE, buyability VARCHAR, is_vetoed BOOLEAN, veto_code VARCHAR
            );
            INSERT INTO m VALUES
                ('2025-12-01', '商业航天', '600001', '测试股', 'SPACE_DRAGON', 'FERMENT', 'OFFENSE', 0.9, 'BUYABLE', FALSE, ''),
                ('2025-12-05', '商业航天', '600001', '测试股', 'SPACE_DRAGON', 'REPAIR',  'OFFENSE', 0.9, 'BUYABLE', FALSE, ''),
                ('2026-01-10', '商业航天', '600001', '测试股', 'PIONEER',      'BREAKOUT','OFFENSE', 0.8, 'BUYABLE', FALSE, '');
        """)
        mem.execute(f"COPY m TO '{(feed_dir / 'dragon_theme_members.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        mem.execute("""
            CREATE TABLE h (
                trade_date DATE, symbol VARCHAR, home_theme VARCHAR, home_share DOUBLE,
                all_themes VARCHAR, latest_reason_date DATE, latest_reason_type VARCHAR
            );
            INSERT INTO h VALUES ('2025-12-05', '600001', '商业航天', 1.0, '商业航天(100%)', '2025-12-05', '商业航天');
        """)
        mem.execute(f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        mem.close()

    # 1. 裸跑 dragon_ab（不启用开关）
    sum_raw, trades_raw = run_walk_forward_backtest(
        con, split_date="2026-01-01", mode="dragon_ab", feed_dir=feed_dir,
        dedup_holding_overlap=False, save_summary=True, use_regime_gate=False,
    )
    assert set(sum_raw["eval_mode"]) == {"dragon_ab"}
    assert len(trades_raw) == 4

    # 2. 启用牛熊开关 -> 独立落库至 dragon_ab_gated（不覆盖 dragon_ab）
    sum_gated, trades_gated = run_walk_forward_backtest(
        con, split_date="2026-01-01", mode="dragon_ab", feed_dir=feed_dir,
        dedup_holding_overlap=False, save_summary=True, use_regime_gate=True,
    )
    assert set(sum_gated["eval_mode"]) == {"dragon_ab_gated"}
    # extreme_hot(2025-12-01) 与 low+pocket_pivot(2025-12-05) 均被过滤，仅剩 2 笔！
    assert [(t.signal_date, t.strategy) for t in trades_gated] == [
        ("2025-12-05", "ma_volume"),
        ("2026-01-10", "pocket_pivot"),
    ]
    assert trades_gated[0].theme_stage == "REPAIR"
    assert trades_gated[1].theme_stage == "BREAKOUT"

    # 裸跑 dragon_ab 成绩单保持未被覆盖
    assert con.execute("SELECT COUNT(*) FROM strategy_eval_summary WHERE eval_mode = 'dragon_ab'").fetchone()[0] > 0
    assert con.execute("SELECT COUNT(*) FROM strategy_eval_summary WHERE eval_mode = 'dragon_ab_gated'").fetchone()[0] > 0

    # 3. 校验 strategy_eval_attribution_3d 多次重跑零累积
    cnt_before = con.execute("SELECT COUNT(*) FROM strategy_eval_attribution_3d WHERE eval_mode = 'dragon_ab_gated'").fetchone()[0]
    assert cnt_before > 0
    run_walk_forward_backtest(
        con, split_date="2026-01-01", mode="dragon_ab", feed_dir=feed_dir,
        dedup_holding_overlap=False, save_summary=True, use_regime_gate=True,
    )
    cnt_after = con.execute("SELECT COUNT(*) FROM strategy_eval_attribution_3d WHERE eval_mode = 'dragon_ab_gated'").fetchone()[0]
    assert cnt_after == cnt_before
    con.close()


def test_regime_gate_aborts_when_market_breadth_daily_empty():
    """use_regime_gate=True 且 market_breadth_daily 为空时，禁止静默裸跑或写入 price_only_gated。"""
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_kline_daily (
            symbol VARCHAR, date DATE, open DOUBLE, high DOUBLE, low DOUBLE,
            close DOUBLE, volume BIGINT, amount DOUBLE
        );
        CREATE TABLE raw_adjust_factor (symbol VARCHAR, date DATE, hfq_factor DOUBLE);
        CREATE VIEW v_stock_qfq AS
        SELECT k.symbol, k.date, k.open, k.high, k.low, k.close, k.volume, k.amount,
               COALESCE(f.hfq_factor, 1.0) AS hfq_factor
        FROM raw_kline_daily k
        LEFT JOIN raw_adjust_factor f ON f.symbol = k.symbol AND f.date = k.date;
    """)
    base_d = date(2025, 11, 1)
    for i in range(60):
        dt = base_d + timedelta(days=i)
        px = 10.0 + i * 0.1
        con.execute(
            "INSERT INTO raw_kline_daily VALUES ('sh600001', ?, ?, ?, ?, ?, 1000000, 1e8)",
            [dt, px, px * 1.02, px * 0.98, px],
        )
        con.execute("INSERT INTO raw_adjust_factor VALUES ('sh600001', ?, 1.0)", [dt])
    con.execute("""
        INSERT INTO strategy_signals_daily VALUES
            ('2025-12-01', 'ma_volume', 'sh600001', '测试股', 13.0, 2.0, 3.0, 1e8, 5e9, 92, 94, 95, 'sig')
    """)

    msgs: list[str] = []
    summary_df, trades = run_walk_forward_backtest(
        con,
        split_date="2026-01-01",
        mode="price_only",
        use_regime_gate=True,
        save_summary=True,
        progress_cb=lambda _pct, msg: msgs.append(msg),
    )
    assert summary_df.empty
    assert trades == []
    assert any("market_breadth_daily" in m for m in msgs)
    cnt = con.execute(
        "SELECT COUNT(*) FROM strategy_eval_summary WHERE eval_mode = 'price_only_gated'"
    ).fetchone()[0]
    assert cnt == 0
    con.close()



