"""全市场择时雷达、概念主线宽度与旧版二级行业宽度 NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import numpy as np
import pandas as pd
from nicegui import ui

from ui.components import (
    render_date_nav,
    render_echart,
    render_kpi_row,
    render_stock_aggrid,
)
from ui.db_state import (
    _L2_FILTER,
    _has_dragon_feed_cached,
    _load_market_radar_cfg,
    get_con,
    ttl_cache,
)


def _coolwarm_hex(val: float, *, reverse: bool = False) -> str:
    """纯 Python 近似 Moreland coolwarm 色阶（替代 ~110MB matplotlib 依赖）。"""
    if val is None or np.isnan(val):
        return "#f7f7f7"
    t = max(0.0, min(1.0, float(val)))
    if reverse:
        t = 1.0 - t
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


@ttl_cache(ttl=300)
def load_market_breadth_series(_con_id: int, db_path: str, days: int = 250) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute(f"""
            SELECT * FROM market_breadth_daily
            ORDER BY trade_date DESC LIMIT {int(days)}
        """).df().iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_trin_series(_con_id: int, db_path: str, market: str, end_date: str, n_days: int = 120) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute(f"""
            SELECT trade_date AS 日期, adv_count AS 上涨家数, dec_count AS 下跌家数,
                   ROUND(ad_ratio, 3) AS 涨跌比, ROUND(trin, 3) AS TRIN,
                   ROUND(trin_ma10, 3) AS "TRIN MA10"
            FROM market_trin_daily
            WHERE market = $1 AND trade_date <= $2
            ORDER BY trade_date DESC LIMIT {int(n_days)}
        """, [market, end_date]).df().sort_values("日期")
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=600)
def _load_concept_dates(_con_id: int, db_path: str) -> list[str]:
    from core.concept_breadth import load_concept_breadth_dates
    return load_concept_breadth_dates(get_con(db_path), db_path=db_path, limit=120)


@ttl_cache(ttl=600)
def _load_concept_snapshot(_con_id: int, db_path: str, trade_date: str, min_members: int) -> pd.DataFrame:
    from core.concept_breadth import load_concept_breadth_snapshot
    return load_concept_breadth_snapshot(get_con(db_path), trade_date, db_path=db_path, min_members=int(min_members))


@ttl_cache(ttl=600)
def _load_concept_series(
    _con_id: int, db_path: str, theme: str, end_date: str, lookback_days: int = 60
) -> tuple[pd.DataFrame, bool]:
    from core.concept_breadth import load_concept_breadth_series
    return load_concept_breadth_series(
        get_con(db_path), theme, end_date, lookback_days=int(lookback_days), db_path=db_path
    )


@ttl_cache(ttl=300)
def load_breadth_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT trade_date FROM block_breadth_daily ORDER BY trade_date DESC LIMIT 250"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_breadth_l2(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute(f"""
            SELECT b.block_name AS 行业, b.member_count AS 成员数,
                   b.new_high_count AS 新高, b.new_low_count AS 新低,
                   b.nh_nl AS "NH-NL", ROUND(b.high_low_index, 1) AS "HL指数",
                   ROUND(b.high_low_index_ma10, 1) AS "HL指数MA10",
                   ROUND(b.breadth_ma20, 1) AS "MA20占比",
                   b.above_ma20_count AS "MA20上方家数"
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            WHERE b.trade_date = $1 AND {_L2_FILTER}
            ORDER BY b.breadth_ma20 DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


def _to_f(s: pd.Series) -> list[Any]:
    return [None if pd.isna(v) else round(float(v), 2) for v in s]


def _render_market_radar_tab(con_id: int, db_path: str) -> None:
    from core.market_radar import classify_radar_regime

    df = load_market_breadth_series(con_id, db_path, days=250)
    if df.empty:
        ui.label("market_breadth_daily 暂无数据，请先在「数据与更新管理」初始化或刷新数据。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full"
        )
        return

    rcfg = _load_market_radar_cfg()
    latest = df.iloc[-1]
    badge, level, desc = classify_radar_regime(latest, rcfg)
    latest_d = str(latest["trade_date"])[:10]

    tone_cls = {
        "extreme_hot": "bg-red-50 border-red-200 text-red-800",
        "overheat": "bg-orange-50 border-orange-200 text-orange-800",
        "low": "bg-emerald-50 border-emerald-200 text-emerald-800",
        "extreme_low": "bg-emerald-50 border-emerald-300 text-emerald-900",
        "reversal": "bg-blue-50 border-blue-200 text-blue-800",
    }.get(level, "bg-slate-50 border-slate-200 text-slate-800")

    with ui.card().classes(f"w-full p-3 border rounded-lg {tone_cls}"):
        ui.label(f"{badge}  （最新交易日：{latest_d}）").classes("text-base font-bold")
        ui.label(desc).classes("text-xs opacity-90")

    ma50_v = f"{float(latest['pct_above_ma50']):.1f}%" if pd.notna(latest.get("pct_above_ma50")) else "-"
    nhnl_v = f"{float(latest['nh_nl_250_pct']):+.2f}%" if pd.notna(latest.get("nh_nl_250_pct")) else "-"
    d1_v = f"{float(latest['nh_nl_250_delta1d']):+.2f}%" if pd.notna(latest.get("nh_nl_250_delta1d")) else "-"
    elig_v = f"{int(latest['eligible_total'])}" if pd.notna(latest.get("eligible_total")) else "-"
    render_kpi_row([
        ("站上 MA50 占比", ma50_v, "中线趋势宽度"),
        ("250 日 NH-NL%", nhnl_v, "新高减新低净占比"),
        ("NH-NL 单日变动", d1_v, "动量拐点观测"),
        ("全市场有效样本", elig_v, latest_d),
    ])

    xd = [str(d)[:10] for d in df["trade_date"]]
    with ui.card().classes("ms-card w-full p-3 gap-2"):
        render_echart({
            "title": {"text": "全市场 MA50 占比% 与 250 日 NH-NL% 全景图", "textStyle": {"fontSize": 13}},
            "tooltip": {"trigger": "axis"},
            "legend": {"right": 12, "top": 2},
            "grid": {"left": 48, "right": 48, "top": 56, "bottom": 28},
            "xAxis": {"type": "category", "data": xd},
            "yAxis": [
                {"type": "value", "name": "MA50占比%", "min": 0, "max": 100},
                {"type": "value", "name": "NH-NL%"},
            ],
            "series": [
                {"name": "MA50占比%", "type": "line", "showSymbol": False, "data": _to_f(df["pct_above_ma50"]), "lineStyle": {"color": "#2563EB", "width": 2}},
                {"name": "NH-NL%", "type": "bar", "yAxisIndex": 1, "data": _to_f(df["nh_nl_250_pct"]), "itemStyle": {"color": "#F59E0B"}},
            ],
        }, height=360)

    trin_df = load_trin_series(con_id, db_path, "ALL", latest_d, n_days=120)
    if not trin_df.empty:
        tx = [str(d)[:10] for d in trin_df["日期"]]
        with ui.card().classes("ms-card w-full p-3"):
            render_echart({
                "title": {"text": "全市场 TRIN（阿姆斯特朗指数，近 120 日）", "textStyle": {"fontSize": 13}},
                "tooltip": {"trigger": "axis"},
                "legend": {"right": 12, "top": 2},
                "grid": {"left": 45, "right": 20, "top": 52, "bottom": 28},
                "xAxis": {"type": "category", "data": tx},
                "yAxis": {"type": "value"},
                "series": [
                    {"name": "TRIN", "type": "line", "showSymbol": False, "data": _to_f(trin_df["TRIN"]), "lineStyle": {"color": "#94A3B8", "width": 1.2}},
                    {"name": "TRIN MA10", "type": "line", "showSymbol": False, "data": _to_f(trin_df["TRIN MA10"]), "lineStyle": {"color": "#DC2626", "width": 2}},
                ],
            }, height=280)


def _render_concept_breadth_tab(con_id: int, db_path: str) -> None:
    if not _has_dragon_feed_cached(con_id, db_path):
        ui.label(
            "本地尚未同步 dragon_feed 概念主线数据。请前往左侧「⚙️ 数据与更新管理 → 同步 Dragon Feed」拉取最新 Feed。"
        ).classes("text-blue-700 bg-blue-50 border border-blue-200 rounded-lg p-4 w-full text-sm")
        return

    dates = _load_concept_dates(con_id, db_path)
    if not dates:
        ui.label("本地行情日期与 dragon_feed 尚无交集日期，请先同步行情与 Dragon Feed。").classes(
            "text-slate-500 text-sm py-4"
        )
        return

    state: dict[str, Any] = {"date": dates[0], "min_members": 5, "theme": None}

    @ui.refreshable
    def cb_body() -> None:
        sel_d = state["date"]
        mm = int(state["min_members"])
        with ui.card().classes("ms-card w-full p-3"):
            with ui.row().classes("w-full items-center gap-4 flex-wrap"):
                render_date_nav(dates, sel_d, lambda d: (state.update(date=d, theme=None), cb_body.refresh()))
                ui.number("最小成分股数", value=mm, min=1, max=50, step=1,
                          on_change=lambda e: (state.update(min_members=int(e.value or 5), theme=None), cb_body.refresh())).props("dense outlined").classes("w-36")

        snap = _load_concept_snapshot(con_id, db_path, sel_d, mm)
        if snap.empty:
            ui.label(f"{sel_d} 暂无满足「成分股数 ≥ {mm}」的概念题材数据。").classes("text-slate-400 py-4")
            return

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            ui.label(f"概念主线趋势宽度表 — {sel_d}").classes("text-sm font-bold text-slate-700")
            render_stock_aggrid(snap, height=400, searchable=True, csv_filename=f"concept_breadth_{sel_d}.csv")

        themes = snap["概念题材"].tolist()
        if state["theme"] not in themes:
            state["theme"] = themes[0]

        @ui.refreshable
        def series_panel() -> None:
            th = state["theme"]
            ser, used_backfill = _load_concept_series(con_id, db_path, th, sel_d, lookback_days=60)
            if ser.empty:
                ui.label(f"概念「{th}」暂无近 60 日走势数据。").classes("text-slate-400 text-sm")
                return
            xd = [str(d)[:10] for d in ser["日期"]]
            with ui.grid(columns=3).classes("w-full gap-3"):
                render_echart({
                    "title": {"text": "MA20% / MA50% 趋势宽度", "textStyle": {"fontSize": 12}},
                    "tooltip": {"trigger": "axis"},
                    "legend": {"top": 22, "textStyle": {"fontSize": 11}},
                    "grid": {"left": 40, "right": 12, "top": 48, "bottom": 26},
                    "xAxis": {"type": "category", "data": xd},
                    "yAxis": {"type": "value", "min": 0, "max": 100},
                    "series": [
                        {"name": "MA20占比%", "type": "line", "showSymbol": False, "data": _to_f(ser["MA20占比%"]), "lineStyle": {"color": "#EF4444", "width": 2}},
                        {"name": "MA50占比%", "type": "line", "showSymbol": False, "data": _to_f(ser["MA50占比%"]), "lineStyle": {"color": "#3B82F6", "width": 2}},
                    ],
                }, height=290)
                render_echart({
                    "title": {"text": "成交额占比% 与 MA5", "textStyle": {"fontSize": 12}},
                    "tooltip": {"trigger": "axis"},
                    "legend": {"top": 22, "textStyle": {"fontSize": 11}},
                    "grid": {"left": 40, "right": 12, "top": 48, "bottom": 26},
                    "xAxis": {"type": "category", "data": xd},
                    "yAxis": {"type": "value"},
                    "series": [
                        {"name": "成交额占比%", "type": "line", "showSymbol": False, "data": _to_f(ser["成交额占比%"]), "lineStyle": {"color": "#F59E0B", "width": 1.6}},
                        {"name": "MA5%", "type": "line", "showSymbol": False, "data": _to_f(ser["成交额占比MA5%"]), "lineStyle": {"color": "#7C3AED", "width": 2.2}},
                    ],
                }, height=290)
                render_echart({
                    "title": {"text": "趋势信号堆积数", "textStyle": {"fontSize": 12}},
                    "tooltip": {"trigger": "axis"},
                    "grid": {"left": 38, "right": 12, "top": 42, "bottom": 26},
                    "xAxis": {"type": "category", "data": xd},
                    "yAxis": {"type": "value"},
                    "series": [
                        {"name": "趋势信号数", "type": "bar", "data": [int(v) for v in ser["趋势信号数"]], "itemStyle": {"color": "#10B981"}},
                    ],
                }, height=290)
            if used_backfill:
                ui.label("注：历史区间未覆盖部分采用最新成分股口径回溯，仅用于趋势观察，不参与 PIT 回测。").classes(
                    "text-xs text-slate-400"
                )

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            with ui.row().classes("w-full items-center gap-3"):
                ui.label("单概念近 60 日宽度与资金趋势").classes("text-sm font-bold text-slate-700")
                ui.select(
                    options=themes,
                    value=state["theme"],
                    label="选择概念题材",
                    with_input=True,
                    on_change=lambda e: (state.__setitem__("theme", e.value), series_panel.refresh()) if e.value else None,
                ).props("dense outlined options-dense").classes("w-60")
            series_panel()

    cb_body()


def _render_industry_breadth_tab(con_id: int, db_path: str) -> None:
    dates = load_breadth_dates(con_id, db_path)
    if not dates:
        ui.label("block_breadth_daily 暂无数据。").classes("text-slate-400 py-4")
        return
    state = {"date": dates[0]}

    @ui.refreshable
    def l2_body() -> None:
        render_date_nav(dates, state["date"], lambda d: (state.__setitem__("date", d), l2_body.refresh()))
        df = load_breadth_l2(con_id, db_path, state["date"])
        render_stock_aggrid(df, height=520, searchable=True, csv_filename=f"l2_breadth_{state['date']}.csv")

    with ui.card().classes("ms-card w-full p-3 gap-2"):
        l2_body()


def render_breadth(con_id: int, db_path: str, open_kline: Callable | None = None) -> None:
    from core.concept_breadth import show_legacy_l2_breadth_enabled

    _ = open_kline
    opts = {
        "radar": "📡 择时雷达与大盘全景图",
        "concept": "🔥 概念主线宽度与资金趋势",
    }
    if show_legacy_l2_breadth_enabled():
        opts["legacy_l2"] = "🔥 二级行业宽度（旧版）"

    state = {"view": "radar"}

    @ui.refreshable
    def view_body() -> None:
        if state["view"] == "radar":
            _render_market_radar_tab(con_id, db_path)
        elif state["view"] == "concept":
            _render_concept_breadth_tab(con_id, db_path)
        else:
            _render_industry_breadth_tab(con_id, db_path)

    ui.toggle(
        opts,
        value=state["view"],
        on_change=lambda e: (state.__setitem__("view", e.value), view_body.refresh()),
    ).props("dense no-caps unelevated toggle-color=primary")
    view_body()
