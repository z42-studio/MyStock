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


def test_legacy_release_without_mood_syncs_and_registers_empty_mood_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """老版本 Release 缺少 dragon_market_mood.parquet 时，同步不报错且 dragon_market_mood 空视图可查。"""
    import hashlib
    import json
    import core.dragon_feed as df_mod

    src_dir = tmp_path / "remote_src"
    _write_mock_feed(src_dir)

    raw_blobs: dict[str, bytes] = {}
    files_meta: dict[str, dict] = {}
    for fname in df_mod.REQUIRED_FEED_FILES:
        b = (src_dir / fname).read_bytes()
        raw_blobs[fname] = b
        files_meta[fname] = {"rows": 3, "sha256": hashlib.sha256(b).hexdigest()}

    manifest = {
        "schema_version": 1,
        "as_of_date": "2026-12-05",
        "files": files_meta,
    }
    raw_blobs[df_mod.FEED_MANIFEST_FILE] = json.dumps(manifest).encode("utf-8")

    fake_release = {
        "assets": [
            {
                "name": name,
                "url": f"https://fake.local/api/{name}",
                "browser_download_url": f"https://fake.local/dl/{name}",
            }
            for name in raw_blobs
        ]
    }
    monkeypatch.setattr(df_mod, "_http_get_json", lambda url, **kw: fake_release)
    monkeypatch.setattr(
        df_mod,
        "_http_get_bytes",
        lambda url, **kw: raw_blobs[url.rsplit("/", 1)[-1]],
    )

    dst_db = tmp_path / "client" / "tdx.db"
    res1 = sync_dragon_feed(dst_db, repo="z42-studio/dragon-engine", tag="mystock-feed-latest")
    assert res1["status"] == "downloaded"
    assert res1["as_of_date"] == "2026-12-05"
    dst_feed = tmp_path / "client" / "dragon_feed"
    assert not (dst_feed / df_mod.FEED_MOOD_FILE).exists()

    # 第二次同步应幂等命中 up_to_date，不会因缺少可选 mood 文件反复重下
    res2 = sync_dragon_feed(dst_db, repo="z42-studio/dragon-engine", tag="mystock-feed-latest")
    assert res2["status"] == "up_to_date"

    # 注册视图：dragon_market_mood 应退化为 0 行但 12 列合法空视图
    con = _make_base_db(":memory:")
    status = register_dragon_views(con, feed_dir=dst_feed)
    assert status["dragon_theme_cycle"] is True
    assert status["dragon_market_mood"] is False
    mood_df = con.execute("SELECT * FROM dragon_market_mood").df()
    assert mood_df.empty
    assert list(mood_df.columns) == [
        "trade_date", "stage", "stage_cn", "stage_score",
        "zt_count", "dt_count", "zb_count", "zb_rate",
        "promotion_rate", "yesterday_zt_ret", "max_boards", "market_amount_yi",
    ]
    con.close()


def test_enrich_df_with_dragon_tags_dedup_fallback_and_offline(tmp_path: Path):
    """验证 enrich_df_with_dragon_tags 正常挂标、确定性去重、home_theme 兜底及无 Feed 优雅降级。"""
    from core.dragon_feed import enrich_df_with_dragon_tags

    feed_dir = tmp_path / "dragon_feed"
    _write_mock_feed(feed_dir)
    # 增补一条 home_theme 兜底股（不在 dragon_theme_members 中）以及一条带 veto_code 的股
    mem = duckdb.connect(":memory:")
    try:
        mem.execute(
            f"CREATE TABLE m AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_theme_members.parquet').resolve()}')"
        )
        mem.execute(
            """
            INSERT INTO m VALUES
                ('2026-12-05', '可控核聚变', '600888', '排雷测试', 'TREND_CORE', 'CONSOLIDATION', 'VETO', 0.70, 'BUYABLE', TRUE, 'QUANT_HEARTBEAT')
            """
        )
        mem.execute(
            f"COPY m TO '{(feed_dir / 'dragon_theme_members.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        mem.execute(
            f"CREATE TABLE h AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}')"
        )
        mem.execute(
            """
            INSERT INTO h VALUES
                ('2026-12-05', '002999', '商业航天', 0.90, '商业航天(90%)', '2026-12-03', '商业航天')
            """
        )
        mem.execute(
            f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
    finally:
        mem.close()

    con = _make_base_db(":memory:")
    try:
        in_df = pd.DataFrame(
            [
                {"代码": "sh603169", "名称": "兰石重装"},  # 双题材去重 -> 选 0.88 可控核聚变 / SPACE_DRAGON
                {"代码": "SZ000001", "名称": "平安测试"},  # CAPACITY_CORE
                {"代码": "300308", "名称": "航天先锋"},    # PIONEER / OFFENSE
                {"代码": "sh600888", "名称": "排雷测试"},  # TREND_CORE / veto_code
                {"代码": "sz002999", "名称": "兜底股"},    # 仅在 home_themes -> 兜底商业航天 + 周期阶段
                {"代码": "sh600000", "名称": "无题材"},    # 无匹配 -> 空串
            ]
        )
        out = enrich_df_with_dragon_tags(
            con, in_df, "2026-12-05", feed_dir=feed_dir, code_col="代码"
        )
        assert len(out) == 6
        by_code = {r["代码"]: r for _, r in out.iterrows()}

        assert by_code["sh603169"]["主线题材"] == "可控核聚变"
        assert by_code["sh603169"]["题材阶段"] == "缩量蓄势 · PROBE"
        assert by_code["sh603169"]["题材角色"] == "空间龙"
        assert by_code["sh603169"]["_action_bucket"] == "PROBE"
        assert bool(by_code["sh603169"]["_is_vetoed"]) is False

        assert by_code["SZ000001"]["题材角色"] == "容量中军"
        assert by_code["300308"]["主线题材"] == "商业航天"
        assert by_code["300308"]["题材阶段"] == "破局启动 · OFFENSE"
        assert by_code["300308"]["题材角色"] == "日内先锋"
        assert by_code["300308"]["_action_bucket"] == "OFFENSE"

        assert by_code["sh600888"]["题材角色"] == "趋势核心"
        assert by_code["sh600888"]["排雷标记"] == "QUANT_HEARTBEAT"
        assert bool(by_code["sh600888"]["_is_vetoed"]) is True

        assert by_code["sz002999"]["主线题材"] == "商业航天"
        assert by_code["sz002999"]["题材阶段"] == "破局启动 · OFFENSE"
        assert by_code["sz002999"]["题材角色"] == ""

        assert by_code["sh600000"]["主线题材"] == ""
        assert by_code["sh600000"]["题材阶段"] == ""
        assert by_code["sh600000"]["排雷标记"] == ""

        # 无 Feed 目录时优雅降级为空串且不抛异常
        out_off = enrich_df_with_dragon_tags(
            con, in_df, "2026-12-05", feed_dir=tmp_path / "missing_feed", code_col="代码"
        )
        assert len(out_off) == 6
        assert (out_off["主线题材"] == "").all()
        assert (out_off["题材阶段"] == "").all()
        assert (out_off["_is_vetoed"] == False).all()
    finally:
        con.close()


def test_unscored_background_members_ignored_in_stock_tagging(tmp_path: Path):
    """未进入梯队打分的广义扩边成员（role='' 且 action_score IS NULL）不应误挂主线或覆盖真实 home_theme。"""
    from core.dragon_feed import enrich_df_with_dragon_tags

    feed_dir = tmp_path / "dragon_feed"
    _write_mock_feed(feed_dir)
    mem = duckdb.connect(":memory:")
    try:
        mem.execute(
            f"CREATE TABLE m AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_theme_members.parquet').resolve()}')"
        )
        # 601899 (有真实 home_theme=可控核聚变) 与 001311 (无 home_theme) 均仅作为未打分扩边股出现在商业航天中
        mem.execute(
            """
            INSERT INTO m VALUES
                ('2026-12-05', '商业航天', '601899', '矿业龙头', '', 'BREAKOUT', 'OFFENSE', NULL, '', FALSE, ''),
                ('2026-12-05', '商业航天', '001311', '汽配样本', '', 'BREAKOUT', 'OFFENSE', NULL, '', FALSE, '')
            """
        )
        mem.execute(
            f"COPY m TO '{(feed_dir / 'dragon_theme_members.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        mem.execute(
            f"CREATE TABLE h AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}')"
        )
        mem.execute(
            """
            INSERT INTO h VALUES
                ('2026-12-05', '601899', '可控核聚变', 0.85, '可控核聚变(85%)', '2026-12-04', '可控核聚变')
            """
        )
        mem.execute(
            f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
    finally:
        mem.close()

    con = _make_base_db(":memory:")
    try:
        in_df = pd.DataFrame(
            [
                {"代码": "sh601899", "名称": "矿业龙头"},
                {"代码": "sz001311", "名称": "汽配样本"},
                {"代码": "300308", "名称": "航天先锋"},  # 真正入围梯队的 PIONEER
            ]
        )
        out = enrich_df_with_dragon_tags(
            con, in_df, "2026-12-05", feed_dir=feed_dir, code_col="代码"
        )
        by_code = {r["代码"]: r for _, r in out.iterrows()}

        # 601899 保留真实 home_theme（可控核聚变），不被未打分扩边股覆盖成商业航天
        assert by_code["sh601899"]["主线题材"] == "可控核聚变"
        assert by_code["sh601899"]["题材角色"] == ""
        # 001311 无 home_theme 且未入围梯队 -> 保持空串，不被强挂商业航天
        assert by_code["sz001311"]["主线题材"] == ""
        assert by_code["sz001311"]["题材阶段"] == ""
        assert by_code["sz001311"]["_action_bucket"] == ""
        # 300308 入围梯队打分 -> 正常挂商业航天 + 日内先锋
        assert by_code["300308"]["主线题材"] == "商业航天"
        assert by_code["300308"]["题材角色"] == "日内先锋"

        # v_strategy_signals_enriched 同样过滤未打分扩边股
        register_dragon_views(con, feed_dir=feed_dir)
        con.execute(
            """
            INSERT INTO strategy_signals_daily
                (trade_date, strategy, symbol, name, close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250, signal_note)
            VALUES
                ('2026-12-05', 'ma_volume', 'sh601899', '矿业龙头', 18.0, 2.0, 1.5, 5e8, 2e11, 90, 91, 92, 'test'),
                ('2026-12-05', 'ma_volume', 'sz001311', '汽配样本', 25.0, 1.5, 2.0, 2e8, 5e9, 88, 89, 90, 'test')
            """
        )
        enr = con.execute(
            "SELECT symbol, primary_theme, action_bucket FROM v_strategy_signals_enriched ORDER BY symbol"
        ).df()
        by_s = {r["symbol"]: r for _, r in enr.iterrows()}
        assert by_s["sh601899"]["primary_theme"] == "可控核聚变"
        assert pd.isna(by_s["sz001311"]["primary_theme"])
        assert by_s["sz001311"]["action_bucket"] == "UNMAPPED"
    finally:
        con.close()


def test_lone_wolf_demoted_and_home_theme_preferred(tmp_path: Path):
    """同一股票多题材命中时：LONE_WOLF 降权、命中 home_theme 优先，且 LONE_WOLF 映射为「孤狼」。"""
    from core.dragon_feed import enrich_df_with_dragon_tags

    feed_dir = tmp_path / "dragon_feed"
    _write_mock_feed(feed_dir)
    mem = duckdb.connect(":memory:")
    try:
        mem.execute(
            f"CREATE TABLE m AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_theme_members.parquet').resolve()}')"
        )
        # 001311: 可控核聚变(home_theme, FOLLOWER, 0.28) vs 商业航天(LONE_WOLF, 0.55) -> 必须选可控核聚变
        # 002888: 仅一条 LONE_WOLF 记录 -> 仍可正常挂标且角色显示「孤狼」
        mem.execute(
            """
            INSERT INTO m VALUES
                ('2026-12-05', '可控核聚变', '001311', '多利样本', 'FOLLOWER',  'CONSOLIDATION', 'VETO', 0.28, 'NON_ZT', TRUE,  'THEME_EBB_VETO'),
                ('2026-12-05', '商业航天',   '001311', '多利样本', 'LONE_WOLF', 'BREAKOUT',      'VETO', 0.55, 'NON_ZT', FALSE, 'LONE_WOLF_RISK'),
                ('2026-12-05', '商业航天',   '002888', '孤狼样本', 'LONE_WOLF', 'BREAKOUT',      'VETO', 0.50, 'NON_ZT', FALSE, 'LONE_WOLF_RISK')
            """
        )
        mem.execute(
            f"COPY m TO '{(feed_dir / 'dragon_theme_members.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        mem.execute(
            f"CREATE TABLE h AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}')"
        )
        mem.execute(
            """
            INSERT INTO h VALUES
                ('2026-12-05', '001311', '可控核聚变', 0.68, '可控核聚变(68%)/商业航天(22%)', '2026-12-05', '可控核聚变')
            """
        )
        mem.execute(
            f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
    finally:
        mem.close()

    con = _make_base_db(":memory:")
    try:
        in_df = pd.DataFrame(
            [
                {"代码": "sz001311", "名称": "多利样本"},
                {"代码": "sz002888", "名称": "孤狼样本"},
            ]
        )
        out = enrich_df_with_dragon_tags(
            con, in_df, "2026-12-05", feed_dir=feed_dir, code_col="代码"
        )
        by_code = {r["代码"]: r for _, r in out.iterrows()}
        assert by_code["sz001311"]["主线题材"] == "可控核聚变"
        assert by_code["sz001311"]["题材角色"] == "跟风"
        assert by_code["sz002888"]["主线题材"] == "商业航天"
        assert by_code["sz002888"]["题材角色"] == "孤狼"
    finally:
        con.close()


def test_load_stock_theme_provenance(tmp_path: Path):
    """验证 load_stock_theme_provenance 返回当日梯队/历史归属/同题材龙头/通达信行业溯源文案。"""
    from core.dragon_feed import load_stock_theme_provenance

    feed_dir = tmp_path / "dragon_feed"
    _write_mock_feed(feed_dir)
    con = _make_base_db(":memory:")
    try:
        con.execute("CREATE TABLE raw_tdx_blocks_info (block_code VARCHAR, block_name VARCHAR, block_type VARCHAR, block_level INTEGER)")
        con.execute("CREATE TABLE raw_tdx_blocks_member (block_code VARCHAR, stock_symbol VARCHAR)")
        con.execute("INSERT INTO raw_tdx_blocks_info VALUES ('B1', '专用设备', 'tdx_research', 2)")
        con.execute("INSERT INTO raw_tdx_blocks_member VALUES ('B1', 'sh603169')")

        prov = load_stock_theme_provenance(con, "sh603169", "2026-12-05", feed_dir=feed_dir)
        assert prov["source"] == "ladder"
        assert prov["primary_theme"] == "可控核聚变"
        assert prov["role_cn"] == "空间龙"
        assert prov["tdx_industry"] == "专用设备"
        assert "当日梯队(0.88)" in prov["summary_text"]
        assert "龙头：兰石重装 / 平安测试" in prov["summary_text"]
        assert "归属：可控核聚变(80%)" in prov["summary_text"]
        assert "行业：专用设备" in prov["summary_text"]

        # 无 Feed 匹配时优雅降级
        prov_none = load_stock_theme_provenance(con, "sh600000", "2026-12-05", feed_dir=feed_dir)
        assert prov_none["source"] == "none"
        assert prov_none["summary_text"] == ""
    finally:
        con.close()


def test_low_purity_home_theme_filtered_from_stock_tagging(tmp_path: Path):
    """home_share < 0.35 的散概念兜底股不应强挂主线题材。"""
    from core.dragon_feed import enrich_df_with_dragon_tags

    feed_dir = tmp_path / "dragon_feed"
    _write_mock_feed(feed_dir)
    mem = duckdb.connect(":memory:")
    try:
        mem.execute(
            f"CREATE TABLE h AS SELECT * FROM read_parquet('{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}')"
        )
        mem.execute(
            """
            INSERT INTO h VALUES
                ('2026-12-05', '002777', '商业航天', 0.28, '商业航天(28%)/消费(26%)/汽车(24%)/化工(22%)', '2026-12-04', '杂毛'),
                ('2026-12-05', '002778', '商业航天', 0.40, '商业航天(40%)/汽车(30%)/化工(30%)', '2026-12-04', '商业航天')
            """
        )
        mem.execute(
            f"COPY h TO '{(feed_dir / 'dragon_stock_home_themes.parquet').resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
    finally:
        mem.close()

    con = _make_base_db(":memory:")
    try:
        in_df = pd.DataFrame([{"代码": "sz002777", "名称": "低纯度"}, {"代码": "sz002778", "名称": "达标纯度"}])
        out = enrich_df_with_dragon_tags(con, in_df, "2026-12-05", feed_dir=feed_dir, code_col="代码")
        by_c = {r["代码"]: r for _, r in out.iterrows()}
        assert by_c["sz002777"]["主线题材"] == ""
        assert by_c["sz002778"]["主线题材"] == "商业航天"
    finally:
        con.close()





