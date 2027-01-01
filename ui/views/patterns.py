"""Sequoia-X 14 策略形态选股与趋势 NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import pandas as pd
from nicegui import ui

from core.pattern_strategies import STRATEGY_META as _PATTERN_META
from ui.components import (
    render_date_nav,
    render_dragon_filter_bar,
    render_echart,
    render_kpi_row,
    render_stock_aggrid,
    render_strategy_chips,
    render_view_tabs,
)
from ui.db_state import (
    _attach_industry,
    _table_columns,
    filter_dragon_tags,
    get_con,
    load_industry,
    ttl_cache,
)

_PATTERN_COLORS = {
    "stage2_trend":       "#2563EB",
    "pocket_pivot":       "#06B6D4",
    "rps_pullback":       "#14B8A6",
    "midterm_adjust":     "#84CC16",
    "monthly_reversal":   "#F97316",
    "strong_new_entry":   "#E11D48",
    "vcp_contraction":    "#7C3AED",
    "turtle":             "#3B82F6",
    "ma_volume":          "#F59E0B",
    "high_tight_flag":    "#8B5CF6",
    "limit_up_shakeout":  "#EF4444",
    "uptrend_limit_down": "#10B981",
    "rps_breakout":       "#EC4899",
    "backtrace_ma250":    "#6366F1",
}


@ttl_cache(ttl=1800)
def load_pattern_dates(_con_id: int, db_path: str) -> list[str]:
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT trade_date FROM strategy_signals_daily ORDER BY trade_date DESC LIMIT 120"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_pattern_counts(_con_id: int, db_path: str, trade_date: str) -> dict[str, int]:
    cur = get_con(db_path).cursor()
    counts = {k: 0 for k in _PATTERN_META}
    try:
        rows = cur.execute(
            "SELECT strategy, COUNT(*) FROM strategy_signals_daily WHERE trade_date = $1 GROUP BY strategy",
            [trade_date],
        ).fetchall()
        for strat, cnt in rows:
            counts[str(strat)] = int(cnt)
    except Exception:
        pass
    finally:
        cur.close()
    return counts


@ttl_cache(ttl=1800)
def load_pattern_signals(
    _con_id: int, db_path: str, trade_date: str, strategy: str | None = None
) -> pd.DataFrame:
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
    cur = con.cursor()
    try:
        return cur.execute(f"""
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
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_pattern_trend(
    _con_id: int, db_path: str, end_date: str, n_days: int = 60
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    lookback_days = max(int(n_days) * 3, 180)
    try:
        return cur.execute(f"""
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
    finally:
        cur.close()


def render_patterns(con_id: int, db_path: str, open_kline: Callable) -> None:
    dates = load_pattern_dates(con_id, db_path)
    if not dates:
        ui.label("strategy_signals_daily 暂无形态选股数据，请先到「数据与更新管理」执行日常刷新或初始化历史。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full"
        )
        return

    ind_df = load_industry(con_id, db_path)
    state: dict[str, Any] = {
        "date": dates[0],
        "strategy": "ALL",
        "only_szh": False,
        "only_surge": False,
        "min_hits": 1,
        "bucket": "全部",
        "hide_veto": False,
        "tab": "list",
    }

    @ui.refreshable
    def body() -> None:
        sel_d = state["date"]
        counts = load_pattern_counts(con_id, db_path, sel_d)
        total_sigs = sum(counts.values())

        with ui.card().classes("ms-card w-full px-3.5 py-2.5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    render_date_nav(dates, sel_d, lambda d: _upd(date=d))
                    ui.button("最新", on_click=lambda: _upd(date=dates[0])).props(
                        "outline dense size=sm"
                    ).classes("px-2.5").set_enabled(sel_d != dates[0])

        render_view_tabs(
            {"list": "🎯 形态信号池", "trend": "📈 近 60 日触发趋势"},
            value=state["tab"],
            on_change=lambda v: _upd(tab=v),
        )

        if state["tab"] == "trend":
            tdf = load_pattern_trend(con_id, db_path, sel_d, n_days=60)
            with ui.card().classes("ms-card w-full p-3"):
                if tdf.empty:
                    ui.label("暂无趋势数据").classes("text-slate-400")
                else:
                    piv = tdf.pivot(index="trade_date", columns="strategy", values="cnt").fillna(0).sort_index()
                    x_d = [str(d)[:10] for d in piv.index]
                    series = []
                    for sk in piv.columns:
                        lbl = _PATTERN_META.get(str(sk), {}).get("label", str(sk))
                        series.append({
                            "name": lbl,
                            "type": "line",
                            "showSymbol": False,
                            "data": [int(v) for v in piv[sk]],
                            "lineStyle": {"color": _PATTERN_COLORS.get(str(sk), "#64748B"), "width": 1.6},
                        })
                    render_echart({
                        "title": {"text": "近 60 日各形态策略每日触发家数", "textStyle": {"fontSize": 14}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"type": "scroll", "bottom": 0},
                        "grid": {"left": 45, "right": 18, "top": 44, "bottom": 42},
                        "xAxis": {"type": "category", "data": x_d},
                        "yAxis": {"type": "value"},
                        "series": series,
                    }, height=440)
            return

        # 策略筹码概览卡片网格（支持点击直达单策略筛选，再次点击恢复全部）
        chip_items = [
            (k, str(meta.get("label", k)), counts.get(k, 0))
            for k, meta in _PATTERN_META.items()
        ]
        render_strategy_chips(
            f"14 策略当日命中概览（{sel_d} · 点击卡片快捷切换策略）",
            chip_items,
            active_key=None if state["strategy"] == "ALL" else state["strategy"],
            on_select=lambda k: _upd(strategy="ALL" if state["strategy"] == k else k),
        )

        # 策略筹码选择条
        strat_opts = {"ALL": f"全部策略 ({total_sigs})"}
        for k, meta in _PATTERN_META.items():
            strat_opts[k] = f"{meta.get('label', k)} ({counts.get(k, 0)})"

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                ui.select(
                    options=strat_opts,
                    value=state["strategy"],
                    label="形态策略",
                    on_change=lambda e: _upd(strategy=e.value or "ALL"),
                ).props("dense outlined options-dense").classes("w-64")
                ui.checkbox("仅看三线红", value=state["only_szh"],
                            on_change=lambda e: _upd(only_szh=bool(e.value))).props("dense")
                ui.checkbox("仅看放量", value=state["only_surge"],
                            on_change=lambda e: _upd(only_surge=bool(e.value))).props("dense")
                if state["strategy"] == "ALL":
                    ui.number("最少共振策略数", value=state["min_hits"], min=1, max=14, step=1,
                              on_change=lambda e: _upd(min_hits=int(e.value or 1))).props("dense outlined").classes("w-36")
            render_dragon_filter_bar(
                state["bucket"], state["hide_veto"],
                lambda b, h: _upd(bucket=b, hide_veto=h),
            )

        raw = load_pattern_signals(
            con_id, db_path, sel_d,
            None if state["strategy"] == "ALL" else state["strategy"],
        )
        if raw.empty:
            ui.label(f"{sel_d} 当前策略无命中信号。").classes("text-slate-400 text-sm py-4")
            return

        if state["strategy"] == "ALL":
            agg_rows = []
            for sym, grp in raw.groupby("代码", sort=False):
                first = grp.iloc[0]
                labels = [_PATTERN_META.get(str(k), {}).get("label", str(k)) for k in grp["strategy_key"]]
                notes = [str(n) for n in grp["形态摘要"] if pd.notna(n) and str(n).strip()]
                agg_rows.append({
                    "代码": sym,
                    "名称": first["名称"],
                    "命中数": len(labels),
                    "触发策略": " / ".join(dict.fromkeys(labels)),
                    "形态摘要": "；".join(notes[:3]),
                    "现价": first["现价"],
                    "涨跌幅": first["涨跌幅"],
                    "成交额亿": first["成交额亿"],
                    "换手率": first["换手率"],
                    "流通市值亿": first["流通市值亿"],
                    "RPS50": first["RPS50"],
                    "RPS120": first["RPS120"],
                    "RPS250": first["RPS250"],
                    "三线红": bool(first["三线红"]),
                    "放量": bool(first["放量"]),
                })
            view = pd.DataFrame(agg_rows).sort_values(["命中数", "成交额亿"], ascending=[False, False]).reset_index(drop=True)
            if state["min_hits"] > 1:
                view = view[view["命中数"] >= int(state["min_hits"])]
        else:
            view = raw.drop(columns=["strategy_key"], errors="ignore").copy()

        if state["only_szh"] and "三线红" in view.columns:
            view = view[view["三线红"] == True]
        if state["only_surge"] and "放量" in view.columns:
            view = view[view["放量"] == True]
        if not view.empty and not ind_df.empty:
            view = _attach_industry(view, ind_df)
        view = filter_dragon_tags(
            con_id, db_path, view.reset_index(drop=True), sel_d,
            bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
        )

        render_kpi_row([
            ("命中标的家数", f"{len(view)} 只", sel_d),
            ("当日总信号", f"{total_sigs} 条", "14 策略合计"),
            ("叠加三线红", f"{int(view['三线红'].sum()) if (not view.empty and '三线红' in view.columns) else 0} 只", "趋势共振"),
            ("叠加放量", f"{int(view['放量'].sum()) if (not view.empty and '放量' in view.columns) else 0} 只", "量价齐升"),
        ])

        with ui.card().classes("ms-card w-full p-3"):
            render_stock_aggrid(
                view,
                on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, sel_d, stock_list=slist),
                height=540,
                csv_filename=f"patterns_{state['strategy']}_{sel_d}.csv",
            )

    def _upd(**kw: Any) -> None:
        state.update(kw)
        body.refresh()

    body()
