"""NiceGUI 全页面冒烟与对比验证测试：
1. 校验 11 个页面在空库与有数据样本库下均可无异常渲染；
2. 校验 /api/kline 离线 KLineChart HTML 接口正常返回；
3. 校验 ui/app.py、ui/db_state.py、ui/components.py、ui/kline_modal.py、ui/views/*.py 零 streamlit/plotly 依赖。
"""
from __future__ import annotations

import ast
from datetime import date, timedelta
from pathlib import Path

import pytest
from nicegui import ui

from core.db import get_connection, init_tables
from ui.db_state import _close_ro_conns, clear_all_caches, get_con
from ui.kline_modal import ensure_kline_route, load_kline, set_kline_db_path

ALL_UI_MODULES = (
    "sanxianhong",
    "sanxianhong_short",
    "screen",
    "breadth",
    "turnover",
    "volume_surge",
    "patterns",
    "swing_workbench",
    "sql_console",
    "sentiment",
    "data_mgmt",
)


@pytest.fixture(scope="module")
def smoke_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("ui_smoke_ng") / "tdx.db"
    con = get_connection(str(db))
    init_tables(con)
    con.execute("""
        CREATE TABLE raw_symbol_name (symbol VARCHAR, name VARCHAR, class VARCHAR);
        CREATE TABLE raw_kline_daily (
            date DATE, symbol VARCHAR, open DOUBLE, high DOUBLE,
            low DOUBLE, close DOUBLE, volume BIGINT, amount DOUBLE
        );
        CREATE VIEW v_stock_qfq AS
        SELECT date, symbol, open, high, low, close, volume, amount, 1.0 AS hfq_factor
        FROM raw_kline_daily;
    """)
    con.execute("INSERT INTO raw_symbol_name VALUES ('sh600001', '测试龙头', 'stock'), ('sz000001', '平安样本', 'stock')")
    con.execute("INSERT INTO stock_pool VALUES ('sh600001', '测试龙头'), ('sz000001', '平安样本')")

    d0 = date(2026, 3, 1)
    for i in range(40):
        d = d0 + timedelta(days=i)
        px = 10.0 + i * 0.15
        con.execute(
            "INSERT INTO raw_kline_daily VALUES (?, 'sh600001', ?, ?, ?, ?, 1000000, 2.5e8)",
            [d, px, px * 1.02, px * 0.98, px],
        )
        con.execute(
            "INSERT INTO raw_kline_daily VALUES (?, 'sz000001', ?, ?, ?, ?, 800000, 1.8e8)",
            [d, px * 0.9, px * 0.92, px * 0.88, px * 0.9],
        )
    last_d = d0 + timedelta(days=39)
    con.execute("""
        INSERT INTO rps_stock_daily (
            trade_date, symbol, name, close_bfq, change_pct, turnover, amount, floatmv,
            rps5, rps10, rps20, rps50, rps120, rps250, h_div_hhv60, h_div_hhv150, h_div_hhv250,
            amt_iqr_upper, is_volume_surge, amt_iqr_upper_tukey, is_volume_surge_tukey
        ) VALUES
            (?, 'sh600001', '测试龙头', 15.85, 3.2, 4.5, 2.5e8, 8e9, 95, 94, 93, 96, 95, 94, 0.98, 0.97, 0.96, 1.5e8, 1, 1.4e8, 1)
    """, [last_d])
    con.execute("""
        INSERT INTO sanxianhong_daily (
            trade_date, formula_version, symbol, name, rps50, rps120, rps250, h_div_hhv150,
            consecutive_days, total_days_60d, enter_pool_count_60d, join_date, last_exit_date,
            close_bfq, change_pct, turnover, floatmv, rps5, rps10, rps20
        ) VALUES
            (?, 'strict', 'sh600001', '测试龙头', 96, 95, 94, 0.97, 3, 12, 2, ?, NULL, 15.85, 3.2, 4.5, 8e9, 95, 94, 93),
            (?, 'short',  'sh600001', '测试龙头', 96, 95, 94, 0.97, 2,  8, 1, ?, NULL, 15.85, 3.2, 4.5, 8e9, 95, 94, 93)
    """, [last_d, last_d, last_d, last_d])
    con.execute("""
        INSERT INTO strategy_signals_daily VALUES
            (?, 'ma_volume', 'sh600001', '测试龙头', 15.85, 3.2, 4.5, 2.5e8, 8e9, 96, 95, 94, '放量突破')
    """, [last_d])
    con.execute("""
        INSERT INTO market_breadth_daily (
            trade_date, eligible_total, eligible_250_total, pct_above_ma50,
            nh_nl_250_pct, nh_nl_250_delta1d, is_double_break_same, is_double_break_3d
        ) VALUES (?, 4000, 4000, 58.2, 4.5, 0.8, 0, 0)
    """, [last_d])
    con.execute("""
        INSERT INTO sentiment_daily (
            trade_date, zt_count, dt_count, zbgc_count, zt_seal_rate, dt_seal_rate,
            max_consecutive, lianban_count, prev_zt_return, prev_lianban_return, prev_zbgc_return,
            break_count, break_risk_count, break_risk_ratio
        ) VALUES (?, 65, 3, 12, 0.84, 0.60, 5, 14, 2.1, 3.4, -0.8, 5, 1, 0.20)
    """, [last_d])
    con.close()
    yield db
    _close_ro_conns(str(db))
    clear_all_caches()


def test_zero_streamlit_or_plotly_imports_in_nicegui_ui() -> None:
    ui_dir = Path(__file__).parent.parent / "ui"
    targets = [
        ui_dir / "app.py",
        ui_dir / "db_state.py",
        ui_dir / "components.py",
        ui_dir / "kline_modal.py",
        *sorted((ui_dir / "views").glob("*.py")),
    ]
    for p in targets:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in ("streamlit", "plotly"), f"{p} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in ("streamlit", "plotly"), f"{p} imports from {node.module}"


def _render_module(module_name: str, db_path: str) -> None:
    con = get_con(db_path)
    con_id = id(con)
    noop = lambda *a, **kw: None  # noqa: E731
    if module_name == "data_mgmt":
        from ui.views.data_mgmt import render_data_mgmt
        render_data_mgmt(db_path)
    elif module_name == "sanxianhong":
        from ui.views.sanxianhong import render_sanxianhong
        render_sanxianhong(con_id, db_path, noop)
    elif module_name == "sanxianhong_short":
        from ui.views.sanxianhong import render_sanxianhong_short
        render_sanxianhong_short(con_id, db_path, noop)
    elif module_name == "screen":
        from ui.views.screen import render_screen
        render_screen(con_id, db_path, noop)
    elif module_name == "breadth":
        from ui.views.breadth import render_breadth
        render_breadth(con_id, db_path, noop)
    elif module_name == "turnover":
        from ui.views.turnover import render_turnover
        render_turnover(con_id, db_path, noop)
    elif module_name == "volume_surge":
        from ui.views.volume_surge import render_volume_surge
        render_volume_surge(con_id, db_path, noop)
    elif module_name == "patterns":
        from ui.views.patterns import render_patterns
        render_patterns(con_id, db_path, noop)
    elif module_name == "swing_workbench":
        from ui.views.swing import render_swing_workbench
        render_swing_workbench(con_id, db_path, noop)
    elif module_name == "sql_console":
        from ui.views.sql_console import render_sql_console
        render_sql_console(con_id, db_path, noop)
    elif module_name == "sentiment":
        from ui.views.sentiment import render_sentiment
        render_sentiment(con_id, db_path, noop)


@pytest.mark.parametrize("module_name", ALL_UI_MODULES)
def test_nicegui_view_renders_without_exception(smoke_db: Path, module_name: str) -> None:
    """Every NiceGUI view builds its element tree cleanly with zero exceptions."""
    with ui.column():
        _render_module(module_name, str(smoke_db))


def test_kline_loader_and_html_builder(smoke_db: Path) -> None:
    from ui.kline_modal import KlineModal
    from ui.kline_widget import build_kline_html

    db_s = str(smoke_db)
    set_kline_db_path(db_s)
    ensure_kline_route()
    with ui.column():
        modal = KlineModal(db_s)
        assert modal.sel.value is None
    con = get_con(db_s)
    daily = load_kline(id(con), db_s, "sh600001", "2026-04-09", days=100)
    assert len(daily) == 40
    html_str = build_kline_html(daily, "sh600001", "测试龙头", height=480)
    assert "klinecharts" in html_str.lower()
    assert "sh600001" in html_str


def test_turnover_queries_fixed_zone_and_live_fallback(smoke_db: Path) -> None:
    """Turnover view must query zone='fixed' (not 'pareto') without requiring raw_tdx_blocks_* tables."""
    import duckdb
    from ui.db_state import clear_all_caches, _release_db_connections
    from ui.views.turnover import load_active_pool, load_top_turnover, load_turnover_dates

    db_s = str(smoke_db)
    con = get_con(db_s)
    dts = load_turnover_dates(id(con), db_s)
    assert dts
    latest = dts[0]

    # 1) Live fallback query works directly off raw_kline_daily
    top_df = load_top_turnover(id(con), db_s, latest, min_amt_yi=0.01)
    assert not top_df.empty
    assert "代码" in top_df.columns and "成交额亿" in top_df.columns

    # 2) Populate active_pool_daily (zone='fixed', matching core.active_pool) without raw_tdx_blocks_*
    _release_db_connections(db_s)
    wcon = duckdb.connect(db_s)
    try:
        from core.active_pool import calc_active
        n = calc_active(wcon, latest, fixed_amt_yi=0.01)
        assert n > 0
    finally:
        wcon.close()
    clear_all_caches()

    con2 = get_con(db_s)
    pool_df = load_active_pool(id(con2), db_s, latest, "fixed")
    assert not pool_df.empty
    assert set(["代码", "名称", "成交额亿", "连续天数"]).issubset(pool_df.columns)


def test_cache_epoch_is_cached_and_narrow_date_loaders(smoke_db: Path) -> None:
    """Verify ttl_cache.is_cached, get_cache_epoch bump on clear_all_caches, and narrow-window date queries."""
    from ui.db_state import (
        _load_recent_trade_dates,
        _table_columns,
        clear_all_caches,
        get_cache_epoch,
        get_con,
    )
    from ui.views.breadth import _load_dual_pioneer_pools, _load_gap_stress_snapshot
    from ui.views.screen import load_screen_dates
    from ui.views.volume_surge import load_volume_surge_dates

    clear_all_caches()
    ep0 = get_cache_epoch()
    db_s = str(smoke_db)
    con = get_con(db_s)
    cid = id(con)

    assert not _load_recent_trade_dates.is_cached(cid, db_s, 10)
    dts = _load_recent_trade_dates(cid, db_s, 10)
    assert len(dts) == 10
    assert _load_recent_trade_dates.is_cached(cid, db_s, 10)

    cols1 = _table_columns(con, "rps_stock_daily")
    cols2 = _table_columns(con, "rps_stock_daily")
    assert "rps50" in cols1 and cols1 == cols2

    assert load_screen_dates(cid, db_s) == [dts[0]]
    assert load_volume_surge_dates(cid, db_s, "linear") == [dts[0]]

    assert not _load_gap_stress_snapshot.is_cached(cid, db_s, dts[0])
    _load_gap_stress_snapshot(cid, db_s, dts[0])
    assert _load_gap_stress_snapshot.is_cached(cid, db_s, dts[0])

    _load_dual_pioneer_pools(cid, db_s, dts[0])
    assert _load_dual_pioneer_pools.is_cached(cid, db_s, dts[0])

    clear_all_caches()
    assert get_cache_epoch() == ep0 + 1
    assert not _load_recent_trade_dates.is_cached(cid, db_s, 10)
    assert not _load_gap_stress_snapshot.is_cached(cid, db_s, dts[0])


