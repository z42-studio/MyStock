"""PR-1 Tests: RPS BSE exclusion, dragon-engine Parquet feed bus, cross-prefix RIGHT(symbol, 6) joins,
4 pattern_family x 3 action_bucket folding (including TREND_REVERSAL), rps_theme_daily, dual pioneer pools,
and read_only=True / offline / :memory: zero-error degradation."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sys

import duckdb
import pandas as pd
import pytest

from core.db import init_tables, refresh_stock_pool
from core.dragon_feed import (
    PATTERN_FAMILY_MAP,
    calc_theme_rps,
    calc_theme_rps_history,
    open_dragon_cursor,
    register_dragon_views,
    sync_dragon_feed,
)
from core.market_radar import load_dual_pioneer_pools
from core.rps_calculator import calc_stock_rps


def _make_base_db(db_path: str = ":memory:") -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(db_path)
    init_tables(con)
    con.execute("""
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
            k.symbol, k.date, k.open, k.high, k.low, k.close,
            b.preclose, b.turnover, b.floatmv, b.totalmv, b.change_pct,
            b.amplitude, 1.0 AS hfq_factor, 1.0 AS qfq_factor, k.amount
        FROM raw_kline_daily k
        JOIN raw_basic_daily b ON b.symbol = k.symbol AND b.date = k.date;
    """)
    return con


def _write_mock_feed(feed_dir: Path) -> None:
    feed_dir.mkdir(parents=True, exist_ok=True)
    mem = duckdb.connect(":memory:")
    try:
        # 2 dates: 2026-12-01 (old leader 核聚变 BREAKOUT), 2026-12-05 (核聚变 CONSOLIDATION + 新主线 商业航天 BREAKOUT W1)
        mem.execute("""
            CREATE TABLE c (
                trade_date DATE, theme VARCHAR, stage VARCHAR, stage_cn VARCHAR,
                action_bucket VARCHAR, wave_num INTEGER, streak_in_wave INTEGER,
                sub_tag VARCHAR, confidence DOUBLE,
                space_anchor_code VARCHAR, space_anchor_name VARCHAR,
                capacity_anchor_code VARCHAR, capacity_anchor_name VARCHAR
            );
            INSERT INTO c VALUES
                ('2026-12-01', '可控核聚变', 'BREAKOUT',      '破局启动', 'OFFENSE', 1, 1, '', 0.85, '603169', '兰石重装', '000001', '平安测试'),
                ('2026-12-05', '可控核聚变', 'CONSOLIDATION', '缩量蓄势', 'PROBE',   1, 3, '', 0.78, '603169', '兰石重装', '000001', '平安测试'),
                ('2026-12-05', '商业航天',   'BREAKOUT',      '破局启动', 'OFFENSE', 1, 1, '', 0.88, '300308', '航天先锋', '300308', '航天先锋');
        """)
        mem.execute(f"COPY c TO '{(feed_dir / 'dragon_theme_cycle.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")

        # Include a duplicate theme row for 603169 to verify best_member deduplication (no 1:N fan-out!)
        mem.execute("""
            CREATE TABLE m (
                trade_date DATE, theme VARCHAR, symbol VARCHAR, name VARCHAR,
                role VARCHAR, theme_stage VARCHAR, action_bucket VARCHAR,
                action_score DOUBLE, buyability VARCHAR, is_vetoed BOOLEAN, veto_code VARCHAR
            );
            INSERT INTO m VALUES
                ('2026-12-05', '可控核聚变', '603169', '兰石重装', 'SPACE_DRAGON',  'CONSOLIDATION', 'PROBE',   0.88, 'BUYABLE',     FALSE, ''),
                ('2026-12-05', '核电设备',   '603169', '兰石重装', 'FOLLOWER',      'CHAOS',         'PROBE',   0.45, 'NON_ZT',      FALSE, ''),
                ('2026-12-05', '可控核聚变', '000001', '平安测试', 'CAPACITY_CORE', 'CONSOLIDATION', 'PROBE',   0.81, 'NON_ZT',      FALSE, ''),
                ('2026-12-05', '商业航天',   '300308', '航天先锋', 'PIONEER',       'BREAKOUT',      'OFFENSE', 0.92, 'HARD_TO_BUY', FALSE, '');
        """)
        mem.execute(f"COPY m TO '{(feed_dir / 'dragon_theme_members.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")

        mem.execute("""
            CREATE TABLE h (
                trade_date DATE, symbol VARCHAR, home_theme VARCHAR, home_share DOUBLE,
                all_themes VARCHAR, latest_reason_date DATE, latest_reason_type VARCHAR
            );
            INSERT INTO h VALUES
                ('2026-12-05', '603169', '可控核聚变', 0.80, '可控核聚变(80%)/核电设备(20%)', '2026-12-01', '可控核聚变'),
                ('2026-12-05', '000001', '可控核聚变', 1.00, '可控核聚变(100%)',              '2026-12-01', '可控核聚变'),
                ('2026-12-05', '300308', '商业航天',   1.00, '商业航天(100%)',                '2026-12-05', '商业航天');
        """)
        mem.execute(f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        mem.close()


def test_rps_exclude_bse_keeps_stock_pool_intact():
    con = _make_base_db()
    symbols = [("sh600001", "沪股A", 1.01), ("sz000001", "深股B", 1.005), ("bj920001", "北交暴涨", 1.08)]
    start = date(2026, 1, 2)
    for sym, nm, drift in symbols:
        con.execute("INSERT INTO raw_symbol_class VALUES (?, 'stock')", [sym])
        con.execute("INSERT INTO raw_symbol_name VALUES (?, ?, 'stock')", [sym, nm])
        p = 10.0
        for i in range(25):
            dt = start + timedelta(days=i)
            p *= drift
            con.execute("INSERT INTO raw_kline_daily VALUES (?, ?, ?, ?, ?, ?, 100000, ?)", [sym, p, p * 1.01, p * 0.99, p, p * 1e6, dt])
            con.execute("INSERT INTO raw_basic_daily VALUES (?, ?, ?, ?, ?, 2.0, 3.0, 5e9, 8e9)", [dt, sym, p, p / drift, (drift - 1) * 100])
            con.execute("INSERT INTO raw_adjust_factor VALUES (?, ?, 1.0)", [sym, dt])

    assert refresh_stock_pool(con) == 3  # stock_pool still preserves BSE for market_trin_daily
    target_d = (start + timedelta(days=24)).isoformat()

    n_excl = calc_stock_rps(con, target_d, exclude_bse=True)
    assert n_excl == 2
    syms_excl = {r[0] for r in con.execute("SELECT symbol FROM rps_stock_daily WHERE trade_date = ?", [target_d]).fetchall()}
    assert syms_excl == {"sh600001", "sz000001"}

    # With exclude_bse=False, BSE is included again
    n_incl = calc_stock_rps(con, target_d, exclude_bse=False)
    assert n_incl == 3


def test_cross_prefix_joins_1to1_and_readonly_degradation(tmp_path: Path):
    db_file = tmp_path / "test_mystock.duckdb"
    feed_dir = tmp_path / "dragon_feed"
    _write_mock_feed(feed_dir)

    con = _make_base_db(str(db_file))
    # Insert 3 stocks using 3 DIFFERENT prefix formats: sh603169, SH000001 (mixed), 300308 (bare)
    con.execute("""
        INSERT INTO rps_stock_daily (trade_date, symbol, name, rps5, rps10, rps20, pct_10d, pct_20d, is_above_ma20, is_volume_surge_tukey)
        VALUES
            ('2026-12-05', 'sh603169', '兰石重装', 92, 94, 91, 25.0, 40.0, 1, 1),
            ('2026-12-05', 'SZ000001', '平安测试', 80, 82, 85, 15.0, 22.0, 1, 0),
            ('2026-12-05', '300308',   '航天先锋', 96, 95, 93, 35.0, 50.0, 1, 1)
    """)
    con.execute("""
        INSERT INTO strategy_signals_daily
            (trade_date, strategy, symbol, name, close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250, signal_note)
        VALUES
            ('2026-12-05', 'rps_pullback',     'sh603169', '兰石重装', 12.0,  2.1, 4.0, 5e8, 8e9, 91, 93, 95, '首踩MA10'),
            ('2026-12-05', 'stage2_trend',     'SZ000001', '平安测试', 15.0,  1.2, 2.0, 9e8, 5e10, 85, 88, 90, '二阶段'),
            ('2026-12-05', 'pocket_pivot',     '300308',   '航天先锋', 95.0, 12.5, 6.0, 3e9, 6e10, 94, 96, 97, '口袋支点'),
            ('2026-12-05', 'limit_up_shakeout','300308',   '航天先锋', 95.0, 12.5, 6.0, 3e9, 6e10, 94, 96, 97, '洗盘')
    """)

    # Theme RPS calculation
    n_theme = calc_theme_rps(con, "2026-12-05", feed_dir=feed_dir)
    assert n_theme == 3  # 可控核聚变, 核电设备, 商业航天
    th_rows = con.execute("SELECT theme, member_count, core_count, pct_10d, core_pct_10d, action_bucket FROM rps_theme_daily ORDER BY theme").df()
    nuc = th_rows[th_rows["theme"] == "可控核聚变"].iloc[0]
    assert int(nuc["member_count"]) == 2
    assert int(nuc["core_count"]) == 2
    assert nuc["pct_10d"] == pytest.approx(20.0)
    assert nuc["action_bucket"] == "PROBE"
    con.close()

    # Open STRICTLY READ_ONLY (just like Streamlit!) and verify TEMP VIEW + cursor + 1:1 row count + TREND_REVERSAL
    ro = duckdb.connect(str(db_file), read_only=True)
    try:
        with open_dragon_cursor(ro, db_path=str(db_file)) as cur:
            df = cur.execute("SELECT * FROM v_strategy_signals_enriched ORDER BY symbol, strategy").df()
        assert len(df) == 4, "1:1 row count must be strictly preserved (no fan-out from multi-theme membership)"

        by_key = {(r["symbol"], r["strategy"]): r for _, r in df.iterrows()}
        r_nuc = by_key[("sh603169", "rps_pullback")]
        assert r_nuc["primary_theme"] == "可控核聚变"  # best_member picked 0.88 over 0.45
        assert r_nuc["pattern_family"] == "PULLBACK"
        assert r_nuc["action_bucket"] == "PROBE"

        r_s2 = by_key[("SZ000001", "stage2_trend")]
        assert r_s2["pattern_family"] == "TREND_REVERSAL"
        assert r_s2["primary_theme"] == "可控核聚变"

        r_pp = by_key[("300308", "pocket_pivot")]
        assert r_pp["pattern_family"] == "BREAKOUT"
        assert r_pp["dragon_buyability"] == "HARD_TO_BUY"
        assert r_pp["action_bucket"] == "OFFENSE"

        assert by_key[("300308", "limit_up_shakeout")]["pattern_family"] == "EXTREME_SHAKEOUT"

        # Dual pioneer pools on read_only connection
        pool_a, pool_b = load_dual_pioneer_pools(ro, "2026-12-05", db_path=str(db_file))
        assert len(pool_a) == 1 and pool_a.iloc[0]["代码"] == "sh603169"
        assert len(pool_b) == 1 and pool_b.iloc[0]["代码"] == "300308"
    finally:
        ro.close()


def test_offline_and_inmemory_zero_error_degradation(tmp_path: Path):
    # :memory: with no feed files at all -> empty TEMP VIEWs, zero errors
    con = _make_base_db(":memory:")
    status = register_dragon_views(con, feed_dir=tmp_path / "nonexistent")
    assert status["dragon_theme_cycle"] is False
    assert status["v_strategy_signals_enriched"] is True

    con.execute("""
        INSERT INTO strategy_signals_daily
            (trade_date, strategy, symbol, name, close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250, signal_note)
        VALUES ('2026-12-05', 'monthly_reversal', 'sh600001', '测试', 10.0, 3.0, 2.0, 1e8, 5e9, 90, 91, 92, '首现')
    """)
    df = con.execute("SELECT pattern_family, action_bucket, primary_theme FROM v_strategy_signals_enriched").df()
    assert len(df) == 1
    assert df.iloc[0]["pattern_family"] == "TREND_REVERSAL"
    assert df.iloc[0]["action_bucket"] == "UNMAPPED"
    assert pd.isna(df.iloc[0]["primary_theme"])

    assert calc_theme_rps_history(con, "2026-12-01", "2026-12-05") == 0
    pool_a, pool_b = load_dual_pioneer_pools(con, "2026-12-05")
    assert pool_a.empty and pool_b.empty

    # Offline sync degrades without throwing
    res = sync_dragon_feed(tmp_path / "x.duckdb", base_url="http://127.0.0.1:1/unreachable", timeout=1.0)
    assert res["status"] == "offline_fallback"
    assert set(PATTERN_FAMILY_MAP.values()) == {"BREAKOUT", "PULLBACK", "TREND_REVERSAL", "EXTREME_SHAKEOUT"}
