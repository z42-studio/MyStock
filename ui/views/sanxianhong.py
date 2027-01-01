"""三线红榜单（长周期 strict/loose + 短周期 RPS5/10/20）NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import pandas as pd
from nicegui import ui

from ui.components import (
    render_date_nav,
    render_dragon_filter_bar,
    render_kpi_row,
    render_stock_aggrid,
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

    state: dict[str, Any] = {
        "date": dates[0],
        "version": "short" if is_short else "strict",
        "block": "全部",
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
            with ui.row().classes("w-full items-center gap-4 flex-wrap"):
                render_date_nav(dates, sel_d, lambda d: _update(date=d))
                if not is_short:
                    ui.toggle(
                        {"strict": "严格版 (strict)", "loose": "宽松版 (loose)"},
                        value=ver,
                        on_change=lambda e: _update(version=e.value),
                    ).props("dense no-caps unelevated toggle-color=primary")
                ui.select(
                    options=blocks,
                    value=blk,
                    label="板块筛选",
                    with_input=True,
                    on_change=lambda e: _update(block=e.value or "全部"),
                ).props("dense outlined options-dense").classes("w-56")

            render_dragon_filter_bar(
                state["bucket"],
                state["hide_veto"],
                lambda b, h: _update(bucket=b, hide_veto=h),
            )

        if is_short:
            df_all = load_short_sanxianhong(con_id, db_path, sel_d, blk)
            df_new = load_short_new_entries(con_id, db_path, sel_d)
            df_exit = load_short_exits(con_id, db_path, sel_d)
        else:
            df_all = load_sanxianhong(con_id, db_path, sel_d, ver, blk)
            df_new = load_new_entries(con_id, db_path, sel_d, ver)
            df_exit = load_exits(con_id, db_path, sel_d, ver)

        if not df_all.empty and not ind_df.empty:
            df_all = _attach_industry(df_all, ind_df)
        view_all = filter_dragon_tags(
            con_id, db_path, df_all, sel_d,
            bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
        )
        avg_chg = f"{view_all['涨跌幅'].mean():+.2f}%" if (not view_all.empty and "涨跌幅" in view_all.columns) else "-"
        render_kpi_row([
            ("当前上榜", f"{len(view_all)} 只", f"原池 {len(df_all)} 只"),
            ("今日新进", f"{len(df_new)} 只", "连续天数 = 1"),
            ("今日离场", f"{len(df_exit)} 只", "较上交易日剔除"),
            ("平均涨跌幅", avg_chg, sel_d),
        ])

        with ui.row().classes("w-full items-center gap-2 mt-1"):
            ui.toggle(
                {
                    "all": f"📋 完整榜单 ({len(view_all)})",
                    "new": f"🆕 今日新进 ({len(df_new)})",
                    "exit": f"🚪 今日离场 ({len(df_exit)})",
                },
                value=state["tab"],
                on_change=lambda e: _update(tab=e.value),
            ).props("dense no-caps unelevated toggle-color=primary")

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
                    con_id, db_path, df_new, sel_d,
                    bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                )
                render_stock_aggrid(v_new, on_stock_click=_click, height=500, csv_filename=f"szh_new_{ver}_{sel_d}.csv")
            else:
                v_exit = filter_dragon_tags(
                    con_id, db_path, df_exit, sel_d,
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
