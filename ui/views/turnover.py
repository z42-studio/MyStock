"""全市场成交额分布与资金主力区进退榜 NiceGUI 视图。"""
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
from ui.db_state import REPO_ROOT, get_con, ttl_cache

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


@ttl_cache(ttl=1800)
def load_turnover_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute("""
            SELECT DISTINCT date FROM raw_kline_daily
            WHERE date >= (SELECT MAX(date) FROM raw_kline_daily) - INTERVAL 220 DAY
            ORDER BY date DESC LIMIT 120
        """).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_turnover_values(_con_id: int, db_path: str, trade_date: str) -> np.ndarray:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute("""
            SELECT k.amount / 1e8 AS amt_yi
            FROM raw_kline_daily k
            JOIN stock_pool sp ON sp.symbol = k.symbol
            WHERE k.date = $1 AND k.amount > 0
            ORDER BY amt_yi
        """, [trade_date]).fetchall()
        return np.array([r[0] for r in rows], dtype=float)
    except Exception:
        return np.array([], dtype=float)
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_knee_trend(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        df = cur.execute("""
            SELECT trade_date, knee_amt, pareto_amt
            FROM active_threshold_daily WHERE trade_date <= $1
            ORDER BY trade_date DESC LIMIT 60
        """, [trade_date]).df()
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_active_pool(_con_id: int, db_path: str, trade_date: str, zone: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute("""
            WITH win AS (
                SELECT trade_date FROM active_threshold_daily
                WHERE trade_date <= $1 ORDER BY trade_date DESC LIMIT 60
            ),
            stats60 AS (
                SELECT symbol, COUNT(*) AS days60,
                       COUNT(*) FILTER (WHERE consecutive_days = 1) AS times60
                FROM active_pool_daily
                WHERE zone = $2 AND trade_date IN (SELECT trade_date FROM win)
                GROUP BY symbol
            ),
            ind AS (
                SELECT bm.stock_symbol AS symbol,
                       STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS 二级行业
                FROM raw_tdx_blocks_member bm
                JOIN raw_tdx_blocks_info i ON i.block_code = bm.block_code
                WHERE i.block_type = 'tdx_research' AND i.block_level = 2
                GROUP BY bm.stock_symbol
            )
            SELECT p.symbol AS 代码, p.name AS 名称, ind.二级行业,
                   p.amount_yi AS 成交额亿, p.rps50, p.rps120, p.rps250,
                   p.change_pct AS 涨跌幅, p.close_bfq AS 现价,
                   p.consecutive_days AS 连续天数,
                   COALESCE(s60.days60, 0) AS "60日在榜",
                   COALESCE(s60.times60, 0) AS "60日上榜次数",
                   p.join_date AS 本轮进榜, (p.consecutive_days = 1) AS 新进榜
            FROM active_pool_daily p
            LEFT JOIN stats60 s60 ON s60.symbol = p.symbol
            LEFT JOIN ind ON ind.symbol = p.symbol
            WHERE p.trade_date = $1 AND p.zone = $2
            ORDER BY p.amount_yi DESC
        """, [trade_date, zone]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_active_exits(_con_id: int, db_path: str, trade_date: str, zone: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        prev = cur.execute("""
            SELECT MAX(trade_date) FROM active_pool_daily
            WHERE trade_date < $1 AND zone = $2
        """, [trade_date, zone]).fetchone()
        if not prev or not prev[0]:
            return pd.DataFrame()
        return cur.execute("""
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
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_turnover_dist(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    vals = load_turnover_values(_con_id, db_path, trade_date)
    rows = []
    for lo, hi, label in _AMT_BUCKETS:
        mask = (vals >= lo) if hi is None else ((vals >= lo) & (vals < hi))
        rows.append({
            "区间": label,
            "家数": int(np.sum(mask)),
            "成交额亿": round(float(np.sum(vals[mask])), 1) if vals.size else 0.0,
        })
    return pd.DataFrame(rows)


def render_turnover(con_id: int, db_path: str, open_kline: Callable) -> None:
    from core.active_pool import compute_thresholds

    dates = load_turnover_dates(con_id, db_path)
    if not dates:
        ui.label("raw_kline_daily 暂无数据，请先到「数据与更新管理」初始化行情。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full"
        )
        return

    state: dict[str, Any] = {"date": dates[0], "tab": "pareto"}

    @ui.refreshable
    def body() -> None:
        sel_d = state["date"]
        vals = load_turnover_values(con_id, db_path, sel_d)
        with ui.card().classes("ms-card w-full p-3 gap-2"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                render_date_nav(dates, sel_d, lambda d: _upd(date=d))
                ui.toggle(
                    {"pareto": "🏆 动态主力区 (Pareto)", "chart": "📊 分布与门槛走势", "fixed": "💎 固定门槛主力区"},
                    value=state["tab"],
                    on_change=lambda e: _upd(tab=e.value),
                ).props("dense no-caps unelevated toggle-color=primary")

        if vals.size == 0:
            ui.label(f"{sel_d} 无成交数据").classes("text-slate-400 py-4")
            return

        total_amt = float(vals.sum())
        total_cnt = int(vals.size)
        p90 = float(np.percentile(vals, 90))
        pareto_v, knee_v, _, _ = compute_thresholds(vals)

        render_kpi_row([
            ("全市场成交额", f"{total_amt/1e4:.2f} 万亿" if total_amt >= 1e4 else f"{total_amt:.0f} 亿", sel_d),
            ("有成交个股", f"{total_cnt} 只", None),
            ("拐点门槛", f"{knee_v:.2f} 亿" if knee_v else "—", f"Pareto {pareto_v:.2f} 亿" if pareto_v else None),
            ("前 10% 门槛 P90", f"{p90:.2f} 亿", None),
        ])

        def _click(sym: str, nm: str, slist: list[tuple[str, str]]) -> None:
            open_kline(sym, nm, sel_d, stock_list=slist)

        if state["tab"] in ("pareto", "fixed"):
            zone = state["tab"]
            pool_df = load_active_pool(con_id, db_path, sel_d, zone)
            exit_df = load_active_exits(con_id, db_path, sel_d, zone)
            with ui.card().classes("ms-card w-full p-3 gap-2"):
                ui.label(f"在榜个股（{len(pool_df)} 只）").classes("text-sm font-bold text-slate-700")
                render_stock_aggrid(pool_df, on_stock_click=_click, height=480, csv_filename=f"turnover_{zone}_{sel_d}.csv")
            with ui.expansion(f"🚪 今日退榜（{len(exit_df)} 只）", value=False).classes("ms-card w-full"):
                render_stock_aggrid(exit_df, on_stock_click=_click, height=300, searchable=False)
        else:
            dist_df = load_turnover_dist(con_id, db_path, sel_d)
            kt_df = load_knee_trend(con_id, db_path, sel_d)
            with ui.grid(columns=2).classes("w-full gap-3"):
                with ui.card().classes("ms-card p-3"):
                    render_echart({
                        "title": {"text": f"{sel_d} 成交额分档分布", "textStyle": {"fontSize": 13}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"top": 24},
                        "grid": {"left": 48, "right": 48, "top": 52, "bottom": 36},
                        "xAxis": {"type": "category", "data": dist_df["区间"].tolist(), "axisLabel": {"rotate": 25}},
                        "yAxis": [{"type": "value", "name": "家数"}, {"type": "value", "name": "成交额(亿)"}],
                        "series": [
                            {"name": "家数", "type": "bar", "data": [int(v) for v in dist_df["家数"]], "itemStyle": {"color": "#3B82F6"}},
                            {"name": "成交额亿", "type": "line", "yAxisIndex": 1, "data": [float(v) for v in dist_df["成交额亿"]], "lineStyle": {"color": "#F59E0B", "width": 2}},
                        ],
                    }, height=360)
                with ui.card().classes("ms-card p-3"):
                    if kt_df.empty:
                        ui.label("暂无近 60 日门槛走势").classes("text-slate-400")
                    else:
                        xd = [str(d)[:10] for d in kt_df["trade_date"]]
                        render_echart({
                            "title": {"text": "近 60 日活跃门槛走势（亿）", "textStyle": {"fontSize": 13}},
                            "tooltip": {"trigger": "axis"},
                            "legend": {"top": 24},
                            "grid": {"left": 45, "right": 18, "top": 52, "bottom": 28},
                            "xAxis": {"type": "category", "data": xd},
                            "yAxis": {"type": "value"},
                            "series": [
                                {"name": "Pareto 门槛", "type": "line", "showSymbol": False, "data": [None if pd.isna(v) else float(v) for v in kt_df["pareto_amt"]], "lineStyle": {"color": "#DC2626", "width": 2}},
                                {"name": "拐点门槛", "type": "line", "showSymbol": False, "data": [None if pd.isna(v) else float(v) for v in kt_df["knee_amt"]], "lineStyle": {"color": "#2563EB", "width": 1.8}},
                            ],
                        }, height=360)

    def _upd(**kw: Any) -> None:
        state.update(kw)
        body.refresh()

    body()
