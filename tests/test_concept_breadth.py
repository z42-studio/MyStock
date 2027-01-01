"""概念题材趋势宽度与近 60 日资金走势单测（core/concept_breadth.py）。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from core.concept_breadth import (
    SERIES_COLUMNS,
    SNAPSHOT_COLUMNS,
    has_dragon_feed_data,
    load_concept_breadth_series,
    load_concept_breadth_snapshot,
)
from core.db import init_tables


def _make_minimal_market_db() -> tuple[duckdb.DuckDBPyConnection, list[date]]:
    """构造含 60 个交易日、12 只标的（含 1 只 ST、1 只零成交）的内存 DuckDB。"""
    con = duckdb.connect(":memory:")
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_symbol_name (symbol VARCHAR, name VARCHAR, class VARCHAR);
        CREATE TABLE raw_kline_daily (
            symbol VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE,
            close DOUBLE, amount DOUBLE, volume BIGINT, date DATE
        );
        CREATE VIEW v_stock_qfq AS
        SELECT symbol, date, open, high, low, close FROM raw_kline_daily;
    """)

    start = date(2026, 9, 1)
    dates = [start + timedelta(days=i) for i in range(60)]
    last_d = dates[-1]

    # 概念A（OFFENSE，5 只有效 + 1 只 ST + 1 只当日停牌零成交）：
    #   3 只持续上涨（close > MA20 且 > MA50），2 只持续下跌（close < MA20 且 < MA50）
    #   每只有效股当日成交额 = 200.0 -> 概念A 当日总成交额 = 1000.0
    # 概念B（PROBE，5 只有效，全部上涨），每只当日成交额 = 400.0 -> 概念B 当日总成交额 = 2000.0
    # 概念C（OFFENSE，5 只有效，复用 2 只上涨 + 3 只下跌），每只当日成交额 = 100.0（仅用来测同桶排序）
    # 独立杂毛股（不属于任何概念）当日成交额 = 1000.0
    # -> 全市场当日总成交额 = 1000 (A) + 2000 (B) + 1000 (杂毛) = 4000.0
    stocks = [
        # (symbol, name, trend, daily_amt, zero_last_day)
        ("sh600001", "概念A涨1", +0.2, 200.0, False),
        ("sh600002", "概念A涨2", +0.2, 200.0, False),
        ("sh600003", "概念A涨3", +0.2, 200.0, False),
        ("sh600004", "概念A跌1", -0.1, 200.0, False),
        ("sh600005", "概念A跌2", -0.1, 200.0, False),
        ("sh600006", "*ST垃圾",  +0.2, 500.0, False),  # 应被 ST 剔除
        ("sh600007", "停牌测试", +0.2, 200.0, True),   # 当日零成交，应被剔除
        ("sz000001", "概念B涨1", +0.3, 400.0, False),
        ("sz000002", "概念B涨2", +0.3, 400.0, False),
        ("sz000003", "概念B涨3", +0.3, 400.0, False),
        ("sz000004", "概念B涨4", +0.3, 400.0, False),
        ("sz000005", "概念B涨5", +0.3, 400.0, False),
        ("sz300099", "全市场杂毛", +0.05, 1000.0, False),
    ]

    k_rows = []
    for sym, nm, drift, amt, zero_last in stocks:
        con.execute("INSERT INTO raw_symbol_name VALUES (?, ?, 'stock')", [sym, nm])
        px = 20.0
        for d in dates:
            px = max(2.0, px + drift)
            is_zero = zero_last and (d == last_d)
            day_amt = 0.0 if is_zero else amt
            day_vol = 0 if is_zero else 100000
            k_rows.append((sym, px, px * 1.01, px * 0.99, px, day_amt, day_vol, d))

    k_df = pd.DataFrame(k_rows, columns=["symbol", "open", "high", "low", "close", "amount", "volume", "date"])
    con.register("_tmp_k", k_df)
    con.execute("INSERT INTO raw_kline_daily SELECT * FROM _tmp_k")

    # 在最后一天为 sh600001（命中白名单 ma_volume）与 sh600002（未命中白名单 turtle）写入信号
    con.execute(
        """
        INSERT INTO strategy_signals_daily
            (trade_date, strategy, symbol, name, close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250, signal_note)
        VALUES
            (?, 'ma_volume', 'sh600001', '概念A涨1', 30.0, 3.0, 4.0, 200.0, 1e9, 92, 93, 94, '放量突破'),
            (?, 'turtle',    'sh600002', '概念A涨2', 30.0, 2.0, 3.0, 200.0, 1e9, 90, 91, 92, '非白名单')
        """,
        [last_d, last_d],
    )
    return con, dates


def _write_concept_feed(feed_dir: Path, trade_dates: list[date]) -> None:
    feed_dir.mkdir(parents=True, exist_ok=True)
    last_d = trade_dates[-1]
    mem = duckdb.connect(":memory:")
    try:
        mem.execute(
            """
            CREATE TABLE c (
                trade_date DATE, theme VARCHAR, stage VARCHAR, stage_cn VARCHAR,
                action_bucket VARCHAR, wave_num INTEGER, streak_in_wave INTEGER,
                sub_tag VARCHAR, confidence DOUBLE,
                space_anchor_code VARCHAR, space_anchor_name VARCHAR,
                capacity_anchor_code VARCHAR, capacity_anchor_name VARCHAR
            );
            INSERT INTO c VALUES
                (?, '商业航天',   'BREAKOUT',      '破局启动', 'OFFENSE', 1, 1, '', 0.90, '600001', '概念A涨1', '', ''),
                (?, '可控核聚变', 'CONSOLIDATION', '缩量蓄势', 'PROBE',   1, 2, '', 0.80, '000001', '概念B涨1', '', ''),
                (?, '次优进攻',   'FERMENT',       '发酵主升', 'OFFENSE', 1, 1, '', 0.85, '600001', '概念A涨1', '', ''),
                (?, '小众题材',   'EBB',           '退潮杀跌', 'VETO',    1, 1, '', 0.70, '600001', '概念A涨1', '', '');
            """,
            [last_d, last_d, last_d, last_d],
        )
        mem.execute(f"COPY c TO '{(feed_dir / 'dragon_theme_cycle.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")

        # 商业航天：4 只在 members（含 ST 与停牌各 1 只），另 2 只在 home_themes -> 有效并集恰好 5 只！
        # 可控核聚变：最近 5 天都有 PIT 成分股（用于测试 lookback_days=5 时 used_static_backfill=False）
        # 次优进攻：与商业航天同为 OFFENSE，但仅 5 只中含 2 只 A 涨 + 2 只 A 跌 + 1 只 B 涨，成交额占比更高
        m_rows = [
            (last_d, "商业航天", "600001", "概念A涨1", "SPACE_DRAGON", "BREAKOUT", "OFFENSE", 0.90, "BUYABLE", False, ""),
            (last_d, "商业航天", "600002", "概念A涨2", "PIONEER",      "BREAKOUT", "OFFENSE", 0.85, "BUYABLE", False, ""),
            (last_d, "商业航天", "600003", "概念A涨3", "TREND_CORE",   "BREAKOUT", "OFFENSE", 0.80, "BUYABLE", False, ""),
            (last_d, "商业航天", "600006", "*ST垃圾",  "FOLLOWER",     "BREAKOUT", "OFFENSE", 0.50, "BUYABLE", False, ""),
            (last_d, "商业航天", "600007", "停牌测试", "FOLLOWER",     "BREAKOUT", "OFFENSE", 0.50, "BUYABLE", False, ""),
            # 次优进攻（OFFENSE，成交额 = 200*4 + 400 = 1200 > 商业航天 1000，应排在商业航天前！）
            (last_d, "次优进攻", "600001", "概念A涨1", "PIONEER",      "FERMENT",  "OFFENSE", 0.80, "BUYABLE", False, ""),
            (last_d, "次优进攻", "600002", "概念A涨2", "FOLLOWER",     "FERMENT",  "OFFENSE", 0.70, "BUYABLE", False, ""),
            (last_d, "次优进攻", "600004", "概念A跌1", "FOLLOWER",     "FERMENT",  "OFFENSE", 0.60, "BUYABLE", False, ""),
            (last_d, "次优进攻", "600005", "概念A跌2", "FOLLOWER",     "FERMENT",  "OFFENSE", 0.55, "BUYABLE", False, ""),
            (last_d, "次优进攻", "000001", "概念B涨1", "CAPACITY_CORE","FERMENT",  "OFFENSE", 0.82, "BUYABLE", False, ""),
            # 小众题材（仅 2 只，应被 min_members=5 过滤）
            (last_d, "小众题材", "600001", "概念A涨1", "FOLLOWER", "EBB", "VETO", 0.40, "BUYABLE", True, "THEME_EBB_VETO"),
            (last_d, "小众题材", "600002", "概念A涨2", "FOLLOWER", "EBB", "VETO", 0.35, "BUYABLE", True, "THEME_EBB_VETO"),
        ]
        # 可控核聚变：连续 5 天 PIT 覆盖
        for d in trade_dates[-5:]:
            for code in ("000001", "000002", "000003", "000004", "000005"):
                m_rows.append((d, "可控核聚变", code, "概念B", "CAPACITY_CORE", "CONSOLIDATION", "PROBE", 0.80, "BUYABLE", False, ""))

        m_df = pd.DataFrame(
            m_rows,
            columns=[
                "trade_date", "theme", "symbol", "name", "role", "theme_stage",
                "action_bucket", "action_score", "buyability", "is_vetoed", "veto_code",
            ],
        )
        mem.register("_m", m_df)
        mem.execute(f"COPY _m TO '{(feed_dir / 'dragon_theme_members.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")

        # home_themes 补足商业航天的 600004、600005（测试 members ∪ home_themes 并集口径）
        mem.execute(
            """
            CREATE TABLE h (
                trade_date DATE, symbol VARCHAR, home_theme VARCHAR, home_share DOUBLE,
                all_themes VARCHAR, latest_reason_date DATE, latest_reason_type VARCHAR
            );
            INSERT INTO h VALUES
                (?, '600004', '商业航天', 1.0, '商业航天(100%)', ?, '商业航天'),
                (?, '600005', '商业航天', 1.0, '商业航天(100%)', ?, '商业航天');
            """,
            [last_d, last_d, last_d, last_d],
        )
        mem.execute(f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        mem.close()


def test_concept_breadth_snapshot_metrics_and_deterministic_ordering(tmp_path: Path):
    con, dates = _make_minimal_market_db()
    feed_dir = tmp_path / "dragon_feed"
    _write_concept_feed(feed_dir, dates)
    last_d = dates[-1].isoformat()

    try:
        assert has_dragon_feed_data(con, feed_dir=feed_dir) is True
        snap = load_concept_breadth_snapshot(con, last_d, feed_dir=feed_dir, min_members=5)
        assert list(snap.columns) == SNAPSHOT_COLUMNS
        # 小众题材（2 只）被过滤；剩余 3 个按 动作桶优先级 -> 成交额占比% DESC 排序：
        # 1. 次优进攻 (OFFENSE, 成交额占比 1200/4500)
        # 2. 商业航天 (OFFENSE, 成交额占比 1000/4500)
        # 3. 可控核聚变 (PROBE,   成交额占比 2000/4500)
        assert list(snap["概念题材"]) == ["次优进攻", "商业航天", "可控核聚变"]

        by_th = {r["概念题材"]: r for _, r in snap.iterrows()}
        aero = by_th["商业航天"]
        # 5 只有效股（剔除了 ST 和 停牌零成交）：3 涨 2 跌 -> MA20% = 60.0, MA50% = 60.0
        assert int(aero["成分股数"]) == 5
        assert aero["MA20占比%"] == pytest.approx(60.0)
        assert aero["MA50占比%"] == pytest.approx(60.0)
        # 全市场总成交额 = 1000(A有效) + 500(ST) + 2000(B) + 1000(杂毛) = 4500.0 -> 1000/4500*100 = 22.22%
        assert aero["成交额占比%"] == pytest.approx(22.22)
        # 仅 sh600001 命中 enabled_strategies（ma_volume），sh600002 的 turtle 不计入
        assert int(aero["趋势信号数"]) == 1

        nuc = by_th["可控核聚变"]
        assert int(nuc["成分股数"]) == 5
        assert nuc["MA20占比%"] == pytest.approx(100.0)
        assert nuc["MA50占比%"] == pytest.approx(100.0)
        assert nuc["成交额占比%"] == pytest.approx(44.44)
    finally:
        con.close()


def test_concept_breadth_series_static_backfill_flag(tmp_path: Path):
    con, dates = _make_minimal_market_db()
    feed_dir = tmp_path / "dragon_feed"
    _write_concept_feed(feed_dir, dates)
    last_d = dates[-1].isoformat()

    try:
        # 商业航天仅有最后 1 天 Feed，请求近 60 日 -> 必须触发静态回溯 used_static_backfill=True
        ser_back, used_backfill = load_concept_breadth_series(
            con, "商业航天", last_d, lookback_days=60, feed_dir=feed_dir
        )
        assert used_backfill is True
        assert list(ser_back.columns) == SERIES_COLUMNS
        assert len(ser_back) == 60
        assert ser_back["日期"].is_monotonic_increasing
        assert ser_back.iloc[-1]["MA20占比%"] == pytest.approx(60.0)
        assert ser_back.iloc[-1]["成交额占比%"] == pytest.approx(22.22)
        assert int(ser_back.iloc[-1]["趋势信号数"]) == 1
        assert pd.notna(ser_back.iloc[-1]["成交额占比MA5%"])

        # 可控核聚变连续 5 天均有 PIT 成分股，请求 lookback_days=5 -> used_static_backfill=False
        ser_pit, used_pit_backfill = load_concept_breadth_series(
            con, "可控核聚变", last_d, lookback_days=5, feed_dir=feed_dir
        )
        assert used_pit_backfill is False
        assert len(ser_pit) == 5
        assert (ser_pit["MA20占比%"] == 100.0).all()
    finally:
        con.close()


def test_concept_breadth_without_feed_returns_empty_safely(tmp_path: Path):
    con, dates = _make_minimal_market_db()
    missing_dir = tmp_path / "no_feed_here"
    last_d = dates[-1].isoformat()
    try:
        assert has_dragon_feed_data(con, feed_dir=missing_dir) is False
        snap = load_concept_breadth_snapshot(con, last_d, feed_dir=missing_dir)
        assert snap.empty
        assert list(snap.columns) == SNAPSHOT_COLUMNS

        ser, used_backfill = load_concept_breadth_series(
            con, "商业航天", last_d, lookback_days=60, feed_dir=missing_dir
        )
        assert ser.empty
        assert list(ser.columns) == SERIES_COLUMNS
        assert used_backfill is False
    finally:
        con.close()


def test_concept_breadth_excludes_index_etf_from_market_amount_denominator(tmp_path: Path):
    """raw_kline_daily 混入高成交额宽基指数（不在 stock_pool 中）时，概念成交额占比% 不受干扰。"""
    con, dates = _make_minimal_market_db()
    feed_dir = tmp_path / "dragon_feed"
    _write_concept_feed(feed_dir, dates)
    last_d = dates[-1]
    try:
        # 仅把 A 股股票写入 stock_pool（不含宽基指数 sh000001）
        con.execute("INSERT INTO stock_pool SELECT symbol, name FROM raw_symbol_name")
        # 往 raw_kline_daily 注入巨额宽基指数 sh000001（单日成交额 100000，远超全市场股票 4500）
        for d in dates:
            con.execute(
                "INSERT INTO raw_kline_daily VALUES ('sh000001', 3000, 3050, 2980, 3020, 100000.0, 50000000, ?)",
                [d],
            )

        snap = load_concept_breadth_snapshot(con, last_d.isoformat(), feed_dir=feed_dir, min_members=5)
        row_a = snap[snap["概念题材"] == "商业航天"].iloc[0]
        # 商业航天有效成交额 = 1000.0，A股股票池总成交额 = 4500.0 -> 22.22%（若混入指数则仅 0.96%）
        assert row_a["成交额占比%"] == pytest.approx(22.22)

        ser, _ = load_concept_breadth_series(
            con, "商业航天", last_d.isoformat(), lookback_days=10, feed_dir=feed_dir
        )
        assert ser.iloc[-1]["成交额占比%"] == pytest.approx(22.22)
    finally:
        con.close()


def test_load_concept_members_detail(tmp_path: Path):
    """验证 load_concept_members_detail 返回概念全部有效成分股的来源、角色、成交额占比及空 Feed 降级。"""
    from core.concept_breadth import MEMBER_DETAIL_COLUMNS, load_concept_members_detail

    con, dates = _make_minimal_market_db()
    feed_dir = tmp_path / "dragon_feed"
    _write_concept_feed(feed_dir, dates)
    last_d = dates[-1].isoformat()
    try:
        df = load_concept_members_detail(con, "商业航天", last_d, feed_dir=feed_dir)
        assert list(df.columns) == MEMBER_DETAIL_COLUMNS
        assert len(df) == 5
        # 5 只有效成分股成交额各 200 -> 概念内占比各 20.0%
        assert df["概念内占比%"].sum() == pytest.approx(100.0)
        assert "当日梯队" in set(df["来源"])
        assert "历史归属" in set(df["来源"])

        empty_df = load_concept_members_detail(con, "商业航天", last_d, feed_dir=tmp_path / "missing")
        assert empty_df.empty
        assert list(empty_df.columns) == MEMBER_DETAIL_COLUMNS
    finally:
        con.close()


