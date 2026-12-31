"""三线红榜单（长周期 strict/loose + 短周期 RPS5/10/20）页面。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.db_state import (
    _COL_CFG,
    _attach_industry,
    _table_columns,
    apply_dragon_tag_filter,
    get_con,
    load_blocks,
    load_industry,
)
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import render_date_nav, render_page_header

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
    view = apply_dragon_tag_filter(
        con_id, db_path, view, selected_date, key_prefix="szh", code_col="代码"
    )
    if view.empty:
        st.info("当前主线过滤条件下无符合个股")
        clicked = None
        clicked_list: list[tuple[str, str]] = []
    else:
        clicked = render_stock_table(view, key="szh_tbl", height=600)
        clicked_list = _extract_stock_list(view) if clicked else []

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
    view = apply_dragon_tag_filter(
        con_id, db_path, view, selected_date, key_prefix="szhs", code_col="代码"
    )

    if view.empty:
        st.info("当前主线过滤条件下无符合个股")
        clicked = None
        clicked_list: list[tuple[str, str]] = []
    else:
        clicked = render_stock_table(view, key="szhs_tbl", height=600)
        clicked_list = _extract_stock_list(view) if clicked else []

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

