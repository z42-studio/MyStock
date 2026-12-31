"""A股情绪周期看板 — Streamlit app.

模块：
    📈 三线红榜单     — sanxianhong_daily 长周期(strict/loose)榜单 / 新上榜 / 退榜
    ⚡ 短周期三线红   — sanxianhong_daily 短周期(RPS5/10/20 > 90，近高比可选)榜单 / 新上榜 / 退榜
    🔍 自选筛选       — 个股 RPS / 近高比自定义筛选
    🌡️ 市场宽度       — block_breadth_daily 按通达信二级行业的 NH-NL / High-Low Index / MA20 宽度
                        + market_trin_daily 全市场 TRIN（阿姆斯指标）
    💰 成交额分布     — 全市场成交额分布 / 资金主力区进退榜
    📊 放量异动       — rps_stock_daily 近20日成交额 IQR 放量个股 / 行业聚集 / 走势
    🎯 形态选股       — strategy_signals_daily（Sequoia-X 6 个 K 线技术形态策略）

Run from repo root:
    streamlit run ui/streamlit_app.py -- --db /path/to/your.duckdb
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import duckdb
import json
import numpy as np
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent))  # 仓库根，供 import core.*

from ui.stock_table import render_stock_table
from ui.theme import (
    apply_plotly_theme,
    inject_theme_css,
    render_date_nav,
    render_page_header,
    render_sidebar_brand,
    render_sidebar_db_card,
    render_sidebar_nav,
    render_strategy_chips,
    set_page_leave_guard,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="MyStock · A股动量与择时工作台",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 通达信二级行业过滤口径（与 load_industry 一致）
_L2_FILTER = "i.block_type = 'tdx_research' AND i.block_level = 2"

# ---------------------------------------------------------------------------
# DB connection — cached per db path
# ---------------------------------------------------------------------------

@st.cache_resource
def _get_db_state() -> dict:
    """进程级 DuckDB 连接互斥锁与只读连接注册表（跨 Streamlit 热重载保持单例）。"""
    import threading
    return {"lock": threading.RLock(), "ro_conns": {}}


def _norm_db_key(db_path: str) -> str:
    return os.path.normcase(os.path.abspath(str(db_path)))


def _close_ro_conns(db_path: str | None = None) -> None:
    """在互斥锁内显式关闭已注册的只读连接并触发 GC，确保 DuckDB 释放配置与文件锁。"""
    import gc

    state = _get_db_state()
    with state["lock"]:
        conns: dict = state["ro_conns"]
        keys = [_norm_db_key(db_path)] if db_path else list(conns.keys())
        for k in keys:
            c = conns.pop(k, None)
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        if not db_path:
            conns.clear()
        gc.collect()


def get_con(db_path: str) -> duckdb.DuckDBPyConnection:
    """获取进程级复用的只读连接（受互斥锁保护，与写操作严格串行，并自动只读挂载 user_vault.db）。"""
    import gc
    import time
    from core.db import open_readonly_connection

    abs_path = os.path.abspath(str(db_path))
    key = os.path.normcase(abs_path)
    state = _get_db_state()
    with state["lock"]:
        con = state["ro_conns"].get(key)
        if con is not None:
            return con
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                con = open_readonly_connection(abs_path)
                state["ro_conns"][key] = con
                return con
            except duckdb.ConnectionException as e:
                last_err = e
                if "different configuration" not in str(e) or attempt == 3:
                    raise
                gc.collect()
                time.sleep(0.1 * (attempt + 1))
        assert last_err is not None
        raise last_err


get_con.clear = _close_ro_conns  # type: ignore[attr-defined]


def _db_path_from_args() -> str | None:
    """Read --db argument from streamlit's extra args (after --)."""
    args = sys.argv
    try:
        idx = args.index("--db")
        return args[idx + 1]
    except (ValueError, IndexError):
        return None


@st.cache_data(ttl=300)
def _load_latest_trade_date(_con_id: int, db_path: str) -> str | None:
    """Return latest trade date in raw_kline_daily (YYYY-MM-DD), or None."""
    try:
        con = get_con(db_path)
        row = con.execute("SELECT CAST(MAX(date) AS VARCHAR) FROM raw_kline_daily").fetchone()
        return str(row[0])[:10] if row and row[0] else None
    except Exception:
        return None


@st.cache_data(ttl=300)
def _load_recent_trade_dates(_con_id: int, db_path: str, limit: int = 250) -> list[str]:
    """Return recent trade dates in raw_kline_daily descending (YYYY-MM-DD)."""
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT CAST(date AS VARCHAR) AS d FROM raw_kline_daily ORDER BY d DESC LIMIT $1",
            [int(limit)],
        ).fetchall()
        return [str(r[0])[:10] for r in rows if r and r[0]]
    except Exception:
        return []
    finally:
        cur.close()


# ---------------------------------------------------------------------------
# Data loaders — 三线红
# ---------------------------------------------------------------------------

@st.cache_data(ttl=300)
def load_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    rows = con.execute(
        "SELECT DISTINCT trade_date FROM sanxianhong_daily "
        "WHERE formula_version IN ('strict', 'loose') "
        "ORDER BY trade_date DESC LIMIT 120"
    ).fetchall()
    return [str(r[0]) for r in rows]


@st.cache_data(ttl=300)
def load_blocks(_con_id: int, db_path: str, trade_date: str, version: str) -> list[str]:
    """Return sorted list of blocks that contain stocks on this date."""
    con = get_con(db_path)
    try:
        rows = con.execute("""
            SELECT DISTINCT bi.block_name
            FROM sanxianhong_daily s
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = s.symbol
            JOIN raw_tdx_blocks_info   bi ON bi.block_code   = bm.block_code
            WHERE s.trade_date = $1 AND s.formula_version = $2
            ORDER BY bi.block_name
        """, [trade_date, version]).fetchall()
        return ["全部"] + [r[0] for r in rows]
    except Exception:
        return ["全部"]


@st.cache_data(ttl=300)
def load_sanxianhong(
    _con_id: int,
    db_path: str,
    trade_date: str,
    version: str,
    block_filter: str | None,
) -> pd.DataFrame:
    con = get_con(db_path)

    block_join = ""
    block_where = ""
    if block_filter and block_filter != "全部":
        block_join = """
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = s.symbol
            JOIN raw_tdx_blocks_info   bi ON bi.block_code   = bm.block_code
        """
        block_where = f"AND bi.block_name = '{block_filter.replace(chr(39), chr(39)+chr(39))}'"

    sql = f"""
        SELECT
            s.symbol                                    AS 代码,
            s.name                                      AS 名称,
            s.rps50                                     AS RPS50,
            s.rps120                                    AS RPS120,
            s.rps250                                    AS RPS250,
            ROUND(s.h_div_hhv150, 3)                    AS 近高比,
            s.consecutive_days                          AS 连续天数,
            s.total_days_60d                            AS "60日在榜",
            s.enter_pool_count_60d                      AS 上榜次数,
            s.join_date                                 AS 本轮入榜,
            s.last_exit_date                            AS 上次离场,
            ROUND(s.close_bfq, 2)                       AS 现价,
            ROUND(s.change_pct, 2)                      AS 涨跌幅,
            ROUND(s.turnover, 2)                        AS 换手率,
            ROUND(s.floatmv / 1e8, 1)                   AS 流通市值亿
        FROM sanxianhong_daily s
        {block_join}
        WHERE s.trade_date = $1
          AND s.formula_version = $2
          {block_where}
        ORDER BY s.consecutive_days DESC, s.rps50 DESC
    """
    try:
        df = con.execute(sql, [trade_date, version]).df()
    except Exception as e:
        st.error(f"查询失败: {e}")
        df = pd.DataFrame()

    if block_filter and block_filter != "全部" and not df.empty:
        df = df.drop_duplicates(subset=["代码"])

    return df


@st.cache_data(ttl=300)
def load_industry(_con_id: int, db_path: str) -> pd.DataFrame:
    """Return symbol → 所属行业 mapping (行业二级)."""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT bm.stock_symbol AS symbol,
                   STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS 所属行业
            FROM raw_tdx_blocks_member bm
            JOIN raw_tdx_blocks_info   i ON i.block_code = bm.block_code
            WHERE {_L2_FILTER}
            GROUP BY bm.stock_symbol
        """).df()
    except Exception:
        return pd.DataFrame(columns=["symbol", "所属行业"])


def _attach_industry(df: pd.DataFrame, industry_df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.merge(industry_df, left_on="代码", right_on="symbol", how="left").drop(columns=["symbol"])
    cols = df.columns.tolist()
    cols.remove("所属行业")
    cols.insert(cols.index("名称") + 1, "所属行业")
    return df[cols]


@st.cache_data(ttl=300)
def load_new_entries(_con_id: int, db_path: str, trade_date: str, version: str) -> pd.DataFrame:
    """Stocks entering the list today (consecutive_days = 1)."""
    con = get_con(db_path)
    try:
        df = con.execute("""
            SELECT
                s.symbol                        AS 代码,
                s.name                          AS 名称,
                s.rps50                         AS RPS50,
                s.rps120                        AS RPS120,
                s.rps250                        AS RPS250,
                ROUND(s.h_div_hhv150, 3)        AS 近高比,
                s.last_exit_date                AS 上次离场,
                ROUND(s.close_bfq, 2)           AS 现价,
                ROUND(s.change_pct, 2)          AS 涨跌幅,
                ROUND(s.floatmv / 1e8, 1)       AS 流通市值亿
            FROM sanxianhong_daily s
            WHERE s.trade_date = $1
              AND s.formula_version = $2
              AND s.consecutive_days = 1
            ORDER BY s.rps50 DESC
        """, [trade_date, version]).df()
    except Exception:
        df = pd.DataFrame()
    return df


@st.cache_data(ttl=300)
def load_exits(_con_id: int, db_path: str, trade_date: str, version: str) -> pd.DataFrame:
    """Stocks that were on the list the previous trading day but not today."""
    con = get_con(db_path)
    try:
        # Previous trading date that has sanxianhong data
        row = con.execute("""
            SELECT MAX(trade_date) FROM sanxianhong_daily
            WHERE trade_date < $1 AND formula_version = $2
        """, [trade_date, version]).fetchone()
        prev_date = row[0] if row and row[0] else None
        if not prev_date:
            return pd.DataFrame()

        df = con.execute("""
            SELECT
                p.symbol                        AS 代码,
                p.name                          AS 名称,
                p.rps50                         AS RPS50,
                p.rps120                        AS RPS120,
                p.rps250                        AS RPS250,
                ROUND(p.h_div_hhv150, 3)        AS 近高比,
                p.consecutive_days              AS 离场前连续天数,
                ROUND(p.close_bfq, 2)           AS 现价,
                ROUND(p.change_pct, 2)          AS 涨跌幅,
                ROUND(p.floatmv / 1e8, 1)       AS 流通市值亿
            FROM sanxianhong_daily p
            WHERE p.trade_date = $1
              AND p.formula_version = $2
              AND p.symbol NOT IN (
                  SELECT symbol FROM sanxianhong_daily
                  WHERE trade_date = $3 AND formula_version = $2
              )
            ORDER BY p.consecutive_days DESC
        """, [str(prev_date), version, trade_date]).df()
    except Exception:
        df = pd.DataFrame()
    return df


# ---------------------------------------------------------------------------
# Data loaders — 短周期三线红（RPS5 / RPS10 / RPS20 > 90，近高比可选）
# ---------------------------------------------------------------------------

def _table_columns(con: duckdb.DuckDBPyConnection, table_name: str) -> set[str]:
    try:
        return {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = $1",
                [table_name],
            ).fetchall()
        }
    except Exception:
        return set()


@st.cache_data(ttl=300)
def load_short_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    try:
        rows = con.execute(
            "SELECT DISTINCT trade_date FROM sanxianhong_daily "
            "WHERE formula_version = 'short' "
            "ORDER BY trade_date DESC LIMIT 120"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=300)
def load_short_sanxianhong(
    _con_id: int,
    db_path: str,
    trade_date: str,
    block_filter: str | None,
) -> pd.DataFrame:
    con = get_con(db_path)
    szh_cols = _table_columns(con, "sanxianhong_daily")
    rps_cols = _table_columns(con, "rps_stock_daily")

    rps5_expr = "COALESCE(s.rps5, r.rps5)" if "rps5" in szh_cols else "r.rps5"
    rps10_expr = "COALESCE(s.rps10, r.rps10)" if "rps10" in szh_cols else "r.rps10"
    rps20_expr = "COALESCE(s.rps20, r.rps20)" if "rps20" in szh_cols else "r.rps20"
    hhv60_expr = "COALESCE(r.h_div_hhv60, s.h_div_hhv150)" if "h_div_hhv60" in rps_cols else "s.h_div_hhv150"

    block_join = ""
    block_where = ""
    if block_filter and block_filter != "全部":
        block_join = """
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = s.symbol
            JOIN raw_tdx_blocks_info   bi ON bi.block_code   = bm.block_code
        """
        block_where = f"AND bi.block_name = '{block_filter.replace(chr(39), chr(39)+chr(39))}'"

    sql = f"""
        SELECT
            s.symbol                                    AS 代码,
            s.name                                      AS 名称,
            ROUND({rps5_expr},  2)                      AS RPS5,
            ROUND({rps10_expr}, 2)                      AS RPS10,
            ROUND({rps20_expr}, 2)                      AS RPS20,
            ROUND({hhv60_expr}, 3)                      AS 近高比60,
            ROUND(r.h_div_hhv150, 3)                    AS 近高比150,
            ROUND(r.h_div_hhv250, 3)                    AS 近高比250,
            s.consecutive_days                          AS 连续天数,
            s.total_days_60d                            AS "60日在榜",
            s.enter_pool_count_60d                      AS 上榜次数,
            s.join_date                                 AS 本轮入榜,
            s.last_exit_date                            AS 上次离场,
            ROUND(s.close_bfq, 2)                       AS 现价,
            ROUND(s.change_pct, 2)                      AS 涨跌幅,
            ROUND(s.turnover, 2)                        AS 换手率,
            ROUND(s.floatmv / 1e8, 1)                   AS 流通市值亿
        FROM sanxianhong_daily s
        LEFT JOIN rps_stock_daily r
               ON r.symbol = s.symbol AND r.trade_date = s.trade_date
        {block_join}
        WHERE s.trade_date = $1
          AND s.formula_version = 'short'
          {block_where}
        ORDER BY s.consecutive_days DESC, RPS5 DESC
    """
    try:
        df = con.execute(sql, [trade_date]).df()
    except Exception as e:
        st.error(f"查询失败: {e}")
        df = pd.DataFrame()

    if block_filter and block_filter != "全部" and not df.empty:
        df = df.drop_duplicates(subset=["代码"])

    return df


@st.cache_data(ttl=300)
def load_short_new_entries(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """Short-period stocks entering the list today (consecutive_days = 1)."""
    con = get_con(db_path)
    szh_cols = _table_columns(con, "sanxianhong_daily")
    rps_cols = _table_columns(con, "rps_stock_daily")

    rps5_expr = "COALESCE(s.rps5, r.rps5)" if "rps5" in szh_cols else "r.rps5"
    rps10_expr = "COALESCE(s.rps10, r.rps10)" if "rps10" in szh_cols else "r.rps10"
    rps20_expr = "COALESCE(s.rps20, r.rps20)" if "rps20" in szh_cols else "r.rps20"
    hhv60_expr = "COALESCE(r.h_div_hhv60, s.h_div_hhv150)" if "h_div_hhv60" in rps_cols else "s.h_div_hhv150"

    try:
        df = con.execute(f"""
            SELECT
                s.symbol                        AS 代码,
                s.name                          AS 名称,
                ROUND({rps5_expr},  2)          AS RPS5,
                ROUND({rps10_expr}, 2)          AS RPS10,
                ROUND({rps20_expr}, 2)          AS RPS20,
                ROUND({hhv60_expr}, 3)          AS 近高比60,
                ROUND(r.h_div_hhv150, 3)        AS 近高比150,
                ROUND(r.h_div_hhv250, 3)        AS 近高比250,
                s.last_exit_date                AS 上次离场,
                ROUND(s.close_bfq, 2)           AS 现价,
                ROUND(s.change_pct, 2)          AS 涨跌幅,
                ROUND(s.floatmv / 1e8, 1)       AS 流通市值亿
            FROM sanxianhong_daily s
            LEFT JOIN rps_stock_daily r
                   ON r.symbol = s.symbol AND r.trade_date = s.trade_date
            WHERE s.trade_date = $1
              AND s.formula_version = 'short'
              AND s.consecutive_days = 1
            ORDER BY RPS5 DESC
        """, [trade_date]).df()
    except Exception:
        df = pd.DataFrame()
    return df


@st.cache_data(ttl=300)
def load_short_exits(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """Short-period stocks on the list the previous trading day but not today."""
    con = get_con(db_path)
    szh_cols = _table_columns(con, "sanxianhong_daily")
    rps_cols = _table_columns(con, "rps_stock_daily")

    rps5_expr = "COALESCE(p.rps5, r.rps5)" if "rps5" in szh_cols else "r.rps5"
    rps10_expr = "COALESCE(p.rps10, r.rps10)" if "rps10" in szh_cols else "r.rps10"
    rps20_expr = "COALESCE(p.rps20, r.rps20)" if "rps20" in szh_cols else "r.rps20"
    hhv60_expr = "COALESCE(r.h_div_hhv60, p.h_div_hhv150)" if "h_div_hhv60" in rps_cols else "p.h_div_hhv150"

    try:
        row = con.execute("""
            SELECT MAX(trade_date) FROM sanxianhong_daily
            WHERE trade_date < $1 AND formula_version = 'short'
        """, [trade_date]).fetchone()
        prev_date = row[0] if row and row[0] else None
        if not prev_date:
            return pd.DataFrame()

        df = con.execute(f"""
            SELECT
                p.symbol                        AS 代码,
                p.name                          AS 名称,
                ROUND({rps5_expr},  2)          AS RPS5,
                ROUND({rps10_expr}, 2)          AS RPS10,
                ROUND({rps20_expr}, 2)          AS RPS20,
                ROUND({hhv60_expr}, 3)          AS 近高比60,
                ROUND(r.h_div_hhv150, 3)        AS 近高比150,
                ROUND(r.h_div_hhv250, 3)        AS 近高比250,
                p.consecutive_days              AS 离场前连续天数,
                ROUND(p.close_bfq, 2)           AS 现价,
                ROUND(p.change_pct, 2)          AS 涨跌幅,
                ROUND(p.floatmv / 1e8, 1)       AS 流通市值亿
            FROM sanxianhong_daily p
            LEFT JOIN rps_stock_daily r
                   ON r.symbol = p.symbol AND r.trade_date = p.trade_date
            WHERE p.trade_date = $1
              AND p.formula_version = 'short'
              AND p.symbol NOT IN (
                  SELECT symbol FROM sanxianhong_daily
                  WHERE trade_date = $2 AND formula_version = 'short'
              )
            ORDER BY p.consecutive_days DESC
        """, [str(prev_date), trade_date]).df()
    except Exception:
        df = pd.DataFrame()
    return df


# ---------------------------------------------------------------------------
# Data loaders — 市场宽度（通达信二级行业）
# ---------------------------------------------------------------------------

@st.cache_data(ttl=300)
def load_breadth_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    try:
        rows = con.execute(
            "SELECT DISTINCT trade_date FROM block_breadth_daily ORDER BY trade_date DESC LIMIT 250"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=300)
def load_breadth_l2(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """每个二级行业当日的宽度指标。"""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT
                b.block_name                    AS 行业,
                b.member_count                  AS 成员数,
                b.new_high_count                AS 新高,
                b.new_low_count                 AS 新低,
                b.nh_nl                         AS "NH-NL",
                ROUND(b.high_low_index, 1)      AS "HL指数",
                ROUND(b.high_low_index_ma10, 1) AS "HL指数MA10",
                ROUND(b.breadth_ma20, 1)        AS "MA20占比",
                b.above_ma20_count              AS "MA20上方家数"
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            WHERE b.trade_date = $1 AND {_L2_FILTER}
            ORDER BY b.breadth_ma20 DESC
        """, [trade_date]).df()
    except Exception as e:
        st.error(f"查询失败: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_breadth_series(_con_id: int, db_path: str, block_name: str) -> pd.DataFrame:
    """单个二级行业的宽度时间序列。"""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT
                b.trade_date                    AS 日期,
                b.nh_nl                          AS "NH-NL",
                ROUND(b.high_low_index, 1)      AS "HL指数",
                ROUND(b.high_low_index_ma10, 1) AS "HL指数MA10",
                ROUND(b.breadth_ma20, 1)        AS "MA20占比"
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            WHERE i.block_name = $1 AND {_L2_FILTER}
            ORDER BY b.trade_date
        """, [block_name]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_trin_series(_con_id: int, db_path: str, market: str, end_date: str, n_days: int = 120) -> pd.DataFrame:
    """全市场 / 分市场 TRIN 时间序列（截至 end_date 的最近 n_days 个交易日）。"""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT
                trade_date                 AS 日期,
                adv_count                  AS 上涨家数,
                dec_count                  AS 下跌家数,
                flat_count                 AS 平盘家数,
                ROUND(ad_ratio, 3)         AS 涨跌比,
                ROUND(trin, 3)             AS TRIN,
                ROUND(trin_amt, 3)         AS "TRIN(成交额)",
                ROUND(trin_ma10, 3)        AS "TRIN MA10",
                ROUND(trin_open10, 3)      AS "Open-10 TRIN"
            FROM market_trin_daily
            WHERE market = $1 AND trade_date <= $2
            ORDER BY trade_date DESC
            LIMIT {int(n_days)}
        """, [market, end_date]).df().sort_values("日期")
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_breadth_heatmap(_con_id: int, db_path: str, metric_col: str, end_date: str | None = None, n_days: int = 30) -> pd.DataFrame:
    """Last n_days up to end_date × 二级行业 pivot table for one breadth metric."""
    _metric_map = {
        "MA20占比":   "ROUND(b.breadth_ma20, 1)",
        "NH-NL":      "b.nh_nl",
        "HL指数":     "ROUND(b.high_low_index, 1)",
        "HL指数MA10": "ROUND(b.high_low_index_ma10, 1)",
        "新高":       "b.new_high_count",
        "新低":       "b.new_low_count",
    }
    expr = _metric_map.get(metric_col, "ROUND(b.breadth_ma20, 1)")
    date_filter = f"WHERE trade_date <= '{end_date}'" if end_date else ""
    con = get_con(db_path)
    try:
        df = con.execute(f"""
            WITH latest AS (
                SELECT DISTINCT trade_date FROM block_breadth_daily
                {date_filter}
                ORDER BY trade_date DESC LIMIT {n_days}
            )
            SELECT
                b.trade_date::VARCHAR   AS 日期,
                i.block_name            AS 行业,
                {expr}                  AS val
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            JOIN latest l              ON l.trade_date  = b.trade_date
            WHERE {_L2_FILTER}
        """).df()
        if df.empty:
            return pd.DataFrame()
        pivot = df.pivot(index="日期", columns="行业", values="val")
        pivot = pivot.sort_index(ascending=True)
        return pivot
    except Exception as e:
        st.error(f"pivot 失败: {e}")
        return pd.DataFrame()


# ---------------------------------------------------------------------------
# Data loaders — 情绪周期
# ---------------------------------------------------------------------------

@st.cache_data(ttl=300)
def load_sentiment_series(_con_id: int, db_path: str, days: int = 120) -> pd.DataFrame:
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT trade_date AS 日期,
                   zt_count, dt_count, zbgc_count,
                   ROUND(zt_seal_rate * 100, 1)  AS zt_seal_pct,
                   ROUND(dt_seal_rate * 100, 1)  AS dt_seal_pct,
                   max_consecutive, lianban_count,
                   ROUND(prev_zt_return, 2)       AS prev_zt_ret,
                   ROUND(prev_lianban_return, 2)  AS prev_lb_ret,
                   ROUND(prev_zbgc_return, 2)     AS prev_zb_ret,
                   break_count, break_risk_count,
                   ROUND(break_risk_ratio * 100, 1) AS break_risk_pct
            FROM sentiment_daily
            ORDER BY trade_date DESC LIMIT {days}
        """).df().iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_pool_detail(_con_id: int, db_path: str, trade_date: str, pool: str) -> pd.DataFrame:
    con = get_con(db_path)
    table = {"涨停": "zt_pool_daily", "跌停": "dt_pool_daily", "炸板": "zbgc_pool_daily"}[pool]
    try:
        if pool == "涨停":
            return con.execute("""
                SELECT symbol AS 代码, name AS 名称, close AS 现价,
                       ROUND(pct_change,2) AS 涨跌幅,
                       consecutive AS 连板数,
                       open_count AS 炸板次数,
                       first_seal_time AS 首封时间,
                       last_seal_time AS 尾封时间,
                       ROUND(seal_amount/1e8,2) AS 封板资金亿,
                       zt_stat AS 涨停统计, industry AS 行业
                FROM zt_pool_daily WHERE trade_date=$1
                ORDER BY consecutive DESC, seal_amount DESC
            """, [trade_date]).df()
        if pool == "跌停":
            return con.execute("""
                SELECT symbol AS 代码, name AS 名称, close AS 现价,
                       ROUND(pct_change,2) AS 涨跌幅,
                       consecutive_dt AS 连续跌停,
                       open_count AS 开板次数,
                       last_seal_time AS 尾封时间,
                       ROUND(seal_amount/1e8,2) AS 封单资金亿,
                       industry AS 行业
                FROM dt_pool_daily WHERE trade_date=$1
                ORDER BY consecutive_dt DESC, seal_amount DESC
            """, [trade_date]).df()
        # 炸板
        return con.execute("""
            SELECT symbol AS 代码, name AS 名称, close AS 现价,
                   ROUND(pct_change,2) AS 涨跌幅,
                   open_count AS 炸板次数,
                   first_seal_time AS 首封时间,
                   ROUND(amplitude,1) AS 振幅,
                   zt_stat AS 涨停统计, industry AS 行业
            FROM zbgc_pool_daily WHERE trade_date=$1
            ORDER BY open_count DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_sentiment_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    try:
        rows = con.execute(
            "SELECT DISTINCT trade_date FROM sentiment_daily ORDER BY trade_date DESC LIMIT 250"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Module: 情绪周期
# ---------------------------------------------------------------------------

def render_sentiment(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    dates = load_sentiment_dates(con_id, db_path)
    if not dates:
        st.warning("sentiment_daily 暂无数据，请先同步股池并运行计算")
        return

    # 顶部日期选择（用于池详情）
    import datetime
    all_pool_dates = sorted({d for d in dates})
    tc1, tc2 = st.columns([2, 5])
    picked = tc1.date_input("查看日期（股池详情）", value=datetime.date.fromisoformat(dates[0]),
                             min_value=datetime.date.fromisoformat(dates[-1]),
                             max_value=datetime.date.fromisoformat(dates[0]), key="sent_date")
    selected_date = picked.isoformat()
    if selected_date not in {d for d in dates}:
        valid = [d for d in sorted(dates) if d <= selected_date]
        selected_date = valid[-1] if valid else dates[0]

    df = load_sentiment_series(con_id, db_path)
    if df.empty:
        st.info("暂无情绪数据")
        return

    df["日期"] = pd.to_datetime(df["日期"])

    # ── 统计概览（选中日当日）──────────────────────────────────────────
    row = df[df["日期"].dt.date.astype(str) == selected_date]
    if not row.empty:
        r = row.iloc[0]
        m1,m2,m3,m4,m5,m6,m7 = st.columns(7)
        m1.metric("涨停", int(r["zt_count"]) if pd.notna(r["zt_count"]) else "-")
        m2.metric("跌停", int(r["dt_count"]) if pd.notna(r["dt_count"]) else "-")
        m3.metric("炸板", int(r["zbgc_count"]) if pd.notna(r["zbgc_count"]) else "-")
        m4.metric("涨停封板率", f"{r['zt_seal_pct']:.1f}%" if pd.notna(r["zt_seal_pct"]) else "-")
        m5.metric("最高连板", int(r["max_consecutive"]) if pd.notna(r["max_consecutive"]) else "-")
        m6.metric("昨涨停今收益", f"{r['prev_zt_ret']:.2f}%" if pd.notna(r["prev_zt_ret"]) else "-")
        m7.metric("断板风险率", f"{r['break_risk_pct']:.1f}%" if pd.notna(r["break_risk_pct"]) else "-")

    st.divider()

    # ── 时序图 ─────────────────────────────────────────────────────────
    fig = make_subplots(
        rows=4, cols=1, shared_xaxes=True,
        subplot_titles=("涨跌停家数", "封板率 %", "T+1 收益 %", "断板风险 %"),
        vertical_spacing=0.07,
        row_heights=[0.3, 0.2, 0.25, 0.25],
    )
    x = df["日期"]

    # 1. 涨跌停家数
    fig.add_trace(go.Bar(x=x, y=df["zt_count"],  name="涨停", marker_color="#d62728"), row=1, col=1)
    fig.add_trace(go.Bar(x=x, y=-df["dt_count"], name="跌停", marker_color="#1f77b4"), row=1, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["zbgc_count"], name="炸板",
                             mode="lines", line=dict(color="orange", width=1.5)), row=1, col=1)

    # 2. 封板率
    fig.add_trace(go.Scatter(x=x, y=df["zt_seal_pct"], name="涨停封板率",
                             mode="lines", line=dict(color="#d62728", width=1.5)), row=2, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["dt_seal_pct"], name="跌停封板率",
                             mode="lines", line=dict(color="#1f77b4", width=1.5, dash="dot")), row=2, col=1)

    # 3. T+1 收益
    fig.add_trace(go.Scatter(x=x, y=df["prev_zt_ret"], name="昨涨停今收益",
                             mode="lines", line=dict(color="#d62728", width=1.5)), row=3, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["prev_lb_ret"], name="昨连板今收益",
                             mode="lines", line=dict(color="purple", width=1.5)), row=3, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["prev_zb_ret"], name="昨炸板今收益",
                             mode="lines", line=dict(color="orange", width=1.5)), row=3, col=1)
    fig.add_hline(y=0, line_dash="dash", line_color="gray", row=3, col=1)

    # 4. 断板风险
    fig.add_trace(go.Scatter(x=x, y=df["break_risk_pct"], name="断板风险%",
                             mode="lines", fill="tozeroy",
                             line=dict(color="crimson", width=1.5)), row=4, col=1)

    fig.update_layout(height=700, showlegend=True,
                      legend=dict(orientation="h", y=-0.05),
                      margin=dict(l=40, r=20, t=40, b=40),
                      barmode="relative")
    apply_plotly_theme(fig)
    st.plotly_chart(fig, use_container_width=True)

    st.divider()

    # ── 当日股池详情 ──────────────────────────────────────────────────
    st.subheader(f"股池详情 — {selected_date}")
    tab_zt, tab_dt, tab_zb = st.tabs(["📈 涨停池", "📉 跌停池", "💥 炸板池"])
    sent_clicked = None
    sent_list: list[tuple[str, str]] = []

    with tab_zt:
        d = load_pool_detail(con_id, db_path, selected_date, "涨停")
        if d.empty:
            st.info("当日无涨停数据（需先同步股池）")
        else:
            c_zt = render_stock_table(d, key="sent_zt_tbl", height=500)
            if c_zt and not sent_clicked:
                sent_clicked, sent_list = c_zt, _extract_stock_list(d)

    with tab_dt:
        d = load_pool_detail(con_id, db_path, selected_date, "跌停")
        if d.empty:
            st.info("当日无跌停数据")
        else:
            c_dt = render_stock_table(d, key="sent_dt_tbl", height=500)
            if c_dt and not sent_clicked:
                sent_clicked, sent_list = c_dt, _extract_stock_list(d)

    with tab_zb:
        d = load_pool_detail(con_id, db_path, selected_date, "炸板")
        if d.empty:
            st.info("当日无炸板数据")
        else:
            c_zb = render_stock_table(d, key="sent_zb_tbl", height=500)
            if c_zb and not sent_clicked:
                sent_clicked, sent_list = c_zb, _extract_stock_list(d)

    if sent_clicked:
        _kline_dialog(
            con_id, db_path, sent_clicked[0], sent_clicked[1], selected_date, stock_list=sent_list
        )


# ---------------------------------------------------------------------------
# Shared column config
# ---------------------------------------------------------------------------

_COL_CFG = {
    "代码":         st.column_config.TextColumn("代码", width="small"),
    "名称":         st.column_config.TextColumn("名称", width="small"),
    "所属行业":     st.column_config.TextColumn("所属行业", width="medium"),
    "RPS5":         st.column_config.NumberColumn("RPS5",   format="%.2f"),
    "RPS10":        st.column_config.NumberColumn("RPS10",  format="%.2f"),
    "RPS20":        st.column_config.NumberColumn("RPS20",  format="%.2f"),
    "RPS50":        st.column_config.NumberColumn("RPS50",  format="%.2f"),
    "RPS120":       st.column_config.NumberColumn("RPS120", format="%.2f"),
    "RPS250":       st.column_config.NumberColumn("RPS250", format="%.2f"),
    "近高比":       st.column_config.NumberColumn("近高比", format="%.3f"),
    "近高比60":     st.column_config.NumberColumn("近高比60", format="%.3f"),
    "近高比150":    st.column_config.NumberColumn("近高比150", format="%.3f"),
    "近高比250":    st.column_config.NumberColumn("近高比250", format="%.3f"),
    "连续天数":     st.column_config.NumberColumn("连续天数", format="%d"),
    "离场前连续天数": st.column_config.NumberColumn("离场前连续天数", format="%d"),
    "60日在榜":     st.column_config.NumberColumn("60日在榜", format="%d"),
    "上榜次数":     st.column_config.NumberColumn("上榜次数", format="%d"),
    "本轮入榜":     st.column_config.DateColumn("本轮入榜"),
    "上次离场":     st.column_config.DateColumn("上次离场"),
    "现价":         st.column_config.NumberColumn("现价",   format="%.2f"),
    "涨跌幅":       st.column_config.NumberColumn("涨跌幅", format="%.2f%%"),
    "换手率":       st.column_config.NumberColumn("换手率", format="%.2f%%"),
    "流通市值亿":   st.column_config.NumberColumn("流通市值(亿)", format="%.1f"),
}

_BREADTH_COL_CFG = {
    "行业":        st.column_config.TextColumn("行业", width="medium"),
    "成员数":      st.column_config.NumberColumn("成员数", format="%d"),
    "新高":        st.column_config.NumberColumn("新高", format="%d"),
    "新低":        st.column_config.NumberColumn("新低", format="%d"),
    "NH-NL":       st.column_config.NumberColumn("NH-NL", format="%d"),
    "HL指数":      st.column_config.NumberColumn("HL指数", format="%.1f"),
    "HL指数MA10":  st.column_config.NumberColumn("HL指数MA10", format="%.1f"),
    "MA20占比":    st.column_config.NumberColumn("MA20占比", format="%.1f%%"),
    "MA20上方家数": st.column_config.NumberColumn("MA20上方家数", format="%d"),
}


# ---------------------------------------------------------------------------
# Module: 三线红榜单
# ---------------------------------------------------------------------------

def render_sanxianhong(con_id: int, db_path: str) -> None:
    dates = load_dates(con_id, db_path)
    if not dates:
        st.warning("sanxianhong_daily 暂无数据，请先运行 `--init-history`")
        return

    # 顶部日期切换（统一前一日 / 后一日 / 下拉 / 最新）
    selected_date = render_date_nav(dates, "szh_date", key_prefix="szh")

    # 筛选与排序条
    c2, c3, c4, c5 = st.columns([1.4, 2.2, 2.0, 0.9])
    version = c2.selectbox("版本", ["strict", "loose"], index=0, key="szh_ver",
                           help="strict: rps50/120/250 全部达标 + h_div_hhv150\nloose: 任一RPS ≥ 阈值 + h_div_hhv250")
    blocks = load_blocks(con_id, db_path, selected_date, version)
    selected_block = c3.selectbox("板块筛选", blocks, index=0, key="szh_block")
    sort_col = c4.selectbox(
        "排序列",
        ["连续天数", "60日在榜", "上榜次数", "RPS50", "RPS120", "RPS250", "近高比", "流通市值亿", "涨跌幅", "换手率"],
        index=0, key="szh_sort",
    )
    sort_asc = c5.checkbox("升序", value=False, key="szh_asc")

    # Load data
    df = load_sanxianhong(con_id, db_path, selected_date, version, selected_block)
    df_new = load_new_entries(con_id, db_path, selected_date, version)
    df_exit = load_exits(con_id, db_path, selected_date, version)
    industry_df = load_industry(con_id, db_path)
    df = _attach_industry(df, industry_df)
    df_new = _attach_industry(df_new, industry_df)
    df_exit = _attach_industry(df_exit, industry_df)

    if df.empty:
        st.info(f"{selected_date} 暂无三线红数据")
        return

    if sort_col in df.columns:
        df = df.sort_values(sort_col, ascending=sort_asc)

    # Summary metrics
    col1, col2, col3, col4, col5, col6 = st.columns(6)
    col1.metric("在榜股票数", len(df))
    col2.metric("平均连续天数", f"{df['连续天数'].mean():.1f}")
    col3.metric("平均RPS50", f"{df['RPS50'].mean():.1f}")
    col4.metric("平均流通市值(亿)", f"{df['流通市值亿'].mean():.1f}" if df['流通市值亿'].notna().any() else "N/A")
    col5.metric("今日新上榜", len(df_new))
    col6.metric("今日退榜", len(df_exit))

    st.divider()

    view = df.reset_index(drop=True)
    clicked = render_stock_table(view, key="szh_tbl", height=600)
    clicked_list: list[tuple[str, str]] = _extract_stock_list(view) if clicked else []

    c_sp, c_dl = st.columns([4, 1])
    csv = view.to_csv(index=False, encoding="utf-8-sig")
    c_dl.download_button(
        label="下载 CSV",
        data=csv,
        file_name=f"sanxianhong_{selected_date}.csv",
        mime="text/csv",
        use_container_width=True,
    )

    st.divider()

    with st.expander(f"🟢 今日新上榜 ({len(df_new)} 只)", expanded=True):
        if df_new.empty:
            st.info("今日无新上榜")
        else:
            new_tbl = df_new.reset_index(drop=True)
            c_new = render_stock_table(
                new_tbl, key="szh_new_tbl", height=360, searchable=False
            )
            if c_new and not clicked:
                clicked, clicked_list = c_new, _extract_stock_list(new_tbl)

    with st.expander(f"🔴 今日退榜 ({len(df_exit)} 只)", expanded=True):
        if df_exit.empty:
            st.info("今日无退榜")
        else:
            exit_tbl = df_exit.reset_index(drop=True)
            c_exit = render_stock_table(
                exit_tbl, key="szh_exit_tbl", height=360, searchable=False
            )
            if c_exit and not clicked:
                clicked, clicked_list = c_exit, _extract_stock_list(exit_tbl)

    if clicked:
        _kline_dialog(
            con_id, db_path, clicked[0], clicked[1], selected_date, stock_list=clicked_list
        )


# ---------------------------------------------------------------------------
# Module: 短周期三线红（RPS5 / RPS10 / RPS20 > 90，近高比可选）
# ---------------------------------------------------------------------------

def render_sanxianhong_short(con_id: int, db_path: str) -> None:
    dates = load_short_dates(con_id, db_path)
    if not dates:
        st.warning(
            "sanxianhong_daily 暂无短周期（`short`）数据。"
            "请先到 ⚙️ 数据管理 执行日常刷新或初始化历史。"
        )
        return

    # ── 顶部日期切换 + 板块 / 排序 ─────────────────────────────────────
    selected_date = render_date_nav(dates, "szhs_date", key_prefix="szhs")

    # 筛选与排序条（含近高比可选）
    c1, c2, c3, c4, c5 = st.columns([2, 1.5, 1.3, 1.8, 0.9])
    blocks = load_blocks(con_id, db_path, selected_date, "short")
    selected_block = c1.selectbox("板块筛选", blocks, index=0, key="szhs_block")
    hhv_opt = c2.selectbox(
        "近高比筛选（可选）",
        ["不限", "60日近高比", "150日近高比", "250日近高比"],
        index=0,
        key="szhs_hhv_opt",
    )
    hhv_min = c3.number_input(
        "近高比 ≥",
        min_value=0.0, max_value=1.0, value=0.85, step=0.01, format="%.2f",
        disabled=(hhv_opt == "不限"),
        key="szhs_hhv_min",
    )
    sort_col = c4.selectbox(
        "排序列",
        ["连续天数", "60日在榜", "上榜次数", "RPS5", "RPS10", "RPS20",
         "近高比60", "近高比150", "流通市值亿", "涨跌幅", "换手率"],
        index=0, key="szhs_sort",
    )
    sort_asc = c5.checkbox("升序", value=False, key="szhs_asc")

    st.caption("入选条件：RPS5 > 90 且 RPS10 > 90 且 RPS20 > 90（已排除 ST/退）；近高比可在上方按需叠加过滤。")

    # Load data
    df = load_short_sanxianhong(con_id, db_path, selected_date, selected_block)
    df_new = load_short_new_entries(con_id, db_path, selected_date)
    df_exit = load_short_exits(con_id, db_path, selected_date)
    industry_df = load_industry(con_id, db_path)
    df = _attach_industry(df, industry_df)
    df_new = _attach_industry(df_new, industry_df)
    df_exit = _attach_industry(df_exit, industry_df)

    # 可选近高比过滤（同时作用于主榜与今日新上榜）
    _hhv_col_map = {
        "60日近高比":  "近高比60",
        "150日近高比": "近高比150",
        "250日近高比": "近高比250",
    }
    hhv_filter_col = _hhv_col_map.get(hhv_opt)
    if hhv_filter_col:
        if not df.empty and hhv_filter_col in df.columns:
            df = df[df[hhv_filter_col] >= float(hhv_min)]
        if not df_new.empty and hhv_filter_col in df_new.columns:
            df_new = df_new[df_new[hhv_filter_col] >= float(hhv_min)]

    if df.empty:
        st.info(f"{selected_date} 当前条件下暂无短周期三线红数据")
        return

    if sort_col in df.columns:
        df = df.sort_values(sort_col, ascending=sort_asc, na_position="last")
    df = df.reset_index(drop=True)

    # Summary metrics
    col1, col2, col3, col4, col5, col6 = st.columns(6)
    col1.metric("在榜股票数", len(df))
    col2.metric("平均连续天数", f"{df['连续天数'].mean():.1f}")
    col3.metric("平均RPS5", f"{df['RPS5'].mean():.1f}" if df["RPS5"].notna().any() else "N/A")
    col4.metric("平均流通市值(亿)", f"{df['流通市值亿'].mean():.1f}" if df["流通市值亿"].notna().any() else "N/A")
    col5.metric("今日新上榜", len(df_new))
    col6.metric("今日退榜", len(df_exit))

    st.divider()

    # 若未选 250 日近高比，默认隐藏近高比250 以保持列宽紧凑
    drop_cols = [] if hhv_opt == "250日近高比" else ["近高比250"]
    view = df.drop(columns=[c for c in drop_cols if c in df.columns])

    clicked = render_stock_table(view, key="szhs_tbl", height=600)
    clicked_list: list[tuple[str, str]] = _extract_stock_list(view) if clicked else []

    c_sp, c_dl = st.columns([4, 1])
    csv = view.to_csv(index=False, encoding="utf-8-sig")
    c_dl.download_button(
        label="下载 CSV",
        data=csv,
        file_name=f"sanxianhong_short_{selected_date}.csv",
        mime="text/csv",
        use_container_width=True,
    )

    st.divider()

    new_view = df_new.drop(columns=[c for c in drop_cols if c in df_new.columns])
    exit_view = df_exit.drop(columns=[c for c in drop_cols if c in df_exit.columns])

    with st.expander(f"🟢 今日新上榜 ({len(new_view)} 只)", expanded=True):
        if new_view.empty:
            st.info("今日无新上榜")
        else:
            new_tbl = new_view.reset_index(drop=True)
            c_new = render_stock_table(
                new_tbl, key="szhs_new_tbl", height=360, searchable=False
            )
            if c_new and not clicked:
                clicked, clicked_list = c_new, _extract_stock_list(new_tbl)

    with st.expander(f"🔴 今日退榜 ({len(exit_view)} 只)", expanded=True):
        if exit_view.empty:
            st.info("今日无退榜")
        else:
            exit_tbl = exit_view.reset_index(drop=True)
            c_exit = render_stock_table(
                exit_tbl, key="szhs_exit_tbl", height=360, searchable=False
            )
            if c_exit and not clicked:
                clicked, clicked_list = c_exit, _extract_stock_list(exit_tbl)

    if clicked:
        _kline_dialog(
            con_id, db_path, clicked[0], clicked[1], selected_date,
            default_sub="RPS_SHORT", stock_list=clicked_list,
        )


# ---------------------------------------------------------------------------
# Module: 市场宽度（通达信二级行业）
# ---------------------------------------------------------------------------

def _render_trin(con_id: int, db_path: str, selected_date: str) -> None:
    """全市场 TRIN（阿姆斯指标）概览 + 走势。"""
    st.divider()
    st.subheader("TRIN（阿姆斯指标）")
    _mkt_map = {"全A": "ALL", "沪市": "SH", "深市": "SZ", "北交所": "BJ"}
    tc1, tc2 = st.columns([2, 3])
    mkt_label = tc1.radio("市场", list(_mkt_map), horizontal=True, key="trin_mkt")
    n_days = tc2.slider("走势天数", 20, 250, 120, step=10, key="trin_days")
    trin = load_trin_series(con_id, db_path, _mkt_map[mkt_label], selected_date, n_days)
    if trin.empty:
        st.info("market_trin_daily 暂无数据，请先运行每日更新或 `--init-history`")
        return

    last = trin.iloc[-1]
    prev = trin.iloc[-2] if len(trin) > 1 else None

    def _fmt(v) -> str:
        return "—" if pd.isna(v) else f"{v:.2f}"

    def _delta(col: str):
        if prev is None or pd.isna(last[col]) or pd.isna(prev[col]):
            return None
        return f"{last[col] - prev[col]:+.2f}"

    m1, m2, m3, m4, m5 = st.columns(5)
    # TRIN 越低越强：delta 颜色反转
    m1.metric("TRIN", _fmt(last["TRIN"]), _delta("TRIN"), delta_color="inverse")
    m2.metric("TRIN MA10", _fmt(last["TRIN MA10"]), _delta("TRIN MA10"), delta_color="inverse")
    m3.metric("Open-10 TRIN", _fmt(last["Open-10 TRIN"]), _delta("Open-10 TRIN"), delta_color="inverse")
    m4.metric("TRIN(成交额)", _fmt(last["TRIN(成交额)"]), _delta("TRIN(成交额)"), delta_color="inverse")
    m5.metric("涨 / 跌 / 平", f"{int(last['上涨家数'])} / {int(last['下跌家数'])} / {int(last['平盘家数'])}")
    st.caption(
        f"数据日期 {str(last['日期'])[:10]}。TRIN = (上涨家数/下跌家数) ÷ (上涨成交量/下跌成交量)。"
        "≈1 多空均衡；<1 资金集中流入上涨股（买方强）；>1 资金集中流向下跌股（卖方强）。"
        "单日 >2 常见于恐慌抛售（超卖），<0.5 常见于普涨亢奋（超买）；趋势判断看 MA10 / Open-10。"
    )

    chart = trin.set_index("日期")
    cc1, cc2 = st.columns(2)
    with cc1:
        st.caption("TRIN / MA10 / Open-10（1 为多空分界）")
        st.line_chart(chart[["TRIN", "TRIN MA10", "Open-10 TRIN"]], height=300)
    with cc2:
        st.caption("涨跌比（上涨家数 / 下跌家数）")
        st.bar_chart(chart[["涨跌比"]], height=300)


@st.cache_data(ttl=300)
def _load_market_radar_cfg() -> dict:
    from core.market_radar import DEFAULT_RADAR_CFG
    cfg_path = Path(__file__).parent.parent / "config" / "thresholds.yaml"
    try:
        import yaml
        with open(cfg_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        return {**DEFAULT_RADAR_CFG, **(raw.get("market_radar") or {})}
    except Exception:
        return dict(DEFAULT_RADAR_CFG)


@st.cache_data(ttl=1800)
def load_market_breadth_all(_con_id: int, db_path: str) -> pd.DataFrame:
    """加载全部 market_breadth_daily 日度择时宽度序列（按日期升序）。"""
    cur = get_con(db_path).cursor()
    try:
        df = cur.execute("SELECT * FROM market_breadth_daily ORDER BY trade_date").df()
        if not df.empty:
            df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@st.cache_data(ttl=300)
def load_radar_benchmark(_con_id: int, db_path: str) -> tuple[str, pd.DataFrame]:
    from core.market_radar import load_benchmark_series
    return load_benchmark_series(get_con(db_path))


@st.cache_data(ttl=1800)
def _load_gap_stress_snapshot(_con_id: int, db_path: str, target_date: str) -> pd.DataFrame:
    from core.market_radar import load_gap_stress_snapshot
    return load_gap_stress_snapshot(get_con(db_path), target_date)


@st.cache_data(ttl=1800)
def _load_dual_pioneer_pools(
    _con_id: int, db_path: str, target_date: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    from core.market_radar import load_dual_pioneer_pools
    return load_dual_pioneer_pools(get_con(db_path), target_date, db_path=db_path)


def _render_market_radar_tab(con_id: int, db_path: str) -> None:
    """Tab 1：全市场宽度全景图与 2026 双极值择时雷达。"""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    from core.market_radar import (
        calc_extreme_episodes,
        calc_first_dip_event_stats,
        calc_historical_rank,
        calc_ma50_bucket_odds,
        classify_radar_regime,
        detect_panic_divergence,
        find_similar_history_days,
        get_historical_extremes,
    )

    df_all = load_market_breadth_all(con_id, db_path)
    if df_all.empty:
        st.warning(
            "market_breadth_daily 暂无全市场择时宽度数据。"
            "请到 ⚙️ 数据管理 点击「📡 仅补算全市场择时宽度」或执行日常刷新 / 初始化历史。"
        )
        return

    radar_cfg = _load_market_radar_cfg()
    hist_start = str(radar_cfg.get("history_start_date") or "2005-01-01")
    min_elig_250 = int(radar_cfg.get("min_eligible_250", 500))
    df_modern = df_all[df_all["trade_date"] >= hist_start].reset_index(drop=True)
    if not df_modern.empty:
        df_all = df_modern

    dates_desc = df_all["trade_date"].iloc[::-1].tolist()
    if st.session_state.get("radar_date") not in dates_desc:
        st.session_state["radar_date"] = dates_desc[0]
    idx = dates_desc.index(st.session_state["radar_date"])

    c1, c2, c3, c4, c5, c6 = st.columns([0.85, 0.85, 1.8, 0.75, 1.35, 1.65])
    if c1.button("◀ 前一日", use_container_width=True, key="radar_prev",
                 disabled=idx >= len(dates_desc) - 1):
        st.session_state["radar_date"] = dates_desc[idx + 1]
        st.rerun()
    if c2.button("后一日 ▶", use_container_width=True, key="radar_next",
                 disabled=idx <= 0):
        st.session_state["radar_date"] = dates_desc[idx - 1]
        st.rerun()
    if c4.button("最新", use_container_width=True, key="radar_latest", disabled=idx == 0):
        st.session_state["radar_date"] = dates_desc[0]
        st.rerun()
    selected_date = c3.selectbox("日期", dates_desc, key="radar_date", label_visibility="collapsed")
    span_label = c5.selectbox(
        "全景窗口", ["近1年 (250日)", "近2年 (500日)", "近3年 (750日)", "全部历史"],
        index=1, key="radar_span", label_visibility="collapsed",
    )
    stat_scope_label = c6.selectbox(
        "统计基准期",
        ["2015-07 至今（现代口径）", "2005 至今（含2008极值）"],
        index=0,
        key="radar_stat_scope",
        label_visibility="collapsed",
    )

    # 统计基准期切片（若所选日期早于 2015-07 或库内无 2015-07 之后样本，自动回退全库）
    if stat_scope_label.startswith("2015-07") and selected_date >= "2015-07-01":
        _sub = df_all[df_all["trade_date"] >= "2015-07-01"].reset_index(drop=True)
        df_stat = _sub if not _sub.empty else df_all
        stat_scope_short = "2015-07 至今"
    else:
        df_stat = df_all
        stat_scope_short = f"{str(df_stat['trade_date'].iloc[0])[:7]} 至今"

    df_upto = df_all[df_all["trade_date"] <= selected_date].reset_index(drop=True)
    cur = df_upto.iloc[-1]
    prev = df_upto.iloc[-2] if len(df_upto) > 1 else None
    bench_label, bench_df = load_radar_benchmark(con_id, db_path)

    def _fmt_pct(v) -> str:
        return "—" if v is None or pd.isna(v) else f"{float(v):.1f}%"

    def _delta_pct(col: str) -> str | None:
        if prev is None or pd.isna(cur[col]) or pd.isna(prev[col]):
            return None
        return f"{float(cur[col]) - float(prev[col]):+.1f}%"

    # ── 顶部状态横幅 + 恐慌底背离提示 + 核心指标卡 ──────────────────────
    badge, level, desc = classify_radar_regime(cur, radar_cfg)
    if level == "extreme_low":
        st.error(f"**{badge}** — {desc}")
    elif level == "reversal":
        st.success(f"**{badge}** — {desc}")
    elif level in ("overheat", "extreme_hot"):
        st.warning(f"**{badge}** — {desc}")
    else:
        st.info(f"**{badge}** — {desc}")

    div_info = detect_panic_divergence(df_all, bench_df, selected_date)
    if div_info is not None:
        low_txt = "再创新低" if div_info["is_price_new_low"] else "二次探底"
        p_date = div_info["prior_price_low_date"]
        p_close = div_info["prior_price_low_close"]
        t_date = div_info["prior_date"]
        trough_ref = f"前恐慌谷底 {t_date}" if t_date != p_date else f"前低 {t_date}"
        st.success(
            f"**🟢 恐慌底背离（双底右侧特征）** — 基准指数（{bench_label}）{low_txt}"
            f"（{div_info['cur_close']} vs 前低 {p_date} 的 {p_close}），"
            f"但 250 日 NH-NL% 较{trough_ref}浅了 **+{div_info['shallow_diff']:.1f}pct**"
            f"（{div_info['cur_nhnl']:.1f}% vs {div_info['prior_nhnl']:.1f}%），"
            "符合「价格创新低、恐慌不创新低」的双底结构。"
        )

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("站上 MA50 占比", _fmt_pct(cur["pct_above_ma50"]), _delta_pct("pct_above_ma50"))
    nh_delta = None if pd.isna(cur["nh_nl_250_delta1d"]) else f"{float(cur['nh_nl_250_delta1d']):+.1f}pct"
    k2.metric("250日净新高 NH-NL%", _fmt_pct(cur["nh_nl_250_pct"]), nh_delta)
    k3.metric("强势股占比 (≥90%年高)", _fmt_pct(cur["strong_250_pct"]), _delta_pct("strong_250_pct"))
    k4.metric("二阶段趋势占比", _fmt_pct(cur["stage2_pct"]), _delta_pct("stage2_pct"))
    k5.metric(
        "有效样本 (全A / 满250日)",
        f"{int(cur['eligible_total'] or 0)} / {int(cur['eligible_250_total'] or 0)}",
    )

    rank_info = calc_historical_rank(df_stat, selected_date, min_eligible_250=min_elig_250)
    rank_parts: list[str] = []
    if rank_info["ma50_lower_days"] is not None:
        m_pct = rank_info["ma50_pct_rank"]
        if m_pct <= 25.0:
            m_desc = f"仅 **{rank_info['ma50_lower_days']}** 天更低"
        elif m_pct >= 75.0:
            m_desc = f"仅 **{rank_info['ma50_higher_days']}** 天更高"
        else:
            m_desc = f"有 **{rank_info['ma50_lower_days']}** 天更低"
        rank_parts.append(
            f"MA50 占比在 {stat_scope_short} 共 {rank_info['total_days']} 日中{m_desc}（{m_pct:.1f}% 分位）"
        )
    if rank_info["nhnl_lower_days"] is not None:
        n_pct = rank_info["nhnl_pct_rank"]
        if n_pct <= 25.0:
            n_desc = f"仅 **{rank_info['nhnl_lower_days']}** 天更惨"
        elif n_pct >= 75.0:
            n_desc = f"仅 **{rank_info['nhnl_higher_days']}** 天更强"
        else:
            n_desc = f"有 **{rank_info['nhnl_lower_days']}** 天更低"
        rank_parts.append(f"250日 NH-NL% {n_desc}（{n_pct:.1f}% 分位）")
    if rank_parts:
        st.caption("📍 历史排位：" + " ｜ ".join(rank_parts))

    st.caption(
        f"统计日期 {selected_date} · 沪深非 ST/非北交所分指标独立动态分母（MA50 满50日 / 强势股 满61日 / 二阶段与250日NH-NL 满251日，"
        f"比通达信统一 MA50>0 分母更精确，二阶段占比约高 1%~2%）；"
        f"当日 250 日新高 {int(cur['nh250_count'] or 0)} 只 / 新低 {int(cur['nl250_count'] or 0)} 只"
        f"（净差 {int(cur['nh_nl_250_diff'] or 0):+d}）。"
    )

    # ── 全景四联图（共享时间横轴）───────────────────────────────────────
    span_map = {"近1年 (250日)": 250, "近2年 (500日)": 500, "近3年 (750日)": 750, "全部历史": None}
    n_show = span_map[span_label]
    plot_df = df_upto.tail(n_show).reset_index(drop=True) if n_show else df_upto
    if not bench_df.empty:
        plot_df = plot_df.merge(bench_df[["trade_date", "close"]], on="trade_date", how="left")
    else:
        plot_df["close"] = np.nan

    x_dates = plot_df["trade_date"]
    fig = make_subplots(
        rows=4, cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.24, 0.22, 0.26, 0.28],
        subplot_titles=(
            f"① 基准走势：{bench_label}",
            "② 强势股占比 & 二阶段占比（%）",
            "③ 250日归一化净新高 NH-NL%（极值线 -50%）",
            "④ 四均线宽度：MA20 / MA50 / MA120 / MA250（%）",
        ),
    )

    if plot_df["close"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=x_dates, y=plot_df["close"], name=bench_label,
                mode="lines", line=dict(color="#1E293B", width=1.8),
            ),
            row=1, col=1,
        )

    fig.add_trace(
        go.Scatter(
            x=x_dates, y=plot_df["strong_250_pct"], name="强势股占比%",
            mode="lines", line=dict(color="#EF4444", width=1.8),
        ),
        row=2, col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=x_dates, y=plot_df["stage2_pct"], name="二阶段占比%",
            mode="lines", line=dict(color="#8B5CF6", width=1.5),
        ),
        row=2, col=1,
    )
    fig.add_hline(
        y=6.0, line_dash="dot", line_color="#16A34A", opacity=0.7, row=2, col=1,
        annotation_text="6% 冰点", annotation_position="top right",
        annotation_font=dict(size=10, color="#16A34A"),
    )
    fig.add_hline(
        y=20.0, line_dash="dot", line_color="#DC2626", opacity=0.7, row=2, col=1,
        annotation_text="20% 活跃", annotation_position="top right",
        annotation_font=dict(size=10, color="#DC2626"),
    )

    nh_vals = plot_df["nh_nl_250_pct"].fillna(0.0)
    bar_colors = ["#EF4444" if v >= 0 else "#10B981" for v in nh_vals]
    nh_custom = np.column_stack([
        plot_df["nh250_count"].fillna(0).astype(int),
        plot_df["nl250_count"].fillna(0).astype(int),
        plot_df["nh_nl_250_diff"].fillna(0).astype(int),
    ])
    fig.add_trace(
        go.Bar(
            x=x_dates, y=plot_df["nh_nl_250_pct"], name="250日NH-NL%",
            marker_color=bar_colors, opacity=0.85,
            customdata=nh_custom,
            hovertemplate="250日NH-NL%: %{y:.1f}% (新高 %{customdata[0]} / 新低 %{customdata[1]} / 净差 %{customdata[2]:+d})<extra></extra>",
        ),
        row=3, col=1,
    )
    db_pts = plot_df[(plot_df["is_double_break_same"] == 1) | (plot_df["is_double_break_3d"] == 1)]
    if not db_pts.empty:
        fig.add_trace(
            go.Scatter(
                x=db_pts["trade_date"], y=db_pts["nh_nl_250_pct"],
                name="双破极值共振",
                mode="markers",
                marker=dict(color="#F59E0B", size=8, symbol="diamond", line=dict(color="#78350F", width=1)),
            ),
            row=3, col=1,
        )
    nh_low = float(radar_cfg["nh_nl_extreme_low"])
    fig.add_hline(
        y=nh_low,
        line_dash="dash", line_color="#DC2626", opacity=0.75, row=3, col=1,
        annotation_text=f"{nh_low:g}% 极值", annotation_position="bottom right",
        annotation_font=dict(size=10, color="#DC2626"),
    )

    for col_name, lbl, clr, w in (
        ("pct_above_ma20", "MA20占比%", "#94A3B8", 1.2),
        ("pct_above_ma50", "MA50占比%", "#2563EB", 2.1),
        ("pct_above_ma120", "MA120占比%", "#F59E0B", 1.5),
        ("pct_above_ma250", "MA250占比%", "#10B981", 1.5),
    ):
        fig.add_trace(
            go.Scatter(
                x=x_dates, y=plot_df[col_name], name=lbl,
                mode="lines", line=dict(color=clr, width=w),
            ),
            row=4, col=1,
        )
    ma50_val = float(radar_cfg["ma50_value_zone"])
    ma50_hot = float(radar_cfg["ma50_overheat"])
    fig.add_hline(
        y=ma50_val, line_dash="dot", line_color="#16A34A", opacity=0.7, row=4, col=1,
        annotation_text=f"{ma50_val:g}% 极低", annotation_position="bottom right",
        annotation_font=dict(size=10, color="#16A34A"),
    )
    fig.add_hline(
        y=25.0, line_dash="dot", line_color="#64748B", opacity=0.5, row=4, col=1,
        annotation_text="25% 低位", annotation_position="top right",
        annotation_font=dict(size=10, color="#64748B"),
    )
    fig.add_hline(
        y=ma50_hot, line_dash="dot", line_color="#DC2626", opacity=0.7, row=4, col=1,
        annotation_text=f"{ma50_hot:g}% 过热", annotation_position="top right",
        annotation_font=dict(size=10, color="#DC2626"),
    )

    fig.update_layout(
        height=800,
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.05, xanchor="left", x=0),
        margin=dict(l=48, r=20, t=82, b=30),
    )
    apply_plotly_theme(fig)
    fig.update_xaxes(type="category", nticks=10)
    st.plotly_chart(fig, use_container_width=True)

    st.divider()

    # ── 底部左右卡片：历史赔率 & 相似日 | 次日低开缓冲压力推演 ──────────
    left_col, right_col = st.columns([1.35, 1.0])

    with left_col:
        st.markdown(f"##### 📊 MA50 占比五档历史赔率表（{stat_scope_short}）")
        odds_df = calc_ma50_bucket_odds(
            df_stat, bench_df,
            min_eligible_250=min_elig_250,
            current_ma50=cur.get("pct_above_ma50"),
        )
        if odds_df.empty:
            st.info("历史样本或基准数据不足，暂无法统计五档赔率。")
        else:
            st.dataframe(odds_df, use_container_width=True, hide_index=True)

        dip_th = float(radar_cfg.get("ma50_value_zone", 10.0))
        dip_stats = calc_first_dip_event_stats(
            df_stat, bench_df, threshold=dip_th, min_eligible_250=min_elig_250
        )
        if dip_stats["event_count"] > 0 and dip_stats["win_rate_60d"] is not None:
            matured_txt = (
                f"（其中 {dip_stats['valid_60d']} 次满 60 日）"
                if dip_stats["valid_60d"] < dip_stats["event_count"]
                else ""
            )
            loss_yr_txt = (
                f"；60日亏损年份：{', '.join(dip_stats['loss_years_60d'])}"
                if dip_stats["loss_years_60d"]
                else "；60日无亏损年份"
            )
            st.caption(
                f"📌 独立事件统计（去重）：共 **{dip_stats['event_count']}** 次「首次跌破 {dip_th:g}%」{matured_txt}"
                f"→ 后 60 日胜率 **{dip_stats['win_rate_60d']:.1f}%**、均值 **{dip_stats['avg_ret_60d']:+.2f}%**"
                f"{loss_yr_txt}。（极低区 = 高赔率区域，不等于精确见底）"
            )
        elif dip_stats["event_count"] > 0 and dip_stats["win_rate_20d"] is not None:
            st.caption(
                f"📌 独立事件统计（去重）：共 **{dip_stats['event_count']}** 次「首次跌破 {dip_th:g}%」"
                f"（满 20 日 {dip_stats['valid_20d']} 次）→ 后 20 日胜率 **{dip_stats['win_rate_20d']:.1f}%**、"
                f"均值 **{dip_stats['avg_ret_20d']:+.2f}%**。（极低区 = 高赔率区域，不等于精确见底）"
            )

        st.markdown(f"##### 🔎 Top-5 历史最相似日及前瞻表现（{stat_scope_short}）")
        sim_df = find_similar_history_days(
            df_stat, bench_df, selected_date,
            top_n=5, exclude_recent=15, min_eligible_250=min_elig_250,
        )
        if sim_df.empty:
            st.info("历史样本不足（需距今超过 15 个交易日且具备有效 250 日宽度）。")
        else:
            st.dataframe(sim_df, use_container_width=True, hide_index=True)
            st.caption(f"前瞻收益率基准：{bench_label}（已自动排除距 {selected_date} 近 15 个交易日内的重叠样本）。")

    with right_col:
        st.markdown("##### 🛡️ 盘后次日低开缓冲分布压力推演")
        custom_gap = st.slider(
            "自定义情景涨跌幅 (%)",
            min_value=-10.0, max_value=5.0, value=-5.0, step=0.5,
            key="radar_custom_gap",
        )
        base_gaps = [float(g) for g in radar_cfg.get("gap_scenarios_pct", [-1.5, -2.5, -3.5])]
        all_gaps = tuple(sorted(set(base_gaps + [float(custom_gap)]), reverse=True))
        from core.market_radar import eval_gap_stress_from_snapshot
        snap_df = _load_gap_stress_snapshot(con_id, db_path, selected_date)
        stress_df = eval_gap_stress_from_snapshot(snap_df, gap_pcts=all_gaps, cfg=radar_cfg)
        if stress_df.empty:
            st.info(f"{selected_date} 暂无可用于次日缓冲推演的个股快照。")
        else:
            show_stress = stress_df[
                ["假设涨跌幅", "预估MA50占比%", "预估250日NH-NL%", "nh250_count", "nl250_count", "极值触发预判"]
            ].rename(columns={"nh250_count": "预估新高数", "nl250_count": "预估新低数"})
            st.dataframe(show_stress, use_container_width=True, hide_index=True)
            st.caption(
                f"基于 {selected_date} 收盘精确恒等式 `c_next > sum49_close / 49.0` 推算次日全市场同步涨跌后的宽度落点"
                f"（双破阈值：MA50<{radar_cfg['ma50_extreme_low']:g}% 且 NH-NL%<{radar_cfg['nh_nl_extreme_low']:g}%）。"
            )

    # ── 底部扩展区：历史极值段聚合复盘 & 历史最惨 Top-10 排行榜 ──────────
    st.divider()
    st.markdown(f"##### 📜 历史极值段聚合复盘与极端 Top-10 排行（{stat_scope_short}）")
    ep_tab1, ep_tab2, ep_tab3 = st.tabs([
        "🔴 双破极值段（3日滚动共振）",
        f"🟡 单指标 MA50 < {radar_cfg['ma50_extreme_low']:g}% 极值段",
        "🏆 历史最惨 Top-10 交易日",
    ])
    with ep_tab1:
        ep_db = calc_extreme_episodes(
            df_stat, bench_df, mode="double_3d", cfg=radar_cfg, min_eligible_250=min_elig_250
        )
        if ep_db.empty:
            st.info(f"{stat_scope_short} 内暂无双破极值共振段。")
        else:
            st.dataframe(ep_db, use_container_width=True, hide_index=True)
            st.caption("将间隔 ≤ 5 个交易日的双破共振日自动归并为独立历史段；后 10/20/60 日收益按每段起始日测算（重叠首日通常非精确底，底常落在第 3~7 天）。")
    with ep_tab2:
        ep_ma = calc_extreme_episodes(
            df_stat, bench_df, mode="ma50_low", cfg=radar_cfg, min_eligible_250=min_elig_250
        )
        if ep_ma.empty:
            st.info(f"{stat_scope_short} 内暂无 MA50 < {radar_cfg['ma50_extreme_low']:g}% 极值段。")
        else:
            st.dataframe(ep_ma, use_container_width=True, hide_index=True)
            st.caption("单看 MA50 占比极低时，需对照「NH-NL最低%」：若 NH-NL 未同步跌破极值线，往往只是下跌中继而非恐慌出清。")
    with ep_tab3:
        ex1, ex2 = st.columns(2)
        with ex1:
            st.markdown("**250日 NH-NL% 最惨 Top-10**")
            ext_nh = get_historical_extremes(
                df_stat, bench_df, col="nh_nl_250_pct", top_n=10, min_eligible_250=min_elig_250
            )
            if ext_nh.empty:
                st.info("暂无数据")
            else:
                st.dataframe(ext_nh, use_container_width=True, hide_index=True)
        with ex2:
            st.markdown("**MA50 占比最低 Top-10**")
            ext_ma = get_historical_extremes(
                df_stat, bench_df, col="pct_above_ma50", top_n=10, min_eligible_250=min_elig_250
            )
            if ext_ma.empty:
                st.info("暂无数据")
            else:
                st.dataframe(ext_ma, use_container_width=True, hide_index=True)

    # ── 底部扩展区 2：新老双先手池（依赖 dragon-engine Feed，离线自动降级） ──
    st.divider()
    st.markdown(f"##### 🧭 冰点/蓄势新老双先手池（{selected_date} · 叙事主线 × 技术形态正交）")
    pool_a, pool_b = _load_dual_pioneer_pools(con_id, db_path, selected_date)
    pool_clicked = None
    pool_list: list[tuple[str, str]] = []
    p_col1, p_col2 = st.columns(2)
    with p_col1:
        st.markdown("**🔥 池 A：老主线休眠二波池（曾强主线 + 回踩收敛）**")
        if pool_a.empty:
            st.caption("当日暂无命中标的（或尚未同步 dragon-engine Feed）。")
        else:
            pa_tbl = pool_a.reset_index(drop=True)
            c_pa = render_stock_table(pa_tbl, key="radar_pool_a_tbl", height=360, searchable=False)
            if c_pa and not pool_clicked:
                pool_clicked, pool_list = c_pa, _extract_stock_list(pa_tbl)
    with p_col2:
        st.markdown("**⚡ 池 B：冰点逆势新破局池（1波破局/混沌 + 口袋支点/月反/新强）**")
        if pool_b.empty:
            st.caption("当日暂无命中标的（或尚未同步 dragon-engine Feed）。")
        else:
            pb_tbl = pool_b.reset_index(drop=True)
            c_pb = render_stock_table(pb_tbl, key="radar_pool_b_tbl", height=360, searchable=False)
            if c_pb and not pool_clicked:
                pool_clicked, pool_list = c_pb, _extract_stock_list(pb_tbl)
    if pool_clicked:
        _kline_dialog(
            con_id, db_path, pool_clicked[0], pool_clicked[1], selected_date, stock_list=pool_list
        )


def _coolwarm_hex(val: float, *, reverse: bool = False) -> str:
    """纯 Python 近似 Moreland coolwarm 色阶（替代 ~110MB matplotlib 依赖）。"""
    if val is None or np.isnan(val):
        return "#f7f7f7"
    t = max(0.0, min(1.0, float(val)))
    if reverse:
        t = 1.0 - t
    # 蓝 (#3b4cc0) -> 浅灰 (#f7f7f7) -> 红 (#b40426)
    if t <= 0.5:
        u = t * 2.0
        r = round(0x3B + (0xF7 - 0x3B) * u)
        g = round(0x4C + (0xF7 - 0x4C) * u)
        b = round(0xC0 + (0xF7 - 0xC0) * u)
    else:
        u = (t - 0.5) * 2.0
        r = round(0xF7 + (0xB4 - 0xF7) * u)
        g = round(0xF7 + (0x04 - 0xF7) * u)
        b = round(0xF7 + (0x26 - 0xF7) * u)
    return f"#{r:02x}{g:02x}{b:02x}"


def _render_industry_breadth_tab(con_id: int, db_path: str) -> None:
    import datetime
    import streamlit.components.v1 as components

    dates = load_breadth_dates(con_id, db_path)
    if not dates:
        st.warning("block_breadth_daily 暂无数据，请先运行 `--init-history`")
        return

    date_objs = sorted({datetime.date.fromisoformat(d) for d in dates})
    min_d, max_d = date_objs[0], date_objs[-1]
    date_set = {d.isoformat() for d in date_objs}

    # ── 顶部控件行 ─────────────────────────────────────────────────────
    tc1, tc2 = st.columns([2, 3])
    picked = tc1.date_input(
        "日期", value=max_d, min_value=min_d, max_value=max_d, key="bw_date",
    )
    # 若选中日期不在数据中，向前找最近有效日期
    selected_date = picked.isoformat()
    if selected_date not in date_set:
        valid = [d for d in sorted(date_set) if d <= selected_date]
        selected_date = valid[-1] if valid else sorted(date_set)[-1]

    hm_metric = tc2.selectbox(
        "热力表指标", ["MA20占比", "NH-NL", "HL指数MA10", "HL指数", "新高", "新低"],
        index=0, key="bw_hm_metric",
    )

    # ── 全市场统计概览 ─────────────────────────────────────────────────
    df = load_breadth_l2(con_id, db_path, selected_date)
    if df.empty:
        st.info(f"{selected_date} 暂无市场宽度数据")
        return

    total_members = int(df["成员数"].sum())
    total_nh      = int(df["新高"].sum())
    total_nl      = int(df["新低"].sum())
    total_above   = int(df["MA20上方家数"].sum())
    mkt_ma20 = total_above / total_members * 100 if total_members else 0
    mkt_hl   = total_nh / (total_nh + total_nl) * 100 if (total_nh + total_nl) else 0

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("二级行业数", len(df))
    m2.metric("全市场新高", total_nh)
    m3.metric("全市场新低", total_nl)
    m4.metric("全市场 NH-NL", total_nh - total_nl)
    m5.metric("全市场 MA20 宽度", f"{mkt_ma20:.1f}%")
    st.caption(f"全市场 High-Low Index ≈ {mkt_hl:.1f}")

    _render_trin(con_id, db_path, selected_date)

    st.divider()

    # ── 热力表（统计下方）─────────────────────────────────────────────
    pivot = load_breadth_heatmap(con_id, db_path, hm_metric, end_date=selected_date)
    if not pivot.empty:
        t = pivot.T
        t.columns = [d[5:] for d in t.columns]
        rev_cmap = (hm_metric == "新低")
        vals = t.values.astype(float)
        colors = []
        for ci in range(vals.shape[1]):
            col = vals[:, ci]
            vmin, vmax = np.nanmin(col), np.nanmax(col)
            denom = vmax - vmin if vmax > vmin else 1.0
            normed = (col - vmin) / denom
            colors.append([_coolwarm_hex(float(v), reverse=rev_cmap) for v in normed])
        colors_t = [[colors[ci][ri] for ci in range(len(colors))] for ri in range(len(t))]

        rows_json   = json.dumps(t.index.tolist())
        cols_json   = json.dumps(t.columns.tolist())
        vals_json   = json.dumps([[int(v) if not np.isnan(v) else None for v in row] for row in vals])
        colors_json = json.dumps(colors_t)
        n_rows = len(t)
        hdr_h, row_h = 70, 18
        total_h = hdr_h + n_rows * row_h + 20

        html = f"""
<style>
  #hm-wrap {{font-family:monospace;font-size:10px;width:100%;overflow:hidden}}
  #hm-table {{border-collapse:collapse;width:100%}}
  #hm-table td {{padding:0 3px;line-height:{row_h}px;height:{row_h}px;text-align:center;white-space:nowrap;cursor:default}}
  #hm-table th.idx {{padding:0 4px;text-align:left;vertical-align:bottom;white-space:nowrap;height:{hdr_h}px}}
  #hm-table th.col-hdr {{height:{hdr_h}px;padding:0;vertical-align:bottom;text-align:left;cursor:pointer;white-space:nowrap}}
  #hm-table th.col-hdr div {{transform:rotate(-45deg);transform-origin:left bottom;width:1.5em;margin-left:8px;padding-bottom:2px}}
  #hm-table th.col-hdr.asc::after  {{content:" ▲";font-size:8px}}
  #hm-table th.col-hdr.desc::after {{content:" ▼";font-size:8px}}
  #hm-table tr:hover td {{outline:1px solid #888}}
</style>
<div id="hm-wrap"><table id="hm-table"><thead><tr id="hdr-row"></tr></thead><tbody id="body"></tbody></table></div>
<script>
(function(){{
  const rows   = {rows_json};
  const cols   = {cols_json};
  const vals   = {vals_json};
  const colors = {colors_json};
  let sortCol = cols.length - 1;
  let sortAsc = true;
  function contrast(hex) {{
    const r=parseInt(hex.slice(1,3),16), g=parseInt(hex.slice(3,5),16), b=parseInt(hex.slice(5,7),16);
    return (0.299*r + 0.587*g + 0.114*b) / 255 > 0.55 ? '#000' : '#fff';
  }}
  function render() {{
    const hdr = document.getElementById('hdr-row');
    hdr.innerHTML = '';
    const th0 = document.createElement('th');
    th0.className = 'idx';
    hdr.appendChild(th0);
    cols.forEach((c, ci) => {{
      const th = document.createElement('th');
      th.className = 'col-hdr' + (ci===sortCol ? (sortAsc?' asc':' desc') : '');
      th.innerHTML = '<div>' + c + '</div>';
      th.onclick = () => {{
        if (sortCol === ci) {{ sortAsc = !sortAsc; }}
        else {{ sortCol = ci; sortAsc = true; }}
        render();
      }};
      hdr.appendChild(th);
    }});
    const order = rows.map((_, i) => i).sort((a, b) => {{
      const av = vals[a][sortCol], bv = vals[b][sortCol];
      if (av===null && bv===null) return 0;
      if (av===null) return 1;
      if (bv===null) return -1;
      return sortAsc ? av - bv : bv - av;
    }});
    const tbody = document.getElementById('body');
    tbody.innerHTML = '';
    order.forEach(ri => {{
      const tr = document.createElement('tr');
      const td0 = document.createElement('td');
      td0.style.textAlign = 'left';
      td0.textContent = rows[ri];
      tr.appendChild(td0);
      vals[ri].forEach((v, ci) => {{
        const td = document.createElement('td');
        td.style.background = colors[ri][ci];
        td.style.color = contrast(colors[ri][ci]);
        td.textContent = v === null ? '' : v;
        tr.appendChild(td);
      }});
      tbody.appendChild(tr);
    }});
  }}
  render();
}})();
</script>
"""
        components.html(html, height=total_h, scrolling=False)

    st.divider()

    # ── 行业明细表 ─────────────────────────────────────────────────────
    metric_choice = st.selectbox(
        "明细排序", ["MA20占比", "NH-NL", "HL指数MA10", "新高", "新低"],
        index=0, key="bw_metric",
    )
    st.dataframe(
        df.sort_values(metric_choice, ascending=False).reset_index(drop=True),
        use_container_width=True,
        height=480,
        column_config=_BREADTH_COL_CFG,
        hide_index=True,
    )
    csv = df.to_csv(index=False, encoding="utf-8-sig")
    st.download_button("下载 CSV", data=csv,
                       file_name=f"breadth_l2_{selected_date}.csv", mime="text/csv")

    st.divider()

    # ── 单行业时间序列 ─────────────────────────────────────────────────
    st.subheader("行业宽度走势")
    industries = df.sort_values("MA20占比", ascending=False)["行业"].tolist()
    sel = st.selectbox("选择二级行业", industries, index=0, key="bw_series")
    series = load_breadth_series(con_id, db_path, sel)
    if series.empty:
        st.info("无走势数据")
        return

    series = series.set_index("日期")
    cc1, cc2 = st.columns(2)
    with cc1:
        st.caption("HL指数 / HL指数MA10 / MA20占比")
        st.line_chart(series[["HL指数", "HL指数MA10", "MA20占比"]], height=300)
    with cc2:
        st.caption("NH-NL（新高 - 新低）")
        st.bar_chart(series[["NH-NL"]], height=300)


def render_breadth(con_id: int, db_path: str) -> None:
    view = st.radio(
        "市场宽度视图",
        [
            "📡 择时雷达与大盘全景图",
            "🔥 二级行业宽度与板块效应热力表",
        ],
        horizontal=True,
        label_visibility="collapsed",
        key="bw_active_view",
    )
    if view == "📡 择时雷达与大盘全景图":
        _render_market_radar_tab(con_id, db_path)
    else:
        _render_industry_breadth_tab(con_id, db_path)


# ---------------------------------------------------------------------------
# 自选 RPS 筛选
# ---------------------------------------------------------------------------

@st.cache_data(ttl=1800)
def load_screen_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    rows = con.execute(
        "SELECT DISTINCT trade_date FROM rps_stock_daily ORDER BY trade_date DESC LIMIT 120"
    ).fetchall()
    return [str(r[0]) for r in rows]


@st.cache_data(ttl=1800)
def load_screen(
    _con_id: int, db_path: str, trade_date: str,
    rps50_min: float, rps120_min: float, rps250_min: float,
    hhv_ratio_min: float, mode: str,
) -> pd.DataFrame:
    con = get_con(db_path)
    if mode == "strict":
        where = (
            f"r.rps50 >= {rps50_min} AND r.rps120 >= {rps120_min} "
            f"AND r.rps250 >= {rps250_min} AND r.h_div_hhv150 >= {hhv_ratio_min}"
        )
        hhv_col = "r.h_div_hhv150 AS 近高比150"
    else:
        where = (
            f"(r.rps50 >= {rps50_min} OR r.rps120 >= {rps120_min} OR r.rps250 >= {rps250_min}) "
            f"AND r.h_div_hhv250 >= {hhv_ratio_min}"
        )
        hhv_col = "r.h_div_hhv250 AS 近高比250"
    sql = f"""
        SELECT r.symbol, n.name AS 名称,
               ROUND(r.rps50,2)  AS rps50,
               ROUND(r.rps120,2) AS rps120,
               ROUND(r.rps250,2) AS rps250,
               {hhv_col},
               ROUND(r.close_bfq,2) AS 现价,
               ROUND(r.change_pct,2) AS 涨跌幅,
               ROUND(r.floatmv/1e8,1) AS 流通市值亿,
               ROUND(r.turnover,2) AS 换手率,
               (s.symbol IS NOT NULL) AS 在榜
        FROM rps_stock_daily r
        JOIN raw_symbol_name n ON n.symbol = r.symbol
        LEFT JOIN sanxianhong_daily s
               ON s.symbol = r.symbol AND s.trade_date = r.trade_date
              AND s.formula_version = $2
        WHERE r.trade_date = $1 AND {where}
          AND n.name NOT LIKE '%ST%' AND n.name NOT LIKE '%退%'
        ORDER BY 在榜 DESC, r.rps50 DESC
    """
    return con.execute(sql, [trade_date, mode]).df()


@st.cache_data(ttl=1800)
def load_board_only(
    _con_id: int, db_path: str, trade_date: str,
    rps50_min: float, rps120_min: float, rps250_min: float,
    hhv_ratio_min: float, mode: str,
) -> pd.DataFrame:
    """榜单有、但不满足自选条件的股票。"""
    con = get_con(db_path)
    if mode == "strict":
        not_where = (
            f"NOT (r.rps50 >= {rps50_min} AND r.rps120 >= {rps120_min} "
            f"AND r.rps250 >= {rps250_min} AND r.h_div_hhv150 >= {hhv_ratio_min})"
        )
        hhv_col = "r.h_div_hhv150 AS 近高比150"
    else:
        not_where = (
            f"NOT ((r.rps50 >= {rps50_min} OR r.rps120 >= {rps120_min} OR r.rps250 >= {rps250_min}) "
            f"AND r.h_div_hhv250 >= {hhv_ratio_min})"
        )
        hhv_col = "r.h_div_hhv250 AS 近高比250"
    sql = f"""
        SELECT r.symbol, s.name AS 名称,
               ROUND(r.rps50,2)  AS rps50,
               ROUND(r.rps120,2) AS rps120,
               ROUND(r.rps250,2) AS rps250,
               {hhv_col},
               ROUND(r.close_bfq,2) AS 现价,
               ROUND(r.change_pct,2) AS 涨跌幅,
               ROUND(r.floatmv/1e8,1) AS 流通市值亿,
               ROUND(r.turnover,2) AS 换手率
        FROM sanxianhong_daily s
        JOIN rps_stock_daily r ON r.symbol = s.symbol AND r.trade_date = s.trade_date
        WHERE s.trade_date = $1 AND s.formula_version = $2
          AND {not_where}
        ORDER BY r.rps50 DESC
    """
    return con.execute(sql, [trade_date, mode]).df()


def render_screen(con_id: int, db_path: str) -> None:
    dates = load_screen_dates(con_id, db_path)
    if not dates:
        st.warning("rps_stock_daily 暂无数据，请先运行 `--init-history`")
        return

    # ── 控件行 ────────────────────────────────────────────────────────
    c1, c2 = st.columns([2, 1])
    selected_date = c1.selectbox("日期", dates, index=0, key="sc_date")
    mode = c2.radio("模式", ["strict", "loose"], horizontal=True, key="sc_mode")

    st.divider()
    s1, s2, s3, s4, s5 = st.columns(5)
    rps50_min  = s1.number_input("RPS50 ≥",  min_value=0.0, max_value=99.0, value=90.0, step=0.1, format="%.1f", key="sc_rps50")
    rps120_min = s2.number_input("RPS120 ≥", min_value=0.0, max_value=99.0, value=93.0, step=0.1, format="%.1f", key="sc_rps120")
    rps250_min = s3.number_input("RPS250 ≥", min_value=0.0, max_value=99.0, value=95.0, step=0.1, format="%.1f", key="sc_rps250")
    hhv_min    = s4.number_input("近高比 ≥", min_value=0.0, max_value=1.0,  value=0.85, step=0.01, format="%.2f", key="sc_hhv")
    run        = s5.button("查询", type="primary", use_container_width=True, key="sc_run")

    # ── 结果分组显示 ──────────────────────────────────────────────────
    if run:
        df = load_screen(con_id, db_path, selected_date,
                         float(rps50_min), float(rps120_min), float(rps250_min),
                         float(hhv_min), mode)
        df_board_only = load_board_only(con_id, db_path, selected_date,
                                        float(rps50_min), float(rps120_min), float(rps250_min),
                                        float(hhv_min), mode)
        st.session_state["sc_result"] = df
        st.session_state["sc_board_only"] = df_board_only

    df = st.session_state.get("sc_result")
    df_board_only = st.session_state.get("sc_board_only", pd.DataFrame())
    if df is not None:
        cols = [c for c in df.columns if c != "在榜"]
        on_board  = df[df["在榜"] == True][cols].reset_index(drop=True)
        off_board = df[df["在榜"] == False][cols].reset_index(drop=True)

        t1, t2, t3 = st.tabs([
            f"自选 ∩ 在榜 ({len(on_board)})",
            f"自选独有 ({len(off_board)})",
            f"榜单独有 ({len(df_board_only)})",
        ])
        sc_clicked = None
        sc_list: list[tuple[str, str]] = []
        with t1:
            if on_board.empty:
                st.info("无")
            else:
                c_on = render_stock_table(on_board, key="sc_on_tbl", height=520)
                if c_on and not sc_clicked:
                    sc_clicked, sc_list = c_on, _extract_stock_list(on_board)
        with t2:
            if off_board.empty:
                st.info("无")
            else:
                c_off = render_stock_table(off_board, key="sc_off_tbl", height=520)
                if c_off and not sc_clicked:
                    sc_clicked, sc_list = c_off, _extract_stock_list(off_board)
        with t3:
            if df_board_only.empty:
                st.info("无")
            else:
                bd_tbl = df_board_only.reset_index(drop=True)
                c_bd = render_stock_table(
                    bd_tbl, key="sc_board_tbl", height=520
                )
                if c_bd and not sc_clicked:
                    sc_clicked, sc_list = c_bd, _extract_stock_list(bd_tbl)
        if sc_clicked:
            _kline_dialog(
                con_id, db_path, sc_clicked[0], sc_clicked[1], selected_date, stock_list=sc_list
            )


# ---------------------------------------------------------------------------
# 成交额分布（即时查 raw_basic_daily）
# ---------------------------------------------------------------------------

# 成交额分桶（单位：亿元），(下界, 上界或None, 标签)
_AMT_BUCKETS = [
    (0,    0.5,  "<0.5亿"),
    (0.5,  1,    "0.5-1亿"),
    (1,    2,    "1-2亿"),
    (2,    3,    "2-3亿"),
    (3,    5,    "3-5亿"),
    (5,    10,   "5-10亿"),
    (10,   20,   "10-20亿"),
    (20,   50,   "20-50亿"),
    (50,   None, ">50亿"),
]


@st.cache_data(ttl=1800)
def load_turnover_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    rows = con.execute(
        """
        SELECT DISTINCT date
        FROM raw_kline_daily
        WHERE date >= (SELECT MAX(date) FROM raw_kline_daily) - INTERVAL 220 DAY
        ORDER BY date DESC
        LIMIT 120
        """
    ).fetchall()
    return [str(r[0]) for r in rows]


@st.cache_data(ttl=1800)
def load_turnover_values(_con_id: int, db_path: str, trade_date: str) -> np.ndarray:
    """当天所有股票成交额（亿），用于对数分布与分位数分析。"""
    con = get_con(db_path)
    rows = con.execute("""
        SELECT k.amount / 1e8 AS amt_yi
        FROM raw_kline_daily k
        JOIN stock_pool sp ON sp.symbol = k.symbol
        WHERE k.date = $1 AND k.amount > 0
        ORDER BY amt_yi
    """, [trade_date]).fetchall()
    return np.array([r[0] for r in rows], dtype=float)


@st.cache_data(ttl=1800)
def load_active_stocks(_con_id: int, db_path: str, trade_date: str,
                       min_amt_yi: float) -> pd.DataFrame:
    """成交额 ≥ 门槛的股票清单，交叉 RPS（若已计算）。"""
    con = get_con(db_path)
    sql = """
        SELECT k.symbol AS 代码,
               sp.name   AS 名称,
               ROUND(k.amount / 1e8, 2) AS 成交额亿,
               ROUND(r.rps50, 1)  AS rps50,
               ROUND(r.rps120, 1) AS rps120,
               ROUND(r.rps250, 1) AS rps250,
               ROUND(r.change_pct, 2) AS 涨跌幅,
               ROUND(r.close_bfq, 2)  AS 现价,
               ROUND(r.floatmv / 1e8, 1) AS 流通市值亿
        FROM raw_kline_daily k
        JOIN stock_pool sp ON sp.symbol = k.symbol
        LEFT JOIN rps_stock_daily r
               ON r.symbol = k.symbol AND r.trade_date = k.date
        WHERE k.date = $1 AND k.amount / 1e8 >= $2
        ORDER BY k.amount DESC
    """
    return con.execute(sql, [trade_date, min_amt_yi]).df()


@st.cache_data(ttl=300)
def load_kline(_con_id: int, db_path: str, symbol: str, end_date: str,
               days: int = 500) -> pd.DataFrame:
    """前复权日K + 量额 + RPS + 20日IQR放量上界（截止 end_date 往前 days 个交易日）。"""
    con = get_con(db_path)
    rps_cols = _table_columns(con, "rps_stock_daily")
    if "amt_iqr_upper_tukey" in rps_cols and "amt_iqr_upper" in rps_cols:
        iqr_expr = "COALESCE(r.amt_iqr_upper_tukey, r.amt_iqr_upper)"
    elif "amt_iqr_upper" in rps_cols:
        iqr_expr = "r.amt_iqr_upper"
    else:
        iqr_expr = "NULL::DOUBLE"
    try:
        return con.execute(f"""
            SELECT
                q.date,
                q.open, q.high, q.low, q.close,
                k.volume,
                k.amount,
                r.rps5, r.rps10, r.rps20,
                r.rps50, r.rps120, r.rps250,
                {iqr_expr} AS amt_iqr_upper
            FROM v_stock_qfq q
            LEFT JOIN raw_kline_daily k
                   ON k.symbol = q.symbol AND k.date = q.date
            LEFT JOIN rps_stock_daily r
                   ON r.symbol = q.symbol AND r.trade_date = q.date
            WHERE q.symbol = $1 AND q.date <= $2
            ORDER BY q.date DESC LIMIT $3
        """, [symbol, end_date, days]).df().iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


def _extract_stock_list(
    df: pd.DataFrame,
    symbol_col: str = "代码",
    name_col: str = "名称",
) -> list[tuple[str, str]]:
    """从榜单 DataFrame 按当前展示顺序提取去重后的 [(symbol, name), ...]，供 K 线弹窗连续切换。"""
    if df is None or df.empty or symbol_col not in df.columns:
        return []
    syms = df[symbol_col].tolist()
    names = df[name_col].tolist() if name_col in df.columns else [""] * len(syms)
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for s, n in zip(syms, names):
        s_str = "" if pd.isna(s) else str(s).strip()
        if not s_str or s_str in seen:
            continue
        seen.add(s_str)
        n_str = "" if pd.isna(n) else str(n).strip()
        out.append((s_str, n_str))
    return out


@st.dialog("K 线（前复权 · KLineChart）", width="large")
def _kline_dialog(
    con_id: int,
    db_path: str,
    symbol: str,
    name: str,
    end_date: str,
    default_sub: str = "RPS_LONG",
    stock_list: list[tuple[str, str]] | None = None,
):
    import streamlit.components.v1 as components
    from ui.kline_widget import build_kline_html

    items: list[tuple[str, str]] = []
    seen_s: set[str] = set()
    for s, n in (stock_list or []):
        s_str = str(s).strip()
        if s_str and s_str not in seen_s:
            seen_s.add(s_str)
            items.append((s_str, str(n or "").strip()))
    if symbol not in seen_s:
        items.insert(0, (symbol, name))

    cur_sym, cur_name = symbol, name
    if len(items) > 1:
        total = len(items)
        open_sig = (symbol, end_date, default_sub, tuple(s for s, _ in items))
        if st.session_state.get("_kline_open_sig") != open_sig:
            init_idx = next((i for i, (s, _) in enumerate(items) if s == symbol), 0)
            st.session_state["_kline_open_sig"] = open_sig
            st.session_state["_kline_idx"] = init_idx
            st.session_state["_kline_sel_idx"] = init_idx

        cur_idx = max(0, min(total - 1, int(st.session_state.get("_kline_idx", 0))))
        st.session_state["_kline_idx"] = cur_idx
        if st.session_state.get("_kline_sel_idx") != cur_idx:
            st.session_state["_kline_sel_idx"] = cur_idx

        def _step(delta: int) -> None:
            new_i = max(0, min(total - 1, int(st.session_state.get("_kline_idx", 0)) + delta))
            st.session_state["_kline_idx"] = new_i
            st.session_state["_kline_sel_idx"] = new_i

        def _on_sel() -> None:
            st.session_state["_kline_idx"] = int(st.session_state.get("_kline_sel_idx", 0))

        nc1, nc2, nc3 = st.columns([1.0, 3.2, 1.0])
        nc1.button(
            "⬅️ 上一只",
            use_container_width=True,
            disabled=(cur_idx <= 0),
            on_click=_step,
            args=(-1,),
            key="_kline_prev_btn",
        )
        nc2.selectbox(
            "切换个股",
            options=list(range(total)),
            format_func=lambda i: f"{i + 1}/{total} · {items[i][0]} {items[i][1]}".strip(),
            label_visibility="collapsed",
            key="_kline_sel_idx",
            on_change=_on_sel,
        )
        nc3.button(
            "下一只 ➡️",
            use_container_width=True,
            disabled=(cur_idx >= total - 1),
            on_click=_step,
            args=(1,),
            key="_kline_next_btn",
        )
        cur_sym, cur_name = items[cur_idx]

    daily = load_kline(con_id, db_path, cur_sym, end_date, days=500)
    if daily.empty:
        st.info(f"{cur_sym} {cur_name} 无 K 线数据")
        return
    html = build_kline_html(
        daily, cur_sym, cur_name, height=480, default_sub=default_sub
    )
    components.html(html, height=486, scrolling=False)


@st.cache_data(ttl=1800)
def load_knee_trend(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """最近 60 个交易日的拐点门槛走势（读 active_threshold_daily，需先刷新）。"""
    con = get_con(db_path)
    try:
        df = con.execute("""
            SELECT trade_date, knee_amt, pareto_amt
            FROM active_threshold_daily
            WHERE trade_date <= $1
            ORDER BY trade_date DESC LIMIT 60
        """, [trade_date]).df()
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_active_pool(_con_id: int, db_path: str, trade_date: str, zone: str) -> pd.DataFrame:
    """某日某分区在榜个股（含连续天数），标注是否新进榜。"""
    con = get_con(db_path)
    try:
        return con.execute("""
            WITH win AS (   -- 最近 60 个交易日
                SELECT trade_date FROM active_threshold_daily
                WHERE trade_date <= $1 ORDER BY trade_date DESC LIMIT 60
            ),
            stats60 AS (
                SELECT
                    symbol,
                    COUNT(*)                                     AS days60,
                    COUNT(*) FILTER (WHERE consecutive_days = 1) AS times60
                FROM active_pool_daily
                WHERE zone = $2 AND trade_date IN (SELECT trade_date FROM win)
                GROUP BY symbol
            ),
            ind AS (   -- 通达信二级行业
                SELECT bm.stock_symbol AS symbol,
                       STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS 二级行业
                FROM raw_tdx_blocks_member bm
                JOIN raw_tdx_blocks_info i ON i.block_code = bm.block_code
                WHERE i.block_type = 'tdx_research' AND i.block_level = 2
                GROUP BY bm.stock_symbol
            )
            SELECT p.symbol AS 代码, p.name AS 名称,
                   ind.二级行业,
                   p.amount_yi AS 成交额亿,
                   p.rps50, p.rps120, p.rps250,
                   p.change_pct AS 涨跌幅, p.close_bfq AS 现价,
                   p.consecutive_days AS 连续天数,
                   COALESCE(s60.days60, 0)  AS "60日在榜",
                   COALESCE(s60.times60, 0) AS "60日上榜次数",
                   p.join_date AS 本轮进榜,
                   (p.consecutive_days = 1) AS 新进榜
            FROM active_pool_daily p
            LEFT JOIN stats60 s60 ON s60.symbol = p.symbol
            LEFT JOIN ind ON ind.symbol = p.symbol
            WHERE p.trade_date = $1 AND p.zone = $2
            ORDER BY p.amount_yi DESC
        """, [trade_date, zone]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_active_exits(_con_id: int, db_path: str, trade_date: str, zone: str) -> pd.DataFrame:
    """退榜：上一交易日在榜、今日不在榜。"""
    con = get_con(db_path)
    try:
        prev = con.execute("""
            SELECT MAX(trade_date) FROM active_pool_daily
            WHERE trade_date < $1 AND zone = $2
        """, [trade_date, zone]).fetchone()
        if not prev or not prev[0]:
            return pd.DataFrame()
        return con.execute("""
            SELECT p.symbol AS 代码, p.name AS 名称,
                   p.amount_yi AS 昨成交额亿, p.consecutive_days AS 昨连续天数
            FROM active_pool_daily p
            WHERE p.trade_date = $2 AND p.zone = $3
              AND NOT EXISTS (
                  SELECT 1 FROM active_pool_daily t
                  WHERE t.trade_date = $1 AND t.zone = $3 AND t.symbol = p.symbol
              )
            ORDER BY p.amount_yi DESC
        """, [trade_date, prev[0], zone]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_turnover_dist(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """直接基于 load_turnover_values 内存分桶，避免重复扫描 raw_kline_daily。"""
    vals = load_turnover_values(_con_id, db_path, trade_date)
    rows = []
    for lo, hi, label in _AMT_BUCKETS:
        if hi is None:
            mask = vals >= lo
        else:
            mask = (vals >= lo) & (vals < hi)
        rows.append({
            "区间": label,
            "家数": int(np.sum(mask)),
            "成交额亿": round(float(np.sum(vals[mask])), 1) if vals.size else 0.0,
        })
    return pd.DataFrame(rows)


def render_turnover(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go

    dates = load_turnover_dates(con_id, db_path)
    if not dates:
        st.warning("raw_kline_daily 暂无数据，请先到 ⚙️ 数据管理 初始化行情")
        return

    selected_date = render_date_nav(dates, "tv_date", key_prefix="tv")

    vals = load_turnover_values(con_id, db_path, selected_date)
    if vals.size == 0:
        st.info(f"{selected_date} 无成交数据")
        return

    total_amt = float(vals.sum())
    total_cnt = int(vals.size)

    # 分位数（找活跃门槛用）
    pcts = {p: float(np.percentile(vals, p)) for p in (50, 80, 90, 95, 99)}

    # 门槛计算（各 tab 共用；与 active_pool 落库逻辑一致）
    from core.active_pool import compute_thresholds, _HIST_BINS
    pareto_v, knee_v, _tot, _cnt = compute_thresholds(vals)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("全市场成交额", f"{total_amt/1e4:.2f} 万亿" if total_amt >= 1e4 else f"{total_amt:.0f} 亿")
    m2.metric("有成交个股", f"{total_cnt}")
    m3.metric("拐点", f"{knee_v:.2f} 亿" if knee_v else "—")
    m4.metric("前10% 门槛 P90", f"{pcts[90]:.2f} 亿")

    # 资金主力区固定门槛（配置）
    import yaml
    fixed_amt = 20.0
    try:
        _cfgp = Path(__file__).parent.parent / "config" / "thresholds.yaml"
        fixed_amt = float(yaml.safe_load(open(_cfgp, encoding="utf-8"))
                          .get("active_pool", {}).get("fixed_amt_yi", 20.0))
    except Exception:
        pass

    tab_p, tab_chart, tab_fix = st.tabs([
        f"🟠 资金主力区（≥{fixed_amt:g}亿）",
        "对数分布（找门槛）",
        "固定档位",
    ])

    def _render_pool_section(zone: str) -> None:
        """某分区的进退榜（读 active_pool_daily，需先 run_daily 刷新）。"""
        st.markdown("**跨日进退榜**")
        st.caption("连续在榜天数 / 新进榜 / 退榜。数据来自 active_pool_daily，"
                   "需先在 ⚙️ 数据管理 执行刷新。")
        pool = load_active_pool(con_id, db_path, selected_date, zone)
        exits = load_active_exits(con_id, db_path, selected_date, zone)
        if pool.empty and exits.empty:
            st.info("该日无数据（未刷新或当天该分区为空）")
            return
        new_in = pool[pool["新进榜"] == True] if not pool.empty else pool
        pool_show = pool.drop(columns=["新进榜"]) if not pool.empty else pool
        st.markdown(f"在榜 {len(pool)} 只（新进榜 {len(new_in)}）")
        clicked = None
        clicked_list: list[tuple[str, str]] = []
        if not pool_show.empty:
            main_tbl = pool_show.reset_index(drop=True)
            clicked = render_stock_table(
                main_tbl, key=f"tv_tbl_{zone}", height=520
            )
            if clicked:
                clicked_list = _extract_stock_list(main_tbl)

        e1, e2 = st.columns(2)
        with e1:
            st.markdown(f"🆕 今日新进榜（{len(new_in)}）")
            if new_in.empty:
                st.caption("无")
            else:
                new_tbl = new_in.drop(columns=["新进榜"]).reset_index(drop=True)
                c_new = render_stock_table(
                    new_tbl,
                    key=f"tv_new_{zone}", height=340, searchable=False,
                )
                if c_new and not clicked:
                    clicked, clicked_list = c_new, _extract_stock_list(new_tbl)
        with e2:
            st.markdown(f"🚪 今日退榜（{len(exits)}）")
            if exits.empty:
                st.caption("无")
            else:
                exit_tbl = exits.reset_index(drop=True)
                c_exit = render_stock_table(
                    exit_tbl,
                    key=f"tv_exit_{zone}", height=340, searchable=False,
                )
                if c_exit and not clicked:
                    clicked, clicked_list = c_exit, _extract_stock_list(exit_tbl)

        if clicked:
            _kline_dialog(
                con_id, db_path, clicked[0], clicked[1], selected_date, stock_list=clicked_list
            )

    # ── 对数刻度直方图 + 各门槛竖线 ────────────────────────────────────
    with tab_chart:
        st.caption("成交额取对数后作直方图：长尾被拉直，主峰/肩部/波谷即天然分界；"
                   "竖线为各门槛（每日自适应总量能）。")
        logv = np.log10(vals)
        nbins = _HIST_BINS  # 与 active_pool 落库口径共用同一分箱数
        lo, hi = logv.min(), logv.max()
        edges = np.linspace(lo, hi, nbins + 1)
        counts, _ = np.histogram(logv, bins=edges)
        centers = (edges[:-1] + edges[1:]) / 2
        lows = 10 ** edges[:-1]
        highs = 10 ** edges[1:]
        hover = [f"{lo_:.2f}–{hi_:.2f} 亿<br>%d 只" % c
                 for lo_, hi_, c in zip(lows, highs, counts)]

        accent = "#3B82F6"
        fig = go.Figure(go.Bar(
            x=centers, y=counts, marker_color=accent, marker_line_width=0,
            width=(edges[1] - edges[0]) * 0.95,
            hovertext=hover, hovertemplate="%{hovertext}<extra></extra>",
        ))
        # 分位数竖线（顶部标注）
        pct_colors = {50: "#94A3B8", 80: "#F59E0B", 90: "#EF4444", 95: "#B91C1C", 99: "#7F1D1D"}
        for p, v in pcts.items():
            x = np.log10(v)
            fig.add_vline(x=x, line_width=1.5, line_dash="dash", line_color=pct_colors[p])
            fig.add_annotation(x=x, yref="paper", y=1.0,
                               text=f"P{p}<br>{v:.1f}亿", showarrow=False,
                               font=dict(size=10, color=pct_colors[p]), yanchor="bottom")

        # μ+1σ / μ+2σ（对数空间）——实线，底部标注
        mu_log, sd_log = float(logv.mean()), float(logv.std())
        for label, xlog, color in [("μ+1σ", mu_log + sd_log, "#10B981"),
                                    ("μ+2σ", mu_log + 2 * sd_log, "#059669")]:
            fig.add_vline(x=xlog, line_width=1.5, line_color=color)
            fig.add_annotation(x=xlog, yref="paper", y=0.0,
                               text=f"{label}<br>{10**xlog:.1f}亿", showarrow=False,
                               font=dict(size=10, color=color), yanchor="top")

        # Pareto50%（紫点线）
        px = np.log10(pareto_v)
        fig.add_vline(x=px, line_width=2, line_dash="dot", line_color="#8B5CF6")
        fig.add_annotation(x=px, yref="paper", y=0.5, text=f"Pareto50%<br>{pareto_v:.1f}亿",
                           showarrow=False, font=dict(size=10, color="#8B5CF6"),
                           bgcolor="rgba(255,255,255,0.6)")
        # 拐点（橙实线）
        if knee_v:
            kx = np.log10(knee_v)
            fig.add_vline(x=kx, line_width=2, line_color="#F97316")
            fig.add_annotation(x=kx, yref="paper", y=0.85, text=f"拐点<br>{knee_v:.1f}亿",
                               showarrow=False, font=dict(size=10, color="#F97316"),
                               bgcolor="rgba(255,255,255,0.6)")

        ticks_yi = [0.1, 0.3, 1, 3, 10, 30, 100, 300]
        ticks_yi = [t for t in ticks_yi if lo <= np.log10(t) <= hi]
        fig.update_xaxes(tickvals=[np.log10(t) for t in ticks_yi],
                         ticktext=[f"{t:g}亿" for t in ticks_yi],
                         title="成交额（对数刻度）")
        fig.update_yaxes(title="个股数", gridcolor="rgba(128,128,128,0.2)")
        fig.update_layout(height=440, margin=dict(l=10, r=10, t=40, b=10))
        apply_plotly_theme(fig)
        st.plotly_chart(fig, use_container_width=True)
        st.caption(
            f"P50={pcts[50]:.2f} · P90={pcts[90]:.2f} · P95={pcts[95]:.2f}亿 ｜ "
            f"μ+1σ={10**(mu_log+sd_log):.2f} · μ+2σ={10**(mu_log+2*sd_log):.2f}亿 ｜ "
            f"Pareto50%={pareto_v:.2f}亿"
            + (f" ｜ 拐点≈{knee_v:.2f}亿" if knee_v else "")
        )

        # ── 近60日拐点走势 ────────────────────────────────────────────
        st.divider()
        st.markdown("**近 60 日拐点走势**")
        trend = load_knee_trend(con_id, db_path, selected_date)
        if trend.empty or trend["knee_amt"].notna().sum() == 0:
            st.info("暂无历史门槛数据（需先在 ⚙️ 数据管理 执行刷新）")
        else:
            tfig = go.Figure(go.Scatter(
                x=trend["trade_date"].astype(str), y=trend["knee_amt"],
                mode="lines+markers", line=dict(color="#F97316", width=2),
                marker=dict(size=5), connectgaps=False,
                hovertemplate="%{x}<br>拐点 %{y:.2f}亿<extra></extra>",
            ))
            tfig.update_layout(
                height=260, margin=dict(l=10, r=10, t=10, b=10),
                yaxis_title="拐点（亿）", xaxis_title="",
            )
            apply_plotly_theme(tfig)
            st.plotly_chart(tfig, use_container_width=True)
            st.caption("断点表示当天未检出有效拐点（分布无明显肩部）。")

    # ── 资金主力区：在榜 + 进退榜 ─────────────────────────────────────
    with tab_p:
        _render_pool_section("fixed")

    # ── 固定档位柱状图（参考）──────────────────────────────────────────
    with tab_fix:
        df = load_turnover_dist(con_id, db_path, selected_date)
        metric = st.radio("统计口径", ["家数", "成交额亿"], horizontal=True, key="tv_metric")
        txt = df[metric].map(lambda v: f"{v:.0f}")
        fig2 = go.Figure(go.Bar(
            x=df["区间"], y=df[metric], text=txt, textposition="outside",
            marker_color="#3B82F6", marker_line_width=0,
            hovertemplate="%{x}<br>%{y}<extra></extra>",
        ))
        fig2.update_layout(
            height=420, margin=dict(l=10, r=10, t=30, b=10),
            yaxis_title=metric, xaxis_title="成交额区间",
        )
        apply_plotly_theme(fig2)
        st.plotly_chart(fig2, use_container_width=True)
        with st.expander("明细表"):
            st.dataframe(df, use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# Module: 放量异动（rps_stock_daily 近20日成交额 > Q3 + 1.5×IQR）
# ---------------------------------------------------------------------------

_VOL_SURGE_COL_CFG = {
    **_COL_CFG,
    "成交额亿":    st.column_config.NumberColumn("成交额(亿)", format="%.2f"),
    "IQR上界亿":   st.column_config.NumberColumn("IQR上界(亿)", format="%.2f"),
    "放量倍数":    st.column_config.NumberColumn("放量倍数", format="%.2fx"),
    "Tukey倍数":   st.column_config.NumberColumn("Tukey倍数", format="%.2fx"),
    "线性倍数":    st.column_config.NumberColumn("线性倍数", format="%.2fx"),
    "三线红":      st.column_config.CheckboxColumn("三线红"),
    "主力区":      st.column_config.CheckboxColumn("主力区"),
}

_VOL_IND_COL_CFG = {
    "行业":        st.column_config.TextColumn("行业", width="medium"),
    "放量家数":    st.column_config.NumberColumn("放量家数", format="%d"),
    "行业成员数":  st.column_config.NumberColumn("行业成员数", format="%d"),
    "放量占比":    st.column_config.NumberColumn("放量占比", format="%.1f%%"),
    "放量上涨":    st.column_config.NumberColumn("放量上涨", format="%d"),
    "平均放量倍数": st.column_config.NumberColumn("平均放量倍数", format="%.2fx"),
    "平均涨跌幅":  st.column_config.NumberColumn("平均涨跌幅", format="%.2f%%"),
}

_VOL_SURGE_METHODS = {
    "tukey":  ("Tukey 二分法", "amt_iqr_upper_tukey", "is_volume_surge_tukey"),
    "linear": ("线性插值 (R-7)", "amt_iqr_upper", "is_volume_surge"),
}


def _vol_surge_cols(method: str) -> tuple[str, str]:
    _, upper_col, flag_col = _VOL_SURGE_METHODS.get(method, _VOL_SURGE_METHODS["linear"])
    return upper_col, flag_col


@st.cache_data(ttl=1800)
def load_volume_surge_dates(_con_id: int, db_path: str, method: str = "linear") -> list[str]:
    """返回已计算对应放量标志位的最近 120 个交易日（降序）。"""
    con = get_con(db_path)
    _, flag_col = _vol_surge_cols(method)
    try:
        rows = con.execute(f"""
            SELECT DISTINCT trade_date
            FROM rps_stock_daily
            WHERE {flag_col} IS NOT NULL
            ORDER BY trade_date DESC
            LIMIT 120
        """).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=1800)
def load_volume_surge_summary(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> dict[str, int]:
    """当日有效股票总数（用于计算全市场放量占比）。"""
    con = get_con(db_path)
    upper_col, _ = _vol_surge_cols(method)
    st_filter = "AND name NOT LIKE '%ST%' AND name NOT LIKE '%退%'" if exclude_st else ""
    try:
        row = con.execute(f"""
            SELECT
                COUNT(*) AS total_cnt,
                COUNT(*) FILTER (WHERE {upper_col} IS NOT NULL) AS eligible_cnt
            FROM rps_stock_daily
            WHERE trade_date = $1
              {st_filter}
        """, [trade_date]).fetchone()
        return {
            "total": int(row[0]) if row and row[0] else 0,
            "eligible": int(row[1]) if row and row[1] else 0,
        }
    except Exception:
        return {"total": 0, "eligible": 0}


@st.cache_data(ttl=1800)
def load_volume_surge_stocks(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    """加载某日全部放量个股，并关联三线红(strict)、资金主力区(fixed)与另一种口径的对照倍数。"""
    con = get_con(db_path)
    upper_col, flag_col = _vol_surge_cols(method)
    other_upper, other_alias = (
        ("amt_iqr_upper", "线性倍数") if method == "tukey" else ("amt_iqr_upper_tukey", "Tukey倍数")
    )
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""

    # 兼容尚未迁移 Tukey 列的老库
    try:
        cols = {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'rps_stock_daily'"
            ).fetchall()
        }
    except Exception:
        cols = set()
    other_select = (
        f"ROUND(r.amount / NULLIF(r.{other_upper}, 0), 2) AS {other_alias},"
        if other_upper in cols
        else ""
    )

    try:
        return con.execute(f"""
            SELECT
                r.symbol                                                AS 代码,
                r.name                                                  AS 名称,
                ROUND(r.amount / 1e8, 2)                                AS 成交额亿,
                ROUND(r.{upper_col} / 1e8, 2)                           AS IQR上界亿,
                ROUND(r.amount / NULLIF(r.{upper_col}, 0), 2)           AS 放量倍数,
                {other_select}
                ROUND(r.change_pct, 2)                                  AS 涨跌幅,
                ROUND(r.turnover, 2)                                    AS 换手率,
                ROUND(r.close_bfq, 2)                                   AS 现价,
                ROUND(r.floatmv / 1e8, 1)                               AS 流通市值亿,
                ROUND(r.rps50, 2)                                       AS RPS50,
                ROUND(r.rps120, 2)                                      AS RPS120,
                ROUND(r.rps250, 2)                                      AS RPS250,
                (s.symbol IS NOT NULL)                                  AS 三线红,
                (ap.symbol IS NOT NULL)                                 AS 主力区
            FROM rps_stock_daily r
            LEFT JOIN sanxianhong_daily s
                   ON s.symbol = r.symbol
                  AND s.trade_date = r.trade_date
                  AND s.formula_version = 'strict'
            LEFT JOIN active_pool_daily ap
                   ON ap.symbol = r.symbol
                  AND ap.trade_date = r.trade_date
                  AND ap.zone = 'fixed'
            WHERE r.trade_date = $1
              AND r.{flag_col} = 1
              {st_filter}
            ORDER BY 放量倍数 DESC NULLS LAST, r.amount DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_volume_surge_industry(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    """按通达信二级行业汇总当日放量聚集度。"""
    con = get_con(db_path)
    upper_col, flag_col = _vol_surge_cols(method)
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""
    try:
        return con.execute(f"""
            SELECT
                i.block_name                                                         AS 行业,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1)                             AS 放量家数,
                COUNT(*)                                                             AS 行业成员数,
                ROUND(
                    COUNT(*) FILTER (WHERE r.{flag_col} = 1) * 100.0
                    / NULLIF(COUNT(*), 0),
                    1
                )                                                                    AS 放量占比,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1 AND r.change_pct > 0)        AS 放量上涨,
                ROUND(
                    AVG(r.amount / NULLIF(r.{upper_col}, 0))
                    FILTER (WHERE r.{flag_col} = 1),
                    2
                )                                                                    AS 平均放量倍数,
                ROUND(
                    AVG(r.change_pct) FILTER (WHERE r.{flag_col} = 1),
                    2
                )                                                                    AS 平均涨跌幅
            FROM rps_stock_daily r
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = r.symbol
            JOIN raw_tdx_blocks_info   i  ON i.block_code    = bm.block_code
            WHERE r.trade_date = $1
              AND {_L2_FILTER}
              {st_filter}
            GROUP BY i.block_name
            HAVING COUNT(*) FILTER (WHERE r.{flag_col} = 1) > 0
            ORDER BY 放量家数 DESC, 放量占比 DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_volume_surge_trend(
    _con_id: int, db_path: str, end_date: str, n_days: int = 60,
    exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    """近 N 个交易日全市场放量家数与占比走势。"""
    con = get_con(db_path)
    _, flag_col = _vol_surge_cols(method)
    st_filter = "AND name NOT LIKE '%ST%' AND name NOT LIKE '%退%'" if exclude_st else ""
    lookback_days = max(int(n_days) * 3, 180)
    try:
        df = con.execute(f"""
            SELECT
                trade_date,
                COUNT(*)                                                             AS total_cnt,
                COUNT(*) FILTER (WHERE {flag_col} = 1)                               AS surge_cnt,
                COUNT(*) FILTER (WHERE {flag_col} = 1 AND change_pct > 0)            AS surge_up,
                COUNT(*) FILTER (WHERE {flag_col} = 1
                                   AND COALESCE(change_pct, 0) <= 0)                 AS surge_down,
                ROUND(
                    COUNT(*) FILTER (WHERE {flag_col} = 1) * 100.0
                    / NULLIF(COUNT(*), 0),
                    2
                )                                                                    AS surge_pct
            FROM rps_stock_daily
            WHERE trade_date <= CAST($1 AS DATE)
              AND trade_date >= CAST($1 AS DATE) - INTERVAL '{lookback_days} DAY'
              AND {flag_col} IS NOT NULL
              {st_filter}
            GROUP BY trade_date
            ORDER BY trade_date DESC
            LIMIT $2
        """, [end_date, n_days]).df()
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


def render_volume_surge(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    # ── 分位数口径与过滤选项（放在判空前，便于在老库上切换回线性口径）──
    opt1, opt2 = st.columns([2.5, 1.5])
    method = opt1.radio(
        "分位数口径",
        list(_VOL_SURGE_METHODS.keys()),
        format_func=lambda k: _VOL_SURGE_METHODS[k][0],
        horizontal=True,
        key="vs_method",
    )
    exclude_st = opt2.checkbox("排除 ST / 退市整理股", value=True, key="vs_excl_st")

    dates = load_volume_surge_dates(con_id, db_path, method=method)
    if not dates:
        method_label = _VOL_SURGE_METHODS[method][0]
        st.warning(
            f"rps_stock_daily 暂无「{method_label}」放量指标数据。"
            "请先到 ⚙️ 数据管理 执行日常刷新或初始化历史。"
        )
        return

    # ── 顶部日期切换（前一日 / 后一日 / 下拉 / 最新）────────────────────
    selected_date = render_date_nav(dates, "vs_date", key_prefix="vs")

    if method == "tukey":
        st.caption(
            "口径（Tukey 二分法）：近 20 根有成交日线（含当日）排序后平分前 10 / 后 10 各自取中位数作 Q1 / Q3，"
            "当日成交额 > Q3 + 1.5 × IQR（样本不足 20 根不计）。"
        )
    else:
        st.caption(
            "口径（线性插值 R-7）：近 20 根有成交日线（含当日）按 QUANTILE_CONT(0.25/0.75) 算 Q1 / Q3，"
            "当日成交额 > Q3 + 1.5 × IQR（样本不足 20 根不计）。"
        )

    raw_df = load_volume_surge_stocks(
        con_id, db_path, selected_date, exclude_st=exclude_st, method=method
    )
    summary = load_volume_surge_summary(
        con_id, db_path, selected_date, exclude_st=exclude_st, method=method
    )
    industry_df = load_industry(con_id, db_path)
    df = _attach_industry(raw_df, industry_df) if not raw_df.empty else raw_df

    # ── 概览指标 ────────────────────────────────────────────────────────
    surge_cnt = len(df)
    eligible = summary["eligible"] or summary["total"]
    surge_ratio = (surge_cnt * 100.0 / eligible) if eligible > 0 else 0.0
    up_cnt = int((df["涨跌幅"] > 0).sum()) if not df.empty else 0
    dn_cnt = int((df["涨跌幅"] < 0).sum()) if not df.empty else 0
    szh_cnt = int(df["三线红"].sum()) if not df.empty else 0
    ap_cnt = int(df["主力区"].sum()) if not df.empty else 0

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("放量家数", f"{surge_cnt}", delta=f"全市场 {surge_ratio:.1f}%", delta_color="off")
    m2.metric("放量上涨", f"{up_cnt}")
    m3.metric("放量下跌", f"{dn_cnt}")
    m4.metric("叠加三线红", f"{szh_cnt}")
    m5.metric("叠加资金主力区", f"{ap_cnt}")

    tab_list, tab_ind, tab_trend = st.tabs([
        "📋 放量个股",
        "🏭 行业聚集",
        "📈 近60日放量走势",
    ])

    # ── Tab 1: 放量个股明细 + 筛选 + K线弹窗 ────────────────────────────
    with tab_list:
        if df.empty:
            st.info(f"{selected_date} 无放量个股")
        else:
            ind_opts = ["全部"] + sorted(
                {x for s in df["所属行业"].dropna().astype(str) for x in s.split(" / ") if x}
            )
            f1, f2, f3, f4, f5 = st.columns([1.4, 1.8, 1.3, 1.5, 1.2])
            dir_filter = f1.selectbox("涨跌方向", ["全部", "放量上涨 (>0%)", "放量下跌 (<0%)"],
                                      key="vs_dir")
            ind_filter = f2.selectbox("行业筛选", ind_opts, key="vs_ind")
            min_amt = f3.number_input("最低成交额(亿)", min_value=0.0, value=0.0,
                                      step=1.0, format="%.1f", key="vs_min_amt")
            sort_col = f4.selectbox(
                "排序列",
                ["放量倍数", "成交额亿", "涨跌幅", "换手率", "RPS50", "RPS120", "流通市值亿"],
                index=0, key="vs_sort",
            )
            only_szh = f5.checkbox("仅看三线红", value=False, key="vs_only_szh")

            view = df.copy()
            if dir_filter == "放量上涨 (>0%)":
                view = view[view["涨跌幅"] > 0]
            elif dir_filter == "放量下跌 (<0%)":
                view = view[view["涨跌幅"] < 0]
            if ind_filter != "全部":
                view = view[view["所属行业"].fillna("").apply(
                    lambda s: ind_filter in s.split(" / ")
                )]
            if min_amt > 0:
                view = view[view["成交额亿"] >= min_amt]
            if only_szh:
                view = view[view["三线红"] == True]
            if sort_col in view.columns:
                view = view.sort_values(sort_col, ascending=False, na_position="last")
            view = view.reset_index(drop=True)

            if view.empty:
                st.info("当前筛选条件下无符合个股")
            else:
                clicked = render_stock_table(view, key="vs_tbl", height=560)

                c_sp, c_dl = st.columns([4, 1])
                csv = view.to_csv(index=False, encoding="utf-8-sig")
                c_dl.download_button(
                    label="下载 CSV",
                    data=csv,
                    file_name=f"volume_surge_{method}_{selected_date}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )

                if clicked:
                    _kline_dialog(
                        con_id, db_path, clicked[0], clicked[1], selected_date,
                        stock_list=_extract_stock_list(view),
                    )

    # ── Tab 2: 行业聚集（通达信二级行业）───────────────────────────────
    with tab_ind:
        ind_agg = load_volume_surge_industry(
            con_id, db_path, selected_date, exclude_st=exclude_st, method=method
        )
        if ind_agg.empty:
            st.info(f"{selected_date} 暂无行业放量聚集数据")
        else:
            rank_by = st.radio(
                "排行口径", ["放量家数", "放量占比"], horizontal=True, key="vs_ind_rank"
            )
            ranked_ind = ind_agg.sort_values(
                [rank_by, "放量家数"], ascending=[False, False]
            ).reset_index(drop=True)
            top = ranked_ind.head(20).iloc[::-1]

            x_vals = top[rank_by]
            x_text = [f"{v:.1f}%" if rank_by == "放量占比" else f"{int(v)}" for v in x_vals]
            bar_fig = go.Figure(go.Bar(
                x=x_vals,
                y=top["行业"],
                orientation="h",
                text=x_text,
                textposition="outside",
                marker_color="#3B82F6",
                hovertemplate=(
                    "%{y}<br>放量家数: %{customdata[0]} / %{customdata[1]}"
                    "<br>放量占比: %{customdata[2]:.1f}%"
                    "<br>平均放量倍数: %{customdata[3]:.2f}x"
                    "<br>平均涨跌幅: %{customdata[4]:+.2f}%<extra></extra>"
                ),
                customdata=top[["放量家数", "行业成员数", "放量占比", "平均放量倍数", "平均涨跌幅"]].values,
            ))
            bar_fig.update_layout(
                height=max(360, len(top) * 26 + 60),
                margin=dict(l=10, r=40, t=20, b=20),
                xaxis_title="放量占比 (%)" if rank_by == "放量占比" else "放量家数",
                yaxis_title="",
            )
            apply_plotly_theme(bar_fig)
            bar_fig.update_xaxes(showgrid=True, gridcolor="#F1F5F9")
            bar_fig.update_yaxes(showgrid=False)
            st.plotly_chart(bar_fig, use_container_width=True)

            st.dataframe(
                ranked_ind,
                use_container_width=True,
                height=420,
                column_config=_VOL_IND_COL_CFG,
                hide_index=True,
            )

    # ── Tab 3: 近 60 日放量家数与占比走势 ───────────────────────────────
    with tab_trend:
        trend = load_volume_surge_trend(
            con_id, db_path, selected_date, n_days=60, exclude_st=exclude_st, method=method
        )
        if trend.empty:
            st.info("暂无历史放量走势数据（请先执行历史回填）")
        else:
            x_dates = trend["trade_date"].astype(str)
            tfig = make_subplots(specs=[[{"secondary_y": True}]])
            tfig.add_trace(
                go.Bar(
                    x=x_dates, y=trend["surge_up"], name="放量上涨",
                    marker_color="#EF4444", opacity=0.85,
                ),
                secondary_y=False,
            )
            tfig.add_trace(
                go.Bar(
                    x=x_dates, y=trend["surge_down"], name="放量下跌/平盘",
                    marker_color="#10B981", opacity=0.85,
                ),
                secondary_y=False,
            )
            tfig.add_trace(
                go.Scatter(
                    x=x_dates, y=trend["surge_pct"], name="放量占比 (%)",
                    mode="lines+markers", line=dict(color="#3B82F6", width=2),
                    marker=dict(size=4),
                ),
                secondary_y=True,
            )
            tfig.update_layout(
                barmode="stack",
                height=420,
                margin=dict(l=10, r=10, t=30, b=10),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
                hovermode="x unified",
            )
            apply_plotly_theme(tfig)
            tfig.update_yaxes(title_text="放量家数", secondary_y=False)
            tfig.update_yaxes(title_text="全市场放量占比 (%)", showgrid=False, secondary_y=True)
            st.plotly_chart(tfig, use_container_width=True)
            st.caption("堆叠柱：当日放量上涨（红）与放量下跌/平盘（绿）家数；蓝线：放量家数占当日全市场个股比例。")


# ---------------------------------------------------------------------------
# Module: 形态选股（整合自 Sequoia-X 的 6 个 K 线技术形态策略）
# ---------------------------------------------------------------------------

from core.pattern_strategies import STRATEGY_META as _PATTERN_META

_PATTERN_COL_CFG = {
    **_COL_CFG,
    "触发策略": st.column_config.TextColumn("触发策略", width="medium"),
    "命中数":   st.column_config.NumberColumn("命中数", format="%d"),
    "形态摘要": st.column_config.TextColumn("形态摘要", width="large"),
    "成交额亿": st.column_config.NumberColumn("成交额(亿)", format="%.2f"),
    "三线红":   st.column_config.CheckboxColumn("三线红"),
    "放量":     st.column_config.CheckboxColumn("放量"),
}

_PATTERN_COLORS = {
    # 西湖趋势买点（7）
    "stage2_trend":       "#2563EB",
    "pocket_pivot":       "#06B6D4",
    "rps_pullback":       "#14B8A6",
    "midterm_adjust":     "#84CC16",
    "monthly_reversal":   "#F97316",
    "strong_new_entry":   "#E11D48",
    "vcp_contraction":    "#7C3AED",
    # Sequoia-X 形态（7）
    "turtle":             "#3B82F6",
    "ma_volume":          "#F59E0B",
    "high_tight_flag":    "#8B5CF6",
    "limit_up_shakeout":  "#EF4444",
    "uptrend_limit_down": "#10B981",
    "rps_breakout":       "#EC4899",
    "backtrace_ma250":    "#6366F1",
}


@st.cache_data(ttl=1800)
def load_pattern_dates(_con_id: int, db_path: str) -> list[str]:
    """返回 strategy_signals_daily 最近 120 个有数据的交易日（降序）。"""
    con = get_con(db_path)
    try:
        rows = con.execute("""
            SELECT DISTINCT trade_date
            FROM strategy_signals_daily
            ORDER BY trade_date DESC
            LIMIT 120
        """).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=1800)
def load_pattern_counts(_con_id: int, db_path: str, trade_date: str) -> dict[str, int]:
    """当日各策略命中家数。"""
    con = get_con(db_path)
    counts = {k: 0 for k in _PATTERN_META}
    try:
        rows = con.execute("""
            SELECT strategy, COUNT(*)
            FROM strategy_signals_daily
            WHERE trade_date = $1
            GROUP BY strategy
        """, [trade_date]).fetchall()
        for strat, cnt in rows:
            counts[str(strat)] = int(cnt)
    except Exception:
        pass
    return counts


@st.cache_data(ttl=1800)
def load_pattern_signals(
    _con_id: int, db_path: str, trade_date: str, strategy: str | None = None
) -> pd.DataFrame:
    """加载某日形态选股结果，叠加三线红(strict)与放量标记。"""
    con = get_con(db_path)
    rps_cols = _table_columns(con, "rps_stock_daily")
    if "is_volume_surge_tukey" in rps_cols:
        surge_expr = "(COALESCE(r.is_volume_surge_tukey, 0) = 1)"
    elif "is_volume_surge" in rps_cols:
        surge_expr = "(COALESCE(r.is_volume_surge, 0) = 1)"
    else:
        surge_expr = "FALSE"

    strat_where = "AND p.strategy = $2" if strategy else ""
    params = [trade_date, strategy] if strategy else [trade_date]
    try:
        return con.execute(f"""
            SELECT
                p.strategy                                   AS strategy_key,
                p.symbol                                     AS 代码,
                p.name                                       AS 名称,
                p.signal_note                                AS 形态摘要,
                ROUND(p.close_bfq, 2)                        AS 现价,
                ROUND(p.change_pct, 2)                       AS 涨跌幅,
                ROUND(p.amount / 1e8, 2)                     AS 成交额亿,
                ROUND(p.turnover, 2)                         AS 换手率,
                ROUND(p.floatmv / 1e8, 1)                    AS 流通市值亿,
                ROUND(p.rps50, 2)                            AS RPS50,
                ROUND(p.rps120, 2)                           AS RPS120,
                ROUND(p.rps250, 2)                           AS RPS250,
                (s.symbol IS NOT NULL)                       AS 三线红,
                {surge_expr}                                 AS 放量
            FROM strategy_signals_daily p
            LEFT JOIN sanxianhong_daily s
                   ON s.symbol = p.symbol
                  AND s.trade_date = p.trade_date
                  AND s.formula_version = 'strict'
            LEFT JOIN rps_stock_daily r
                   ON r.symbol = p.symbol
                  AND r.trade_date = p.trade_date
            WHERE p.trade_date = $1
              {strat_where}
            ORDER BY p.floatmv DESC NULLS LAST, p.amount DESC NULLS LAST
        """, params).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_pattern_trend(
    _con_id: int, db_path: str, end_date: str, n_days: int = 60
) -> pd.DataFrame:
    """近 N 个交易日各形态策略每日命中家数走势。"""
    con = get_con(db_path)
    lookback_days = max(int(n_days) * 3, 180)
    try:
        return con.execute(f"""
            WITH dates AS (
                SELECT DISTINCT trade_date
                FROM strategy_signals_daily
                WHERE trade_date <= CAST($1 AS DATE)
                  AND trade_date >= CAST($1 AS DATE) - INTERVAL '{lookback_days} DAY'
                ORDER BY trade_date DESC
                LIMIT $2
            )
            SELECT p.trade_date, p.strategy, COUNT(*) AS cnt
            FROM strategy_signals_daily p
            JOIN dates d ON d.trade_date = p.trade_date
            WHERE p.trade_date >= CAST($1 AS DATE) - INTERVAL '{lookback_days} DAY'
              AND p.trade_date <= CAST($1 AS DATE)
            GROUP BY p.trade_date, p.strategy
            ORDER BY p.trade_date
        """, [end_date, n_days]).df()
    except Exception:
        return pd.DataFrame()


def render_patterns(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go

    dates = load_pattern_dates(con_id, db_path)
    if not dates:
        st.warning(
            "strategy_signals_daily 暂无形态选股数据。"
            "请先到 ⚙️ 数据管理 点击「🎯 仅补算形态选股」或执行日常刷新 / 初始化历史。"
        )
        return

    # ── 顶部日期切换 ────────────────────────────────────────────────────
    selected_date = render_date_nav(dates, "pt_date", key_prefix="pt")

    xihu_keys = [k for k, v in _PATTERN_META.items() if v.get("group") == "xihu"]
    seq_keys = [k for k, v in _PATTERN_META.items() if v.get("group") != "xihu"]

    st.caption(
        f"共 {len(_PATTERN_META)} 个策略：西湖趋势买点（{len(xihu_keys)}）+ Sequoia-X 形态（{len(seq_keys)}），"
        "基于前复权 OHLC，已剔除北交所、ST/退与停牌日。"
    )

    # ── 当日各策略命中家数概览（按西湖 / Sequoia-X 分组卡片展示，不截断标签）──
    counts = load_pattern_counts(con_id, db_path, selected_date)
    render_strategy_chips(
        f"西湖趋势买点（{len(xihu_keys)}）",
        [(_PATTERN_META[k]["label"], counts.get(k, 0)) for k in xihu_keys],
    )
    render_strategy_chips(
        f"Sequoia-X K线形态（{len(seq_keys)}）",
        [(_PATTERN_META[k]["label"], counts.get(k, 0)) for k in seq_keys],
    )

    tab_list, tab_trend = st.tabs([
        "📋 策略选股明细",
        "📈 近60日命中走势",
    ])

    # ── Tab 1: 选股明细 + 分组多选 + 多策略共振 + K 线弹窗 ──────────────
    with tab_list:
        all_keys = list(_PATTERN_META.keys())
        if "pt_selected_strats" not in st.session_state:
            st.session_state["pt_selected_strats"] = list(xihu_keys)

        p1, p2, p3, p4 = st.columns([1.2, 1.2, 1.3, 2.3])
        if p1.button("🌊 西湖买点全选", use_container_width=True, key="pt_preset_xihu"):
            st.session_state["pt_selected_strats"] = list(xihu_keys)
            st.rerun()
        if p2.button("⚡ 全部14策略", use_container_width=True, key="pt_preset_all"):
            st.session_state["pt_selected_strats"] = list(all_keys)
            st.rerun()
        if p3.button("🌲 Sequoia-X全选", use_container_width=True, key="pt_preset_seq"):
            st.session_state["pt_selected_strats"] = list(seq_keys)
            st.rerun()
        only_resonance = p4.checkbox(
            "🔥 仅看多策略共振（命中 ≥ 2）", value=False, key="pt_only_resonance"
        )

        def _fmt_strat(k: str) -> str:
            m = _PATTERN_META[k]
            tag = "西湖" if m.get("group") == "xihu" else "形态"
            return f"[{tag}] {m['label']} ({counts.get(k, 0)})"

        selected_strats = st.multiselect(
            "选择策略（支持跨组多选合并共振）",
            options=all_keys,
            format_func=_fmt_strat,
            key="pt_selected_strats",
        )

        if not selected_strats:
            st.info("请在上方至少勾选 1 个策略。")
        else:
            single_mode = len(selected_strats) == 1
            raw_all = load_pattern_signals(
                con_id, db_path, selected_date,
                strategy=selected_strats[0] if single_mode else None,
            )
            raw = (
                raw_all[raw_all["strategy_key"].isin(selected_strats)].copy()
                if not raw_all.empty else raw_all
            )
            industry_df = load_industry(con_id, db_path)

            if single_mode:
                st.caption(f"策略说明：{_PATTERN_META[selected_strats[0]]['desc']}")

            if raw.empty:
                st.info(f"{selected_date} 当前所选策略无命中个股")
            else:
                raw["触发策略"] = raw["strategy_key"].map(
                    lambda k: _PATTERN_META.get(k, {}).get("label", k)
                )

                if not single_mode:
                    agg = (
                        raw.groupby("代码", as_index=False)
                        .agg({
                            "名称": "first",
                            "触发策略": lambda s: " / ".join(dict.fromkeys(s)),
                            "strategy_key": "nunique",
                            "形态摘要": lambda s: "；".join(dict.fromkeys(s.dropna().astype(str))),
                            "现价": "first",
                            "涨跌幅": "first",
                            "成交额亿": "first",
                            "换手率": "first",
                            "流通市值亿": "first",
                            "RPS50": "first",
                            "RPS120": "first",
                            "RPS250": "first",
                            "三线红": "any",
                            "放量": "any",
                        })
                        .rename(columns={"strategy_key": "命中数"})
                    )
                    df = _attach_industry(agg, industry_df)
                    sort_opts = ["命中数", "成交额亿", "流通市值亿", "涨跌幅", "RPS250", "RPS120", "RPS50", "换手率"]
                    default_sort = "命中数"
                else:
                    df = _attach_industry(raw.drop(columns=["strategy_key", "触发策略"]), industry_df)
                    sort_opts = ["流通市值亿", "成交额亿", "涨跌幅", "RPS250", "RPS120", "RPS50", "换手率"]
                    default_sort = _PATTERN_META[selected_strats[0]]["default_sort"]

                s2, s3, s4, s5 = st.columns([2.0, 1.6, 1.0, 1.0])
                ind_opts = ["全部"] + sorted(
                    {x for s in df["所属行业"].dropna().astype(str) for x in s.split(" / ") if x}
                )
                ind_filter = s2.selectbox("行业筛选", ind_opts, key="pt_ind")
                sort_idx = sort_opts.index(default_sort) if default_sort in sort_opts else 0
                sort_key = f"pt_sort_{'multi' if not single_mode else selected_strats[0]}"
                sort_col = s3.selectbox("排序列", sort_opts, index=sort_idx, key=sort_key)
                only_szh = s4.checkbox("仅三线红", value=False, key="pt_only_szh")
                only_surge = s5.checkbox("仅放量", value=False, key="pt_only_surge")

                view = df.copy()
                if only_resonance:
                    if "命中数" in view.columns:
                        view = view[view["命中数"] >= 2]
                    else:
                        st.caption("提示：当前仅勾选了 1 个策略，「多策略共振（命中 ≥ 2）」需至少勾选 2 个策略才会生效。")
                if ind_filter != "全部":
                    view = view[view["所属行业"].fillna("").apply(
                        lambda s: ind_filter in s.split(" / ")
                    )]
                if only_szh:
                    view = view[view["三线红"] == True]
                if only_surge:
                    view = view[view["放量"] == True]
                if sort_col in view.columns:
                    secondary = "成交额亿" if sort_col != "成交额亿" else "流通市值亿"
                    view = view.sort_values(
                        [sort_col, secondary], ascending=[False, False], na_position="last"
                    )
                view = view.reset_index(drop=True)

                if view.empty:
                    st.info("当前筛选条件下无符合个股")
                else:
                    clicked = render_stock_table(view, key="pt_tbl", height=560)

                    c_sp, c_dl = st.columns([4, 1])
                    csv = view.to_csv(index=False, encoding="utf-8-sig")
                    fname_tag = selected_strats[0] if single_mode else f"multi_{len(selected_strats)}"
                    c_dl.download_button(
                        label="下载 CSV",
                        data=csv,
                        file_name=f"patterns_{fname_tag}_{selected_date}.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )

                    if clicked:
                        _kline_dialog(
                            con_id, db_path, clicked[0], clicked[1], selected_date,
                            stock_list=_extract_stock_list(view),
                        )

    # ── Tab 2: 近 60 日各策略命中走势 ──────────────────────────────────
    with tab_trend:
        trend = load_pattern_trend(con_id, db_path, selected_date, n_days=60)
        if trend.empty:
            st.info("暂无历史形态选股走势数据（请先执行历史回填或「🎯 仅补算形态选股」）")
        else:
            piv = (
                trend.pivot(index="trade_date", columns="strategy", values="cnt")
                .fillna(0)
                .sort_index()
            )
            x_dates = piv.index.astype(str)
            pfig = go.Figure()
            for skey, meta in _PATTERN_META.items():
                if skey in piv.columns:
                    pfig.add_trace(go.Scatter(
                        x=x_dates,
                        y=piv[skey],
                        name=meta["label"],
                        mode="lines+markers",
                        line=dict(color=_PATTERN_COLORS.get(skey, "#3B82F6"), width=2),
                        marker=dict(size=4),
                    ))
            pfig.update_layout(
                height=440,
                margin=dict(l=10, r=10, t=30, b=10),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
                yaxis_title="命中家数",
                hovermode="x unified",
            )
            apply_plotly_theme(pfig)
            st.plotly_chart(pfig, use_container_width=True)
            st.caption("点击图例可单独隐藏/显示某一策略曲线，观察不同市场阶段各形态的信号密度。")


# ---------------------------------------------------------------------------
# 数据管理：tdx2db 初始化/更新 + 本项目数据初始化/刷新
# ---------------------------------------------------------------------------

def _cli_cmd(py: str, repo_root: str, *args: str) -> list[str]:
    """构造运行 cli.run_daily 的命令。

    便携版嵌入式 Python 存在 ._pth 时进入隔离模式：忽略 PYTHONPATH，
    `-m` 也不把 cwd 加进 sys.path，导致 `python -m cli.run_daily` 报
    No module named 'cli'。这里改用 -c 在运行时显式插入 repo_root 到
    sys.path 再调用 CLI，与 ._pth/PYTHONPATH 无关，最稳。
    """
    boot = (
        "import sys; sys.path.insert(0, r'%s'); "
        "from cli.run_daily import main; main()" % repo_root
    )
    return [py, "-c", boot, *args]


def _run_command(cmd: list[str], cwd: str | None = None) -> bool:
    """运行命令并把输出实时打到 UI。返回是否成功。"""
    import subprocess

    # 便携版嵌入式 Python 的 ._pth 会隔离 sys.path、不含当前目录，
    # 于是 `python -m cli.run_daily` 即使 cwd=仓库根也 import 不到 cli。
    # 显式把 cwd 注入 PYTHONPATH 兜底，保证子进程能导入项目包。
    env = None
    if cwd:
        env = dict(os.environ)
        env["PYTHONPATH"] = cwd + os.pathsep + env.get("PYTHONPATH", "")

    st.code(" ".join(cmd), language="bash")
    placeholder = st.empty()
    lines: list[str] = []
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except FileNotFoundError as e:
        st.error(f"无法启动: {e}")
        return False

    for line in proc.stdout:  # type: ignore[union-attr]
        lines.append(line.rstrip("\n"))
        placeholder.code("\n".join(lines[-200:]))
    proc.wait()
    if proc.returncode == 0:
        st.success(f"完成 (exit {proc.returncode})")
        return True
    st.error(f"失败 (exit {proc.returncode})")
    return False


def _release_db_connections(db_path: str | None = None) -> None:
    """释放 streamlit 持有的只读连接，避免 DuckDB 写锁冲突。"""
    try:
        _close_ro_conns(db_path)
    except Exception:
        pass


def _list_drives() -> list[str]:
    """Windows 列出盘符；其它平台返回根。"""
    import os
    import string
    if os.name == "nt":
        return [f"{d}:\\" for d in string.ascii_uppercase
                if os.path.exists(f"{d}:\\")]
    return ["/"]


def _dir_browser(state_key: str, on_select) -> None:
    """纯 Python 目录浏览器（不依赖 tkinter）。

    state_key: session_state 里保存"当前浏览目录"的键
    on_select: 选定目录时的回调，参数为绝对路径
    """
    import os

    cur = st.session_state.get(state_key) or (_list_drives()[0])
    cur = os.path.abspath(cur)
    st.text_input("当前目录", value=cur, key=f"{state_key}_show", disabled=True)

    # 顶部：上级 + 选定
    cols = st.columns(2)
    if cols[0].button("⬆️ 上级", use_container_width=True, key=f"{state_key}_up"):
        parent = os.path.dirname(cur.rstrip("\\/")) or cur
        st.session_state[state_key] = parent
        st.rerun()
    if cols[1].button("✅ 选定此目录", type="primary", use_container_width=True,
                      key=f"{state_key}_sel"):
        on_select(cur)
        return
    # 盘符快捷切换（Windows 多盘）
    drives = _list_drives()
    if len(drives) > 1:
        dcols = st.columns(len(drives))
        for i, d in enumerate(drives):
            if dcols[i].button(d, use_container_width=True, key=f"{state_key}_drv_{d}"):
                st.session_state[state_key] = d
                st.rerun()

    # 子目录列表
    try:
        subs = sorted(
            [e for e in os.listdir(cur)
             if os.path.isdir(os.path.join(cur, e)) and not e.startswith(".")],
            key=str.lower,
        )
    except Exception as e:
        st.error(f"无法读取目录：{e}")
        subs = []

    if not subs:
        st.caption("（无子目录）")
    for name in subs[:300]:
        if st.button(f"📁 {name}", use_container_width=True,
                     key=f"{state_key}_d_{name}"):
            st.session_state[state_key] = os.path.join(cur, name)
            st.rerun()


def render_data_mgmt(db_path: str) -> None:
    import os

    repo_root = str(Path(__file__).parent.parent)  # ui/ 的上一级即仓库根

    # DB 固定放 data 子目录，不在 UI 配置
    data_dir = os.path.join(repo_root, "data")
    os.makedirs(data_dir, exist_ok=True)
    cur_db = db_path or os.path.join(data_dir, "tdx.db")

    # vipdoc 目录记忆：持久化到 data/dm_config.json
    cfg_path = os.path.join(data_dir, "dm_config.json")

    def _load_vipdoc() -> str:
        try:
            with open(cfg_path, encoding="utf-8") as f:
                return json.load(f).get("vipdoc", "")
        except Exception:
            return ""

    def _save_vipdoc(path: str) -> None:
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"vipdoc": path}, f, ensure_ascii=False)
        except Exception:
            pass

    # 首次进入时把磁盘里记忆的值灌入 session_state
    if "dm_vipdoc" not in st.session_state:
        st.session_state["dm_vipdoc"] = _load_vipdoc()
    # 目录浏览器选定的值（widget 实例化前写入才合法）
    if "dm_vipdoc_pending" in st.session_state:
        st.session_state["dm_vipdoc"] = st.session_state.pop("dm_vipdoc_pending")
    tdx_exe = os.path.join(repo_root, "tdx2db.exe")
    # tdx2db 的 --dburi 只接受正斜杠路径
    dburi = f"duckdb://{cur_db.replace(chr(92), '/')}"

    if not os.path.exists(cur_db):
        st.info(
            "👋 检测到数据库尚未初始化。首次使用请按顺序操作：\n\n"
            "1️⃣ 选择通达信 vipdoc 目录 → 点「tdx2db 初始化」\n\n"
            "2️⃣ 完成后点「本项目初始化历史」\n\n"
            "之后日常只需依次点两个「日常更新 / 刷新」即可。"
        )

    st.caption(f"数据库：`{cur_db}`")
    st.caption("运行前会释放本应用对数据库的连接，避免与 tdx2db 写入冲突。")

    py = sys.executable
    running = bool(st.session_state.get("dm_running"))

    st.divider()
    st.markdown("#### 1. tdx2db 行情数据")

    # ── vipdoc 目录选择 ───────────────────────────────────────────────
    pc1, pc2 = st.columns([1, 3])
    if pc1.button("📂 浏览选择目录", use_container_width=True, key="dm_pick", disabled=running):
        # 初始化浏览起点为当前已填路径
        st.session_state["dm_browse"] = st.session_state.get("dm_vipdoc") or ""
        st.session_state["dm_browse_open"] = True
        st.rerun()
    vipdoc = pc2.text_input("通达信 vipdoc 目录（初始化用）",
                            placeholder=r"C:\new_tdx\vipdoc", key="dm_vipdoc",
                            disabled=running)
    # 手动编辑后也记忆
    if vipdoc and vipdoc != _load_vipdoc():
        _save_vipdoc(vipdoc)

    # 目录浏览器（纯 Python，不依赖 tkinter）
    if st.session_state.get("dm_browse_open") and not running:
        with st.container(border=True):
            st.caption("浏览并选定 vipdoc 目录")

            def _on_select(path: str) -> None:
                # 不能直接改已实例化的 widget state，用 pending 键，下个 run 再写入
                st.session_state["dm_vipdoc_pending"] = path
                _save_vipdoc(path)
                st.session_state["dm_browse_open"] = False
                st.rerun()

            _dir_browser("dm_browse", _on_select)
            if st.button("关闭浏览器", key="dm_browse_close"):
                st.session_state["dm_browse_open"] = False
                st.rerun()

    if st.button("🆕 初始化行情（首次全量，删除重建）", use_container_width=True,
                 key="dm_tdx_init", disabled=running):
        if not vipdoc:
            st.warning("请先选择 vipdoc 目录")
        else:
            st.session_state["dm_confirm_init"] = True

    # 内联二次确认
    if st.session_state.get("dm_confirm_init") and not running:
        st.warning(
            f"⚠️ 初始化会**删除并重建**行情与计算库：\n\n`{cur_db}`\n\n"
            "🛡️ 你的不可再生沉淀数据（实盘账本、持仓、净值与历史涨跌停池）已独立保存于 `user_vault.db`，"
            "删除前会自动抢救迁移并生成备份，不受本次重建影响。"
        )
        cc1, cc2 = st.columns(2)
        if cc1.button("✅ 确认初始化", type="primary", use_container_width=True, key="dm_init_ok"):
            st.session_state.pop("dm_confirm_init", None)
            st.session_state["dm_running"] = True
            st.session_state["dm_task"] = "init"
            st.rerun()
        if cc2.button("取消", use_container_width=True, key="dm_init_cancel"):
            st.session_state.pop("dm_confirm_init", None)
            st.rerun()

    st.divider()
    st.markdown("#### 2. 本项目数据（RPS / 三线红 / 市场宽度 / 形态选股）")
    st.caption("「初始化历史 / 日常刷新」会先用 tdx2db 增量更新行情，再完整重算本项目全部指标表（RPS / 三线红 / 市场宽度 / 形态选股）。")
    st.checkbox(
        "日常刷新时同时同步 Dragon Feed（--sync-dragon-feed）",
        value=True,
        key="dm_sync_dragon_feed",
        disabled=running,
    )
    d1, d2 = st.columns(2)
    if d1.button("🆕 初始化历史", use_container_width=True, key="dm_rps_init", disabled=running):
        st.session_state["dm_confirm_rps_init"] = True
    if d2.button("🔄 日常刷新", type="primary", use_container_width=True, key="dm_rps_daily", disabled=running):
        st.session_state["dm_running"] = True
        st.session_state["dm_task"] = "rps_daily"
        st.rerun()

    # 初始化历史内联二次确认
    if st.session_state.get("dm_confirm_rps_init") and not running:
        st.warning("⚠️ 初始化历史会**删除并重建**本项目所有计算表（RPS / 三线红 / 市场宽度 / 活跃度 / 形态选股），"
                   "彻底清零后全量重算，耗时较长。")
        rc1, rc2 = st.columns(2)
        if rc1.button("✅ 确认初始化历史", type="primary", use_container_width=True, key="dm_rps_init_ok"):
            st.session_state.pop("dm_confirm_rps_init", None)
            st.session_state["dm_running"] = True
            st.session_state["dm_task"] = "rps_init"
            st.rerun()
        if rc2.button("取消", use_container_width=True, key="dm_rps_init_cancel"):
            st.session_state.pop("dm_confirm_rps_init", None)
            st.rerun()

    st.divider()
    st.markdown("#### 3. Dragon Feed 题材特征总线（dragon-engine）")
    dm_feed_st = _read_local_dragon_feed_status(cur_db)
    if dm_feed_st.get("as_of_date"):
        st.caption(
            f"🐉 本地 Dragon Feed 最新日期：**{dm_feed_st['as_of_date']}** ｜ 目录：`{dm_feed_st['feed_dir']}`"
        )
    else:
        st.caption(
            f"🐉 本地 Dragon Feed：**尚未同步**（目录：`{dm_feed_st['feed_dir'] or '未配置'}`；"
            "未同步时纯量价模式仍可离线正常运行）"
        )
    if st.button("🔄 同步 Dragon Feed", use_container_width=True, key="dm_sync_feed_btn", disabled=running):
        st.session_state["dm_running"] = True
        st.session_state["dm_task"] = "sync_dragon_feed"
        st.rerun()

    dm_last_feed_sync = st.session_state.pop("dm_last_feed_sync", None)
    if isinstance(dm_last_feed_sync, dict):
        _render_feed_sync_notice(dm_last_feed_sync)

    st.divider()
    st.markdown("#### 4. 沉淀数据保护（独立 `user_vault.db`，与行情库物理隔离）")
    from core.vault import backup_vault, export_vault_archive, get_vault_stats

    v_stats = get_vault_stats(cur_db)
    if v_stats["exists"]:
        if v_stats.get("locked"):
            st.caption(
                f"🛡️ 沉淀库：`{v_stats['vault_path']}`（{v_stats['size_mb']:.2f} MB）"
                f" ｜ 后台任务写入中，完成后自动刷新表统计 ｜ 已存备份 **{v_stats['backup_count']}** 份"
            )
        else:
            tbls = v_stats["tables"]
            st.caption(
                f"🛡️ 沉淀库：`{v_stats['vault_path']}`（{v_stats['size_mb']:.2f} MB）"
                f" ｜ 交割账本 **{tbls.get('trades_ledger', 0)}** 笔"
                f" ｜ 持仓 **{tbls.get('portfolio_positions', 0)}** 只"
                f" ｜ 净值 **{tbls.get('account_nav_daily', 0)}** 天"
                f" ｜ 涨跌停池 **{tbls.get('zt_pool_daily', 0) + tbls.get('dt_pool_daily', 0) + tbls.get('zbgc_pool_daily', 0)}** 条"
                f" ｜ 已存备份 **{v_stats['backup_count']}** 份"
            )
    else:
        st.caption(
            f"🛡️ 沉淀库：`{v_stats['vault_path'] or '未配置'}`（尚未拆分，首次刷新数据、记账或点击下方按钮时自动无损迁移旧库数据）"
        )
        if os.path.exists(cur_db) and st.button(
            "🔄 立即拆分迁移旧库沉淀数据",
            use_container_width=True,
            key="dm_vault_migrate",
            disabled=running,
        ):
            try:
                from core.db import init_tables
                _run_db_write(cur_db, lambda wcon: init_tables(wcon))
                st.success("已完成旧库沉淀数据拆分迁移至 `user_vault.db`。")
                st.rerun()
            except Exception as e:
                st.error(f"拆分迁移失败：{e}")
    vc1, vc2, vc3 = st.columns(3)
    if vc1.button("💾 立即备份沉淀库", use_container_width=True, key="dm_vault_bk", disabled=running or not v_stats["exists"]):
        try:
            bk_p = backup_vault(cur_db, keep=7)
            if bk_p:
                st.success(f"沉淀库已备份至：`{bk_p}`（自动滚动保留最近 7 份）")
            else:
                st.info("沉淀库尚未创建，无需备份。")
        except Exception as e:
            st.error(f"备份失败：{e}")
    if vc2.button("📦 导出标准 CSV 归档", use_container_width=True, key="dm_vault_csv", disabled=running or not v_stats["exists"]):
        try:
            exp = export_vault_archive(cur_db, fmt="csv")
            st.success(f"已导出标准 CSV 归档至：`{exp['out_dir']}`")
        except Exception as e:
            st.error(f"导出 CSV 失败：{e}")
    if vc3.button("📦 导出标准 Parquet 归档", use_container_width=True, key="dm_vault_pq", disabled=running or not v_stats["exists"]):
        try:
            exp = export_vault_archive(cur_db, fmt="parquet")
            st.success(f"已导出标准 Parquet 归档至：`{exp['out_dir']}`")
        except Exception as e:
            st.error(f"导出 Parquet 失败：{e}")

    # ── 任务执行（侧边栏与页面按钮均已锁定状态下运行）──────────────────
    _TASK_LABELS = {
        "init": "tdx2db 全量初始化行情",
        "rps_init": "本项目初始化历史",
        "rps_daily": "日常增量刷新",
        "sync_dragon_feed": "同步 Dragon Feed",
    }
    task = st.session_state.get("dm_task")
    if running and task:
        task_label = _TASK_LABELS.get(task, task)
        st.warning(f"🔒 正在执行：**{task_label}**。执行期间已锁定页面切换，请勿关闭或刷新浏览器…")
        st.session_state["dm_guard_armed"] = True
        set_page_leave_guard(True)
        # 先插一次渲染让弹窗关闭、侧边栏和按钮全部置灰锁定，再跑阻塞命令
        if not st.session_state.get("dm_started"):
            st.session_state["dm_started"] = True
            st.rerun()
        try:
            if task == "sync_dragon_feed":
                import yaml
                from core.dragon_feed import sync_dragon_feed

                cfg_path = Path(repo_root) / "config" / "thresholds.yaml"
                try:
                    with open(cfg_path, encoding="utf-8") as f:
                        _dm_cfg = (yaml.safe_load(f) or {}).get("dragon_feed") or {}
                except Exception:
                    _dm_cfg = {}
                with st.spinner("正在同步 Dragon Feed（支持离线降级）..."):
                    try:
                        dm_sync_res = sync_dragon_feed(
                            db_path=cur_db,
                            repo=_dm_cfg.get("repo"),
                            tag=_dm_cfg.get("release_tag"),
                        )
                    except Exception as exc:
                        dm_sync_res = {
                            "status": "offline_fallback",
                            "feed_dir": dm_feed_st.get("feed_dir") or "",
                            "error": str(exc),
                        }
                _render_feed_sync_notice(dm_sync_res)
            else:
                _release_db_connections(cur_db)
                if task == "init":
                    try:
                        # 删除旧行情库前，先触发一次自动迁移抢救旧库内可能残留的沉淀表，并自动备份 user_vault.db
                        if os.path.exists(cur_db):
                            from core.db import get_connection
                            try:
                                _mcon = get_connection(cur_db)
                                _mcon.close()
                            except Exception:
                                pass
                        bk_p = backup_vault(cur_db, keep=7)
                        if bk_p:
                            st.info(f"🛡️ 已自动备份沉淀库至 `{bk_p.name}`")
                        if os.path.exists(cur_db):
                            os.remove(cur_db)
                            st.info(f"已删除旧行情库 {cur_db}（沉淀库 user_vault.db 保持完好）")
                        removed = True
                    except Exception as e:
                        st.error(f"删除旧数据库失败（可能仍被占用）：{e}")
                        removed = False
                    if removed:
                        _run_command([tdx_exe, "init", "--dburi", dburi, "--dayfiledir", vipdoc])
                elif task in ("rps_init", "rps_daily"):
                    # 先增量更新行情，成功后再重算本项目数据
                    st.markdown("**① tdx2db 增量更新行情**")
                    if _run_command([tdx_exe, "cron", "--dburi", dburi]):
                        st.markdown("**② 重算本项目数据**")
                        if task == "rps_init":
                            _run_command(_cli_cmd(py, repo_root, "--db", cur_db,
                                                  "--init-history", "--drop-tables"),
                                         cwd=repo_root)
                        else:
                            daily_args = ["--db", cur_db]
                            if st.session_state.get("dm_sync_dragon_feed", True):
                                daily_args.append("--sync-dragon-feed")
                            _run_command(_cli_cmd(py, repo_root, *daily_args), cwd=repo_root)
                    else:
                        st.error("行情更新失败，已中止本项目数据计算。")
        finally:
            st.session_state["dm_running"] = False
            st.session_state.pop("dm_task", None)
            st.session_state.pop("dm_started", None)
            st.session_state.pop("dm_guard_armed", None)
            set_page_leave_guard(False)
            st.cache_data.clear()
        # 不自动 rerun，保留命令输出；用按钮恢复界面（解锁侧边栏与操作按钮）
        st.info("任务已结束。点击下方按钮解锁侧边栏导航并刷新最新数据状态。")
        st.button("✅ 完成，解锁导航并返回", type="primary", key="dm_done")
    elif st.session_state.pop("dm_guard_armed", False):
        set_page_leave_guard(False)


# ---------------------------------------------------------------------------
# Module: 只读 SQL 查询工作台（DuckDB）
# ---------------------------------------------------------------------------

@st.cache_data(ttl=120)
def _load_sql_objects(_con_id: int, db_path: str) -> pd.DataFrame:
    from core.sql_console import list_db_objects
    return list_db_objects(get_con(db_path))


@st.cache_data(ttl=120)
def _load_sql_object_schema(_con_id: int, db_path: str, obj_name: str) -> tuple[pd.DataFrame, int | None]:
    from core.sql_console import describe_object
    return describe_object(get_con(db_path), obj_name)


def _detect_stock_columns(df: pd.DataFrame) -> tuple[str | None, str | None]:
    """检测查询结果中是否包含股票代码列与名称列，用于联动可点击 K 线表。"""
    sym_col = None
    name_col = None
    for c in df.columns:
        low = str(c).strip().lower()
        if sym_col is None and (low in ("代码", "symbol", "stock_symbol", "ts_code")):
            sym_col = str(c)
        if name_col is None and (low in ("名称", "name", "stock_name")):
            name_col = str(c)
    return sym_col, name_col


def render_sql_console(con_id: int, db_path: str) -> None:
    import datetime
    from core.sql_console import SQL_PRESETS, execute_readonly_query

    # 初始化编辑区文本（支持快捷模板 / 表预览 / 历史记录安全回填）
    if "sql_editor_pending" in st.session_state:
        st.session_state["sql_editor"] = st.session_state.pop("sql_editor_pending")
    if "sql_editor" not in st.session_state:
        st.session_state["sql_editor"] = SQL_PRESETS[0]["sql"]

    # ── 1. 库表与字段结构速查（可折叠）───────────────────────────────────
    objs_df = _load_sql_objects(con_id, db_path)
    with st.expander(f"📚 库表与字段结构速查（共 {len(objs_df)} 个表 / 视图）", expanded=False):
        if objs_df.empty:
            st.info("当前数据库暂无表或视图。")
        else:
            obj_labels = [
                f"[{r['group']}] {r['name']}" + (" (VIEW)" if "VIEW" in str(r["kind"]).upper() else "")
                for _, r in objs_df.iterrows()
            ]
            label_to_name = dict(zip(obj_labels, objs_df["name"].tolist()))
            sc1, sc2 = st.columns([3.2, 1.2])
            picked_label = sc1.selectbox("选择表或视图查看字段", obj_labels, key="sql_schema_pick")
            picked_name = label_to_name[picked_label]
            if sc2.button("填入预览 SQL", use_container_width=True, key="sql_fill_preview"):
                quoted = '"' + picked_name.replace('"', '""') + '"'
                st.session_state["sql_editor_pending"] = f"SELECT *\nFROM {quoted}\nLIMIT 100"
                st.rerun()

            try:
                schema_df, row_cnt = _load_sql_object_schema(con_id, db_path, picked_name)
                if row_cnt is not None:
                    st.caption(f"表 `{picked_name}` 共 **{row_cnt:,}** 行 · {len(schema_df)} 列")
                else:
                    st.caption(f"视图 `{picked_name}` · {len(schema_df)} 列（视图不自动统计总行数）")
                st.dataframe(schema_df, use_container_width=True, hide_index=True, height=220)
            except Exception as e:
                st.error(f"读取结构失败：{e}")

    # ── 2. 快捷查询模板 ─────────────────────────────────────────────────
    preset_labels = [p["label"] for p in SQL_PRESETS]
    preset_map = {p["label"]: p["sql"] for p in SQL_PRESETS}
    p1, p2 = st.columns([3.6, 1.0])
    chosen_preset = p1.selectbox(
        "常用快捷查询模板",
        preset_labels,
        key="sql_preset_pick",
        label_visibility="collapsed",
    )
    if p2.button("📋 填入模板", use_container_width=True, key="sql_apply_preset"):
        st.session_state["sql_editor_pending"] = preset_map[chosen_preset]
        st.rerun()

    # ── 3. SQL 编辑区与执行控制条 ───────────────────────────────────────
    st.markdown(
        "<style>"
        "[data-testid='stTextArea'] textarea { "
        "font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace !important; "
        "font-size: 13px !important; line-height: 1.5 !important; }"
        "</style>",
        unsafe_allow_html=True,
    )
    sql_text = st.text_area(
        "只读 SQL 语句（支持 SELECT / WITH / DESCRIBE / SHOW / SUMMARIZE / EXPLAIN）",
        key="sql_editor",
        height=175,
        placeholder="SELECT * FROM market_breadth_daily ORDER BY trade_date DESC LIMIT 30",
    )

    c_run, c_lim, c_mode, c_clr = st.columns([1.2, 1.3, 1.7, 0.8])
    run_clicked = c_run.button("▶ 执行查询", type="primary", use_container_width=True, key="sql_run_btn")
    max_rows = c_lim.selectbox(
        "最多展示行数",
        [100, 500, 2000, 5000],
        index=1,
        format_func=lambda n: f"上限 {n} 行",
        key="sql_max_rows",
        label_visibility="collapsed",
    )
    prefer_stock_tbl = c_mode.checkbox(
        "含股票代码时启用可点击 K 线表",
        value=True,
        key="sql_use_stock_tbl",
    )
    if c_clr.button("清空", use_container_width=True, key="sql_clear_btn"):
        st.session_state["sql_editor_pending"] = ""
        st.session_state.pop("sql_last_result", None)
        st.session_state.pop("sql_last_error", None)
        st.rerun()

    # ── 4. 执行只读查询 ─────────────────────────────────────────────────
    if run_clicked:
        st.session_state.pop("sql_last_error", None)
        try:
            res = execute_readonly_query(get_con(db_path), sql_text, max_rows=int(max_rows))
            st.session_state["sql_last_result"] = res
            hist: list[dict] = st.session_state.setdefault("sql_history", [])
            hist[:] = [h for h in hist if h.get("sql") != res["sql"]]
            hist.insert(
                0,
                {
                    "time": datetime.datetime.now().strftime("%H:%M:%S"),
                    "rows": res["row_count"],
                    "truncated": res["truncated"],
                    "ms": round(res["elapsed_ms"], 1),
                    "sql": res["sql"],
                },
            )
            del hist[10:]
        except Exception as e:
            st.session_state["sql_last_error"] = str(e)
            st.session_state.pop("sql_last_result", None)

    if st.session_state.get("sql_last_error"):
        st.error(f"查询失败：{st.session_state['sql_last_error']}")

    res = st.session_state.get("sql_last_result")
    if res is not None:
        df_res: pd.DataFrame = res["df"]
        trunc_note = f"（已按上限 {res['max_rows']} 行截断，更多数据请加 WHERE / LIMIT 或调大展示上限）" if res["truncated"] else ""
        st.caption(
            f"✅ 执行成功 · 耗时 **{res['elapsed_ms']:.1f} ms** · 返回 **{res['row_count']}** 行 × **{res['col_count']}** 列{trunc_note}"
        )

        if df_res.empty:
            st.info("查询结果为空（0 行）。")
        else:
            sym_col, name_col = _detect_stock_columns(df_res)
            clicked = None
            if prefer_stock_tbl and sym_col is not None:
                clicked = render_stock_table(
                    df_res.reset_index(drop=True),
                    key="sql_res_stk_tbl",
                    height=520,
                    symbol_col=sym_col,
                    name_col=name_col or sym_col,
                )
            else:
                st.dataframe(df_res, use_container_width=True, height=520, hide_index=True)

            c_sp, c_dl = st.columns([4, 1])
            csv = df_res.to_csv(index=False, encoding="utf-8-sig")
            c_dl.download_button(
                label="下载 CSV",
                data=csv,
                file_name="sql_query_result.csv",
                mime="text/csv",
                use_container_width=True,
                key="sql_dl_csv",
            )

            if clicked:
                latest_dt = _load_latest_trade_date(con_id, db_path) or datetime.date.today().isoformat()
                sql_list = _extract_stock_list(
                    df_res, symbol_col=sym_col, name_col=name_col or sym_col
                ) if sym_col else []
                _kline_dialog(
                    con_id, db_path, clicked[0], clicked[1], latest_dt, stock_list=sql_list
                )

    # ── 5. 本次会话最近查询历史 ─────────────────────────────────────────
    hist = st.session_state.get("sql_history") or []
    if hist:
        with st.expander(f"🕘 本次会话查询历史（最近 {len(hist)} 条）", expanded=False):
            for idx_h, item in enumerate(hist):
                hc1, hc2 = st.columns([4.4, 0.8])
                one_line = " ".join(item["sql"].split())
                preview = one_line if len(one_line) <= 110 else one_line[:107] + "..."
                suffix = "+" if item["truncated"] else ""
                hc1.markdown(
                    f"`{item['time']}` · **{item['rows']}{suffix} 行** · {item['ms']} ms — `{preview}`"
                )
                if hc2.button("载入", use_container_width=True, key=f"sql_hist_load_{idx_h}"):
                    st.session_state["sql_editor_pending"] = item["sql"]
                    st.rerun()


def _run_db_write(db_path: str, fn):
    """在进程级互斥锁内释放只读连接 -> 打开短生命周期写连接执行 fn(con) -> 关闭并 GC -> 清理缓存。"""
    import gc
    import time
    from core.db import get_connection, init_tables

    abs_path = os.path.abspath(str(db_path))
    state = _get_db_state()
    with state["lock"]:
        _close_ro_conns(abs_path)
        wcon = None
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                wcon = get_connection(abs_path)
                break
            except duckdb.ConnectionException as e:
                last_err = e
                if "different configuration" not in str(e) or attempt == 3:
                    raise
                _close_ro_conns(None)
                time.sleep(0.1 * (attempt + 1))
        if wcon is None:
            assert last_err is not None
            raise last_err
        try:
            init_tables(wcon)
            res = fn(wcon)
        finally:
            try:
                wcon.close()
            finally:
                wcon = None
                gc.collect()
    return res


def _read_local_dragon_feed_status(db_path: str) -> dict:
    """读取本地 dragon_feed/manifest.json 状态，缺失或损坏时优雅返回未同步信息。"""
    from core.dragon_feed import FEED_MANIFEST_FILE, resolve_feed_dir

    feed_dir = resolve_feed_dir(db_path=db_path)
    if feed_dir is None:
        return {"exists": False, "feed_dir": "", "as_of_date": None}
    m_path = feed_dir / FEED_MANIFEST_FILE
    if not m_path.is_file():
        return {"exists": False, "feed_dir": str(feed_dir), "as_of_date": None}
    try:
        meta = json.loads(m_path.read_text(encoding="utf-8"))
        as_of = meta.get("as_of_date") if isinstance(meta, dict) else None
        return {"exists": True, "feed_dir": str(feed_dir), "as_of_date": str(as_of) if as_of else None}
    except Exception:
        return {"exists": False, "feed_dir": str(feed_dir), "as_of_date": None}


def _render_feed_sync_notice(res: dict) -> None:
    """按 sync_dragon_feed 返回状态在 UI 展示同步结果或离线降级提示。"""
    status = str(res.get("status") or "unknown")
    as_of = res.get("as_of_date") or "未知"
    fdir = res.get("feed_dir") or "未配置"
    err = res.get("error") or ""
    if status in ("downloaded", "downloaded_gh"):
        src = "gh CLI" if status == "downloaded_gh" else "Release / HTTP"
        st.success(f"Dragon Feed 同步完成（{src}）：最新日期 **{as_of}** ｜ 目录：`{fdir}`")
    elif status == "up_to_date":
        st.info(f"Dragon Feed 已是最新：最新日期 **{as_of}** ｜ 目录：`{fdir}`")
    elif status == "local_dir":
        st.info(f"正在使用本地环境变量 DRAGON_FEED_DIR：`{fdir}`")
    else:
        detail = f"（{err}）" if err else ""
        st.warning(
            f"Dragon Feed 未能在线同步（status=`{status}`）{detail}；"
            f"当前目录：`{fdir}`。纯量价模式仍可离线正常运行。"
        )


def render_swing_workbench(con_id: int, db_path: str) -> None:
    """EOD Systematic Swing 明日作战单、活跃持仓半自动记账、滑点归因与样本外成绩单工作台。"""
    import datetime
    import time
    import yaml
    from core.db import open_cursor
    from core.swing_backtest import run_walk_forward_backtest, select_whitelist_strategies
    from core.swing_ledger import (
        compute_ledger_attribution,
        record_buy_fill,
        record_sell_fill,
        snapshot_daily_nav,
        update_position_stop,
    )
    from core.swing_portfolio import DEFAULT_LIVE_CFG, generate_daily_order_sheet

    cfg_path = Path(__file__).parent.parent / "config" / "thresholds.yaml"
    try:
        with open(cfg_path, encoding="utf-8") as f:
            full_cfg = yaml.safe_load(f) or {}
    except Exception:
        full_cfg = {}
    live_cfg = {**DEFAULT_LIVE_CFG, **(full_cfg.get("swing_live") or {})}
    bt_cfg = full_cfg.get("swing_backtest") or {}
    radar_cfg = _load_market_radar_cfg()

    latest_dt = _load_latest_trade_date(con_id, db_path) or datetime.date.today().isoformat()
    try:
        default_dt = datetime.date.fromisoformat(latest_dt[:10])
    except ValueError:
        default_dt = datetime.date.today()
    trade_dates = _load_recent_trade_dates(con_id, db_path, limit=250)

    feed_st = _read_local_dragon_feed_status(db_path)
    if feed_st.get("as_of_date"):
        st.caption(
            f"🐉 本地 Dragon Feed 最新日期：**{feed_st['as_of_date']}** ｜ 目录：`{feed_st['feed_dir']}`"
        )
    else:
        st.caption(
            f"🐉 本地 Dragon Feed：**尚未同步**（目录：`{feed_st['feed_dir'] or '未配置'}`；"
            "可前往「⚙️ 数据管理」同步，或保持纯量价模式离线使用）"
        )

    sw_running = bool(st.session_state.get("sw_running"))
    sw_task = st.session_state.get("sw_task")
    if sw_running and isinstance(sw_task, dict):
        sw_kind = str(sw_task.get("kind") or "")
        sw_label = "T+1 样本外回测" if sw_kind == "backtest" else "生成 / 刷新明日指令单"
        st.warning(f"🔒 正在执行：**{sw_label}**。执行期间已锁定页面切换，请勿关闭或刷新浏览器…")
        st.session_state["sw_guard_armed"] = True
        set_page_leave_guard(True)
        # 先插一次渲染让侧边栏与按钮全部置灰锁定，再执行阻塞计算
        if not st.session_state.get("sw_started"):
            st.session_state["sw_started"] = True
            st.rerun()
        try:
            if sw_kind == "gen_orders":
                with st.spinner("正在生成 / 刷新明日交易指令单，请稍候..."):
                    _, reg = _run_db_write(
                        db_path,
                        lambda wcon: generate_daily_order_sheet(
                            wcon,
                            str(sw_task["as_of"]),
                            account_equity=float(sw_task["equity"]),
                            live_cfg=live_cfg,
                            bt_cfg=bt_cfg,
                            radar_cfg=radar_cfg,
                            db_path=db_path,
                            persist=True,
                        ),
                    )
                st.session_state["sw_last_regime"] = reg
            elif sw_kind == "backtest":
                t0 = time.perf_counter()
                prog_bar = st.progress(0.0, text="正在准备 T+1 样本外回测...")
                summary_df, trades = _run_db_write(
                    db_path,
                    lambda wcon: run_walk_forward_backtest(
                        wcon,
                        split_date=str(sw_task["split_date"]),
                        start_date=sw_task.get("start_date"),
                        mode=str(sw_task["mode"]),
                        cfg=bt_cfg,
                        db_path=db_path,
                        save_summary=True,
                        progress_cb=lambda frac, msg: prog_bar.progress(frac, text=msg),
                    ),
                )
                elapsed = time.perf_counter() - t0
                n_strats = int(summary_df["strategy"].nunique()) if not summary_df.empty else 0
                wl = (
                    select_whitelist_strategies(summary_df, min_oos_r=0.20, min_trades=10, max_per_family=2)
                    if not summary_df.empty
                    else []
                )
                st.session_state["sw_last_bt_result"] = {
                    "mode": str(sw_task["mode"]),
                    "split_date": str(sw_task["split_date"]),
                    "start_date": sw_task.get("start_date"),
                    "elapsed": elapsed,
                    "n_strats": n_strats,
                    "n_signals": len(trades),
                    "whitelist": wl,
                }
        except Exception as e:
            st.session_state["sw_last_error"] = f"{sw_label}失败：{e}"
        finally:
            st.session_state["sw_running"] = False
            st.session_state.pop("sw_task", None)
            st.session_state.pop("sw_started", None)
            st.session_state.pop("sw_guard_armed", None)
            set_page_leave_guard(False)
        st.rerun()
    elif st.session_state.pop("sw_guard_armed", False):
        set_page_leave_guard(False)

    last_sw_err = st.session_state.pop("sw_last_error", None)
    if last_sw_err:
        st.error(last_sw_err)

    sw_clicked = None
    sw_clicked_list: list[tuple[str, str]] = []
    sw_clicked_dt = latest_dt

    tab_orders, tab_pos, tab_attr = st.tabs([
        "📋 明日交易指令单",
        "💼 活跃持仓与半自动记账",
        "📊 实盘归因与回测成绩单",
    ])

    # ── Tab 1：明日交易指令单 ────────────────────────────────────────────
    with tab_orders:
        tc1, tc2, tc3 = st.columns([1.4, 1.4, 1.2])
        if trade_dates:
            as_of_in = str(tc1.selectbox("依据收盘日", options=trade_dates, index=0, key="sw_as_of_sel", disabled=sw_running))
        else:
            as_of_in = tc1.date_input("依据收盘日", value=default_dt, key="sw_as_of_cal", disabled=sw_running).isoformat()
        equity_in = tc2.number_input(
            "账户总权益（元）",
            min_value=50_000.0,
            max_value=500_000_000.0,
            value=float(live_cfg.get("account_equity_yuan", 500_000.0)),
            step=50_000.0,
            key="sw_equity",
            disabled=sw_running,
        )
        tc3.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
        if tc3.button("⚡ 生成 / 刷新明日指令单", type="primary", use_container_width=True, key="sw_gen_btn", disabled=sw_running):
            st.session_state["sw_running"] = True
            st.session_state["sw_started"] = False
            st.session_state["sw_task"] = {
                "kind": "gen_orders",
                "as_of": as_of_in.strip(),
                "equity": float(equity_in),
            }
            st.rerun()

        last_reg = st.session_state.get("sw_last_regime")
        if isinstance(last_reg, dict):
            dd_txt = " ｜ ⚠️ 触发 -8% 回撤风险减半器" if last_reg.get("drawdown_halved") else ""
            st.info(
                f"**{last_reg.get('radar_badge', '')}** — {last_reg.get('note', '')}"
                f" ｜ 最大总仓位 **{last_reg.get('max_total_exposure', 0.0):.0%}**"
                f" ｜ 单笔 1R **{last_reg.get('unit_risk_pct', 0.0):.2%}**{dd_txt}"
            )

        cur = open_cursor(get_con(db_path))
        try:
            orders_df = cur.execute(
                """
                SELECT
                    CAST(plan_for_date AS VARCHAR) AS "执行日",
                    order_side                     AS "指令",
                    priority_rank                  AS "顺位",
                    symbol                         AS "代码",
                    name                           AS "名称",
                    primary_theme                  AS "主线题材",
                    shares                         AS "建议股数",
                    ref_close_bfq                  AS "T日收盘",
                    limit_low_bfq                  AS "开盘下界",
                    limit_high_bfq                 AS "开盘上界",
                    stop_price_bfq                 AS "止损保护价",
                    planned_weight_pct             AS "计划仓位%",
                    planned_risk_pct               AS "计划1R%",
                    expected_r                     AS "期望R",
                    action_reason                  AS "触发依据"
                FROM swing_order_sheet_daily
                WHERE as_of_date = CAST($1 AS DATE)
                ORDER BY
                    CASE order_side WHEN 'SELL' THEN 0 WHEN 'UPDATE_STOP' THEN 1 ELSE 2 END,
                    priority_rank
                """,
                [as_of_in.strip()],
            ).df()
        except Exception:
            orders_df = pd.DataFrame()
        finally:
            cur.close()

        if orders_df.empty:
            st.info(f"{as_of_in} 暂无已落库的指令单。点击上方「⚡ 生成 / 刷新明日指令单」即可按当日行情与持仓生成。")
        else:
            ord_tbl = orders_df.reset_index(drop=True)
            c_ord = render_stock_table(ord_tbl, key="sw_orders_tbl", height=420, searchable=False)
            if c_ord and not sw_clicked:
                sw_clicked, sw_clicked_list, sw_clicked_dt = c_ord, _extract_stock_list(ord_tbl), as_of_in.strip()
            st.caption(
                "次日 09:25 集合竞价对照「开盘下界 ~ 开盘上界」挂单（超出上界不追高、跌破下界不接破位）；"
                "单票市值 ≤ 25%，同主线/二级行业 ≤ 35%，总持仓 ≤ 5 只。"
            )

    # ── Tab 2：活跃持仓与半自动记账 ──────────────────────────────────────
    with tab_pos:
        cur = open_cursor(get_con(db_path))
        try:
            pos_df = cur.execute(
                """
                SELECT
                    symbol            AS "代码",
                    name              AS "名称",
                    primary_theme     AS "主线题材",
                    industry_name     AS "行业",
                    CAST(entry_date AS VARCHAR) AS "买入日",
                    entry_price_bfq   AS "成本价",
                    shares            AS "股数",
                    init_stop_bfq     AS "初始止损",
                    current_stop_bfq  AS "当前止损",
                    risk_1r_yuan      AS "1R风险(元)",
                    is_leader_mode    AS "领头羊锁仓",
                    entry_strategy    AS "入场策略"
                FROM portfolio_positions
                ORDER BY entry_date DESC, symbol
                """
            ).df()
        except Exception:
            pos_df = pd.DataFrame()
        finally:
            cur.close()

        st.markdown("##### 💼 当前活跃持仓（实盘状态表）")
        if pos_df.empty:
            st.info("当前空仓（portfolio_positions 无记录）。")
        else:
            pos_tbl = pos_df.reset_index(drop=True)
            c_pos = render_stock_table(pos_tbl, key="sw_pos_tbl", height=320, searchable=False)
            if c_pos and not sw_clicked:
                sw_clicked, sw_clicked_list, sw_clicked_dt = c_pos, _extract_stock_list(pos_tbl), latest_dt

        st.divider()
        f1, f2 = st.columns(2)
        with f1:
            st.markdown("##### 🟢 录入买入成交")
            with st.form("sw_buy_form"):
                b_sym = st.text_input("代码（如 sh603169）", key="sw_b_sym")
                b_name = st.text_input("名称", key="sw_b_name")
                bc1, bc2 = st.columns(2)
                b_date = bc1.date_input("成交日期", value=default_dt, key="sw_b_date")
                b_shares = bc2.number_input("股数（100整数倍）", min_value=100, step=100, value=1000, key="sw_b_sh")
                bc3, bc4 = st.columns(2)
                b_px = bc3.number_input("实际成交价", min_value=0.01, step=0.1, value=10.0, format="%.2f", key="sw_b_px")
                b_stop = bc4.number_input("初始止损价", min_value=0.01, step=0.1, value=9.3, format="%.2f", key="sw_b_stop")
                b_theme = st.text_input("主线题材（可选）", key="sw_b_th")
                if st.form_submit_button("确认记入买入", use_container_width=True):
                    if not b_sym.strip():
                        st.warning("请填写股票代码")
                    else:
                        try:
                            _run_db_write(
                                db_path,
                                lambda wcon: record_buy_fill(
                                    wcon,
                                    trade_date=b_date.isoformat(),
                                    symbol=b_sym.strip(),
                                    name=b_name.strip(),
                                    shares=int(b_shares),
                                    actual_fill_price=float(b_px),
                                    init_stop_bfq=float(b_stop),
                                    primary_theme=b_theme.strip(),
                                ),
                            )
                            st.success(f"已记入买入 {b_sym.strip()} {int(b_shares)} 股 @ {b_px:.2f}")
                            st.rerun()
                        except Exception as e:
                            st.error(f"记账失败：{e}")

        with f2:
            st.markdown("##### 🔴 录入卖出成交 / 更新止损")
            with st.form("sw_sell_form"):
                s_sym = st.text_input("代码（须在当前持仓中）", key="sw_s_sym")
                sc1, sc2 = st.columns(2)
                s_date = sc1.date_input("成交日期", value=default_dt, key="sw_s_date")
                s_shares = sc2.number_input("卖出股数", min_value=100, step=100, value=1000, key="sw_s_sh")
                sc3, sc4 = st.columns(2)
                s_px = sc3.number_input("实际卖出价", min_value=0.01, step=0.1, value=10.5, format="%.2f", key="sw_s_px")
                s_reason = sc4.selectbox(
                    "出场原因",
                    ["TRAILING_MA10", "STOP_LOSS", "BREAKEVEN_STOP", "TIME_STOP", "CYCLE_EBB_EXIT", "MANUAL"],
                    key="sw_s_reason",
                )
                if st.form_submit_button("确认记入卖出", use_container_width=True):
                    if not s_sym.strip():
                        st.warning("请填写股票代码")
                    else:
                        try:
                            res = _run_db_write(
                                db_path,
                                lambda wcon: record_sell_fill(
                                    wcon,
                                    trade_date=s_date.isoformat(),
                                    symbol=s_sym.strip(),
                                    shares=int(s_shares),
                                    actual_fill_price=float(s_px),
                                    exit_reason=s_reason,
                                ),
                            )
                            st.success(
                                f"已记入卖出 {s_sym.strip()}，净盈亏 {res['realized_pnl_yuan']:+.2f} 元"
                                f"（实现 R = {res['realized_r']}）"
                            )
                            st.rerun()
                        except Exception as e:
                            st.error(f"记账失败：{e}")

            with st.form("sw_stop_form"):
                uc1, uc2, uc3 = st.columns([1.4, 1.0, 1.0])
                u_sym = uc1.text_input("移损代码", key="sw_u_sym")
                u_stop = uc2.number_input("新止损价", min_value=0.01, step=0.1, value=10.0, format="%.2f", key="sw_u_stop")
                u_leader = uc3.checkbox("领头羊锁仓", value=False, key="sw_u_lead")
                if st.form_submit_button("✏️ 更新持仓止损 / 锁仓模式", use_container_width=True):
                    if not u_sym.strip():
                        st.warning("请填写持仓代码")
                    else:
                        try:
                            _run_db_write(
                                db_path,
                                lambda wcon: update_position_stop(
                                    wcon,
                                    u_sym.strip(),
                                    float(u_stop),
                                    is_leader_mode=bool(u_leader),
                                    updated_date=latest_dt,
                                ),
                            )
                            st.success(f"已更新 {u_sym.strip()} 止损位至 {u_stop:.2f}")
                            st.rerun()
                        except Exception as e:
                            st.error(f"移损失败：{e}")

            with st.form("sw_nav_form"):
                nc1, nc2 = st.columns(2)
                nav_date = nc1.date_input("净值快照日", value=default_dt, key="sw_nav_d")
                nav_cash = nc2.number_input("可用现金（元）", min_value=0.0, step=10_000.0, value=float(live_cfg.get("account_equity_yuan", 500_000.0)), key="sw_nav_c")
                if st.form_submit_button("📸 记录今日账户净值快照", use_container_width=True):
                    try:
                        snap = _run_db_write(
                            db_path,
                            lambda wcon: snapshot_daily_nav(wcon, nav_date.isoformat(), cash_yuan=float(nav_cash)),
                        )
                        st.success(f"净值已记录：总权益 {snap['equity_yuan']:,.2f} 元，回撤 {snap['drawdown_pct']*100:.2f}%")
                        st.rerun()
                    except Exception as e:
                        st.error(f"记录净值失败：{e}")

    # ── Tab 3：实盘归因、滑点监控与回测成绩单 ────────────────────────────
    with tab_attr:
        cur = open_cursor(get_con(db_path))
        try:
            attr = compute_ledger_attribution(
                cur,
                as_of_date=latest_dt,
                account_equity=float(live_cfg.get("account_equity_yuan", 500_000.0)),
                drawdown_threshold=float(live_cfg.get("drawdown_halve_pct", 0.08)),
            )
            ledger_df = cur.execute(
                """
                SELECT
                    CAST(trade_date AS VARCHAR) AS "日期",
                    side                        AS "方向",
                    symbol                      AS "代码",
                    name                        AS "名称",
                    shares                      AS "股数",
                    planned_price               AS "计划价",
                    actual_fill_price           AS "成交价",
                    slippage_bps                AS "滑点(bps)",
                    realized_pnl_yuan           AS "实现盈亏(元)",
                    realized_r                  AS "实现R",
                    exit_reason                 AS "原因"
                FROM trades_ledger
                ORDER BY trade_date DESC, created_at DESC
                LIMIT 100
                """
            ).df()
            eval_df = cur.execute(
                """
                SELECT
                    eval_mode            AS "模式",
                    split_tag            AS "区间",
                    pattern_family       AS "形态族",
                    strategy             AS "策略",
                    bucket_filter        AS "桶过滤",
                    signals_cnt          AS "信号数",
                    filled_trades        AS "成交笔数",
                    unfillable_rate_pct  AS "一字不可买%",
                    win_rate_pct         AS "胜率%",
                    payoff_ratio         AS "盈亏比",
                    expectancy_r         AS "期望R",
                    max_consec_losses    AS "最大连亏"
                FROM strategy_eval_summary
                ORDER BY eval_mode, split_tag, expectancy_r DESC NULLS LAST
                """
            ).df()
        except Exception:
            attr = {
                "closed_trades": 0, "win_rate_pct": None, "avg_realized_r": None,
                "total_realized_pnl": 0.0, "avg_slippage_bps": None,
                "current_drawdown_pct": 0.0, "drawdown_halved": False,
            }
            ledger_df = pd.DataFrame()
            eval_df = pd.DataFrame()
        finally:
            cur.close()

        a1, a2, a3, a4, a5 = st.columns(5)
        a1.metric("已平仓笔数", f"{attr['closed_trades']}")
        a2.metric("实盘胜率", "—" if attr["win_rate_pct"] is None else f"{attr['win_rate_pct']:.1f}%")
        a3.metric("实盘平均 R", "—" if attr["avg_realized_r"] is None else f"{attr['avg_realized_r']:+.2f}R")
        a4.metric("平均滑点", "—" if attr["avg_slippage_bps"] is None else f"{attr['avg_slippage_bps']:+.1f} bps")
        a5.metric(
            "当前回撤",
            f"{attr['current_drawdown_pct']:.2f}%",
            "风险已减半" if attr["drawdown_halved"] else "正常预算",
        )

        st.markdown("##### 🧾 交割账本明细（最近 100 笔）")
        if ledger_df.empty:
            st.info("暂无交割记录。")
        else:
            led_tbl = ledger_df.reset_index(drop=True)
            c_led = render_stock_table(led_tbl, key="sw_ledger_tbl", height=360, searchable=False)
            if c_led and not sw_clicked:
                sw_clicked, sw_clicked_list, sw_clicked_dt = c_led, _extract_stock_list(led_tbl), latest_dt

        st.divider()
        st.markdown("##### 🧪 T+1 真实摩擦样本外回测成绩单（`strategy_eval_summary`）")
        bc1, bc2, bc3, bc4 = st.columns([1.2, 1.2, 1.1, 1.25])
        bt_start_in = bc1.date_input(
            "起始日期（留空=全量历史）",
            value=None,
            key="sw_bt_start_d",
            disabled=sw_running,
        )
        bt_split_in = bc2.date_input(
            "样本内外切分日 (split_date)",
            value=datetime.date(2026, 1, 1),
            key="sw_bt_split_d",
            disabled=sw_running,
        )
        bt_mode_in = bc3.selectbox(
            "回测模式",
            options=["price_only", "dragon_ab"],
            index=0,
            key="sw_bt_mode",
            disabled=sw_running,
        )
        bc4.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
        if bc4.button("🧪 运行样本外回测", type="primary", use_container_width=True, key="sw_bt_run_btn", disabled=sw_running):
            if bt_split_in is None:
                st.error("请选择样本内外切分日。")
            else:
                st.session_state["sw_running"] = True
                st.session_state["sw_started"] = False
                st.session_state["sw_task"] = {
                    "kind": "backtest",
                    "start_date": bt_start_in.isoformat() if bt_start_in is not None else None,
                    "split_date": bt_split_in.isoformat(),
                    "mode": bt_mode_in,
                }
                st.rerun()

        last_bt = st.session_state.pop("sw_last_bt_result", None)
        if isinstance(last_bt, dict):
            if last_bt["n_strats"] > 0:
                wl_txt = f" ｜ OOS 推荐白名单：`{', '.join(last_bt['whitelist'])}`" if last_bt.get("whitelist") else ""
                st.success(
                    f"样本外回测完成（模式=`{last_bt['mode']}`，切分日=`{last_bt['split_date']}`）："
                    f"耗时 **{last_bt['elapsed']:.1f}s**，命中 **{last_bt['n_strats']}** 个策略，"
                    f"共评估 **{last_bt['n_signals']}** 条信号{wl_txt}"
                )
            else:
                st.warning(
                    f"回测已完成（耗时 **{last_bt['elapsed']:.1f}s**），"
                    f"但在模式 `{last_bt['mode']}` 下暂无满足条件的信号或行情数据。"
                )

        if eval_df.empty:
            st.caption("尚未运行离线回测；点击上方「🧪 运行样本外回测」即可一键计算并落库。")
        else:
            st.dataframe(eval_df, use_container_width=True, hide_index=True)

    if sw_clicked:
        _kline_dialog(
            con_id, db_path, sw_clicked[0], sw_clicked[1], sw_clicked_dt, stock_list=sw_clicked_list
        )


# ---------------------------------------------------------------------------
# Main UI
# ---------------------------------------------------------------------------

def main() -> None:
    import os

    inject_theme_css()

    db_path = _db_path_from_args()
    if not db_path:
        # 默认数据库：仓库 data/tdx.db，无需用户选择
        repo_root = str(Path(__file__).parent.parent)
        os.makedirs(os.path.join(repo_root, "data"), exist_ok=True)
        db_path = os.path.join(repo_root, "data", "tdx.db")

    db_exists = os.path.exists(db_path)
    dm_running = bool(st.session_state.get("dm_running"))
    sw_running = bool(st.session_state.get("sw_running"))
    nav_locked = dm_running or sw_running

    # 数据库可能尚未初始化（首次使用），连接失败时仍允许进入数据管理模块；
    # 数据管理任务运行期间不主动建立只读连接，避免与写入子进程争用 DuckDB 文件锁。
    con_id: int | None = None
    con_err: str | None = None
    latest_date: str | None = None
    if not dm_running:
        try:
            con = get_con(db_path)
            con_id = id(con)
            if db_exists:
                latest_date = _load_latest_trade_date(con_id, db_path)
        except Exception as e:
            con_err = str(e)

    if "module" not in st.session_state:
        # 首次启动若数据库尚未初始化，直接引导到数据管理
        st.session_state.module = "sanxianhong" if db_exists else "data_mgmt"

    # 执行长耗时 / 写库任务时强制停留在当前任务页，禁止切出
    if dm_running:
        st.session_state.module = "data_mgmt"
    elif sw_running:
        st.session_state.module = "swing_workbench"

    lock_reason = (
        "数据任务执行中，已锁定页面切换"
        if dm_running
        else "波段任务执行中，已锁定页面切换"
    )
    with st.sidebar:
        render_sidebar_brand()
        new_mod = render_sidebar_nav(
            st.session_state.module,
            locked=nav_locked,
            lock_reason=lock_reason,
        )
        if not nav_locked and new_mod != st.session_state.module:
            st.session_state.module = new_mod
            st.rerun()
        render_sidebar_db_card(db_path, db_exists, latest_date=latest_date)

    module = st.session_state.module
    render_page_header(module, latest_date=latest_date)

    if module == "data_mgmt":
        render_data_mgmt(db_path)
        return

    if con_id is None:
        st.error(f"无法连接数据库: {con_err}")
        st.info("如果是首次使用，请先到 ⚙️ 数据与更新管理 初始化数据。")
        return

    if module == "sanxianhong":
        render_sanxianhong(con_id, db_path)
    elif module == "sanxianhong_short":
        render_sanxianhong_short(con_id, db_path)
    elif module == "screen":
        render_screen(con_id, db_path)
    elif module == "breadth":
        render_breadth(con_id, db_path)
    elif module == "turnover":
        render_turnover(con_id, db_path)
    elif module == "volume_surge":
        render_volume_surge(con_id, db_path)
    elif module == "patterns":
        render_patterns(con_id, db_path)
    elif module == "swing_workbench":
        render_swing_workbench(con_id, db_path)
    elif module == "sql_console":
        render_sql_console(con_id, db_path)
    elif module == "sentiment":
        render_sentiment(con_id, db_path)


if __name__ == "__main__":
    main()
