"""成交额 IQR 放量异动 NiceGUI 视图（个股池 + 概念题材聚集 + 近 60 日趋势）。"""
from __future__ import annotations

from typing import Any, Callable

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
    _L2_FILTER,
    _attach_industry,
    _has_dragon_feed_cached,
    filter_dragon_tags,
    get_con,
    load_industry,
    ttl_cache,
)

_VOL_SURGE_METHODS = {
    "tukey":  ("Tukey 二分法", "amt_iqr_upper_tukey", "is_volume_surge_tukey"),
    "linear": ("线性插值 (R-7)", "amt_iqr_upper", "is_volume_surge"),
}


def _vol_surge_cols(method: str) -> tuple[str, str]:
    _, upper_col, flag_col = _VOL_SURGE_METHODS.get(method, _VOL_SURGE_METHODS["linear"])
    return upper_col, flag_col


@ttl_cache(ttl=1800)
def load_volume_surge_dates(_con_id: int, db_path: str, method: str = "linear") -> list[str]:
    cur = get_con(db_path).cursor()
    _, flag_col = _vol_surge_cols(method)
    try:
        rows = cur.execute(f"""
            SELECT DISTINCT trade_date FROM rps_stock_daily
            WHERE trade_date >= (SELECT MAX(trade_date) FROM rps_stock_daily) - INTERVAL 360 DAY
              AND {flag_col} IS NOT NULL
            ORDER BY trade_date DESC LIMIT 120
        """).fetchall()
        if len(rows) < 120:
            has_older = cur.execute("""
                SELECT MIN(trade_date) < MAX(trade_date) - INTERVAL 360 DAY FROM rps_stock_daily
            """).fetchone()
            if has_older and has_older[0]:
                rows = cur.execute(f"""
                    SELECT DISTINCT trade_date FROM rps_stock_daily
                    WHERE {flag_col} IS NOT NULL ORDER BY trade_date DESC LIMIT 120
                """).fetchall()
        return [str(r[0])[:10] for r in rows]
    except Exception:
        return []
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_volume_surge_summary(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> dict[str, int]:
    cur = get_con(db_path).cursor()
    upper_col, _ = _vol_surge_cols(method)
    st_filter = "AND name NOT LIKE '%ST%' AND name NOT LIKE '%退%'" if exclude_st else ""
    try:
        row = cur.execute(f"""
            SELECT COUNT(*) AS total_cnt, COUNT(*) FILTER (WHERE {upper_col} IS NOT NULL) AS eligible_cnt
            FROM rps_stock_daily WHERE trade_date = $1 {st_filter}
        """, [trade_date]).fetchone()
        return {"total": int(row[0]) if row and row[0] else 0, "eligible": int(row[1]) if row and row[1] else 0}
    except Exception:
        return {"total": 0, "eligible": 0}
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_volume_surge_stocks(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    upper_col, flag_col = _vol_surge_cols(method)
    other_upper, other_alias = (
        ("amt_iqr_upper", "线性倍数") if method == "tukey" else ("amt_iqr_upper_tukey", "Tukey倍数")
    )
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""
    try:
        cols = {
            r[0] for r in cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'rps_stock_daily'"
            ).fetchall()
        }
    except Exception:
        cols = set()
    other_select = f"ROUND(r.amount / NULLIF(r.{other_upper}, 0), 2) AS {other_alias}," if other_upper in cols else ""
    try:
        return cur.execute(f"""
            SELECT
                r.symbol                                                AS 代码,
                r.name                                                  AS 名称,
                ROUND(r.amount / 1e8, 2)                                AS 成交额亿,
                ROUND(r.{upper_col} / 1e8, 2)                           AS IQR上界亿,
                ROUND(r.amount / NULLIF(r.{upper_col}, 0), 2)           AS 放量倍数,
                {other_select}
                ROUND(r.change_pct, 2)                                  AS 涨跌幅,
                ROUND(r.turnover, 2)                                    AS 换手率,
                ROUND(r.close_bfq, 2)                                   AS 现价,
                ROUND(r.floatmv / 1e8, 1)                               AS 流通市值亿,
                ROUND(r.rps50, 2)                                       AS RPS50,
                ROUND(r.rps120, 2)                                      AS RPS120,
                ROUND(r.rps250, 2)                                      AS RPS250,
                (s.symbol IS NOT NULL)                                  AS 三线红,
                (ap.symbol IS NOT NULL)                                 AS 主力区
            FROM rps_stock_daily r
            LEFT JOIN sanxianhong_daily s
                   ON s.symbol = r.symbol AND s.trade_date = r.trade_date AND s.formula_version = 'strict'
            LEFT JOIN active_pool_daily ap
                   ON ap.symbol = r.symbol AND ap.trade_date = r.trade_date AND ap.zone = 'fixed'
            WHERE r.trade_date = $1 AND r.{flag_col} = 1 {st_filter}
            ORDER BY 放量倍数 DESC NULLS LAST, r.amount DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=600)
def _load_volume_surge_concepts_cached(
    _con_id: int, db_path: str, selected_date: str, exclude_st: bool, upper_col: str, flag_col: str
) -> pd.DataFrame:
    from core.concept_breadth import load_volume_surge_concepts
    return load_volume_surge_concepts(
        get_con(db_path), selected_date, exclude_st=exclude_st, upper_col=upper_col, flag_col=flag_col, db_path=db_path
    )


@ttl_cache(ttl=1800)
def load_volume_surge_industry(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    upper_col, flag_col = _vol_surge_cols(method)
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""
    try:
        return cur.execute(f"""
            SELECT
                i.block_name                                                         AS 行业,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1)                             AS 放量家数,
                COUNT(*)                                                             AS 行业成员数,
                ROUND(COUNT(*) FILTER (WHERE r.{flag_col} = 1) * 100.0 / NULLIF(COUNT(*), 0), 1) AS 放量占比,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1 AND r.change_pct > 0)        AS 放量上涨,
                ROUND(AVG(r.amount / NULLIF(r.{upper_col}, 0)) FILTER (WHERE r.{flag_col} = 1), 2) AS 平均放量倍数,
                ROUND(AVG(r.change_pct) FILTER (WHERE r.{flag_col} = 1), 2)          AS 平均涨跌幅
            FROM rps_stock_daily r
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = r.symbol
            JOIN raw_tdx_blocks_info   i  ON i.block_code    = bm.block_code
            WHERE r.trade_date = $1 AND {_L2_FILTER} {st_filter}
            GROUP BY i.block_name
            HAVING COUNT(*) FILTER (WHERE r.{flag_col} = 1) > 0
            ORDER BY 放量家数 DESC, 放量占比 DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=1800)
def load_volume_surge_trend(
    _con_id: int, db_path: str, end_date: str, n_days: int = 60, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    _, flag_col = _vol_surge_cols(method)
    st_filter = "AND name NOT LIKE '%ST%' AND name NOT LIKE '%退%'" if exclude_st else ""
    lookback_days = max(int(n_days) * 3, 180)
    try:
        return cur.execute(f"""
            SELECT
                trade_date,
                COUNT(*)                                                  AS total_cnt,
                COUNT(*) FILTER (WHERE {flag_col} = 1)                    AS surge_cnt,
                COUNT(*) FILTER (WHERE {flag_col} = 1 AND change_pct > 0) AS surge_up,
                COUNT(*) FILTER (WHERE {flag_col} = 1 AND COALESCE(change_pct, 0) <= 0) AS surge_down,
                ROUND(COUNT(*) FILTER (WHERE {flag_col} = 1) * 100.0 / NULLIF(COUNT(*), 0), 2) AS surge_pct
            FROM rps_stock_daily
            WHERE trade_date <= CAST($1 AS DATE)
              AND trade_date >= CAST($1 AS DATE) - INTERVAL '{lookback_days} DAY'
              {st_filter}
            GROUP BY trade_date
            ORDER BY trade_date DESC
            LIMIT $2
        """, [end_date, int(n_days)]).df().iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


def render_volume_surge(con_id: int, db_path: str, open_kline: Callable) -> None:
    dates = load_volume_surge_dates(con_id, db_path, "tukey") or load_volume_surge_dates(con_id, db_path, "linear")
    if not dates:
        ui.label("暂无成交额放量异动数据，请先在「数据与更新管理」刷新数据。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full"
        )
        return

    ind_df = load_industry(con_id, db_path)
    sort_opts = ["放量倍数", "成交额亿", "涨跌幅", "换手率", "RPS50", "RPS120", "流通市值亿"]
    state: dict[str, Any] = {
        "date": dates[0],
        "method": "tukey" if load_volume_surge_dates(con_id, db_path, "tukey") else "linear",
        "exclude_st": True,
        "dir": "全部",
        "ind_filter": "全部",
        "sort_col": "放量倍数",
        "min_amt": 0.0,
        "only_szh": False,
        "bucket": "全部",
        "hide_veto": False,
        "tab": "list",
        "rank_by": "放量家数",
    }

    @ui.refreshable
    def body() -> None:
        sel_d = state["date"]
        method = state["method"]
        excl = bool(state["exclude_st"])

        with ui.card().classes("ms-card w-full px-3.5 py-2.5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    render_date_nav(dates, sel_d, lambda d: _upd(date=d))
                    ui.button("最新", on_click=lambda: _upd(date=dates[0])).props(
                        "outline dense size=sm"
                    ).classes("px-2.5").set_enabled(sel_d != dates[0])
                with ui.row().classes("items-center gap-4"):
                    render_pill_toggle(
                        {"tukey": "Tukey 二分法", "linear": "线性插值 (R-7)"},
                        value=method,
                        on_change=lambda v: _upd(method=v),
                    )
                    ui.checkbox("剔除 ST/退市", value=excl, on_change=lambda e: _upd(exclude_st=bool(e.value))).props("dense")

        summary = load_volume_surge_summary(con_id, db_path, sel_d, exclude_st=excl, method=method)
        raw_df = load_volume_surge_stocks(con_id, db_path, sel_d, exclude_st=excl, method=method)
        df = _attach_industry(raw_df, ind_df) if (not raw_df.empty and not ind_df.empty) else raw_df
        elig = summary["eligible"] or summary["total"]
        up_cnt = int((df["涨跌幅"] > 0).sum()) if (not df.empty and "涨跌幅" in df.columns) else 0
        dn_cnt = int((df["涨跌幅"] < 0).sum()) if (not df.empty and "涨跌幅" in df.columns) else 0
        szh_cnt = int(df["三线红"].sum()) if (not df.empty and "三线红" in df.columns) else 0
        ap_cnt = int(df["主力区"].sum()) if (not df.empty and "主力区" in df.columns) else 0
        ratio = f"全市场 {len(df) * 100.0 / elig:.1f}%" if elig > 0 else _VOL_SURGE_METHODS[method][0]

        render_kpi_row([
            ("放量异动家数", f"{len(df)} 只", ratio),
            ("放量上涨", f"{up_cnt} 只", f"占比 {up_cnt * 100.0 / len(df):.1f}%" if len(df) else "—"),
            ("放量下跌", f"{dn_cnt} 只", sel_d),
            ("叠加三线红", f"{szh_cnt} 只", "趋势动量共振"),
            ("叠加资金主力区", f"{ap_cnt} 只", "大资金活跃区"),
        ])

        render_view_tabs(
            {"list": f"📋 放量个股池 ({len(df)})", "concept": "🔥 概念题材聚集", "trend": "📈 近 60 日放量趋势"},
            value=state["tab"],
            on_change=lambda v: _upd(tab=v),
        )

        if state["tab"] == "list":
            ind_col = "所属行业" if "所属行业" in df.columns else None
            ind_opts = ["全部"]
            if ind_col and not df.empty:
                ind_opts += sorted({x for s in df[ind_col].dropna().astype(str) for x in s.split(" / ") if x})
            if state["ind_filter"] not in ind_opts:
                state["ind_filter"] = "全部"

            with ui.card().classes("ms-card w-full p-3 gap-2"):
                with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                    render_pill_toggle(
                        ["全部", "放量上涨", "放量下跌"],
                        value=state["dir"],
                        on_change=lambda v: _upd(dir=v),
                    )
                    ui.select(
                        options=ind_opts,
                        value=state["ind_filter"],
                        label="行业筛选",
                        with_input=True,
                        on_change=lambda e: _upd(ind_filter=e.value or "全部"),
                    ).props("dense outlined options-dense").classes("w-48")
                    ui.number("最小成交额(亿)", value=state["min_amt"], min=0, step=1.0,
                              on_change=lambda e: _upd(min_amt=float(e.value or 0.0))).props("dense outlined").classes("w-32")
                    ui.select(
                        options=sort_opts,
                        value=state["sort_col"],
                        label="排序列",
                        on_change=lambda e: _upd(sort_col=e.value or "放量倍数"),
                    ).props("dense outlined options-dense").classes("w-32")
                    ui.checkbox("仅看三线红", value=state["only_szh"],
                                on_change=lambda e: _upd(only_szh=bool(e.value))).props("dense")
                render_dragon_filter_bar(
                    state["bucket"], state["hide_veto"],
                    lambda b, h: _upd(bucket=b, hide_veto=h),
                )

                view = df.copy()
                if state["dir"] == "放量上涨" and "涨跌幅" in view.columns:
                    view = view[view["涨跌幅"] > 0]
                elif state["dir"] == "放量下跌" and "涨跌幅" in view.columns:
                    view = view[view["涨跌幅"] < 0]
                if ind_col and state["ind_filter"] != "全部":
                    t_ind = state["ind_filter"]
                    view = view[view[ind_col].fillna("").apply(lambda s: t_ind in str(s).split(" / "))]
                if state["min_amt"] > 0 and "成交额亿" in view.columns:
                    view = view[view["成交额亿"] >= state["min_amt"]]
                if state["only_szh"] and "三线红" in view.columns:
                    view = view[view["三线红"] == True]
                if state["sort_col"] in view.columns:
                    view = view.sort_values(state["sort_col"], ascending=False, na_position="last")
                view = filter_dragon_tags(
                    con_id, db_path, view.reset_index(drop=True), sel_d,
                    bucket_mode=state["bucket"], hide_vetoed=state["hide_veto"], code_col="代码",
                )
                render_stock_aggrid(
                    view,
                    on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, sel_d, stock_list=slist),
                    height=540,
                    csv_filename=f"volume_surge_{method}_{sel_d}.csv",
                )

        elif state["tab"] == "concept":
            from core.concept_breadth import show_legacy_l2_breadth_enabled
            has_feed = _has_dragon_feed_cached(con_id, db_path)
            with ui.card().classes("ms-card w-full p-3 gap-2"):
                if has_feed:
                    upper_col, flag_col = _vol_surge_cols(method)
                    cagg = _load_volume_surge_concepts_cached(con_id, db_path, sel_d, excl, upper_col, flag_col)
                    if cagg.empty:
                        ui.label(f"{sel_d} 暂无概念题材放量聚集数据。").classes("text-slate-400")
                    else:
                        render_pill_toggle(
                            ["放量家数", "放量占比"],
                            value=state["rank_by"],
                            on_change=lambda v: _upd(rank_by=v),
                        )
                        rk = state["rank_by"]
                        ranked = cagg.sort_values([rk, "放量家数", "概念题材"], ascending=[False, False, True]).reset_index(drop=True)
                        top = ranked.head(20).iloc[::-1]
                        render_echart({
                            "title": {"text": f"概念题材放量 Top 20（按{rk}）", "left": 6, "top": 2, "textStyle": {"fontSize": 13}},
                            "tooltip": {"trigger": "axis"},
                            "grid": {"left": 120, "right": 30, "top": 38, "bottom": 24},
                            "xAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                            "yAxis": {"type": "category", "data": top["概念题材"].tolist()},
                            "series": [{"type": "bar", "data": [float(v) for v in top[rk]], "itemStyle": {"color": "#3B82F6", "borderRadius": [0, 3, 3, 0]}}],
                        }, height=420)
                        render_stock_aggrid(ranked, height=380, searchable=True, csv_filename=f"volume_surge_concepts_{sel_d}.csv")
                elif show_legacy_l2_breadth_enabled():
                    iagg = load_volume_surge_industry(con_id, db_path, sel_d, exclude_st=excl, method=method)
                    render_stock_aggrid(iagg, height=460, searchable=True)
                else:
                    ui.label("本地尚未同步 Dragon Feed，请先前往「⚙️ 数据与更新管理 → 同步 Dragon Feed」。").classes("text-slate-500 text-sm")

        else:
            tdf = load_volume_surge_trend(con_id, db_path, sel_d, n_days=60, exclude_st=excl, method=method)
            with ui.card().classes("ms-card w-full p-3"):
                if tdf.empty:
                    ui.label("暂无趋势数据").classes("text-slate-400")
                else:
                    x_d = [str(d)[:10] for d in tdf["trade_date"]]
                    render_echart({
                        "title": {"text": "近 60 日放量异动家数与占比走势", "left": 6, "top": 2, "textStyle": {"fontSize": 13.5}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"right": 16, "top": 2, "textStyle": {"fontSize": 11}},
                        "grid": {"left": 48, "right": 52, "top": 42, "bottom": 28},
                        "xAxis": {"type": "category", "data": x_d},
                        "yAxis": [
                            {"type": "value", "name": "家数", "splitLine": {"lineStyle": {"color": "#F1F5F9"}}},
                            {"type": "value", "name": "占比%", "splitLine": {"show": False}},
                        ],
                        "series": [
                            {"name": "放量上涨", "type": "bar", "stack": "s", "data": [int(v) for v in tdf["surge_up"]], "itemStyle": {"color": "#DC2626"}},
                            {"name": "放量下跌/平", "type": "bar", "stack": "s", "data": [int(v) for v in tdf["surge_down"]], "itemStyle": {"color": "#16A34A"}},
                            {"name": "放量占比%", "type": "line", "yAxisIndex": 1, "showSymbol": False, "data": [float(v) for v in tdf["surge_pct"]], "lineStyle": {"color": "#2563EB", "width": 2}},
                        ],
                    }, height=420)

    def _upd(**kw: Any) -> None:
        state.update(kw)
        body.refresh()

    body()
