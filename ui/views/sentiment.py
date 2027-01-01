"""A股情绪周期 NiceGUI 视图（涨停/跌停/炸板四联 ECharts 图 + 三池 AG Grid 明细）。"""
from __future__ import annotations

from typing import Any, Callable

import pandas as pd
from nicegui import ui

from ui.components import (
    render_date_nav,
    render_dragon_filter_bar,
    render_echart,
    render_kpi_row,
    render_stock_aggrid,
    render_view_tabs,
)
from ui.db_state import filter_dragon_tags, get_con, ttl_cache


@ttl_cache(ttl=300)
def load_sentiment_series(_con_id: int, db_path: str, days: int = 120) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute(f"""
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
            ORDER BY trade_date DESC LIMIT {int(days)}
        """).df().iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_pool_detail(_con_id: int, db_path: str, trade_date: str, pool: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        if pool == "涨停":
            return cur.execute("""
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
            return cur.execute("""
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
        return cur.execute("""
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
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_sentiment_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT trade_date FROM sentiment_daily ORDER BY trade_date DESC LIMIT 250"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


def _to_list(s: pd.Series) -> list[Any]:
    return [None if pd.isna(v) else float(v) for v in s]


def render_sentiment(con_id: int, db_path: str, open_kline: Callable) -> None:
    dates = load_sentiment_dates(con_id, db_path)
    if not dates:
        ui.label("sentiment_daily 暂无数据，请先同步股池并运行计算。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full"
        )
        return

    df = load_sentiment_series(con_id, db_path)
    if df.empty:
        ui.label("暂无情绪数据").classes("text-slate-400")
        return

    x_dates = [str(d)[:10] for d in df["日期"]]
    state: dict[str, Any] = {
        "date": dates[0],
        "bucket": "全部",
        "hide_veto": False,
        "pool": "涨停",
    }

    # ── 时序四联图（仅渲染一次，切换下方股池日期/过滤时不重绘图表）──
    with ui.card().classes("ms-card w-full p-3 gap-2"):
        ui.label("近 120 交易日市场情绪四联图").classes("text-sm font-bold text-slate-700")
        with ui.grid(columns=2).classes("w-full gap-3"):
            render_echart({
                "title": {"text": "涨跌停与炸板家数", "left": 4, "top": 2, "textStyle": {"fontSize": 12.5}},
                "tooltip": {"trigger": "axis"},
                "legend": {"right": 10, "top": 2, "textStyle": {"fontSize": 11}},
                "grid": {"left": 45, "right": 16, "top": 38, "bottom": 26},
                "xAxis": {"type": "category", "data": x_dates},
                "yAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                "series": [
                    {"name": "涨停", "type": "bar", "stack": "zt", "data": _to_list(df["zt_count"]), "itemStyle": {"color": "#DC2626"}},
                    {"name": "跌停", "type": "bar", "stack": "zt", "data": [-v if v is not None else None for v in _to_list(df["dt_count"])], "itemStyle": {"color": "#16A34A"}},
                    {"name": "炸板", "type": "line", "showSymbol": False, "data": _to_list(df["zbgc_count"]), "lineStyle": {"color": "#F59E0B", "width": 1.6}},
                ],
            }, height=240)
            render_echart({
                "title": {"text": "封板率 %", "left": 4, "top": 2, "textStyle": {"fontSize": 12.5}},
                "tooltip": {"trigger": "axis"},
                "legend": {"right": 10, "top": 2, "textStyle": {"fontSize": 11}},
                "grid": {"left": 45, "right": 16, "top": 38, "bottom": 26},
                "xAxis": {"type": "category", "data": x_dates},
                "yAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                "series": [
                    {"name": "涨停封板率", "type": "line", "showSymbol": False, "data": _to_list(df["zt_seal_pct"]), "lineStyle": {"color": "#DC2626", "width": 1.8}},
                    {"name": "跌停封板率", "type": "line", "showSymbol": False, "data": _to_list(df["dt_seal_pct"]), "lineStyle": {"color": "#2563EB", "width": 1.5, "type": "dashed"}},
                ],
            }, height=240)
            render_echart({
                "title": {"text": "T+1 溢价收益 %", "left": 4, "top": 2, "textStyle": {"fontSize": 12.5}},
                "tooltip": {"trigger": "axis"},
                "legend": {"right": 10, "top": 2, "textStyle": {"fontSize": 11}},
                "grid": {"left": 45, "right": 16, "top": 38, "bottom": 26},
                "xAxis": {"type": "category", "data": x_dates},
                "yAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                "series": [
                    {"name": "昨涨停今收益", "type": "line", "showSymbol": False, "data": _to_list(df["prev_zt_ret"]), "lineStyle": {"color": "#DC2626", "width": 1.6}},
                    {"name": "昨连板今收益", "type": "line", "showSymbol": False, "data": _to_list(df["prev_lb_ret"]), "lineStyle": {"color": "#7C3AED", "width": 1.6}},
                    {"name": "昨炸板今收益", "type": "line", "showSymbol": False, "data": _to_list(df["prev_zb_ret"]), "lineStyle": {"color": "#F59E0B", "width": 1.5}},
                ],
            }, height=240)
            render_echart({
                "title": {"text": "断板风险 %", "left": 4, "top": 2, "textStyle": {"fontSize": 12.5}},
                "tooltip": {"trigger": "axis"},
                "grid": {"left": 45, "right": 16, "top": 38, "bottom": 26},
                "xAxis": {"type": "category", "data": x_dates},
                "yAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                "series": [
                    {"name": "断板风险%", "type": "line", "showSymbol": False, "areaStyle": {"color": "rgba(220,38,38,0.12)"}, "data": _to_list(df["break_risk_pct"]), "lineStyle": {"color": "#DC2626", "width": 1.8}},
                ],
            }, height=240)

    @ui.refreshable
    def pool_section() -> None:
        sel_d = state["date"]
        row = df[df["日期"].astype(str).str[:10] == sel_d]
        with ui.card().classes("ms-card w-full px-3.5 py-2.5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                render_date_nav(dates, sel_d, lambda d: (state.__setitem__("date", d), pool_section.refresh()), label="股池日期")
                render_dragon_filter_bar(
                    state["bucket"], state["hide_veto"],
                    lambda b, h: (state.update(bucket=b, hide_veto=h), pool_section.refresh()),
                )

        if not row.empty:
            r = row.iloc[0]
            render_kpi_row([
                ("涨停", int(r["zt_count"]) if pd.notna(r["zt_count"]) else "-", None),
                ("跌停", int(r["dt_count"]) if pd.notna(r["dt_count"]) else "-", None),
                ("炸板", int(r["zbgc_count"]) if pd.notna(r["zbgc_count"]) else "-", None),
                ("涨停封板率", f"{r['zt_seal_pct']:.1f}%" if pd.notna(r["zt_seal_pct"]) else "-", None),
                ("最高连板", int(r["max_consecutive"]) if pd.notna(r["max_consecutive"]) else "-", None),
                ("昨涨停今收益", f"{r['prev_zt_ret']:+.2f}%" if pd.notna(r["prev_zt_ret"]) else "-", None),
                ("断板风险率", f"{r['break_risk_pct']:.1f}%" if pd.notna(r["break_risk_pct"]) else "-", None),
            ])

        render_view_tabs(
            {"涨停": "📈 涨停池", "跌停": "📉 跌停池", "炸板": "💥 炸板池"},
            value=state["pool"],
            on_change=lambda v: (state.__setitem__("pool", v), pool_section.refresh()),
        )

        d = load_pool_detail(con_id, db_path, sel_d, state["pool"])
        d_view = filter_dragon_tags(
            con_id, db_path, d, sel_d,
            bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
        )
        with ui.card().classes("ms-card w-full p-3"):
            render_stock_aggrid(
                d_view,
                on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, sel_d, stock_list=slist),
                height=500,
                csv_filename=f"sentiment_{state['pool']}_{sel_d}.csv",
            )

    pool_section()
