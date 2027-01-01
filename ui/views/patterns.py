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

    all_keys = list(_PATTERN_META.keys())
    xihu_keys = [k for k, v in _PATTERN_META.items() if v.get("group") == "xihu"]
    seq_keys = [k for k, v in _PATTERN_META.items() if v.get("group") != "xihu"]

    ind_df = load_industry(con_id, db_path)
    state: dict[str, Any] = {
        "date": dates[0],
        "selected_strats": list(all_keys),
        "only_resonance": False,
        "ind_filter": "全部",
        "sort_col": "命中数",
        "only_szh": False,
        "only_surge": False,
        "bucket": "全部",
        "hide_veto": False,
        "tab": "list",
    }

    def _on_chip_click(k: str) -> None:
        cur_sel = list(state["selected_strats"])
        if cur_sel == [k]:
            _set_strats(list(all_keys))
        else:
            _set_strats([k])

    def _set_strats(new_keys: list[str]) -> None:
        ordered = [k for k in all_keys if k in set(new_keys)]
        prev_single = len(state["selected_strats"]) == 1
        now_single = len(ordered) == 1
        if now_single:
            def_s = _PATTERN_META.get(ordered[0], {}).get("default_sort", "流通市值亿")
            state["sort_col"] = def_s
        elif prev_single and not now_single:
            state["sort_col"] = "命中数"
        state["selected_strats"] = ordered
        body.refresh()

    @ui.refreshable
    def body() -> None:
        sel_d = state["date"]
        counts = load_pattern_counts(con_id, db_path, sel_d)
        total_sigs = sum(counts.values())
        sel_keys = [k for k in all_keys if k in set(state["selected_strats"])]
        sel_set = set(sel_keys)

        with ui.card().classes("ms-card w-full px-3.5 py-2.5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    render_date_nav(dates, sel_d, lambda d: _upd(date=d))
                    ui.button("最新", on_click=lambda: _upd(date=dates[0])).props(
                        "outline dense size=sm"
                    ).classes("px-2.5").set_enabled(sel_d != dates[0])
                ui.label(
                    f"共 {len(all_keys)} 策略：西湖趋势买点（{len(xihu_keys)}）+ Sequoia-X 形态（{len(seq_keys)}），前复权 OHLC，已剔除北交所/ST/退市"
                ).classes("text-xs text-slate-400")

        # 按西湖 / Sequoia-X 分组展示策略命中卡片（支持单击单看该策略，再次单击恢复全选）
        with ui.grid(columns=2).classes("w-full gap-3"):
            render_strategy_chips(
                f"🌊 西湖趋势买点（{len(xihu_keys)}）",
                [(k, str(_PATTERN_META[k]["label"]), counts.get(k, 0)) for k in xihu_keys],
                active_keys=sel_set if len(sel_keys) < len(all_keys) else set(),
                on_select=_on_chip_click,
                hint="点击单看",
            )
            render_strategy_chips(
                f"🌲 Sequoia-X K线形态（{len(seq_keys)}）",
                [(k, str(_PATTERN_META[k]["label"]), counts.get(k, 0)) for k in seq_keys],
                active_keys=sel_set if len(sel_keys) < len(all_keys) else set(),
                on_select=_on_chip_click,
                hint="点击单看",
            )

        render_view_tabs(
            {"list": "🎯 策略选股明细", "trend": "📈 近 60 日命中走势"},
            value=state["tab"],
            on_change=lambda v: _upd(tab=v),
        )

        if state["tab"] == "trend":
            tdf = load_pattern_trend(con_id, db_path, sel_d, n_days=60)
            with ui.card().classes("ms-card w-full p-3"):
                if tdf.empty:
                    ui.label("暂无历史形态选股走势数据（请先执行历史回填或日常刷新）。").classes("text-slate-400 text-sm")
                else:
                    piv = tdf.pivot(index="trade_date", columns="strategy", values="cnt").fillna(0).sort_index()
                    x_d = [str(d)[:10] for d in piv.index]
                    series = []
                    for sk, meta in _PATTERN_META.items():
                        if sk in piv.columns:
                            series.append({
                                "name": meta.get("label", sk),
                                "type": "line",
                                "showSymbol": False,
                                "data": [int(v) for v in piv[sk]],
                                "lineStyle": {"color": _PATTERN_COLORS.get(sk, "#64748B"), "width": 1.8},
                            })
                    render_echart({
                        "title": {"text": "近 60 日各形态策略每日触发家数", "left": 6, "top": 2, "textStyle": {"fontSize": 13}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"type": "scroll", "bottom": 0},
                        "grid": {"left": 45, "right": 18, "top": 40, "bottom": 42},
                        "xAxis": {"type": "category", "data": x_d},
                        "yAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                        "series": series,
                    }, height=440)
            return

        # ── 多选策略栏 + 分组快捷按钮 + 共振与二级筛选 ──────────────────
        strat_opts = {
            k: f"[{'西湖' if meta.get('group') == 'xihu' else '形态'}] {meta.get('label', k)} ({counts.get(k, 0)})"
            for k, meta in _PATTERN_META.items()
        }

        with ui.card().classes("ms-card w-full p-3.5 gap-2.5"):
            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                with ui.row().classes("items-center gap-2 flex-wrap"):
                    ui.button("🌊 西湖买点全选", on_click=lambda: _set_strats(list(xihu_keys))).props("outline dense size=sm")
                    ui.button("🌲 Sequoia-X 全选", on_click=lambda: _set_strats(list(seq_keys))).props("outline dense size=sm")
                    ui.button("⚡ 全部 14 策略", on_click=lambda: _set_strats(list(all_keys))).props("outline dense size=sm")
                    ui.button("清空", on_click=lambda: _set_strats([])).props("flat dense size=sm")
                ui.checkbox(
                    "🔥 仅看多策略共振（命中 ≥ 2）",
                    value=state["only_resonance"],
                    on_change=lambda e: _upd(only_resonance=bool(e.value)),
                ).props("dense")

            ui.select(
                options=strat_opts,
                value=sel_keys,
                multiple=True,
                label="选择策略（支持跨组任意多选合并共振）",
                on_change=lambda e: _set_strats(list(e.value or [])),
            ).props("dense outlined options-dense use-chips").classes("w-full")

            if len(sel_keys) == 1:
                desc_txt = _PATTERN_META.get(sel_keys[0], {}).get("desc", "")
                if desc_txt:
                    ui.label(f"📌 策略说明：{desc_txt}").classes(
                        "text-xs text-blue-800 bg-blue-50/70 border border-blue-100 rounded-lg px-2.5 py-1.5 w-full"
                    )

        if not sel_keys:
            ui.label("请在上方至少勾选 1 个形态策略。").classes("text-slate-500 text-sm py-4")
            return

        single_mode = len(sel_keys) == 1
        raw_all = load_pattern_signals(
            con_id, db_path, sel_d,
            strategy=sel_keys[0] if single_mode else None,
        )
        raw = raw_all[raw_all["strategy_key"].isin(sel_keys)].copy() if not raw_all.empty else raw_all
        if raw.empty:
            ui.label(f"{sel_d} 当前所选策略无命中个股。").classes("text-slate-400 text-sm py-4")
            return

        raw["触发策略"] = raw["strategy_key"].map(lambda k: _PATTERN_META.get(str(k), {}).get("label", str(k)))
        if not single_mode:
            agg_rows = []
            for sym, grp in raw.groupby("代码", sort=False):
                first = grp.iloc[0]
                labels = list(dict.fromkeys(grp["触发策略"].tolist()))
                n_hits = int(grp["strategy_key"].nunique())
                notes = list(dict.fromkeys(str(n) for n in grp["形态摘要"] if pd.notna(n) and str(n).strip()))
                agg_rows.append({
                    "代码": sym,
                    "名称": first["名称"],
                    "触发策略": " / ".join(labels),
                    "命中数": n_hits,
                    "形态摘要": "；".join(notes),
                    "现价": first["现价"],
                    "涨跌幅": first["涨跌幅"],
                    "成交额亿": first["成交额亿"],
                    "换手率": first["换手率"],
                    "流通市值亿": first["流通市值亿"],
                    "RPS50": first["RPS50"],
                    "RPS120": first["RPS120"],
                    "RPS250": first["RPS250"],
                    "三线红": bool(grp["三线红"].any()),
                    "放量": bool(grp["放量"].any()),
                })
            df = pd.DataFrame(agg_rows)
            sort_opts = ["命中数", "成交额亿", "流通市值亿", "涨跌幅", "RPS250", "RPS120", "RPS50", "换手率"]
        else:
            df = raw.drop(columns=["strategy_key", "触发策略"], errors="ignore").copy()
            sort_opts = ["流通市值亿", "成交额亿", "涨跌幅", "RPS250", "RPS120", "RPS50", "换手率"]

        if not df.empty and not ind_df.empty:
            df = _attach_industry(df, ind_df)

        ind_col = "所属行业" if "所属行业" in df.columns else None
        ind_opts = ["全部"]
        if ind_col:
            ind_opts += sorted({x for s in df[ind_col].dropna().astype(str) for x in s.split(" / ") if x})
        if state["ind_filter"] not in ind_opts:
            state["ind_filter"] = "全部"
        if state["sort_col"] not in sort_opts:
            state["sort_col"] = sort_opts[0]

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            with ui.row().classes("w-full items-center justify-between gap-3 flex-wrap"):
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    ui.select(
                        options=ind_opts,
                        value=state["ind_filter"],
                        label="行业筛选",
                        with_input=True,
                        on_change=lambda e: _upd(ind_filter=e.value or "全部"),
                    ).props("dense outlined options-dense").classes("w-48")
                    ui.select(
                        options=sort_opts,
                        value=state["sort_col"],
                        label="排序列",
                        on_change=lambda e: _upd(sort_col=e.value or sort_opts[0]),
                    ).props("dense outlined options-dense").classes("w-36")
                    ui.checkbox("仅三线红", value=state["only_szh"],
                                on_change=lambda e: _upd(only_szh=bool(e.value))).props("dense")
                    ui.checkbox("仅放量", value=state["only_surge"],
                                on_change=lambda e: _upd(only_surge=bool(e.value))).props("dense")
                render_dragon_filter_bar(
                    state["bucket"], state["hide_veto"],
                    lambda b, h: _upd(bucket=b, hide_veto=h),
                )

            if state["only_resonance"] and single_mode:
                ui.label("提示：当前仅勾选了 1 个策略，「多策略共振（命中 ≥ 2）」需至少勾选 2 个策略才会生效。").classes(
                    "text-xs text-amber-700"
                )

        view = df.copy()
        if state["only_resonance"] and "命中数" in view.columns:
            view = view[view["命中数"] >= 2]
        if ind_col and state["ind_filter"] != "全部":
            target_ind = state["ind_filter"]
            view = view[view[ind_col].fillna("").apply(lambda s: target_ind in str(s).split(" / "))]
        if state["only_szh"] and "三线红" in view.columns:
            view = view[view["三线红"] == True]
        if state["only_surge"] and "放量" in view.columns:
            view = view[view["放量"] == True]
        sc = state["sort_col"]
        if sc in view.columns:
            secondary = "成交额亿" if sc != "成交额亿" else "流通市值亿"
            sort_cols = [c for c in (sc, secondary) if c in view.columns]
            view = view.sort_values(sort_cols, ascending=[False] * len(sort_cols), na_position="last")

        view = filter_dragon_tags(
            con_id, db_path, view.reset_index(drop=True), sel_d,
            bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
        )

        res_cnt = int((view["命中数"] >= 2).sum()) if (not view.empty and "命中数" in view.columns) else 0
        render_kpi_row([
            ("命中标的家数", f"{len(view)} 只", f"已选 {len(sel_keys)}/{len(all_keys)} 策略"),
            ("多策略共振 (≥2)", f"{res_cnt} 只" if not single_mode else "—", f"全市场当日 {total_sigs} 条信号"),
            ("叠加三线红", f"{int(view['三线红'].sum()) if (not view.empty and '三线红' in view.columns) else 0} 只", "中长线趋势共振"),
            ("叠加放量异动", f"{int(view['放量'].sum()) if (not view.empty and '放量' in view.columns) else 0} 只", "量价齐升"),
        ])

        fname_tag = sel_keys[0] if single_mode else f"multi_{len(sel_keys)}"
        with ui.card().classes("ms-card w-full p-3"):
            render_stock_aggrid(
                view,
                on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, sel_d, stock_list=slist),
                height=540,
                csv_filename=f"patterns_{fname_tag}_{sel_d}.csv",
            )

    def _upd(**kw: Any) -> None:
        state.update(kw)
        body.refresh()

    body()
