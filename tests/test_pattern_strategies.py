"""Unit tests for the 6 Sequoia-X technical pattern strategies in DuckDB."""
from __future__ import annotations

from datetime import date, timedelta

import duckdb
import pytest

from core.db import init_tables, refresh_stock_pool
from core.pattern_strategies import (
    calc_pattern_strategies,
    calc_pattern_strategies_history,
)


def _make_db() -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(":memory:")
    init_tables(c)
    c.execute("""
        CREATE TABLE raw_symbol_class (symbol VARCHAR, class VARCHAR);
        CREATE TABLE raw_symbol_name  (symbol VARCHAR, name VARCHAR, class VARCHAR);
        CREATE TABLE raw_basic_daily  (
            date DATE, symbol VARCHAR, close DOUBLE, preclose DOUBLE,
            change_pct DOUBLE, amplitude DOUBLE, turnover DOUBLE,
            floatmv DOUBLE, totalmv DOUBLE
        );
        CREATE TABLE raw_adjust_factor (symbol VARCHAR, date DATE, hfq_factor DOUBLE);
        CREATE TABLE raw_kline_daily (
            symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE,
            close DOUBLE, amount DOUBLE, volume BIGINT, date DATE
        );
        CREATE VIEW v_stock_qfq AS
        SELECT
            k.symbol, k.date,
            k.open * f.hfq_factor AS open,
            k.high * f.hfq_factor AS high,
            k.low  * f.hfq_factor AS low,
            k.close* f.hfq_factor AS close,
            b.turnover, b.floatmv, b.totalmv, b.change_pct, b.amplitude,
            f.hfq_factor, f.hfq_factor AS qfq_factor, b.preclose
        FROM raw_kline_daily k
        JOIN raw_adjust_factor f ON f.symbol = k.symbol AND f.date = k.date
        JOIN raw_basic_daily   b ON b.symbol = k.symbol AND b.date = k.date;

        CREATE VIEW v_stock_bfq AS
        SELECT
            k.symbol, k.date,
            k.open, k.high, k.low, k.close,
            b.preclose, b.turnover, b.floatmv, b.totalmv, b.change_pct,
            b.amplitude, 1.0 AS hfq_factor, 1.0 AS qfq_factor, k.amount
        FROM raw_kline_daily k
        JOIN raw_basic_daily b ON b.symbol = k.symbol AND b.date = k.date;
    """)
    return c


def _insert_series(
    c: duckdb.DuckDBPyConnection,
    symbol: str,
    name: str,
    bars: list[tuple[float, float, float, float, int, float]],
    start: date = date(2024, 1, 1),
    rps120_last: float | None = None,
) -> list[str]:
    """Insert synthetic daily bars: list of (open, high, low, close, volume, amount)."""
    c.execute("INSERT INTO raw_symbol_class VALUES (?, 'stock')", [symbol])
    c.execute("INSERT INTO raw_symbol_name  VALUES (?, ?, 'stock')", [symbol, name])
    dates = []
    prev_close = bars[0][3]
    for i, (op, hi, lo, cl, vol, amt) in enumerate(bars):
        dt = start + timedelta(days=i)
        dates.append(dt.isoformat())
        pct = (cl / prev_close - 1) * 100 if prev_close else 0.0
        c.execute(
            "INSERT INTO raw_kline_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [symbol, op, hi, lo, cl, amt, vol, dt],
        )
        c.execute(
            "INSERT INTO raw_basic_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [dt, symbol, cl, prev_close, pct, 2.0, 3.0, 5e9, 8e9],
        )
        c.execute("INSERT INTO raw_adjust_factor VALUES (?, ?, 1.0)", [symbol, dt])
        prev_close = cl

    if rps120_last is not None:
        c.execute(
            "INSERT INTO rps_stock_daily (trade_date, symbol, name, rps120, close_bfq, floatmv, change_pct, turnover, amount) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [dates[-1], symbol, name, rps120_last, bars[-1][3], 5e9, 2.0, 3.0, bars[-1][5]],
        )
    refresh_stock_pool(c)
    return dates


def test_turtle_strategy_positive_and_negative():
    c = _make_db()
    # Positive: 20 flat days at 10.0, day 21 breaks above 10.5 with yang candle and amount > 1e8
    base = [(10.0, 10.5, 9.8, 10.0, 100_000, 5e7) for _ in range(20)]
    dates = _insert_series(c, "sh600001", "海龟合格", base + [(10.6, 11.2, 10.5, 11.0, 200_000, 2e8)])
    # Negative 1: high open, yin candle (close < open) -> filtered out
    _insert_series(c, "sh600002", "假阳阴线", base + [(11.5, 11.6, 10.8, 11.0, 200_000, 2e8)])
    # Negative 2: amount <= 1e8 -> filtered out
    _insert_series(c, "sh600003", "成交不足", base + [(10.6, 11.2, 10.5, 11.0, 200_000, 8e7)])
    # Negative 3: ST stock -> excluded
    _insert_series(c, "sh600004", "*ST海龟", base + [(10.6, 11.2, 10.5, 11.0, 200_000, 2e8)])

    calc_pattern_strategies(c, dates[-1])
    hits = [
        r[0] for r in c.execute(
            "SELECT symbol FROM strategy_signals_daily WHERE trade_date = ? AND strategy = 'turtle'",
            [dates[-1]],
        ).fetchall()
    ]
    assert hits == ["sh600001"]


def test_ma_volume_strategy():
    c = _make_db()
    # 20 days drifting down so MA5 < MA20 on day 20, then big jump on day 21 so MA5 > MA20 with vol > 1.5x vol_ma20
    bars = [(20.0 - i * 0.2, 20.1 - i * 0.2, 19.8 - i * 0.2, 20.0 - i * 0.2, 100_000, 5e7) for i in range(20)]
    # Day 20: ma5 ≈ 16.6, ma20 = 18.1 -> ma5 < ma20; Day 21 close=30 -> ma5 jumps above ma20
    bars_hit = bars + [(25.0, 30.5, 24.5, 30.0, 300_000, 2e8)]
    bars_low_vol = bars + [(25.0, 30.5, 24.5, 30.0, 110_000, 8e7)]
    dates = _insert_series(c, "sz000001", "金叉放量", bars_hit)
    _insert_series(c, "sz000002", "金叉缩量", bars_low_vol)

    calc_pattern_strategies(c, dates[-1])
    hits = [
        r[0] for r in c.execute(
            "SELECT symbol FROM strategy_signals_daily WHERE trade_date = ? AND strategy = 'ma_volume'",
            [dates[-1]],
        ).fetchall()
    ]
    assert hits == ["sz000001"]


def test_high_tight_flag_strategy():
    c = _make_db()
    # Days 0..29: climb from 10.0 to 20.0 (high40/low40 = 2.0 > 1.6)
    ramp = [(10.0 + i * 0.34, 10.2 + i * 0.34, 9.9 + i * 0.34, 10.1 + i * 0.34, 100_000, 5e7) for i in range(30)]
    # Days 30..38: tight consolidation around 19.0..19.8 (high10/low10 < 1.15, low10 >= 0.8*high40)
    cons = [(19.3, 19.8, 19.0, 19.5, 100_000, 5e7) for _ in range(9)]
    # Day 39: shrink volume < 0.6 * prev 20d avg (100_000)
    hit_bars = ramp + cons + [(19.4, 19.6, 19.2, 19.5, 40_000, 2e7)]
    no_shrink = ramp + cons + [(19.4, 19.6, 19.2, 19.5, 90_000, 4e7)]
    dates = _insert_series(c, "sz000010", "高窄旗形", hit_bars)
    _insert_series(c, "sz000011", "未缩量旗形", no_shrink)

    calc_pattern_strategies(c, dates[-1])
    hits = [
        r[0] for r in c.execute(
            "SELECT symbol FROM strategy_signals_daily WHERE trade_date = ? AND strategy = 'high_tight_flag'",
            [dates[-1]],
        ).fetchall()
    ]
    assert hits == ["sz000010"]


def test_limit_up_shakeout_strategy():
    c = _make_db()
    # Day 0: close=10.0; Day 1: close=11.0 (+10% >= 9.5%), vol=100k;
    # Day 2: open=11.8, close=11.3 (< open), low=11.0 (>= prev_close), vol=250k (> 2x prev_vol)
    hit_bars = [
        (9.9, 10.1, 9.8, 10.0, 80_000, 4e7),
        (10.1, 11.0, 10.0, 11.0, 100_000, 6e7),
        (11.8, 11.9, 11.0, 11.3, 250_000, 1.5e8),
    ]
    broke_support = [
        (9.9, 10.1, 9.8, 10.0, 80_000, 4e7),
        (10.1, 11.0, 10.0, 11.0, 100_000, 6e7),
        (11.8, 11.9, 10.8, 11.3, 250_000, 1.5e8),
    ]
    dates = _insert_series(c, "sz000020", "涨停洗盘", hit_bars)
    _insert_series(c, "sz000021", "破昨收", broke_support)

    calc_pattern_strategies(c, dates[-1])
    hits = [
        r[0] for r in c.execute(
            "SELECT symbol FROM strategy_signals_daily WHERE trade_date = ? AND strategy = 'limit_up_shakeout'",
            [dates[-1]],
        ).fetchall()
    ]
    assert hits == ["sz000020"]


def test_uptrend_limit_down_strategy():
    c = _make_db()
    # 60 days rising steadily so yesterday MA20 > MA60, then day 61 limit-down (-10%) with vol > 2x vol_ma20
    up = [(10.0 + i * 0.2, 10.2 + i * 0.2, 9.9 + i * 0.2, 10.0 + i * 0.2, 100_000, 5e7) for i in range(60)]
    prev_cl = up[-1][3]
    down_cl = round(prev_cl * 0.90, 2)
    hit_bars = up + [(prev_cl, prev_cl, down_cl, down_cl, 300_000, 1.5e8)]
    low_vol = up + [(prev_cl, prev_cl, down_cl, down_cl, 120_000, 6e7)]
    dates = _insert_series(c, "sh600030", "上升跌停", hit_bars)
    _insert_series(c, "sh600031", "缩量跌停", low_vol)

    calc_pattern_strategies(c, dates[-1])
    hits = [
        r[0] for r in c.execute(
            "SELECT symbol FROM strategy_signals_daily WHERE trade_date = ? AND strategy = 'uptrend_limit_down'",
            [dates[-1]],
        ).fetchall()
    ]
    assert hits == ["sh600030"]


def test_rps_breakout_and_single_equals_history():
    c = _make_db()
    # 70 days rising -> high120=20, last close=19.0 (>= 0.9 * 20), rps120=95 -> hit
    bars = [(10.0 + i * 0.14, 10.2 + i * 0.14, 9.9 + i * 0.14, 10.0 + i * 0.14, 100_000, 5e7) for i in range(69)]
    bars_hit = bars + [(19.5, 20.0, 18.8, 19.0, 120_000, 6e7)]
    bars_low_rps = bars + [(19.5, 20.0, 18.8, 19.0, 120_000, 6e7)]
    dates = _insert_series(c, "sh600040", "RPS突破", bars_hit, rps120_last=95.0)
    _insert_series(c, "sh600041", "RPS偏低", bars_low_rps, rps120_last=80.0)

    calc_pattern_strategies(c, dates[-1])
    single = c.execute(
        "SELECT strategy, symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? ORDER BY strategy, symbol",
        [dates[-1]],
    ).fetchall()
    assert any(s == "rps_breakout" and sym == "sh600040" for s, sym, _ in single)
    assert not any(s == "rps_breakout" and sym == "sh600041" for s, sym, _ in single)

    # History run covering dates[-10]..dates[-1] must match single-date exactly
    calc_pattern_strategies_history(c, dates[-10], dates[-1])
    hist = c.execute(
        "SELECT strategy, symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? ORDER BY strategy, symbol",
        [dates[-1]],
    ).fetchall()
    assert single == hist


def test_lookback_covers_250_trading_days():
    """450-day calendar lookback must cover >= 250 weekday trading bars (including holidays/suspensions)."""
    c = _make_db()
    # Generate 260 weekday-only bars (~364 calendar days) plus a 30-day gap (~394 calendar days total)
    trade_dates: list[date] = []
    cur = date(2024, 1, 2)
    while len(trade_dates) < 260:
        if cur.weekday() < 5:
            trade_dates.append(cur)
        cur += timedelta(days=1)
        if len(trade_dates) == 100:
            cur += timedelta(days=30)  # simulate extended holiday / suspension

    c.execute("INSERT INTO raw_symbol_class VALUES ('sh600099', 'stock')")
    c.execute("INSERT INTO raw_symbol_name  VALUES ('sh600099', '长回看测试', 'stock')")
    prev_close = 10.0
    for i, dt in enumerate(trade_dates):
        # Put a high spike at bar 145 (115 bars before the end, > 300 calendar days if earlier, within 120 bars)
        cl = 10.0 + i * 0.05
        hi = cl + 0.1
        lo = cl - 0.1
        c.execute(
            "INSERT INTO raw_kline_daily VALUES ('sh600099', ?, ?, ?, ?, 2e8, 200000, ?)",
            [cl - 0.05, hi, lo, cl, dt],
        )
        pct = (cl / prev_close - 1) * 100
        c.execute(
            "INSERT INTO raw_basic_daily VALUES (?, 'sh600099', ?, ?, ?, 2.0, 3.0, 5e9, 8e9)",
            [dt, cl, prev_close, pct],
        )
        c.execute("INSERT INTO raw_adjust_factor VALUES ('sh600099', ?, 1.0)", [dt])
        prev_close = cl
    c.execute(
        "INSERT INTO rps_stock_daily (trade_date, symbol, name, rps120, close_bfq, floatmv, change_pct, turnover, amount) "
        "VALUES (?, 'sh600099', '长回看测试', 95.0, ?, 5e9, 1.0, 3.0, 2e8)",
        [trade_dates[-1].isoformat(), prev_close],
    )
    refresh_stock_pool(c)

    # Verify the 450-day lookback window captures >= 250 trading bars for the last date
    cnt = c.execute(
        """
        SELECT COUNT(*) FROM raw_kline_daily
        WHERE symbol = 'sh600099'
          AND date BETWEEN CAST(? AS DATE) - INTERVAL 450 DAY AND CAST(? AS DATE)
        """,
        [trade_dates[-1].isoformat(), trade_dates[-1].isoformat()],
    ).fetchone()[0]
    assert cnt >= 250

    last_d = trade_dates[-1].isoformat()
    calc_pattern_strategies(c, last_d)
    single = c.execute(
        "SELECT strategy, symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? ORDER BY strategy, symbol",
        [last_d],
    ).fetchall()
    assert any(s == "rps_breakout" for s, _, _ in single)

    calc_pattern_strategies_history(c, trade_dates[0].isoformat(), last_d)
    hist = c.execute(
        "SELECT strategy, symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? ORDER BY strategy, symbol",
        [last_d],
    ).fetchall()
    assert single == hist


def test_pocket_pivot_and_all_yang_zero_boundary():
    """Pocket pivot must trigger when volume > prior 10d max down-day volume,
    and MUST NOT trigger when prior 10 days are all up (zero down days -> NULL, not 0).
    """
    c = _make_db()
    # Base 40 flat days at 10.0 so MA50 ≈ 10.0
    base40 = [(10.0, 10.1, 9.9, 10.0, 100_000, 5e7) for _ in range(40)]

    # Case 1 (HIT): prior 10 days contain a down day with vol=180k, today +4% yang candle with vol=220k near MA10/MA50
    prior10_with_down = [
        (10.0, 10.1, 9.9, 10.05, 100_000, 5e7),
        (10.05, 10.1, 9.8, 9.85, 180_000, 9e7),   # down day (close < prev_close), max down vol = 180k
        (9.85, 10.0, 9.8, 9.95, 110_000, 5.5e7),
        (9.95, 10.05, 9.9, 10.0, 100_000, 5e7),
        (10.0, 10.1, 9.9, 10.02, 100_000, 5e7),
        (10.02, 10.1, 9.9, 9.98, 120_000, 6e7),   # smaller down day, vol = 120k
        (9.98, 10.05, 9.9, 10.0, 95_000, 4.8e7),
        (10.0, 10.08, 9.95, 10.02, 95_000, 4.8e7),
        (10.02, 10.08, 9.95, 10.04, 95_000, 4.8e7),
        (10.04, 10.08, 9.98, 10.05, 95_000, 4.8e7),
    ]
    today_hit = [(10.1, 10.55, 10.05, 10.48, 220_000, 1.2e8)]        # +4.28%, vol 220k > 180k
    today_low_vol = [(10.1, 10.55, 10.05, 10.48, 160_000, 8.5e7)]    # vol 160k <= 180k -> miss

    # Case 2 (ALL-YANG ZERO BOUNDARY): prior 10 days ALL up (zero down days!)
    prior10_all_yang = [
        (10.0 + i * 0.01, 10.02 + i * 0.01, 9.99 + i * 0.01, 10.01 + i * 0.01, 100_000, 5e7)
        for i in range(10)
    ]
    # Even with tiny volume (or any volume), must NOT trigger against a fake 0 threshold
    today_all_yang = [(10.12, 10.6, 10.10, 10.55, 50_000, 2.5e7)]

    # Case 3 (EXTENDED): far above MA10/MA50 (low > MA * 1.08) -> miss
    today_extended = [(11.2, 11.8, 11.1, 11.6, 250_000, 1.4e8)]

    dates = _insert_series(c, "sz000050", "口袋支点合格", base40 + prior10_with_down + today_hit, rps120_last=92.0)
    _insert_series(c, "sz000051", "口袋支点量不足", base40 + prior10_with_down + today_low_vol, rps120_last=92.0)
    _insert_series(c, "sz000052", "前十日全阳边界", base40 + prior10_all_yang + today_all_yang, rps120_last=92.0)
    _insert_series(c, "sz000053", "远离均线起爆", base40 + prior10_with_down + today_extended, rps120_last=92.0)
    _insert_series(c, "sz000054", "弱势杂毛放量", base40 + prior10_with_down + today_hit, rps120_last=60.0)

    calc_pattern_strategies(c, dates[-1])
    hits = [
        r[0] for r in c.execute(
            "SELECT symbol FROM strategy_signals_daily WHERE trade_date = ? AND strategy = 'pocket_pivot'",
            [dates[-1]],
        ).fetchall()
    ]
    assert hits == ["sz000050"]


def test_backtrace_ma250_and_single_equals_history():
    """Backtrace MA250 must trigger on a 60d breakout-from-below + shrunk pullback holding >= MA250,
    and single-day incremental run must equal full history run on a weekday calendar > 450 calendar days.
    """
    c = _make_db()
    # 330 weekday trading bars (~462 calendar days + 20-day gap = ~482 calendar days < 550-day lookback)
    trade_dates: list[date] = []
    cur = date(2024, 1, 2)
    while len(trade_dates) < 330:
        if cur.weekday() < 5:
            trade_dates.append(cur)
        cur += timedelta(days=1)
        if len(trade_dates) == 150:
            cur += timedelta(days=20)

    def _insert_ma250_stock(symbol: str, name: str, break_ma250: bool = False) -> None:
        c.execute("INSERT INTO raw_symbol_class VALUES (?, 'stock')", [symbol])
        c.execute("INSERT INTO raw_symbol_name  VALUES (?, ?, 'stock')", [symbol, name])
        prev_cl = 10.0
        for i, dt in enumerate(trade_dates):
            if i < 270:
                # 270 bars flat at 10.0 -> ma250 == 10.0
                cl, vol = 10.0, 100_000
            elif i < 290:
                # Start of 60-bar window (i=270..289): below MA250 (9.5 < ~10.0)
                cl, vol = 9.5, 100_000
            elif i < 312:
                # Rally from 9.5 up to peak 16.0 at i=311 (18 bars before last bar 329)
                step = (i - 290) / 21.0
                cl = 9.8 + step * 6.2
                vol = 500_000 if i == 311 else 250_000
            else:
                # Pullback from 16.0 down to 11.5 (still > ma250 ~ 10.5), shrinking volume to 120k (< 500k/2)
                step = (i - 312) / 17.0
                cl = 15.5 - step * 4.0
                if break_ma250 and i == 320:
                    cl = 9.0  # dip below MA250 during pullback -> invalidates strategy
                vol = 120_000
            hi, lo = cl + 0.1, cl - 0.1
            pct = (cl / prev_cl - 1) * 100
            c.execute(
                "INSERT INTO raw_kline_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [symbol, cl, hi, lo, cl, cl * vol, vol, dt],
            )
            c.execute(
                "INSERT INTO raw_basic_daily VALUES (?, ?, ?, ?, ?, 2.0, 3.0, 5e9, 8e9)",
                [dt, symbol, cl, prev_cl, pct],
            )
            c.execute("INSERT INTO raw_adjust_factor VALUES (?, ?, 1.0)", [symbol, dt])
            prev_cl = cl

    _insert_ma250_stock("sh600080", "回踩年线合格", break_ma250=False)
    _insert_ma250_stock("sh600081", "回踩破年线", break_ma250=True)
    refresh_stock_pool(c)

    last_d = trade_dates[-1].isoformat()
    calc_pattern_strategies(c, last_d)
    single = c.execute(
        "SELECT symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? AND strategy = 'backtrace_ma250' ORDER BY symbol",
        [last_d],
    ).fetchall()
    assert [s for s, _ in single] == ["sh600080"]

    calc_pattern_strategies_history(c, trade_dates[0].isoformat(), last_d)
    hist = c.execute(
        "SELECT symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? AND strategy = 'backtrace_ma250' ORDER BY symbol",
        [last_d],
    ).fetchall()
    assert single == hist
