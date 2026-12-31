"""Unit tests for RPS calculation using in-memory DuckDB with synthetic data."""
from __future__ import annotations

import math
from datetime import date, timedelta

import duckdb
import pandas as pd
import pytest

from core.db import init_tables, refresh_stock_pool
from core.rps_calculator import (
    calc_block_daily_pct,
    calc_stock_rps,
    calc_stock_rps_history,
    calc_block_rps,
    calc_market_trin,
    calc_market_trin_history,
)
from core.sanxianhong import calc_sanxianhong, calc_sanxianhong_history


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def con():
    """In-memory DuckDB with schema + synthetic data."""
    c = duckdb.connect(":memory:")
    init_tables(c)
    _seed_data(c)
    return c


def _seed_data(c: duckdb.DuckDBPyConnection) -> None:
    """Create minimal tables/views the calculator depends on."""
    # raw tables
    c.execute("""
        CREATE TABLE raw_symbol_class (symbol VARCHAR, class VARCHAR);
        CREATE TABLE raw_symbol_name  (symbol VARCHAR, name VARCHAR, class VARCHAR);
        CREATE TABLE raw_basic_daily  (
            date DATE, symbol VARCHAR, close DOUBLE, preclose DOUBLE,
            change_pct DOUBLE, amplitude DOUBLE, turnover DOUBLE,
            floatmv DOUBLE, totalmv DOUBLE
        );
        CREATE TABLE raw_adjust_factor (symbol VARCHAR, date DATE, hfq_factor DOUBLE);
        CREATE TABLE raw_tdx_blocks_info   (
            block_type VARCHAR, block_name VARCHAR, block_symbol VARCHAR,
            block_code VARCHAR, parent_code VARCHAR, block_level INTEGER
        );
        CREATE TABLE raw_tdx_blocks_member (stock_symbol VARCHAR, block_code VARCHAR);
        CREATE TABLE raw_kline_daily (
            symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE,
            close DOUBLE, amount DOUBLE, volume BIGINT, date DATE
        );
    """)

    # 5 stocks × 300 trading days
    symbols = ["000001", "000002", "000003", "000004", "000005"]
    start = date(2023, 1, 3)
    rows_kline = []
    rows_basic = []
    rows_factor = []
    rows_class = [(s, "stock") for s in symbols]
    rows_name = [(s, f"测试股{s}", "stock") for s in symbols]

    for i, sym in enumerate(symbols):
        price = 10.0 + i * 2
        for d in range(300):
            dt = start + timedelta(days=d)
            # simple linear drift so each stock has different performance
            drift = 1 + (i - 2) * 0.0005
            price *= drift
            rows_kline.append((sym, price * 0.99, price * 1.01, price * 0.98, price, price * 1e6, 100000, dt))
            rows_basic.append((dt, sym, price, price / drift, (drift - 1) * 100, 2.0, 5.0, price * 1e8, price * 2e8))
            rows_factor.append((sym, dt, 1.0))

    c.executemany("INSERT INTO raw_symbol_class VALUES (?, ?)", rows_class)
    c.executemany("INSERT INTO raw_symbol_name  VALUES (?, ?, ?)", rows_name)
    c.executemany("INSERT INTO raw_kline_daily  VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows_kline)
    c.executemany("INSERT INTO raw_basic_daily  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows_basic)
    c.executemany("INSERT INTO raw_adjust_factor VALUES (?, ?, ?)", rows_factor)

    # block membership: 2 blocks
    c.execute("INSERT INTO raw_tdx_blocks_info VALUES ('概念','测试板块A','','BK001','',1)")
    c.execute("INSERT INTO raw_tdx_blocks_info VALUES ('概念','测试板块B','','BK002','',1)")
    for s in symbols[:3]:
        c.execute(f"INSERT INTO raw_tdx_blocks_member VALUES ('{s}', 'BK001')")
    for s in symbols[2:]:
        c.execute(f"INSERT INTO raw_tdx_blocks_member VALUES ('{s}', 'BK002')")

    # Populate static caches that queries depend on
    refresh_stock_pool(c)

    # Create the views that the calculator reads from
    c.execute("""
        CREATE VIEW v_stock_qfq AS
        SELECT
            k.symbol, k.date,
            k.open * f.hfq_factor AS open,
            k.high * f.hfq_factor AS high,
            k.low  * f.hfq_factor AS low,
            k.close* f.hfq_factor AS close,
            b.turnover, b.floatmv, b.totalmv, b.change_pct, b.amplitude,
            f.hfq_factor,
            f.hfq_factor AS qfq_factor,
            b.preclose
        FROM raw_kline_daily k
        JOIN raw_adjust_factor f ON f.symbol = k.symbol AND f.date = k.date
        JOIN raw_basic_daily   b ON b.symbol = k.symbol AND b.date = k.date
    """)
    c.execute("""
        CREATE VIEW v_stock_bfq AS
        SELECT
            k.symbol, k.date,
            k.open, k.high, k.low, k.close,
            b.preclose, b.turnover, b.floatmv, b.totalmv, b.change_pct,
            b.amplitude, 1.0 AS hfq_factor, 1.0 AS qfq_factor,
            k.amount
        FROM raw_kline_daily k
        JOIN raw_basic_daily b ON b.symbol = k.symbol AND b.date = k.date
    """)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_calc_stock_rps_returns_rows(con):
    target = "2023-06-01"
    n = calc_stock_rps(con, target)
    assert n > 0, "Should insert rows for a date with enough history"


def test_rps_range(con):
    target = "2023-06-01"
    calc_stock_rps(con, target)
    rows = con.execute(
        "SELECT rps50 FROM rps_stock_daily WHERE trade_date = ? AND rps50 IS NOT NULL",
        [target],
    ).fetchall()
    assert rows, "Expected rps50 values"
    for (v,) in rows:
        assert 0 <= v <= 100, f"rps50={v} out of range"


def test_rps_ordering(con):
    """The stock with highest 50-day return should have the highest rps50."""
    target = "2023-06-01"
    calc_stock_rps(con, target)
    rows = con.execute("""
        SELECT symbol, rps50, pct_50d
        FROM rps_stock_daily
        WHERE trade_date = ?
        ORDER BY rps50 DESC
    """, [target]).df()
    assert not rows.empty
    # Top RPS stock should have highest or near-highest pct_50d
    top_rps_sym = rows.iloc[0]["symbol"]
    top_pct_sym = rows.sort_values("pct_50d", ascending=False).iloc[0]["symbol"]
    assert top_rps_sym == top_pct_sym, "Highest RPS should match highest N-day return"


def test_no_future_leak(con):
    """Rows for date D must only use data <= D."""
    target = "2023-03-01"
    calc_stock_rps(con, target)
    rows = con.execute(
        "SELECT * FROM rps_stock_daily WHERE trade_date > ?", [target]
    ).fetchall()
    assert rows == [], "No rows should be written for dates after target"


def test_calc_block_rps(con):
    target = "2023-06-01"
    calc_block_daily_pct(con, target)
    n = calc_block_rps(con, target)
    assert n > 0


def test_block_rps_range(con):
    target = "2023-06-01"
    calc_block_daily_pct(con, target)
    calc_block_rps(con, target)
    rows = con.execute(
        "SELECT bkrps5 FROM rps_block_daily WHERE trade_date = ?", [target]
    ).fetchall()
    for (v,) in rows:
        assert 0 <= v <= 100


def test_sanxianhong_subset_of_rps(con):
    """Sanxianhong pool must be a subset of rps_stock_daily for the same date."""
    target = "2023-09-01"
    calc_stock_rps(con, target)
    cfg = {
        "strict": {
            "rps50_min": 50,   # relaxed so synthetic data can hit it
            "rps120_min": 50,
            "rps250_min": 50,
            "hhv_period": 150,
            "hhv_ratio_min": 0.5,
        }
    }
    calc_sanxianhong(con, target, cfg)
    szh = con.execute(
        "SELECT symbol FROM sanxianhong_daily WHERE trade_date = ?", [target]
    ).df()
    rps = con.execute(
        "SELECT symbol FROM rps_stock_daily WHERE trade_date = ?", [target]
    ).df()
    if not szh.empty:
        assert set(szh["symbol"]).issubset(set(rps["symbol"]))


def test_consecutive_days_increments(con):
    """consecutive_days should grow when a stock qualifies on two consecutive dates."""
    cfg = {
        "strict": {
            "rps50_min": 50,
            "rps120_min": 50,
            "rps250_min": 50,
            "hhv_period": 150,
            "hhv_ratio_min": 0.5,
        }
    }
    for d in ["2023-09-01", "2023-09-04"]:
        calc_stock_rps(con, d)
        calc_sanxianhong(con, d, cfg)

    rows = con.execute("""
        SELECT symbol, consecutive_days, trade_date
        FROM sanxianhong_daily
        ORDER BY symbol, trade_date
    """).df()

    for sym, grp in rows.groupby("symbol"):
        days = grp.sort_values("trade_date")["consecutive_days"].tolist()
        if len(days) >= 2 and days[-1] > 0:
            # Consecutive days on the second date should be >= first date's value
            assert days[-1] >= days[-2], (
                f"{sym}: consecutive_days should not decrease: {days}"
            )


def _seed_sanxianhong_pattern(c) -> tuple[list[str], dict]:
    """Seed rps_stock_daily for one symbol with a controlled qualify pattern.

    Qualifies on day indices: run1=0..4, run2=10..12, run3=70..75.
    Non-qualifying days are present too (so td_idx is dense, 1..80).
    """
    import datetime

    days = [(datetime.date(2024, 1, 1) + datetime.timedelta(days=i)).isoformat()
            for i in range(80)]
    qual_idx = set(range(0, 5)) | set(range(10, 13)) | set(range(70, 76))
    rows = []
    for i, d in enumerate(days):
        q = i in qual_idx
        rps = 99 if q else 10
        hh = 0.99 if q else 0.10
        rows.append((d, "A", "测试A", rps, rps, rps, hh, 10.0, 1e9, 1.0, 5.0))
    c.executemany("""
        INSERT INTO rps_stock_daily
          (trade_date, symbol, name, rps50, rps120, rps250, h_div_hhv150,
           close_bfq, floatmv, change_pct, turnover)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, rows)
    cfg = {"strict": {"rps50_min": 90, "rps120_min": 90, "rps250_min": 90,
                      "hhv_ratio_min": 0.85}}
    return days, cfg


def _szh_rows(c):
    return c.execute("""
        SELECT trade_date::VARCHAR t, consecutive_days c, total_days_60d td,
               enter_pool_count_60d e, join_date::VARCHAR j,
               last_exit_date::VARCHAR le
        FROM sanxianhong_daily ORDER BY trade_date
    """).df()


def test_sanxianhong_streaks_and_windows():
    """Exact streak / 60-day window / entry-count values across gaps and re-entry."""
    c = duckdb.connect(":memory:")
    init_tables(c)
    days, cfg = _seed_sanxianhong_pattern(c)
    calc_sanxianhong_history(c, days[0], days[-1], cfg)
    res = _szh_rows(c)

    def row(i):
        return res[res["t"] == days[i]].iloc[0]

    def lexit(i):
        v = res[res["t"] == days[i]].iloc[0]["le"]
        return None if pd.isna(v) else v

    # run1 last day: 5 consecutive, window has only run1 (5 days, 1 entry)
    r = row(4)
    assert (r.c, r.td, r.e, r.j) == (5, 5, 1, days[0])
    assert lexit(4) is None  # first run ever -> no prior exit
    # run2 last day: 3 consecutive; window spans run1+run2 -> 8 days, 2 entries
    r = row(12)
    assert (r.c, r.td, r.e, r.j) == (3, 8, 2, days[10])
    assert lexit(12) == days[4]   # previous run ended on day 4
    # run3 last day: 6 consecutive; old runs have expired from the 60d window
    r = row(75)
    assert (r.c, r.td, r.e, r.j) == (6, 6, 1, days[70])
    assert lexit(75) == days[12]  # previous run ended on day 12


def test_sanxianhong_daily_matches_history():
    """Per-date daily compute must equal the full bulk history compute."""
    c = duckdb.connect(":memory:")
    init_tables(c)
    days, cfg = _seed_sanxianhong_pattern(c)

    calc_sanxianhong_history(c, days[0], days[-1], cfg)
    hist = _szh_rows(c)

    c.execute("DELETE FROM sanxianhong_daily")
    for d in days:
        calc_sanxianhong(c, d, cfg)
    daily = _szh_rows(c)

    assert hist.equals(daily)


def test_market_trin_formula(con):
    """TRIN = (adv/dec) / (adv_vol/dec_vol); synthetic data: 2 up, 1 flat, 2 down."""
    target = "2023-06-01"
    # 让下跌股成交量翻倍：TRIN = (2/2) / (2e5 / 4e5) = 2.0
    con.execute(
        "UPDATE raw_kline_daily SET volume = 200000 WHERE date = ? AND symbol IN ('000001', '000002')",
        [target],
    )
    n = calc_market_trin(con, target)
    assert n == 2, "Expected ALL + SZ rows (all synthetic symbols are 0xxxxx)"
    row = con.execute(
        "SELECT adv_count, dec_count, flat_count, ad_ratio, trin FROM market_trin_daily "
        "WHERE trade_date = ? AND market = 'ALL'", [target],
    ).fetchone()
    adv, dec, flat, ad_ratio, trin = row
    assert (adv, dec, flat) == (2, 2, 1)
    assert ad_ratio == pytest.approx(1.0)
    assert trin == pytest.approx(2.0)


def test_market_trin_single_equals_history(con):
    """Single-date result must match the same date from a history run."""
    target = "2023-06-01"
    calc_market_trin(con, target)
    single = con.execute(
        "SELECT * FROM market_trin_daily WHERE trade_date = ? ORDER BY market", [target]
    ).fetchall()
    calc_market_trin_history(con, "2023-05-01", "2023-06-30")
    hist = con.execute(
        "SELECT * FROM market_trin_daily WHERE trade_date = ? ORDER BY market", [target]
    ).fetchall()
    assert single == hist


def test_volume_surge_iqr_formula_and_boundaries(con):
    """Recent 20 active bars (incl. today): amount > Q3 + 1.5 * IQR triggers surge."""
    import numpy as np

    # Window of 20 consecutive dates ending on 2023-06-01
    dates = [
        r[0] for r in con.execute(
            "SELECT DISTINCT date FROM raw_kline_daily WHERE date <= '2023-06-01' "
            "ORDER BY date DESC LIMIT 20"
        ).fetchall()
    ][::-1]
    assert len(dates) == 20
    target = str(dates[-1])

    # 000001: amounts 1..19 then 100 -> Q1=5.75, Q3=15.25, upper=29.5 -> surge=1
    vals_surge = [float(i) for i in range(1, 20)] + [100.0]
    for dt, amt in zip(dates, vals_surge):
        con.execute(
            "UPDATE raw_kline_daily SET amount = ? WHERE symbol = '000001' AND date = ?",
            [amt, dt],
        )

    # 000002: all 20 bars equal -> IQR=0, upper=50.0, amount==upper -> surge=0 (strict >)
    for dt in dates:
        con.execute(
            "UPDATE raw_kline_daily SET amount = 50.0 WHERE symbol = '000002' AND date = ?",
            [dt],
        )

    # 000003: day 20 equals Q3 + 1.5*IQR exactly (1..19 + 29.5 -> Q1=5.75, Q3=15.25, upper=29.5) -> surge=0
    vals_exact = [float(i) for i in range(1, 20)] + [29.5]
    for dt, amt in zip(dates, vals_exact):
        con.execute(
            "UPDATE raw_kline_daily SET amount = ? WHERE symbol = '000003' AND date = ?",
            [amt, dt],
        )

    # 000004: suspended on target date (amount = 0) -> upper=None, surge=0
    con.execute(
        "UPDATE raw_kline_daily SET amount = 0 WHERE symbol = '000004' AND date = ?",
        [dates[-1]],
    )

    # 000005: 1..19 + 30.0 -> R-7 upper=29.5 (surge=1), Tukey Q1=5.5 Q3=15.5 upper=30.5 (surge=0)
    vals_split = [float(i) for i in range(1, 20)] + [30.0]
    for dt, amt in zip(dates, vals_split):
        con.execute(
            "UPDATE raw_kline_daily SET amount = ? WHERE symbol = '000005' AND date = ?",
            [amt, dt],
        )

    calc_stock_rps(con, target)
    rows = {
        r[0]: r[1:]
        for r in con.execute(
            "SELECT symbol, amt_iqr_upper, is_volume_surge, "
            "       amt_iqr_upper_tukey, is_volume_surge_tukey "
            "FROM rps_stock_daily WHERE trade_date = ?",
            [target],
        ).fetchall()
    }

    q1, q3 = np.percentile(vals_surge, [25, 75])
    expected_upper = q3 + 1.5 * (q3 - q1)
    s_surge = np.sort(vals_surge)
    tq1, tq3 = float(np.median(s_surge[:10])), float(np.median(s_surge[10:]))
    expected_tukey = tq3 + 1.5 * (tq3 - tq1)
    assert rows["000001"][0] == pytest.approx(expected_upper)
    assert rows["000001"][1] == 1
    assert rows["000001"][2] == pytest.approx(expected_tukey)
    assert rows["000001"][3] == 1

    assert rows["000002"][0] == pytest.approx(50.0)
    assert rows["000002"][1] == 0
    assert rows["000002"][2] == pytest.approx(50.0)
    assert rows["000002"][3] == 0

    assert rows["000003"][0] == pytest.approx(29.5)
    assert rows["000003"][1] == 0
    assert rows["000003"][2] == pytest.approx(30.5)
    assert rows["000003"][3] == 0

    assert rows["000004"][0] is None
    assert rows["000004"][1] == 0
    assert rows["000004"][2] is None
    assert rows["000004"][3] == 0

    # Linear triggers (30.0 > 29.5) while Tukey does not (30.0 < 30.5)
    assert rows["000005"][0] == pytest.approx(29.5)
    assert rows["000005"][1] == 1
    assert rows["000005"][2] == pytest.approx(30.5)
    assert rows["000005"][3] == 0


def test_volume_surge_requires_20_active_bars_and_skips_zero_amount(con):
    """Fewer than 20 active bars -> NULL upper & 0; zero-amount days are skipped."""
    # Day index 18 (19th trading day, start=2023-01-03 -> 2023-01-21): only 19 bars available
    day19 = "2023-01-21"
    day20 = "2023-01-22"
    con.execute(
        "UPDATE raw_kline_daily SET amount = 1e12 WHERE symbol = '000001' AND date = ?",
        [day19],
    )
    calc_stock_rps(con, day19)
    upper19, surge19, tupper19, tsurge19 = con.execute(
        "SELECT amt_iqr_upper, is_volume_surge, amt_iqr_upper_tukey, is_volume_surge_tukey "
        "FROM rps_stock_daily WHERE trade_date = ? AND symbol = '000001'",
        [day19],
    ).fetchone()
    assert upper19 is None and surge19 == 0
    assert tupper19 is None and tsurge19 == 0

    # On day20, mark one earlier day as suspended (amount=0) -> still only 19 active bars
    con.execute(
        "UPDATE raw_kline_daily SET amount = 0 WHERE symbol = '000001' AND date = '2023-01-05'"
    )
    con.execute(
        "UPDATE raw_kline_daily SET amount = 1e12 WHERE symbol = '000001' AND date = ?",
        [day20],
    )
    calc_stock_rps(con, day20)
    upper20, surge20, tupper20, tsurge20 = con.execute(
        "SELECT amt_iqr_upper, is_volume_surge, amt_iqr_upper_tukey, is_volume_surge_tukey "
        "FROM rps_stock_daily WHERE trade_date = ? AND symbol = '000001'",
        [day20],
    ).fetchone()
    assert upper20 is None and surge20 == 0
    assert tupper20 is None and tsurge20 == 0

    # On day21 (2023-01-23), now 20 active bars exist (skipping 2023-01-05) -> surge triggers
    day21 = "2023-01-23"
    con.execute(
        "UPDATE raw_kline_daily SET amount = 1e13 WHERE symbol = '000001' AND date = ?",
        [day21],
    )
    calc_stock_rps(con, day21)
    upper21, surge21, tupper21, tsurge21 = con.execute(
        "SELECT amt_iqr_upper, is_volume_surge, amt_iqr_upper_tukey, is_volume_surge_tukey "
        "FROM rps_stock_daily WHERE trade_date = ? AND symbol = '000001'",
        [day21],
    ).fetchone()
    assert upper21 is not None and surge21 == 1
    assert tupper21 is not None and tsurge21 == 1


def test_volume_surge_single_equals_history(con):
    """Single-date volume surge (linear & Tukey) must match history run."""
    target = "2023-06-01"
    con.execute(
        "UPDATE raw_kline_daily SET amount = 1e12 WHERE symbol = '000001' AND date = ?",
        [target],
    )
    calc_stock_rps(con, target)
    single = con.execute(
        "SELECT symbol, amt_iqr_upper, is_volume_surge, "
        "       amt_iqr_upper_tukey, is_volume_surge_tukey "
        "FROM rps_stock_daily WHERE trade_date = ? ORDER BY symbol",
        [target],
    ).fetchall()

    calc_stock_rps_history(con, "2023-05-01", "2023-06-10")
    hist = con.execute(
        "SELECT symbol, amt_iqr_upper, is_volume_surge, "
        "       amt_iqr_upper_tukey, is_volume_surge_tukey "
        "FROM rps_stock_daily WHERE trade_date = ? ORDER BY symbol",
        [target],
    ).fetchall()
    assert single == hist


def test_init_tables_migrates_legacy_rps_stock_daily(con):
    """init_tables adds new columns to legacy rps_stock_daily and sanxianhong_daily."""
    for col in ("h_div_hhv60", "amt_iqr_upper", "is_volume_surge", "amt_iqr_upper_tukey", "is_volume_surge_tukey"):
        con.execute(f"ALTER TABLE rps_stock_daily DROP COLUMN {col}")
    con.execute("DROP TABLE sanxianhong_daily")
    con.execute("""
        CREATE TABLE sanxianhong_daily (
            trade_date DATE NOT NULL,
            symbol VARCHAR NOT NULL,
            name VARCHAR,
            rps50 DOUBLE, rps120 DOUBLE, rps250 DOUBLE,
            h_div_hhv150 DOUBLE,
            formula_version VARCHAR,
            join_date DATE, consecutive_days INTEGER, total_days_60d INTEGER,
            enter_pool_count_60d INTEGER, last_exit_date DATE,
            close_bfq DOUBLE, floatmv DOUBLE, change_pct DOUBLE, turnover DOUBLE,
            PRIMARY KEY (trade_date, symbol, formula_version)
        )
    """)
    init_tables(con)
    rps_cols = {
        r[0]
        for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'rps_stock_daily'"
        ).fetchall()
    }
    szh_cols = {
        r[0]
        for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'sanxianhong_daily'"
        ).fetchall()
    }
    assert {
        "h_div_hhv60", "amt_iqr_upper", "is_volume_surge", "amt_iqr_upper_tukey", "is_volume_surge_tukey"
    }.issubset(rps_cols)
    assert {"rps5", "rps10", "rps20"}.issubset(szh_cols)
    assert calc_stock_rps(con, "2023-06-01") > 0
    cfg = {"short": {"rps5_min": 90, "rps10_min": 90, "rps20_min": 90, "hhv_period": 60, "hhv_ratio_min": None}}
    assert calc_sanxianhong(con, "2023-06-01", cfg, versions=["short"]) >= 0


def test_sanxianhong_short_strict_gt_90_and_optional_hhv():
    """Short version requires RPS5/10/20 all > 90; optional hhv_ratio_min filters cleanly."""
    c = duckdb.connect(":memory:")
    init_tables(c)
    # Seed 1 day with 5 stocks testing boundaries & ST exclusion
    c.executemany("""
        INSERT INTO rps_stock_daily
          (trade_date, symbol, name, rps5, rps10, rps20, rps50, rps120, rps250,
           h_div_hhv60, h_div_hhv150, h_div_hhv250, close_bfq, floatmv, change_pct, turnover)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, [
        ("2024-05-01", "S1", "合格高近高", 95.0, 92.0, 91.0, 50.0, 40.0, 30.0, 0.92, 0.88, 0.80, 10.0, 1e9, 3.0, 5.0),
        ("2024-05-01", "S2", "合格低近高", 96.0, 93.0, 90.5, 50.0, 40.0, 30.0, 0.70, 0.65, 0.60, 10.0, 1e9, 3.0, 5.0),
        ("2024-05-01", "S3", "边界等于90", 90.0, 95.0, 95.0, 50.0, 40.0, 30.0, 0.95, 0.90, 0.85, 10.0, 1e9, 3.0, 5.0),
        ("2024-05-01", "S4", "*ST测试股",  99.0, 99.0, 99.0, 99.0, 99.0, 99.0, 0.99, 0.99, 0.99, 10.0, 1e9, 3.0, 5.0),
        ("2024-05-01", "S5", "RPS20不达标", 95.0, 95.0, 89.9, 50.0, 40.0, 30.0, 0.95, 0.90, 0.85, 10.0, 1e9, 3.0, 5.0),
    ])

    cfg_no_hhv = {
        "short": {"rps5_min": 90, "rps10_min": 90, "rps20_min": 90, "hhv_period": 60, "hhv_ratio_min": None}
    }
    n = calc_sanxianhong(c, "2024-05-01", cfg_no_hhv, versions=["short"])
    assert n == 2
    syms = {
        r[0]: (r[1], r[2], r[3], r[4])
        for r in c.execute(
            "SELECT symbol, rps5, rps10, rps20, h_div_hhv150 FROM sanxianhong_daily "
            "WHERE formula_version = 'short'"
        ).fetchall()
    }
    assert set(syms) == {"S1", "S2"}
    assert syms["S1"] == pytest.approx((95.0, 92.0, 91.0, 0.92))

    # Re-run with optional hhv_ratio_min=0.85 -> stale row S2 must be removed cleanly
    cfg_with_hhv = {
        "short": {"rps5_min": 90, "rps10_min": 90, "rps20_min": 90, "hhv_period": 60, "hhv_ratio_min": 0.85}
    }
    n2 = calc_sanxianhong(c, "2024-05-01", cfg_with_hhv, versions=["short"])
    assert n2 == 1
    syms2 = [
        r[0] for r in c.execute(
            "SELECT symbol FROM sanxianhong_daily WHERE formula_version = 'short'"
        ).fetchall()
    ]
    assert syms2 == ["S1"]


def test_sanxianhong_short_daily_matches_history():
    """Short version single-date compute must match bulk history streaks and 60d windows."""
    import datetime

    c = duckdb.connect(":memory:")
    init_tables(c)
    days = [(datetime.date(2024, 1, 1) + datetime.timedelta(days=i)).isoformat() for i in range(30)]
    qual_idx = set(range(0, 4)) | set(range(8, 12))
    rows = []
    for i, d in enumerate(days):
        v = 95.0 if i in qual_idx else 50.0
        rows.append((d, "A", "短线A", v, v, v, 0.9, 10.0, 1e9, 2.0, 4.0))
    c.executemany("""
        INSERT INTO rps_stock_daily
          (trade_date, symbol, name, rps5, rps10, rps20, h_div_hhv60,
           close_bfq, floatmv, change_pct, turnover)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, rows)

    cfg = {"short": {"rps5_min": 90, "rps10_min": 90, "rps20_min": 90, "hhv_period": 60, "hhv_ratio_min": None}}
    calc_sanxianhong_history(c, days[0], days[-1], cfg, versions=["short"])
    hist = c.execute(
        "SELECT trade_date::VARCHAR, symbol, consecutive_days, total_days_60d, "
        "       enter_pool_count_60d, join_date::VARCHAR, last_exit_date::VARCHAR "
        "FROM sanxianhong_daily WHERE formula_version = 'short' ORDER BY trade_date"
    ).fetchall()
    assert hist[-1] == (days[11], "A", 4, 8, 2, days[8], days[3])

    c.execute("DELETE FROM sanxianhong_daily WHERE formula_version = 'short'")
    for d in days:
        calc_sanxianhong(c, d, cfg, versions=["short"])
    daily = c.execute(
        "SELECT trade_date::VARCHAR, symbol, consecutive_days, total_days_60d, "
        "       enter_pool_count_60d, join_date::VARCHAR, last_exit_date::VARCHAR "
        "FROM sanxianhong_daily WHERE formula_version = 'short' ORDER BY trade_date"
    ).fetchall()
    assert hist == daily

