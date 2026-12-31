"""自选 RPS / 近高比多维筛选页面。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.db_state import filter_dragon_tags, get_con, render_dragon_filter_bar
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import render_date_nav, render_page_header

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
        bucket_mode, hide_vetoed = render_dragon_filter_bar("sc")
        cols = [c for c in df.columns if c != "在榜"]
        on_board = filter_dragon_tags(
            con_id, db_path, df[df["在榜"] == True][cols].reset_index(drop=True),
            selected_date, bucket_mode=bucket_mode, hide_vetoed=hide_vetoed, code_col="symbol",
        )
        off_board = filter_dragon_tags(
            con_id, db_path, df[df["在榜"] == False][cols].reset_index(drop=True),
            selected_date, bucket_mode=bucket_mode, hide_vetoed=hide_vetoed, code_col="symbol",
        )
        bd_tbl = filter_dragon_tags(
            con_id, db_path, df_board_only.reset_index(drop=True),
            selected_date, bucket_mode=bucket_mode, hide_vetoed=hide_vetoed, code_col="symbol",
        )

        t1, t2, t3 = st.tabs([
            f"自选 ∩ 在榜 ({len(on_board)})",
            f"自选独有 ({len(off_board)})",
            f"榜单独有 ({len(bd_tbl)})",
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
            if bd_tbl.empty:
                st.info("无")
            else:
                c_bd = render_stock_table(
                    bd_tbl, key="sc_board_tbl", height=520
                )
                if c_bd and not sc_clicked:
                    sc_clicked, sc_list = c_bd, _extract_stock_list(bd_tbl)
        if sc_clicked:
            _kline_dialog(
                con_id, db_path, sc_clicked[0], sc_clicked[1], selected_date, stock_list=sc_list
            )

