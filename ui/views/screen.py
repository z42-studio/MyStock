"""自选 RPS / 近高比多维筛选 NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import pandas as pd
from nicegui import run, ui

from ui.components import (
    render_date_nav,
    render_dragon_filter_bar,
    render_pill_toggle,
    render_stock_aggrid,
    render_view_tabs,
)
from ui.db_state import filter_dragon_tags, get_con, ttl_cache


@ttl_cache(ttl=1800)
def load_screen_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute("""
            SELECT DISTINCT trade_date FROM rps_stock_daily
            WHERE trade_date >= (SELECT MAX(trade_date) FROM rps_stock_daily) - INTERVAL 360 DAY
            ORDER BY trade_date DESC LIMIT 120
        """).fetchall()
        if 0 < len(rows) < 120:
            has_older = cur.execute("""
                SELECT MIN(trade_date) < MAX(trade_date) - INTERVAL 360 DAY FROM rps_stock_daily
            """).fetchone()
            if has_older and has_older[0]:
                rows = cur.execute(
                    "SELECT DISTINCT trade_date FROM rps_stock_daily ORDER BY trade_date DESC LIMIT 120"
                ).fetchall()
        return [str(r[0])[:10] for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_screen(
    _con_id: int, db_path: str, trade_date: str,
    rps50_min: float, rps120_min: float, rps250_min: float,
    hhv_ratio_min: float, mode: str,
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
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
        return cur.execute(sql, [trade_date, mode]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_board_only(
    _con_id: int, db_path: str, trade_date: str,
    rps50_min: float, rps120_min: float, rps250_min: float,
    hhv_ratio_min: float, mode: str,
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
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
        return cur.execute(sql, [trade_date, mode]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


def render_screen(con_id: int, db_path: str, open_kline: Callable) -> None:
    dates = load_screen_dates(con_id, db_path)
    if not dates:
        ui.label("rps_stock_daily 暂无数据，请先初始化历史数据。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full"
        )
        return

    state: dict[str, Any] = {
        "date": dates[0],
        "mode": "strict",
        "rps50": 90.0,
        "rps120": 93.0,
        "rps250": 95.0,
        "hhv": 0.85,
        "bucket": "全部",
        "hide_veto": False,
        "tab": "on",
        "df": None,
        "df_board_only": pd.DataFrame(),
        "running": False,
    }

    query_btn_ref: dict[str, Any] = {"btn": None}

    async def _run_query() -> None:
        if state["running"]:
            return
        state["running"] = True
        btn = query_btn_ref["btn"]
        if btn is not None:
            btn.set_enabled(False)
            btn.props("loading")
        try:
            dt_v = state["date"]
            r50 = float(state["rps50"])
            r120 = float(state["rps120"])
            r250 = float(state["rps250"])
            hhv_v = float(state["hhv"])
            mode_v = state["mode"]
            df_main, df_bo = await run.io_bound(
                lambda: (
                    load_screen(con_id, db_path, dt_v, r50, r120, r250, hhv_v, mode_v),
                    load_board_only(con_id, db_path, dt_v, r50, r120, r250, hhv_v, mode_v),
                )
            )
            state["df"] = df_main
            state["df_board_only"] = df_bo
            results.refresh()
        except Exception as exc:
            ui.notify(f"筛选执行失败：{exc}", type="negative")
        finally:
            state["running"] = False
            if btn is not None:
                btn.props(remove="loading")
                btn.set_enabled(True)

    with ui.card().classes("ms-card w-full p-3 gap-3"):
        with ui.row().classes("w-full items-center gap-4 flex-wrap"):
            render_date_nav(dates, state["date"], lambda d: state.__setitem__("date", d))
            render_pill_toggle(
                {"strict": "严格版 (strict)", "loose": "宽松版 (loose)"},
                value=state["mode"],
                on_change=lambda v: state.__setitem__("mode", v),
            )

        with ui.row().classes("w-full items-end gap-3 flex-wrap"):
            ui.number("RPS50 ≥", value=90.0, min=0, max=99, step=0.5, format="%.1f",
                      on_change=lambda e: state.__setitem__("rps50", e.value or 0.0)).props("dense outlined").classes("w-28")
            ui.number("RPS120 ≥", value=93.0, min=0, max=99, step=0.5, format="%.1f",
                      on_change=lambda e: state.__setitem__("rps120", e.value or 0.0)).props("dense outlined").classes("w-28")
            ui.number("RPS250 ≥", value=95.0, min=0, max=99, step=0.5, format="%.1f",
                      on_change=lambda e: state.__setitem__("rps250", e.value or 0.0)).props("dense outlined").classes("w-28")
            ui.number("近高比 ≥", value=0.85, min=0, max=1.0, step=0.01, format="%.2f",
                      on_change=lambda e: state.__setitem__("hhv", e.value or 0.0)).props("dense outlined").classes("w-28")
            query_btn_ref["btn"] = ui.button("🔍 执行筛选", on_click=_run_query).props("color=primary unelevated")

    @ui.refreshable
    def results() -> None:
        df = state["df"]
        if df is None:
            ui.label("设置阈值后点击「🔍 执行筛选」查看结果。").classes("text-slate-400 text-sm py-4")
            return
        sel_d = state["date"]
        render_dragon_filter_bar(
            state["bucket"],
            state["hide_veto"],
            lambda b, h: (state.update(bucket=b, hide_veto=h), results.refresh()),
        )
        cols = [c for c in df.columns if c != "在榜"]
        on_board = filter_dragon_tags(
            con_id, db_path, df[df["在榜"] == True][cols].reset_index(drop=True),
            sel_d, bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="symbol",
        )
        off_board = filter_dragon_tags(
            con_id, db_path, df[df["在榜"] == False][cols].reset_index(drop=True),
            sel_d, bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="symbol",
        )
        bd_tbl = filter_dragon_tags(
            con_id, db_path, state["df_board_only"].reset_index(drop=True),
            sel_d, bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="symbol",
        )

        render_view_tabs(
            {
                "on": f"📋 自选 ∩ 在榜 ({len(on_board)})",
                "off": f"🔎 自选独有 ({len(off_board)})",
                "bd": f"🏆 榜单独有 ({len(bd_tbl)})",
            },
            value=state["tab"],
            on_change=lambda v: (state.__setitem__("tab", v), results.refresh()),
        )

        def _click(sym: str, nm: str, slist: list[tuple[str, str]]) -> None:
            open_kline(sym, nm, sel_d, default_sub="RPS_LONG", stock_list=slist)

        with ui.card().classes("ms-card w-full p-3"):
            if state["tab"] == "on":
                render_stock_aggrid(on_board, on_stock_click=_click, height=520, csv_filename=f"screen_on_{sel_d}.csv")
            elif state["tab"] == "off":
                render_stock_aggrid(off_board, on_stock_click=_click, height=520, csv_filename=f"screen_off_{sel_d}.csv")
            else:
                render_stock_aggrid(bd_tbl, on_stock_click=_click, height=520, csv_filename=f"screen_board_only_{sel_d}.csv")

    results()
