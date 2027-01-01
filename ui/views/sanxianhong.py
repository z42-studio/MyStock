"""三线红榜单（长周期 strict/loose + 短周期 RPS5/10/20）NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import pandas as pd
from nicegui import ui

from ui.components import (
    render_date_nav,
    render_dragon_filter_bar,
    render_kpi_row,
    render_pill_toggle,
    render_stock_aggrid,
    render_view_tabs,
)
from ui.db_state import (
    _attach_industry,
    _table_columns,
    filter_dragon_tags,
    get_con,
    load_blocks,
    load_industry,
    ttl_cache,
)


@ttl_cache(ttl=300)
def load_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT trade_date FROM sanxianhong_daily "
            "WHERE formula_version IN ('strict', 'loose') "
            "ORDER BY trade_date DESC LIMIT 120"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_sanxianhong(
    _con_id: int,
    db_path: str,
    trade_date: str,
    version: str,
    block_filter: str | None,
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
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
        df = cur.execute(sql, [trade_date, version]).df()
    except Exception:
        df = pd.DataFrame()
    finally:
        cur.close()
    if block_filter and block_filter != "全部" and not df.empty:
        df = df.drop_duplicates(subset=["代码"])
    return df


@ttl_cache(ttl=300)
def load_new_entries(_con_id: int, db_path: str, trade_date: str, version: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute("""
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
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_exits(_con_id: int, db_path: str, trade_date: str, version: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        row = cur.execute("""
            SELECT MAX(trade_date) FROM sanxianhong_daily
            WHERE trade_date < $1 AND formula_version = $2
        """, [trade_date, version]).fetchone()
        prev_date = row[0] if row and row[0] else None
        if not prev_date:
            return pd.DataFrame()
        return cur.execute("""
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
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_short_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT trade_date FROM sanxianhong_daily "
            "WHERE formula_version = 'short' "
            "ORDER BY trade_date DESC LIMIT 120"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=300)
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
    cur = con.cursor()
    try:
        df = cur.execute(sql, [trade_date]).df()
    except Exception:
        df = pd.DataFrame()
    finally:
        cur.close()
    if block_filter and block_filter != "全部" and not df.empty:
        df = df.drop_duplicates(subset=["代码"])
    return df


@ttl_cache(ttl=300)
def load_short_new_entries(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    con = get_con(db_path)
    szh_cols = _table_columns(con, "sanxianhong_daily")
    rps_cols = _table_columns(con, "rps_stock_daily")
    rps5_expr = "COALESCE(s.rps5, r.rps5)" if "rps5" in szh_cols else "r.rps5"
    rps10_expr = "COALESCE(s.rps10, r.rps10)" if "rps10" in szh_cols else "r.rps10"
    rps20_expr = "COALESCE(s.rps20, r.rps20)" if "rps20" in szh_cols else "r.rps20"
    hhv60_expr = "COALESCE(r.h_div_hhv60, s.h_div_hhv150)" if "h_div_hhv60" in rps_cols else "s.h_div_hhv150"
    cur = con.cursor()
    try:
        return cur.execute(f"""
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
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_short_exits(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    con = get_con(db_path)
    szh_cols = _table_columns(con, "sanxianhong_daily")
    rps_cols = _table_columns(con, "rps_stock_daily")
    rps5_expr = "COALESCE(p.rps5, r.rps5)" if "rps5" in szh_cols else "r.rps5"
    rps10_expr = "COALESCE(p.rps10, r.rps10)" if "rps10" in szh_cols else "r.rps10"
    rps20_expr = "COALESCE(p.rps20, r.rps20)" if "rps20" in szh_cols else "r.rps20"
    hhv60_expr = "COALESCE(r.h_div_hhv60, p.h_div_hhv150)" if "h_div_hhv60" in rps_cols else "p.h_div_hhv150"
    cur = con.cursor()
    try:
        row = cur.execute("""
            SELECT MAX(trade_date) FROM sanxianhong_daily
            WHERE trade_date < $1 AND formula_version = 'short'
        """, [trade_date]).fetchone()
        prev_date = row[0] if row and row[0] else None
        if not prev_date:
            return pd.DataFrame()
        return cur.execute(f"""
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
        return pd.DataFrame()
    finally:
        cur.close()


def _render_szh_common(
    con_id: int,
    db_path: str,
    open_kline: Callable,
    *,
    is_short: bool,
) -> None:
    dates = load_short_dates(con_id, db_path) if is_short else load_dates(con_id, db_path)
    if not dates:
        msg = "暂无短周期三线红数据，请先在「数据与更新管理」初始化或刷新数据。" if is_short else "sanxianhong_daily 暂无数据，请先初始化历史数据。"
        ui.label(msg).classes("text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full")
        return

    sort_opts = (
        ["连续天数", "60日在榜", "上榜次数", "RPS5", "RPS10", "RPS20", "近高比60", "近高比150", "流通市值亿", "涨跌幅", "换手率"]
        if is_short
        else ["连续天数", "60日在榜", "上榜次数", "RPS50", "RPS120", "RPS250", "近高比", "流通市值亿", "涨跌幅", "换手率"]
    )
    state: dict[str, Any] = {
        "date": dates[0],
        "version": "short" if is_short else "strict",
        "block": "全部",
        "hhv_opt": "不限",
        "hhv_min": 0.85,
        "sort_col": "连续天数",
        "sort_asc": False,
        "bucket": "全部",
        "hide_veto": False,
        "tab": "all",
    }
    ind_df = load_industry(con_id, db_path)
    default_sub = "RPS_SHORT" if is_short else "RPS_LONG"

    @ui.refreshable
    def body() -> None:
        sel_d = state["date"]
        ver = state["version"]
        blk = state["block"]
        blocks = load_blocks(con_id, db_path, sel_d, ver)
        if blk not in blocks:
            blk = "全部"
            state["block"] = blk

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                render_date_nav(dates, sel_d, lambda d: _update(date=d))
                ui.button("最新", on_click=lambda: _update(date=dates[0])).props(
                    "outline dense size=sm"
                ).classes("px-2.5").set_enabled(sel_d != dates[0])
                if not is_short:
                    render_pill_toggle(
                        {"strict": "严格版 (strict)", "loose": "宽松版 (loose)"},
                        value=ver,
                        on_change=lambda v: _update(version=v),
                    )
                ui.select(
                    options=blocks,
                    value=blk,
                    label="板块筛选",
                    with_input=True,
                    on_change=lambda e: _update(block=e.value or "全部"),
                ).props("dense outlined options-dense").classes("w-52")
                if is_short:
                    ui.select(
                        options=["不限", "60日近高比", "150日近高比", "250日近高比"],
                        value=state["hhv_opt"],
                        label="近高比筛选",
                        on_change=lambda e: _update(hhv_opt=e.value or "不限"),
                    ).props("dense outlined options-dense").classes("w-36")
                    ui.number(
                        "近高比 ≥",
                        value=state["hhv_min"],
                        min=0.0,
                        max=1.0,
                        step=0.01,
                        format="%.2f",
                        on_change=lambda e: _update(hhv_min=float(e.value or 0.0)),
                    ).props("dense outlined").classes("w-28").set_enabled(state["hhv_opt"] != "不限")
                ui.select(
                    options=sort_opts,
                    value=state["sort_col"],
                    label="排序列",
                    on_change=lambda e: _update(sort_col=e.value or "连续天数"),
                ).props("dense outlined options-dense").classes("w-32")
                ui.checkbox(
                    "升序",
                    value=state["sort_asc"],
                    on_change=lambda e: _update(sort_asc=bool(e.value)),
                ).props("dense")

            render_dragon_filter_bar(
                state["bucket"],
                state["hide_veto"],
                lambda b, h: _update(bucket=b, hide_veto=h),
            )

        if is_short:
            df_all = load_short_sanxianhong(con_id, db_path, sel_d, blk)
            df_new = load_short_new_entries(con_id, db_path, sel_d)
            df_exit = load_short_exits(con_id, db_path, sel_d)
            hhv_map = {"60日近高比": "近高比60", "150日近高比": "近高比150", "250日近高比": "近高比250"}
            hhv_col = hhv_map.get(state["hhv_opt"])
            if hhv_col:
                if not df_all.empty and hhv_col in df_all.columns:
                    df_all = df_all[df_all[hhv_col] >= float(state["hhv_min"])]
                if not df_new.empty and hhv_col in df_new.columns:
                    df_new = df_new[df_new[hhv_col] >= float(state["hhv_min"])]
            drop_c = [] if state["hhv_opt"] == "250日近高比" else ["近高比250"]
            df_all = df_all.drop(columns=[c for c in drop_c if c in df_all.columns], errors="ignore")
            df_new = df_new.drop(columns=[c for c in drop_c if c in df_new.columns], errors="ignore")
            df_exit = df_exit.drop(columns=[c for c in drop_c if c in df_exit.columns], errors="ignore")
        else:
            df_all = load_sanxianhong(con_id, db_path, sel_d, ver, blk)
            df_new = load_new_entries(con_id, db_path, sel_d, ver)
            df_exit = load_exits(con_id, db_path, sel_d, ver)

        if not ind_df.empty:
            if not df_all.empty:
                df_all = _attach_industry(df_all, ind_df)
            if not df_new.empty:
                df_new = _attach_industry(df_new, ind_df)
            if not df_exit.empty:
                df_exit = _attach_industry(df_exit, ind_df)

        sc = state["sort_col"]
        if not df_all.empty and sc in df_all.columns:
            df_all = df_all.sort_values(sc, ascending=bool(state["sort_asc"]), na_position="last").reset_index(drop=True)

        view_all = filter_dragon_tags(
            con_id, db_path, df_all, sel_d,
            bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
        )
        rps_col = "RPS5" if is_short else "RPS50"
        avg_days = f"{view_all['连续天数'].mean():.1f} 天" if (not view_all.empty and "连续天数" in view_all.columns) else "—"
        avg_rps = f"{view_all[rps_col].mean():.1f}" if (not view_all.empty and rps_col in view_all.columns and view_all[rps_col].notna().any()) else "—"
        avg_mv = f"{view_all['流通市值亿'].mean():.1f} 亿" if (not view_all.empty and "流通市值亿" in view_all.columns and view_all["流通市值亿"].notna().any()) else "—"
        avg_chg = f"均涨幅 {view_all['涨跌幅'].mean():+.2f}%" if (not view_all.empty and "涨跌幅" in view_all.columns) else sel_d

        render_kpi_row([
            ("在榜股票数", f"{len(view_all)} 只", f"原池 {len(df_all)} 只"),
            ("平均连续天数", avg_days, avg_chg),
            (f"平均 {rps_col}", avg_rps, "短周期动量" if is_short else "中长线强度"),
            ("平均流通市值", avg_mv, None),
            ("今日新上榜", f"{len(df_new)} 只", "连续天数 = 1"),
            ("今日退榜", f"{len(df_exit)} 只", "较上交易日剔除"),
        ])

        render_view_tabs(
            {
                "all": f"📋 完整榜单 ({len(view_all)})",
                "new": f"🆕 今日新进 ({len(df_new)})",
                "exit": f"🚪 今日离场 ({len(df_exit)})",
            },
            value=state["tab"],
            on_change=lambda v: _update(tab=v),
        )

        def _click(sym: str, nm: str, slist: list[tuple[str, str]]) -> None:
            open_kline(sym, nm, sel_d, default_sub=default_sub, stock_list=slist)

        with ui.card().classes("ms-card w-full p-3"):
            if state["tab"] == "all":
                render_stock_aggrid(
                    view_all,
                    on_stock_click=_click,
                    height=540,
                    csv_filename=f"sanxianhong_{ver}_{sel_d}.csv",
                )
            elif state["tab"] == "new":
                v_new = filter_dragon_tags(
                    con_id, db_path, df_new.reset_index(drop=True), sel_d,
                    bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                )
                render_stock_aggrid(v_new, on_stock_click=_click, height=500, csv_filename=f"szh_new_{ver}_{sel_d}.csv")
            else:
                v_exit = filter_dragon_tags(
                    con_id, db_path, df_exit.reset_index(drop=True), sel_d,
                    bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                )
                render_stock_aggrid(v_exit, on_stock_click=_click, height=500, csv_filename=f"szh_exit_{ver}_{sel_d}.csv")

    def _update(**kw: Any) -> None:
        state.update(kw)
        body.refresh()

    body()


def render_sanxianhong(con_id: int, db_path: str, open_kline: Callable) -> None:
    _render_szh_common(con_id, db_path, open_kline, is_short=False)


def render_sanxianhong_short(con_id: int, db_path: str, open_kline: Callable) -> None:
    _render_szh_common(con_id, db_path, open_kline, is_short=True)
