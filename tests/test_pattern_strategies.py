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
