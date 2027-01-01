"""全市场成交额分布与资金主力区进退榜 NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import numpy as np
import pandas as pd
from nicegui import ui

from ui.components import (
    render_date_nav,
    render_dragon_filter_bar,
    render_echart,
    render_kpi_row,
    render_pill_toggle,
    render_stock_aggrid,
    render_view_tabs,
)
from ui.db_state import (
    REPO_ROOT,
    _attach_industry,
    filter_dragon_tags,
    get_con,
    load_industry,
    ttl_cache,
)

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


def _load_fixed_amt_cfg() -> float:
    import yaml

    try:
        cfg_p = REPO_ROOT / "config" / "thresholds.yaml"
        with open(cfg_p, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return float((data.get("active_pool") or {}).get("fixed_amt_yi", 20.0))
    except Exception:
        return 20.0


def _has_stock_pool_rows(cur) -> bool:
    try:
        row = cur.execute("SELECT 1 FROM stock_pool LIMIT 1").fetchone()
        return row is not None
    except Exception:
        return False


@ttl_cache(ttl=1800)
def load_turnover_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute("""
            SELECT DISTINCT date FROM raw_kline_daily
            WHERE date >= (SELECT MAX(date) FROM raw_kline_daily) - INTERVAL 220 DAY
            ORDER BY date DESC LIMIT 120
        """).fetchall()
        return [str(r[0])[:10] for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_turnover_values(_con_id: int, db_path: str, trade_date: str) -> np.ndarray:
    cur = get_con(db_path).cursor()
    try:
        join_sp = "JOIN stock_pool sp ON sp.symbol = k.symbol" if _has_stock_pool_rows(cur) else ""
        rows = cur.execute(f"""
            SELECT k.amount / 1e8 AS amt_yi
            FROM raw_kline_daily k
            {join_sp}
            WHERE k.date = $1 AND k.amount > 0
            ORDER BY amt_yi
        """, [trade_date]).fetchall()
        return np.array([r[0] for r in rows], dtype=float)
    except Exception:
        return np.array([], dtype=float)
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_top_turnover(_con_id: int, db_path: str, trade_date: str, min_amt_yi: float) -> pd.DataFrame:
    """实时从 raw_kline_daily 查询当日成交额 ≥ 门槛的股票清单（交叉 RPS）。"""
    cur = get_con(db_path).cursor()
    try:
        has_sp = _has_stock_pool_rows(cur)
        join_sp = "JOIN stock_pool sp ON sp.symbol = k.symbol" if has_sp else ""
        name_expr = "sp.name" if has_sp else "k.symbol"
        try:
            return cur.execute(f"""
                SELECT k.symbol                  AS 代码,
                       {name_expr}               AS 名称,
                       ROUND(k.amount / 1e8, 2)  AS 成交额亿,
                       ROUND(r.rps50, 1)         AS RPS50,
                       ROUND(r.rps120, 1)        AS RPS120,
                       ROUND(r.rps250, 1)        AS RPS250,
                       ROUND(r.change_pct, 2)    AS 涨跌幅,
                       ROUND(r.close_bfq, 2)     AS 现价,
                       ROUND(r.floatmv / 1e8, 1) AS 流通市值亿
                FROM raw_kline_daily k
                {join_sp}
                LEFT JOIN rps_stock_daily r
                       ON r.symbol = k.symbol AND r.trade_date = k.date
                WHERE k.date = $1 AND k.amount / 1e8 >= $2
                ORDER BY k.amount DESC, k.symbol ASC
            """, [trade_date, float(min_amt_yi)]).df()
        except Exception:
            return cur.execute(f"""
                SELECT k.symbol                 AS 代码,
                       {name_expr}              AS 名称,
                       ROUND(k.amount / 1e8, 2) AS 成交额亿,
                       ROUND(k.close, 2)        AS 现价
                FROM raw_kline_daily k
                {join_sp}
                WHERE k.date = $1 AND k.amount / 1e8 >= $2
                ORDER BY k.amount DESC, k.symbol ASC
            """, [trade_date, float(min_amt_yi)]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_knee_trend(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        df = cur.execute("""
            SELECT trade_date, knee_amt, pareto_amt
            FROM active_threshold_daily
            WHERE trade_date <= $1
            ORDER BY trade_date DESC LIMIT 60
        """, [trade_date]).df()
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_active_pool(_con_id: int, db_path: str, trade_date: str, zone: str = "fixed") -> pd.DataFrame:
    """读取 active_pool_daily 某日某分区在榜个股（不硬依赖 raw_tdx_blocks_* 表，行业通过 _attach_industry 安全挂载）。"""
    cur = get_con(db_path).cursor()
    try:
        return cur.execute("""
            WITH win AS (
                SELECT DISTINCT trade_date
                FROM active_pool_daily
                WHERE trade_date <= $1 AND zone = $2
                ORDER BY trade_date DESC LIMIT 60
            ),
            stats60 AS (
                SELECT symbol,
                       COUNT(*) AS days60,
                       COUNT(*) FILTER (WHERE consecutive_days = 1) AS times60
                FROM active_pool_daily
                WHERE zone = $2 AND trade_date IN (SELECT trade_date FROM win)
                GROUP BY symbol
            )
            SELECT p.symbol                  AS 代码,
                   p.name                    AS 名称,
                   ROUND(p.amount_yi, 2)     AS 成交额亿,
                   ROUND(p.rps50, 1)         AS RPS50,
                   ROUND(p.rps120, 1)        AS RPS120,
                   ROUND(p.rps250, 1)        AS RPS250,
                   ROUND(p.change_pct, 2)    AS 涨跌幅,
                   ROUND(p.close_bfq, 2)     AS 现价,
                   p.consecutive_days        AS 连续天数,
                   COALESCE(s60.days60, 0)   AS "60日在榜",
                   COALESCE(s60.times60, 0)  AS "60日上榜次数",
                   p.join_date               AS 本轮进榜,
                   (p.consecutive_days = 1)  AS 新进榜
            FROM active_pool_daily p
            LEFT JOIN stats60 s60 ON s60.symbol = p.symbol
            WHERE p.trade_date = $1 AND p.zone = $2
            ORDER BY p.amount_yi DESC, p.symbol ASC
        """, [trade_date, zone]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_active_exits(_con_id: int, db_path: str, trade_date: str, zone: str = "fixed") -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        prev = cur.execute("""
            SELECT MAX(trade_date) FROM active_pool_daily
            WHERE trade_date < $1 AND zone = $2
        """, [trade_date, zone]).fetchone()
        if not prev or not prev[0]:
            return pd.DataFrame()
        return cur.execute("""
            SELECT p.symbol               AS 代码,
                   p.name                 AS 名称,
                   ROUND(p.amount_yi, 2)  AS 昨成交额亿,
                   p.consecutive_days     AS 昨连续天数,
                   ROUND(p.change_pct, 2) AS 昨涨跌幅
            FROM active_pool_daily p
            WHERE p.trade_date = $2 AND p.zone = $3
              AND NOT EXISTS (
                  SELECT 1 FROM active_pool_daily t
                  WHERE t.trade_date = $1 AND t.zone = $3 AND t.symbol = p.symbol
              )
            ORDER BY p.amount_yi DESC, p.symbol ASC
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
    from core.active_pool import _HIST_BINS, compute_thresholds

    dates = load_turnover_dates(con_id, db_path)
    if not dates:
        ui.label("raw_kline_daily 暂无数据，请先到「⚙️ 数据与更新管理」初始化行情。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full text-sm"
        )
        return

    fixed_amt = _load_fixed_amt_cfg()
    ind_df = load_industry(con_id, db_path)
    state: dict[str, Any] = {
        "date": dates[0],
        "tab": "pool",
        "pool_mode": "fixed",
        "bucket": "全部",
        "hide_veto": False,
        "dist_metric": "家数",
    }

    @ui.refreshable
    def body() -> None:
        sel_d = state["date"]
        vals = load_turnover_values(con_id, db_path, sel_d)

        with ui.card().classes("ms-card w-full px-3.5 py-2.5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    render_date_nav(dates, sel_d, lambda d: _upd(date=d))
                    ui.button("最新", on_click=lambda: _upd(date=dates[0])).props(
                        "outline dense size=sm"
                    ).classes("px-2.5").set_enabled(sel_d != dates[0])
                if state["tab"] == "pool":
                    render_dragon_filter_bar(
                        state["bucket"],
                        state["hide_veto"],
                        lambda b, h: _upd(bucket=b, hide_veto=h),
                    )

        if vals.size == 0:
            ui.label(f"{sel_d} 无成交额数据。").classes("text-slate-400 py-4 text-sm")
            return

        total_amt = float(vals.sum())
        total_cnt = int(vals.size)
        pcts = {p: float(np.percentile(vals, p)) for p in (50, 80, 90, 95, 99)}
        pareto_v, knee_v, _, _ = compute_thresholds(vals)

        render_kpi_row([
            ("全市场成交额", f"{total_amt / 1e4:.2f} 万亿" if total_amt >= 1e4 else f"{total_amt:.0f} 亿", f"交易日 {sel_d}"),
            ("有成交个股", f"{total_cnt} 只", f"中位数 P50 = {pcts[50]:.2f} 亿"),
            ("对数分布拐点", f"{knee_v:.2f} 亿" if knee_v else "—", f"Pareto50% = {pareto_v:.2f} 亿" if pareto_v else None),
            ("前 10% 门槛 (P90)", f"{pcts[90]:.2f} 亿", f"P95 = {pcts[95]:.2f} 亿"),
        ])

        render_view_tabs(
            {
                "pool": f"🟠 资金主力区（≥{fixed_amt:g}亿 / Pareto50%）",
                "log_hist": "📈 对数分布（找门槛）",
                "buckets": "📊 固定档位分布",
            },
            value=state["tab"],
            on_change=lambda v: _upd(tab=v),
        )

        def _click(sym: str, nm: str, slist: list[tuple[str, str]]) -> None:
            open_kline(sym, nm, sel_d, stock_list=slist)

        # ── Tab 1：资金主力区（跨日进退榜 + 动态 Pareto50% 切换 + 实时兜底）──
        if state["tab"] == "pool":
            pool_fixed = load_active_pool(con_id, db_path, sel_d, "fixed")
            exit_fixed = load_active_exits(con_id, db_path, sel_d, "fixed")
            used_live_fallback = False
            if pool_fixed.empty:
                live_th = fixed_amt if float(vals.max()) >= fixed_amt else pareto_v
                pool_fixed = load_top_turnover(con_id, db_path, sel_d, live_th)
                used_live_fallback = True

            with ui.card().classes("ms-card w-full p-3.5 gap-2.5"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                    render_pill_toggle(
                        {
                            "fixed": f"固定门槛主力区 (≥{fixed_amt:g}亿)",
                            "pareto_live": f"Pareto50% 动态主力区 (≥{pareto_v:.2f}亿)",
                        },
                        value=state["pool_mode"],
                        on_change=lambda v: _upd(pool_mode=v),
                    )
                    if state["pool_mode"] == "fixed" and used_live_fallback:
                        ui.label(
                            "💡 当前展示 raw_kline_daily 实时成交额榜单；在「数据与更新管理」执行日常刷新后可生成连续天数与跨日进退榜。"
                        ).classes("text-xs text-amber-700")

                if state["pool_mode"] == "pareto_live":
                    raw_df = load_top_turnover(con_id, db_path, sel_d, pareto_v)
                    if not raw_df.empty and not ind_df.empty:
                        raw_df = _attach_industry(raw_df, ind_df)
                    show_df = filter_dragon_tags(
                        con_id, db_path, raw_df, sel_d,
                        bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                    )
                    ui.label(
                        f"Pareto50% 动态主力在榜 {len(show_df)} 只（当日成交额合计占全市场 50%，门槛 ≥ {pareto_v:.2f} 亿）"
                    ).classes("text-xs font-semibold text-slate-600")
                    render_stock_aggrid(
                        show_df, on_stock_click=_click, height=500, csv_filename=f"turnover_pareto_{sel_d}.csv"
                    )
                else:
                    new_in_raw = (
                        pool_fixed[pool_fixed["新进榜"] == True].drop(columns=["新进榜"]).reset_index(drop=True)
                        if ("新进榜" in pool_fixed.columns and not pool_fixed.empty)
                        else pd.DataFrame()
                    )
                    main_raw = (
                        pool_fixed.drop(columns=["新进榜"]).reset_index(drop=True)
                        if ("新进榜" in pool_fixed.columns and not pool_fixed.empty)
                        else pool_fixed.reset_index(drop=True)
                    )
                    if not main_raw.empty and not ind_df.empty:
                        main_raw = _attach_industry(main_raw, ind_df)
                    main_show = filter_dragon_tags(
                        con_id, db_path, main_raw, sel_d,
                        bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                    )
                    sub_note = f"（今日新进榜 {len(new_in_raw)} 只 · 今日退榜 {len(exit_fixed)} 只）" if not used_live_fallback else ""
                    ui.label(f"在榜个股 {len(main_show)} 只{sub_note}").classes("text-xs font-semibold text-slate-600")
                    render_stock_aggrid(
                        main_show, on_stock_click=_click, height=480, csv_filename=f"turnover_fixed_{sel_d}.csv"
                    )

            if state["pool_mode"] == "fixed" and not used_live_fallback:
                with ui.grid(columns=2).classes("w-full gap-3"):
                    with ui.card().classes("ms-card p-3.5 gap-2"):
                        ui.label(f"🆕 今日新进榜（{len(new_in_raw)} 只）").classes("text-sm font-bold text-slate-800")
                        if new_in_raw.empty:
                            ui.label("今日无新进榜个股").classes("text-xs text-slate-400 py-2")
                        else:
                            new_show = _attach_industry(new_in_raw, ind_df) if not ind_df.empty else new_in_raw
                            new_show = filter_dragon_tags(
                                con_id, db_path, new_show, sel_d,
                                bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                            )
                            render_stock_aggrid(new_show, on_stock_click=_click, height=320, searchable=False)

                    with ui.card().classes("ms-card p-3.5 gap-2"):
                        ui.label(f"🚪 今日退榜（{len(exit_fixed)} 只）").classes("text-sm font-bold text-slate-800")
                        if exit_fixed.empty:
                            ui.label("今日无退榜个股").classes("text-xs text-slate-400 py-2")
                        else:
                            exit_show = _attach_industry(exit_fixed, ind_df) if not ind_df.empty else exit_fixed
                            exit_show = filter_dragon_tags(
                                con_id, db_path, exit_show, sel_d,
                                bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                            )
                            render_stock_aggrid(exit_show, on_stock_click=_click, height=320, searchable=False)

        # ── Tab 2：对数刻度直方图 + 各统计门槛线 + 近 60 日门槛走势 ──────────
        elif state["tab"] == "log_hist":
            logv = np.log10(vals)
            lo, hi = float(logv.min()), float(logv.max())
            if hi <= lo:
                hi = lo + 0.5
            edges = np.linspace(lo, hi, _HIST_BINS + 1)
            counts, _ = np.histogram(logv, bins=edges)
            lows = 10.0 ** edges[:-1]
            highs = 10.0 ** edges[1:]
            bin_labels = [f"{a:.2f}~{b:.2f}亿" for a, b in zip(lows, highs)]
            centers = (edges[:-1] + edges[1:]) / 2.0

            def _nearest_bin_idx(val_yi: float) -> int:
                lv = float(np.log10(max(val_yi, 1e-6)))
                return int(np.argmin(np.abs(centers - lv)))

            mu_log, sd_log = float(logv.mean()), float(logv.std())
            mark_lines: list[dict[str, Any]] = [
                {"xAxis": _nearest_bin_idx(pcts[50]), "name": f"P50 ({pcts[50]:.1f}亿)", "lineStyle": {"color": "#94A3B8", "type": "dashed", "width": 1.4}, "label": {"formatter": f"P50\n{pcts[50]:.1f}亿", "color": "#64748B", "fontSize": 10}},
                {"xAxis": _nearest_bin_idx(pcts[90]), "name": f"P90 ({pcts[90]:.1f}亿)", "lineStyle": {"color": "#EF4444", "type": "dashed", "width": 1.5}, "label": {"formatter": f"P90\n{pcts[90]:.1f}亿", "color": "#DC2626", "fontSize": 10}},
                {"xAxis": _nearest_bin_idx(10.0 ** (mu_log + sd_log)), "name": "μ+1σ", "lineStyle": {"color": "#10B981", "type": "solid", "width": 1.5}, "label": {"formatter": f"μ+1σ\n{10.0**(mu_log+sd_log):.1f}亿", "color": "#059669", "fontSize": 10, "position": "insideEndBottom"}},
                {"xAxis": _nearest_bin_idx(pareto_v), "name": "Pareto50%", "lineStyle": {"color": "#7C3AED", "type": "dotted", "width": 2.0}, "label": {"formatter": f"Pareto50%\n{pareto_v:.1f}亿", "color": "#7C3AED", "fontSize": 10.5, "position": "middle"}},
            ]
            if knee_v:
                mark_lines.append({
                    "xAxis": _nearest_bin_idx(knee_v), "name": "拐点",
                    "lineStyle": {"color": "#F97316", "type": "solid", "width": 2.2},
                    "label": {"formatter": f"拐点\n{knee_v:.1f}亿", "color": "#EA580C", "fontSize": 10.5},
                })

            with ui.card().classes("ms-card w-full p-3.5 gap-2"):
                ui.label("成交额对数刻度直方图（长尾拉直 · 主峰右侧肩部即天然资金活跃分界）").classes("text-xs text-slate-500")
                render_echart({
                    "title": {"text": f"{sel_d} 全市场成交额对数分布（40 分箱）", "left": 8, "top": 4, "textStyle": {"fontSize": 13, "fontWeight": 600}},
                    "tooltip": {"trigger": "axis"},
                    "grid": {"left": 48, "right": 24, "top": 54, "bottom": 42},
                    "xAxis": {
                        "type": "category",
                        "data": bin_labels,
                        "axisLabel": {"interval": 4, "rotate": 20, "fontSize": 10.5, "color": "#64748B"},
                    },
                    "yAxis": {"type": "value", "name": "个股数", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                    "series": [{
                        "name": "个股数",
                        "type": "bar",
                        "barCategoryGap": "8%",
                        "data": [int(c) for c in counts],
                        "itemStyle": {"color": "#3B82F6", "borderRadius": [2, 2, 0, 0]},
                        "markLine": {"silent": True, "symbol": "none", "data": mark_lines},
                    }],
                }, height=400)
                knee_txt = f" ｜ 拐点 ≈ {knee_v:.2f} 亿" if knee_v else ""
                ui.label(
                    f"P50 = {pcts[50]:.2f} 亿 · P80 = {pcts[80]:.2f} 亿 · P90 = {pcts[90]:.2f} 亿 · P95 = {pcts[95]:.2f} 亿 ｜ "
                    f"μ+1σ = {10.0**(mu_log+sd_log):.2f} 亿 · μ+2σ = {10.0**(mu_log+2*sd_log):.2f} 亿 ｜ "
                    f"Pareto50% = {pareto_v:.2f} 亿{knee_txt}"
                ).classes("text-xs text-slate-500 font-mono")

            kt_df = load_knee_trend(con_id, db_path, sel_d)
            with ui.card().classes("ms-card w-full p-3.5 gap-2"):
                ui.label("近 60 日活跃门槛走势（拐点 & Pareto50%）").classes("text-sm font-bold text-slate-800")
                if kt_df.empty:
                    ui.label("暂无历史门槛数据（在「⚙️ 数据与更新管理」执行日常刷新后自动生成）。").classes("text-xs text-slate-400 py-2")
                else:
                    xd = [str(d)[:10] for d in kt_df["trade_date"]]
                    render_echart({
                        "tooltip": {"trigger": "axis"},
                        "legend": {"right": 12, "top": 2, "textStyle": {"fontSize": 11}},
                        "grid": {"left": 48, "right": 20, "top": 34, "bottom": 26},
                        "xAxis": {"type": "category", "data": xd},
                        "yAxis": {"type": "value", "name": "门槛(亿)", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                        "series": [
                            {
                                "name": "Pareto50% 门槛", "type": "line", "showSymbol": False,
                                "data": [None if pd.isna(v) else round(float(v), 2) for v in kt_df["pareto_amt"]],
                                "lineStyle": {"color": "#7C3AED", "width": 2},
                            },
                            {
                                "name": "对数拐点门槛", "type": "line", "showSymbol": True, "symbolSize": 4,
                                "connectNulls": False,
                                "data": [None if pd.isna(v) else round(float(v), 2) for v in kt_df["knee_amt"]],
                                "lineStyle": {"color": "#F97316", "width": 2},
                            },
                        ],
                    }, height=280)
                    ui.label("注：拐点曲线断点表示当日对数分布无明显右侧肩部。").classes("text-xs text-slate-400")

        # ── Tab 3：固定档位柱状图 + 明细表 ──────────────────────────────────
        else:
            dist_df = load_turnover_dist(con_id, db_path, sel_d)
            metric = state["dist_metric"]
            with ui.card().classes("ms-card w-full p-3.5 gap-2.5"):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label(f"{sel_d} 全市场成交额九档分布").classes("text-sm font-bold text-slate-800")
                    render_pill_toggle(
                        ["家数", "成交额亿"],
                        value=metric,
                        on_change=lambda v: _upd(dist_metric=v),
                    )
                render_echart({
                    "tooltip": {"trigger": "axis"},
                    "grid": {"left": 52, "right": 24, "top": 28, "bottom": 32},
                    "xAxis": {"type": "category", "data": dist_df["区间"].tolist()},
                    "yAxis": {"type": "value", "name": metric, "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                    "series": [{
                        "name": metric,
                        "type": "bar",
                        "barMaxWidth": 52,
                        "data": [round(float(v), 1) if metric == "成交额亿" else int(v) for v in dist_df[metric]],
                        "itemStyle": {"color": "#2563EB" if metric == "家数" else "#F59E0B", "borderRadius": [4, 4, 0, 0]},
                        "label": {"show": True, "position": "top", "fontSize": 11, "color": "#334155"},
                    }],
                }, height=360)
                render_stock_aggrid(dist_df, height=340, searchable=False, csv_filename=f"turnover_dist_{sel_d}.csv")

    def _upd(**kw: Any) -> None:
        state.update(kw)
        body.refresh()

    body()
