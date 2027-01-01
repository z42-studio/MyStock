"""全市场双极值择时雷达、概念主线宽度与旧版二级行业宽度 NiceGUI 视图。"""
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
    render_view_tabs,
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


@ttl_cache(ttl=1800)
def load_market_breadth_all(_con_id: int, db_path: str) -> pd.DataFrame:
    """加载全部 market_breadth_daily 日度择时宽度序列（按日期升序）。"""
    cur = get_con(db_path).cursor()
    try:
        df = cur.execute("SELECT * FROM market_breadth_daily ORDER BY trade_date").df()
        if not df.empty:
            df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
        return df
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_radar_benchmark(_con_id: int, db_path: str) -> tuple[str, pd.DataFrame]:
    from core.market_radar import load_benchmark_series
    return load_benchmark_series(get_con(db_path))


@ttl_cache(ttl=1800)
def _load_gap_stress_snapshot(_con_id: int, db_path: str, target_date: str) -> pd.DataFrame:
    from core.market_radar import load_gap_stress_snapshot
    try:
        return load_gap_stress_snapshot(get_con(db_path), target_date)
    except Exception:
        return pd.DataFrame()


@ttl_cache(ttl=1800)
def _load_dual_pioneer_pools(
    _con_id: int, db_path: str, target_date: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    from core.market_radar import load_dual_pioneer_pools
    try:
        return load_dual_pioneer_pools(get_con(db_path), target_date, db_path=db_path)
    except Exception:
        return pd.DataFrame(), pd.DataFrame()


@ttl_cache(ttl=300)
def load_trin_series(_con_id: int, db_path: str, market: str, end_date: str, n_days: int = 120) -> pd.DataFrame:
    cur = get_con(db_path).cursor()
    try:
        return cur.execute(f"""
            SELECT trade_date AS 日期, adv_count AS 上涨家数, dec_count AS 下跌家数,
                   ROUND(ad_ratio, 3) AS 涨跌比, ROUND(trin, 3) AS TRIN,
                   ROUND(trin_ma10, 3) AS "TRIN MA10",
                   ROUND(trin_open10, 3) AS "Open-10 TRIN"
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


@ttl_cache(ttl=600)
def _load_concept_members(_con_id: int, db_path: str, theme: str, trade_date: str) -> pd.DataFrame:
    from core.concept_breadth import load_concept_members_detail
    return load_concept_members_detail(get_con(db_path), theme, trade_date, db_path=db_path)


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


def _safe_int(v: Any, default: int = 0) -> int:
    return default if (v is None or pd.isna(v)) else int(v)


def _has_live_loop() -> bool:
    """判断当前是否处于运行中的 NiceGUI 事件循环内（单测无服务器时返回 False 走同步渲染）。"""
    from nicegui import core
    return bool(core.loop is not None and core.loop.is_running())


@ttl_cache(ttl=1800)
def _load_cached_radar_analytics(
    _con_id: int,
    db_path: str,
    sel_d: str,
    scope: str,
) -> dict[str, Any]:
    """缓存指定日期与统计基准期下的恐慌背离、历史分位、五档赔率、首次跌破与相似日检索结果。"""
    from core.market_radar import (
        calc_first_dip_event_stats,
        calc_historical_rank,
        calc_ma50_bucket_odds,
        detect_panic_divergence,
        find_similar_history_days,
    )

    df_all = load_market_breadth_all(_con_id, db_path)
    radar_cfg = _load_market_radar_cfg()
    hist_start = str(radar_cfg.get("history_start_date") or "2005-01-01")
    min_elig_250 = int(radar_cfg.get("min_eligible_250", 500))
    df_modern = df_all[df_all["trade_date"] >= hist_start].reset_index(drop=True)
    if not df_modern.empty:
        df_all = df_modern
    _, bench_df = load_radar_benchmark(_con_id, db_path)

    if scope.startswith("2015-07") and sel_d >= "2015-07-01":
        _sub = df_all[df_all["trade_date"] >= "2015-07-01"].reset_index(drop=True)
        df_stat = _sub if not _sub.empty else df_all
        stat_scope_short = "2015-07 至今"
    else:
        df_stat = df_all
        stat_scope_short = f"{str(df_stat['trade_date'].iloc[0])[:7]} 至今"

    df_upto = df_all[df_all["trade_date"] <= sel_d].reset_index(drop=True)
    cur_ma50 = df_upto.iloc[-1].get("pct_above_ma50") if not df_upto.empty else None
    dip_th = float(radar_cfg.get("ma50_value_zone", 10.0))

    return {
        "stat_scope_short": stat_scope_short,
        "div_info": detect_panic_divergence(df_all, bench_df, sel_d),
        "rank_info": calc_historical_rank(df_stat, sel_d, min_eligible_250=min_elig_250),
        "odds_df": calc_ma50_bucket_odds(
            df_stat, bench_df, min_eligible_250=min_elig_250, current_ma50=cur_ma50
        ),
        "dip_th": dip_th,
        "dip_stats": calc_first_dip_event_stats(
            df_stat, bench_df, threshold=dip_th, min_eligible_250=min_elig_250
        ),
        "sim_df": find_similar_history_days(
            df_stat, bench_df, sel_d, top_n=5, exclude_recent=15, min_eligible_250=min_elig_250
        ),
    }


@ttl_cache(ttl=1800)
def _load_cached_extreme_panel_data(
    _con_id: int,
    db_path: str,
    sel_d: str,
    scope: str,
    ep_tab: str,
) -> dict[str, pd.DataFrame]:
    """按统计基准期缓存历史极值段聚合表与最惨 Top-10 榜单。"""
    from core.market_radar import calc_extreme_episodes, get_historical_extremes

    df_all = load_market_breadth_all(_con_id, db_path)
    radar_cfg = _load_market_radar_cfg()
    hist_start = str(radar_cfg.get("history_start_date") or "2005-01-01")
    min_elig_250 = int(radar_cfg.get("min_eligible_250", 500))
    df_modern = df_all[df_all["trade_date"] >= hist_start].reset_index(drop=True)
    if not df_modern.empty:
        df_all = df_modern
    _, bench_df = load_radar_benchmark(_con_id, db_path)

    if scope.startswith("2015-07") and sel_d >= "2015-07-01":
        _sub = df_all[df_all["trade_date"] >= "2015-07-01"].reset_index(drop=True)
        df_stat = _sub if not _sub.empty else df_all
    else:
        df_stat = df_all

    if ep_tab in ("double_3d", "ma50_low"):
        return {
            "ep_df": calc_extreme_episodes(
                df_stat, bench_df, mode=ep_tab, cfg=radar_cfg, min_eligible_250=min_elig_250
            )
        }
    return {
        "ext_nh": get_historical_extremes(
            df_stat, bench_df, col="nh_nl_250_pct", top_n=10, min_eligible_250=min_elig_250
        ),
        "ext_ma": get_historical_extremes(
            df_stat, bench_df, col="pct_above_ma50", top_n=10, min_eligible_250=min_elig_250
        ),
    }


def _render_market_radar_tab(con_id: int, db_path: str, open_kline: Callable | None = None) -> None:
    """Tab 1：全市场双极值择时雷达全景图、MA50 五档赔率、相似日、次日低开推演、极值复盘与双先手池。"""
    from core.market_radar import (
        classify_radar_regime,
        eval_gap_stress_from_snapshot,
    )

    df_all = load_market_breadth_all(con_id, db_path)
    if df_all.empty:
        ui.label("market_breadth_daily 暂无全市场择时宽度数据，请先在「⚙️ 数据与更新管理」初始化或刷新数据。").classes(
            "text-amber-700 bg-amber-50 border border-amber-200 rounded-lg p-4 w-full text-sm"
        )
        return

    radar_cfg = _load_market_radar_cfg()
    hist_start = str(radar_cfg.get("history_start_date") or "2005-01-01")
    df_modern = df_all[df_all["trade_date"] >= hist_start].reset_index(drop=True)
    if not df_modern.empty:
        df_all = df_modern

    dates_desc = df_all["trade_date"].iloc[::-1].tolist()
    bench_label, bench_df = load_radar_benchmark(con_id, db_path)

    state: dict[str, Any] = {
        "date": dates_desc[0],
        "span": "近2年 (500日)",
        "scope": "2015-07 至今（现代口径）",
        "custom_gap": -5.0,
        "ep_tab": "double_3d",
    }

    @ui.refreshable
    def radar_body() -> None:
        sel_d = state["date"]
        if sel_d not in dates_desc:
            sel_d = dates_desc[0]
            state["date"] = sel_d

        # ── 顶部控制条 ────────────────────────────────────────────────────
        with ui.card().classes("ms-card w-full px-3.5 py-2.5"):
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                render_date_nav(dates_desc, sel_d, lambda d: _upd(date=d), label="择时日期")
                ui.button("最新", on_click=lambda: _upd(date=dates_desc[0])).props(
                    "outline dense size=sm"
                ).classes("px-2.5").set_enabled(sel_d != dates_desc[0])
                with ui.row().classes("items-center gap-1.5"):
                    ui.label("全景窗口").classes("text-xs font-medium text-slate-500")
                    ui.select(
                        options=["近1年 (250日)", "近2年 (500日)", "近3年 (750日)", "全部历史"],
                        value=state["span"],
                        on_change=lambda e: _upd(span=e.value),
                    ).props("dense outlined options-dense").classes("w-36")
                with ui.row().classes("items-center gap-1.5"):
                    ui.label("统计基准期").classes("text-xs font-medium text-slate-500")
                    ui.select(
                        options=["2015-07 至今（现代口径）", "2005 至今（含2008极值）"],
                        value=state["scope"],
                        on_change=lambda e: _upd(scope=e.value),
                    ).props("dense outlined options-dense").classes("w-56")

        stats = _load_cached_radar_analytics(con_id, db_path, sel_d, state["scope"])
        stat_scope_short: str = stats["stat_scope_short"]

        df_upto = df_all[df_all["trade_date"] <= sel_d].reset_index(drop=True)
        cur = df_upto.iloc[-1]
        prev = df_upto.iloc[-2] if len(df_upto) > 1 else None

        def _fmt_pct(v) -> str:
            return "—" if v is None or pd.isna(v) else f"{float(v):.1f}%"

        def _delta_pct(col: str) -> str | None:
            if prev is None or col not in cur or pd.isna(cur[col]) or pd.isna(prev[col]):
                return None
            return f"较昨日 {float(cur[col]) - float(prev[col]):+.1f}%"

        # ── 状态横幅 + 恐慌底背离提示 ─────────────────────────────────────
        badge, level, desc = classify_radar_regime(cur, radar_cfg)
        tone_cls = {
            "extreme_low": "bg-red-50 border-red-200 text-red-900",
            "reversal": "bg-emerald-50 border-emerald-200 text-emerald-900",
            "overheat": "bg-amber-50 border-amber-200 text-amber-900",
            "extreme_hot": "bg-orange-50 border-orange-300 text-orange-900",
        }.get(level, "bg-blue-50/70 border-blue-200 text-slate-800")

        with ui.column().classes(f"w-full p-3.5 border rounded-xl gap-1 {tone_cls}"):
            ui.label(f"{badge}  ·  {sel_d}").classes("text-sm font-bold")
            ui.label(desc).classes("text-xs opacity-90")

        div_info = stats["div_info"]
        if div_info is not None:
            low_txt = "再创新低" if div_info["is_price_new_low"] else "二次探底"
            p_date = div_info["prior_price_low_date"]
            p_close = div_info["prior_price_low_close"]
            t_date = div_info["prior_date"]
            trough_ref = f"前恐慌谷底 {t_date}" if t_date != p_date else f"前低 {t_date}"
            with ui.column().classes("w-full p-3 bg-emerald-50 border border-emerald-200 rounded-xl text-emerald-900 gap-0.5"):
                ui.label(
                    f"🟢 恐慌底背离（双底右侧特征） — 基准指数（{bench_label}）{low_txt}（{div_info['cur_close']} vs 前低 {p_date} 的 {p_close}），"
                    f"但 250 日 NH-NL% 较{trough_ref}浅了 +{div_info['shallow_diff']:.1f}pct（{div_info['cur_nhnl']:.1f}% vs {div_info['prior_nhnl']:.1f}%）。"
                ).classes("text-xs font-medium")

        # ── 5 核心 KPI 卡片 + 历史排位条 ──────────────────────────────────
        nh_delta = (
            f"单日 {float(cur['nh_nl_250_delta1d']):+.1f}pct"
            if ("nh_nl_250_delta1d" in cur and pd.notna(cur["nh_nl_250_delta1d"]))
            else None
        )
        render_kpi_row([
            ("站上 MA50 占比", _fmt_pct(cur.get("pct_above_ma50")), _delta_pct("pct_above_ma50")),
            ("250日净新高 NH-NL%", _fmt_pct(cur.get("nh_nl_250_pct")), nh_delta),
            ("强势股占比 (≥90%年高)", _fmt_pct(cur.get("strong_250_pct")), _delta_pct("strong_250_pct")),
            ("二阶段趋势占比", _fmt_pct(cur.get("stage2_pct")), _delta_pct("stage2_pct")),
            (
                "有效样本 (全A / 满250日)",
                f"{_safe_int(cur.get('eligible_total'))} / {_safe_int(cur.get('eligible_250_total'))}",
                f"新高 {_safe_int(cur.get('nh250_count'))} / 新低 {_safe_int(cur.get('nl250_count'))}",
            ),
        ])

        rank_info = stats["rank_info"]
        rank_parts: list[str] = []
        if rank_info.get("ma50_lower_days") is not None:
            m_pct = rank_info["ma50_pct_rank"]
            m_desc = (
                f"仅 {rank_info['ma50_lower_days']} 天更低" if m_pct <= 25.0
                else (f"仅 {rank_info['ma50_higher_days']} 天更高" if m_pct >= 75.0 else f"有 {rank_info['ma50_lower_days']} 天更低")
            )
            rank_parts.append(f"MA50 占比在 {stat_scope_short} 共 {rank_info['total_days']} 日中{m_desc}（{m_pct:.1f}% 分位）")
        if rank_info.get("nhnl_lower_days") is not None:
            n_pct = rank_info["nhnl_pct_rank"]
            n_desc = (
                f"仅 {rank_info['nhnl_lower_days']} 天更惨" if n_pct <= 25.0
                else (f"仅 {rank_info['nhnl_higher_days']} 天更强" if n_pct >= 75.0 else f"有 {rank_info['nhnl_lower_days']} 天更低")
            )
            rank_parts.append(f"250日 NH-NL% {n_desc}（{n_pct:.1f}% 分位）")
        if rank_parts:
            ui.label("📍 历史排位：" + " ｜ ".join(rank_parts)).classes("text-xs text-slate-600 px-1")

        # ── 全景四联同步堆叠 ECharts 图（共享 X 轴准星与缩放）────────────
        span_map = {"近1年 (250日)": 250, "近2年 (500日)": 500, "近3年 (750日)": 750, "全部历史": None}
        n_show = span_map[state["span"]]
        plot_df = df_upto.tail(n_show).reset_index(drop=True) if n_show else df_upto.copy()
        if not bench_df.empty:
            plot_df = plot_df.merge(bench_df[["trade_date", "close"]], on="trade_date", how="left")
        else:
            plot_df["close"] = np.nan

        xd = plot_df["trade_date"].tolist()
        nh_low = float(radar_cfg.get("nh_nl_extreme_low", -50.0))
        ma50_val = float(radar_cfg.get("ma50_value_zone", 10.0))
        ma50_hot = float(radar_cfg.get("ma50_overheat", 80.0))

        has_bench = bool(plot_df["close"].notna().any())
        has_s2 = "strong_250_pct" in plot_df.columns and "stage2_pct" in plot_df.columns
        nh_series_data = [
            {
                "value": None if pd.isna(v) else round(float(v), 2),
                "itemStyle": {"color": "#EF4444" if (pd.notna(v) and float(v) >= 0) else "#10B981"},
            }
            for v in plot_df["nh_nl_250_pct"]
        ]
        db_pts_data = [
            round(float(r["nh_nl_250_pct"]), 2)
            if (
                (_safe_int(r.get("is_double_break_same")) == 1 or _safe_int(r.get("is_double_break_3d")) == 1)
                and pd.notna(r.get("nh_nl_250_pct"))
            )
            else None
            for _, r in plot_df.iterrows()
        ]

        _axis_lbl = {"color": "#64748B", "fontSize": 10.5}
        _split_ln = {"lineStyle": {"color": "#F1F5F9"}}
        _axis_ln = {"lineStyle": {"color": "#E2E8F0"}}

        panorama_series: list[dict[str, Any]] = [
            {
                "name": bench_label, "type": "line", "xAxisIndex": 0, "yAxisIndex": 0,
                "showSymbol": False, "data": _to_f(plot_df["close"]) if has_bench else [],
                "lineStyle": {"color": "#0F172A", "width": 1.8},
                "areaStyle": {"color": "rgba(15, 23, 42, 0.04)"},
            },
            {
                "name": "强势股%", "type": "line", "xAxisIndex": 1, "yAxisIndex": 1,
                "showSymbol": False, "data": _to_f(plot_df["strong_250_pct"]) if has_s2 else [],
                "lineStyle": {"color": "#EF4444", "width": 1.7},
                "markLine": {"silent": True, "symbol": "none", "label": {"fontSize": 10, "position": "insideEndTop"}, "data": [
                    {"yAxis": 6.0, "lineStyle": {"type": "dashed", "color": "#16A34A"}},
                    {"yAxis": 20.0, "lineStyle": {"type": "dashed", "color": "#DC2626"}},
                ]},
            },
            {
                "name": "二阶段%", "type": "line", "xAxisIndex": 1, "yAxisIndex": 1,
                "showSymbol": False, "data": _to_f(plot_df["stage2_pct"]) if has_s2 else [],
                "lineStyle": {"color": "#8B5CF6", "width": 1.5},
            },
            {
                "name": "NH-NL%", "type": "bar", "xAxisIndex": 2, "yAxisIndex": 2,
                "data": nh_series_data,
                "markLine": {"silent": True, "symbol": "none", "label": {"fontSize": 10, "position": "insideEndTop"}, "data": [
                    {"yAxis": nh_low, "lineStyle": {"type": "dashed", "color": "#DC2626"}},
                ]},
            },
            {
                "name": "双破共振", "type": "scatter", "xAxisIndex": 2, "yAxisIndex": 2,
                "symbol": "diamond", "symbolSize": 9, "data": db_pts_data,
                "itemStyle": {"color": "#F59E0B", "borderColor": "#78350F"},
            },
        ]
        for col_name, lbl, clr, w in (
            ("pct_above_ma20", "MA20%", "#94A3B8", 1.2),
            ("pct_above_ma50", "MA50%", "#2563EB", 2.0),
            ("pct_above_ma120", "MA120%", "#F59E0B", 1.4),
            ("pct_above_ma250", "MA250%", "#10B981", 1.4),
        ):
            if col_name in plot_df.columns:
                s_cfg: dict[str, Any] = {
                    "name": lbl, "type": "line", "xAxisIndex": 3, "yAxisIndex": 3,
                    "showSymbol": False, "data": _to_f(plot_df[col_name]),
                    "lineStyle": {"color": clr, "width": w},
                }
                if col_name == "pct_above_ma50":
                    s_cfg["markLine"] = {
                        "silent": True, "symbol": "none", "label": {"fontSize": 10, "position": "insideEndTop"},
                        "data": [
                            {"yAxis": ma50_val, "lineStyle": {"type": "dashed", "color": "#16A34A"}},
                            {"yAxis": 25.0, "lineStyle": {"type": "dotted", "color": "#64748B"}},
                            {"yAxis": ma50_hot, "lineStyle": {"type": "dashed", "color": "#DC2626"}},
                        ],
                    }
                panorama_series.append(s_cfg)

        bench_title = f"① 基准走势：{bench_label}" if has_bench else f"① 基准走势：{bench_label}（暂无基准指数日线）"
        with ui.card().classes("ms-card w-full p-3"):
            render_echart({
                "tooltip": {"trigger": "axis", "axisPointer": {"type": "line", "lineStyle": {"color": "#94A3B8", "type": "dashed"}}},
                "axisPointer": {"link": [{"xAxisIndex": "all"}]},
                "title": [
                    {"text": bench_title, "left": 50, "top": 6, "textStyle": {"fontSize": 12.5, "fontWeight": 600, "color": "#1E293B"}},
                    {"text": "② 强势股占比 & 二阶段占比 (%)", "left": 50, "top": 182, "textStyle": {"fontSize": 12.5, "fontWeight": 600, "color": "#1E293B"}},
                    {"text": f"③ 250日净新高 NH-NL%（极值线 {nh_low:g}%）", "left": 50, "top": 344, "textStyle": {"fontSize": 12.5, "fontWeight": 600, "color": "#1E293B"}},
                    {"text": "④ 四均线宽度：MA20 / MA50 / MA120 / MA250 (%)", "left": 50, "top": 516, "textStyle": {"fontSize": 12.5, "fontWeight": 600, "color": "#1E293B"}},
                ],
                "legend": [
                    {"data": ["强势股%", "二阶段%"], "right": 18, "top": 180, "itemWidth": 14, "itemHeight": 8, "textStyle": {"fontSize": 11, "color": "#475569"}},
                    {"data": ["NH-NL%", "双破共振"], "right": 18, "top": 342, "itemWidth": 14, "itemHeight": 8, "textStyle": {"fontSize": 11, "color": "#475569"}},
                    {"data": ["MA20%", "MA50%", "MA120%", "MA250%"], "right": 18, "top": 514, "itemWidth": 14, "itemHeight": 8, "textStyle": {"fontSize": 11, "color": "#475569"}},
                ],
                "grid": [
                    {"left": 54, "right": 20, "top": 30, "height": 136},
                    {"left": 54, "right": 20, "top": 206, "height": 122},
                    {"left": 54, "right": 20, "top": 368, "height": 132},
                    {"left": 54, "right": 20, "top": 540, "height": 142},
                ],
                "xAxis": [
                    {"type": "category", "gridIndex": 0, "data": xd, "axisLabel": {"show": False}, "axisTick": {"show": False}, "axisLine": _axis_ln},
                    {"type": "category", "gridIndex": 1, "data": xd, "axisLabel": {"show": False}, "axisTick": {"show": False}, "axisLine": _axis_ln},
                    {"type": "category", "gridIndex": 2, "data": xd, "axisLabel": {"show": False}, "axisTick": {"show": False}, "axisLine": _axis_ln},
                    {"type": "category", "gridIndex": 3, "data": xd, "axisLabel": _axis_lbl, "axisLine": _axis_ln},
                ],
                "yAxis": [
                    {"type": "value", "gridIndex": 0, "scale": True, "axisLabel": _axis_lbl, "splitLine": _split_ln},
                    {"type": "value", "gridIndex": 1, "axisLabel": _axis_lbl, "splitLine": _split_ln},
                    {"type": "value", "gridIndex": 2, "axisLabel": _axis_lbl, "splitLine": _split_ln},
                    {"type": "value", "gridIndex": 3, "min": 0, "max": 100, "axisLabel": _axis_lbl, "splitLine": _split_ln},
                ],
                "dataZoom": [
                    {"type": "inside", "xAxisIndex": [0, 1, 2, 3]},
                    {"type": "slider", "xAxisIndex": [0, 1, 2, 3], "height": 16, "bottom": 6, "borderColor": "#E2E8F0"},
                ],
                "series": panorama_series,
            }, height=725)

        live_loop = _has_live_loop()
        gap_warm = _load_gap_stress_snapshot.is_cached(con_id, db_path, sel_d)
        pools_warm = _load_dual_pioneer_pools.is_cached(con_id, db_path, sel_d)

        # ── 中部左右双栏：历史赔率 & 相似日 | 次日低开缓冲压力推演 ────────
        with ui.grid(columns=2).classes("w-full gap-3"):
            with ui.card().classes("ms-card p-3.5 gap-2.5"):
                ui.label(f"📊 MA50 占比五档历史赔率表（{stat_scope_short}）").classes("text-sm font-bold text-slate-800")
                odds_df = stats["odds_df"]
                if odds_df.empty:
                    ui.label("历史样本或基准数据不足，暂无法统计五档赔率。").classes("text-xs text-slate-400")
                else:
                    render_stock_aggrid(odds_df, height=225, searchable=False)

                dip_th = stats["dip_th"]
                dip_stats = stats["dip_stats"]
                if dip_stats.get("event_count", 0) > 0 and dip_stats.get("win_rate_60d") is not None:
                    loss_yr = f"；60日亏损年份：{', '.join(dip_stats['loss_years_60d'])}" if dip_stats.get("loss_years_60d") else "；60日无亏损年份"
                    ui.label(
                        f"📌 独立事件统计：共 {dip_stats['event_count']} 次首次跌破 {dip_th:g}% → 后 60 日胜率 {dip_stats['win_rate_60d']:.1f}%、均值 {dip_stats['avg_ret_60d']:+.2f}%{loss_yr}"
                    ).classes("text-xs text-slate-500")

                ui.label(f"🔎 Top-5 历史最相似日及前瞻表现（{stat_scope_short}）").classes("text-sm font-bold text-slate-800 pt-1")
                sim_df = stats["sim_df"]
                if sim_df.empty:
                    ui.label("历史样本不足（需距今超过 15 个交易日且具备有效 250 日宽度）。").classes("text-xs text-slate-400")
                else:
                    render_stock_aggrid(sim_df, height=215, searchable=False)

            with ui.card().classes("ms-card p-3.5 gap-2.5"):
                ui.label("🛡️ 盘后次日低开缓冲分布压力推演").classes("text-sm font-bold text-slate-800")

                @ui.refreshable
                def stress_panel() -> None:
                    if live_loop and not _load_gap_stress_snapshot.is_cached(con_id, db_path, sel_d):
                        with ui.row().classes(
                            "w-full h-[240px] items-center justify-center gap-2 text-slate-400 bg-slate-50/70 rounded-lg border border-dashed border-slate-200"
                        ):
                            ui.spinner(size="sm", color="primary")
                            ui.label(f"正在后台推演 {sel_d} 全市场个股低开缓冲快照...").classes("text-xs")
                        return
                    base_gaps = [float(g) for g in radar_cfg.get("gap_scenarios_pct", [-1.5, -2.5, -3.5])]
                    all_gaps = tuple(sorted(set(base_gaps + [float(state["custom_gap"])]), reverse=True))
                    snap_df = _load_gap_stress_snapshot(con_id, db_path, sel_d)
                    stress_df = eval_gap_stress_from_snapshot(snap_df, gap_pcts=all_gaps, cfg=radar_cfg)
                    if stress_df.empty:
                        ui.label(f"{sel_d} 暂无可用于次日缓冲推演的个股快照。").classes("text-xs text-slate-400")
                    else:
                        show_stress = stress_df[
                            ["假设涨跌幅", "预估MA50占比%", "预估250日NH-NL%", "nh250_count", "nl250_count", "极值触发预判"]
                        ].rename(columns={"nh250_count": "预估新高数", "nl250_count": "预估新低数"})
                        render_stock_aggrid(show_stress, height=240, searchable=False)

                with ui.row().classes("w-full items-center gap-3 pt-4"):
                    ui.label("自定义情景涨跌幅 (%)").classes("text-xs text-slate-600")
                    ui.slider(
                        min=-10.0, max=5.0, step=0.5, value=state["custom_gap"],
                        on_change=lambda e: (state.__setitem__("custom_gap", float(e.value)), stress_panel.refresh()),
                    ).props("label-always").classes("flex-1")
                stress_panel()
                ui.label(
                    f"基于 {sel_d} 收盘精确恒等式推算次日全市场同步涨跌后的宽度落点（双破阈值：MA50<{radar_cfg['ma50_extreme_low']:g}% 且 NH-NL%<{radar_cfg['nh_nl_extreme_low']:g}%）。"
                ).classes("text-xs text-slate-400")

        # ── 历史极值段聚合复盘 & 历史最惨 Top-10 ──────────────────────────
        with ui.card().classes("ms-card w-full p-3.5 gap-2.5"):
            ui.label(f"📜 历史极值段聚合复盘与极端 Top-10 排行（{stat_scope_short}）").classes("text-sm font-bold text-slate-800")

            @ui.refreshable
            def ep_panel() -> None:
                ep_data = _load_cached_extreme_panel_data(con_id, db_path, sel_d, state["scope"], state["ep_tab"])
                if state["ep_tab"] == "double_3d":
                    ep_db = ep_data["ep_df"]
                    if ep_db.empty:
                        ui.label(f"{stat_scope_short} 内暂无双破极值共振段。").classes("text-xs text-slate-400")
                    else:
                        render_stock_aggrid(ep_db, height=250, searchable=False)
                elif state["ep_tab"] == "ma50_low":
                    ep_ma = ep_data["ep_df"]
                    if ep_ma.empty:
                        ui.label(f"{stat_scope_short} 内暂无 MA50 < {radar_cfg['ma50_extreme_low']:g}% 极值段。").classes("text-xs text-slate-400")
                    else:
                        render_stock_aggrid(ep_ma, height=250, searchable=False)
                else:
                    ext_nh = ep_data["ext_nh"]
                    ext_ma = ep_data["ext_ma"]
                    with ui.grid(columns=2).classes("w-full gap-3"):
                        with ui.column().classes("gap-1"):
                            ui.label("250日 NH-NL% 最惨 Top-10").classes("text-xs font-bold text-slate-700")
                            render_stock_aggrid(ext_nh, height=260, searchable=False)
                        with ui.column().classes("gap-1"):
                            ui.label("MA50 占比最低 Top-10").classes("text-xs font-bold text-slate-700")
                            render_stock_aggrid(ext_ma, height=260, searchable=False)

            render_view_tabs(
                {
                    "double_3d": "🔴 双破极值段（3日滚动共振）",
                    "ma50_low": f"🟡 单指标 MA50 < {radar_cfg['ma50_extreme_low']:g}% 极值段",
                    "top10": "🏆 历史最惨 Top-10 交易日",
                },
                value=state["ep_tab"],
                on_change=lambda v: (state.__setitem__("ep_tab", v), ep_panel.refresh()),
            )
            ep_panel()

        # ── 新老双先手池（支持点击弹 K 线）────────────────────────────────
        with ui.card().classes("ms-card w-full p-3.5 gap-2.5"):
            ui.label(f"🧭 冰点/蓄势新老双先手池（{sel_d} · 叙事主线 × 技术形态正交）").classes("text-sm font-bold text-slate-800")

            @ui.refreshable
            def pioneer_panel() -> None:
                if live_loop and not _load_dual_pioneer_pools.is_cached(con_id, db_path, sel_d):
                    with ui.row().classes(
                        "w-full h-[140px] items-center justify-center gap-2 text-slate-400 bg-slate-50/70 rounded-lg border border-dashed border-slate-200"
                    ):
                        ui.spinner(size="sm", color="primary")
                        ui.label(f"正在后台检索 {sel_d} 新老双先手池...").classes("text-xs")
                    return
                pool_a, pool_b = _load_dual_pioneer_pools(con_id, db_path, sel_d)
                click_fn = (lambda sym, nm, slist: open_kline(sym, nm, sel_d, stock_list=slist)) if open_kline else None
                with ui.grid(columns=2).classes("w-full gap-3"):
                    with ui.column().classes("gap-1"):
                        ui.label("🔥 池 A：老主线休眠二波池（曾强主线 + 回踩收敛）").classes("text-xs font-bold text-slate-700")
                        if pool_a.empty:
                            ui.label("当日暂无命中标的（或尚未同步 dragon-engine Feed）。").classes("text-xs text-slate-400")
                        else:
                            render_stock_aggrid(pool_a.reset_index(drop=True), on_stock_click=click_fn, height=320, searchable=False)
                    with ui.column().classes("gap-1"):
                        ui.label("⚡ 池 B：冰点逆势新破局池（1波破局/混沌 + 口袋支点/月反/新强）").classes("text-xs font-bold text-slate-700")
                        if pool_b.empty:
                            ui.label("当日暂无命中标的（或尚未同步 dragon-engine Feed）。").classes("text-xs text-slate-400")
                        else:
                            render_stock_aggrid(pool_b.reset_index(drop=True), on_stock_click=click_fn, height=320, searchable=False)

            pioneer_panel()

        # ── TRIN（阿姆斯指标）折叠区 ──────────────────────────────────────
        trin_df = load_trin_series(con_id, db_path, "ALL", sel_d, n_days=120)
        if not trin_df.empty:
            with ui.expansion("📐 全市场 TRIN（阿姆斯指标 · 近 120 日）", value=False).classes("ms-card w-full"):
                tx = [str(d)[:10] for d in trin_df["日期"]]
                with ui.grid(columns=2).classes("w-full gap-3"):
                    render_echart({
                        "title": {"text": "TRIN / MA10 / Open-10（1 为多空分界）", "textStyle": {"fontSize": 12}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"right": 8, "top": 2, "textStyle": {"fontSize": 11}},
                        "grid": {"left": 42, "right": 16, "top": 36, "bottom": 24},
                        "xAxis": {"type": "category", "data": tx},
                        "yAxis": {"type": "value"},
                        "series": [
                            {"name": "TRIN", "type": "line", "showSymbol": False, "data": _to_f(trin_df["TRIN"]), "lineStyle": {"color": "#94A3B8", "width": 1.2}},
                            {"name": "TRIN MA10", "type": "line", "showSymbol": False, "data": _to_f(trin_df["TRIN MA10"]), "lineStyle": {"color": "#DC2626", "width": 2}},
                        ],
                    }, height=240)
                    render_echart({
                        "title": {"text": "涨跌比（上涨家数 / 下跌家数）", "textStyle": {"fontSize": 12}},
                        "tooltip": {"trigger": "axis"},
                        "grid": {"left": 42, "right": 16, "top": 36, "bottom": 24},
                        "xAxis": {"type": "category", "data": tx},
                        "yAxis": {"type": "value"},
                        "series": [
                            {"name": "涨跌比", "type": "line", "showSymbol": False, "data": _to_f(trin_df["涨跌比"]), "lineStyle": {"color": "#2563EB", "width": 1.8}},
                        ],
                    }, height=240)

        if live_loop and not (gap_warm and pools_warm):
            anchor = ui.element("div").classes("hidden")

            async def _kickoff_deferred(target_d: str = sel_d) -> None:
                from nicegui import run

                try:
                    if anchor.is_deleted or state["date"] != target_d:
                        return
                    if not _load_gap_stress_snapshot.is_cached(con_id, db_path, target_d):
                        await run.io_bound(_load_gap_stress_snapshot, con_id, db_path, target_d)
                        if anchor.is_deleted or state["date"] != target_d:
                            return
                        stress_panel.refresh()
                    if not _load_dual_pioneer_pools.is_cached(con_id, db_path, target_d):
                        await run.io_bound(_load_dual_pioneer_pools, con_id, db_path, target_d)
                        if anchor.is_deleted or state["date"] != target_d:
                            return
                        pioneer_panel.refresh()
                except Exception:
                    pass

            ui.timer(0.02, _kickoff_deferred, once=True)

    def _upd(**kw: Any) -> None:
        state.update(kw)
        radar_body.refresh()

    radar_body()


def _render_concept_breadth_tab(con_id: int, db_path: str, open_kline: Callable | None = None) -> None:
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

    state: dict[str, Any] = {"date": dates[0], "min_members": 5, "theme": None, "modal_theme": None}

    members_dialog = ui.dialog()
    with members_dialog:
        modal_card = ui.card().classes("w-full p-3 gap-2").style(
            "width: min(1120px, 95vw); max-width: 96vw; max-height: 92dvh; overflow-y: auto;"
        )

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

        themes = snap["概念题材"].tolist()
        if state["theme"] not in themes:
            state["theme"] = themes[0]

        theme_select_ref: dict[str, Any] = {"el": None}

        @ui.refreshable
        def series_panel() -> None:
            th = state["theme"]
            ser, used_backfill = _load_concept_series(con_id, db_path, th, sel_d, lookback_days=60)
            if ser.empty:
                ui.label(f"概念「{th}」暂无近 60 日走势数据。").classes("text-slate-400 text-sm")
            else:
                xd = [str(d)[:10] for d in ser["日期"]]
                with ui.grid(columns=3).classes("w-full gap-3"):
                    render_echart({
                        "title": {"text": "MA20% / MA50% 趋势宽度", "textStyle": {"fontSize": 12}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"right": 8, "top": 2, "textStyle": {"fontSize": 10.5}},
                        "grid": {"left": 40, "right": 12, "top": 38, "bottom": 24},
                        "xAxis": {"type": "category", "data": xd},
                        "yAxis": {"type": "value", "min": 0, "max": 100},
                        "series": [
                            {"name": "MA20%", "type": "line", "showSymbol": False, "data": _to_f(ser["MA20占比%"]), "lineStyle": {"color": "#EF4444", "width": 2}},
                            {"name": "MA50%", "type": "line", "showSymbol": False, "data": _to_f(ser["MA50占比%"]), "lineStyle": {"color": "#3B82F6", "width": 2}},
                        ],
                    }, height=280)
                    render_echart({
                        "title": {"text": "成交额占比% 与 MA5", "textStyle": {"fontSize": 12}},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"right": 8, "top": 2, "textStyle": {"fontSize": 10.5}},
                        "grid": {"left": 40, "right": 12, "top": 38, "bottom": 24},
                        "xAxis": {"type": "category", "data": xd},
                        "yAxis": {"type": "value"},
                        "series": [
                            {"name": "占比%", "type": "line", "showSymbol": False, "data": _to_f(ser["成交额占比%"]), "lineStyle": {"color": "#F59E0B", "width": 1.6}},
                            {"name": "MA5%", "type": "line", "showSymbol": False, "data": _to_f(ser["成交额占比MA5%"]), "lineStyle": {"color": "#7C3AED", "width": 2.2}},
                        ],
                    }, height=280)
                    render_echart({
                        "title": {"text": "趋势信号堆积数", "textStyle": {"fontSize": 12}},
                        "tooltip": {"trigger": "axis"},
                        "grid": {"left": 38, "right": 12, "top": 38, "bottom": 24},
                        "xAxis": {"type": "category", "data": xd},
                        "yAxis": {"type": "value"},
                        "series": [
                            {"name": "信号数", "type": "bar", "data": [_safe_int(v) for v in ser["趋势信号数"]], "itemStyle": {"color": "#10B981"}},
                        ],
                    }, height=280)
                if used_backfill:
                    ui.label("注：历史区间未覆盖部分采用最新成分股口径回溯，仅用于趋势观察，不参与 PIT 回测。").classes(
                        "text-xs text-slate-400"
                    )

        def _render_members_modal_content(th: str) -> None:
            modal_card.clear()
            cur_idx = themes.index(th) if th in themes else -1
            mem_df = _load_concept_members(con_id, db_path, th, sel_d)

            with modal_card:
                with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        ui.label(f"🔍 {th}").classes("text-base font-bold text-slate-800")
                        ui.badge(str(sel_d), color="blue-grey-2").classes("text-slate-700 font-medium")
                        if cur_idx >= 0:
                            ui.label(f"{cur_idx + 1} / {len(themes)}").classes("text-xs text-slate-400")
                    with ui.row().classes("items-center gap-1"):
                        if cur_idx >= 0 and len(themes) > 1:
                            prev_th = themes[(cur_idx - 1) % len(themes)]
                            next_th = themes[(cur_idx + 1) % len(themes)]
                            ui.button(
                                icon="chevron_left",
                                on_click=lambda t=prev_th: _open_theme_modal(t, sync_series=True),
                            ).props("flat round dense size=sm").tooltip(f"上一题材：{prev_th}")
                            ui.button(
                                icon="chevron_right",
                                on_click=lambda t=next_th: _open_theme_modal(t, sync_series=True),
                            ).props("flat round dense size=sm").tooltip(f"下一题材：{next_th}")
                        ui.button(icon="close", on_click=members_dialog.close).props("flat round dense size=sm")

                if mem_df.empty:
                    ui.label(f"{sel_d} 暂无「{th}」有效成分股明细。").classes("text-sm text-slate-400 py-6")
                else:
                    n_cnt = len(mem_df)
                    amt_sum = float(pd.to_numeric(mem_df["成交额亿"], errors="coerce").fillna(0.0).sum()) if "成交额亿" in mem_df.columns else 0.0
                    pct_s = pd.to_numeric(mem_df["涨跌幅%"], errors="coerce") if "涨跌幅%" in mem_df.columns else pd.Series(dtype=float)
                    red_pct = float((pct_s > 0).mean() * 100.0) if len(pct_s.dropna()) else 0.0
                    ma20_pct = float((mem_df["站上MA20"] == "✓").mean() * 100.0) if "站上MA20" in mem_df.columns else 0.0
                    ma50_pct = float((mem_df["站上MA50"] == "✓").mean() * 100.0) if "站上MA50" in mem_df.columns else 0.0

                    with ui.row().classes("w-full items-center gap-3 flex-wrap bg-slate-50 rounded-md px-3 py-1.5 text-xs text-slate-600"):
                        ui.label(f"成分股 {n_cnt} 只").classes("font-semibold text-slate-800")
                        ui.label(f"合计成交 {amt_sum:.1f} 亿")
                        ui.label(f"红盘率 {red_pct:.1f}%")
                        ui.label(f"MA20+ {ma20_pct:.1f}%")
                        ui.label(f"MA50+ {ma50_pct:.1f}%")

                    click_fn = (lambda sym, nm, slist: open_kline(sym, nm, sel_d, stock_list=slist)) if open_kline else None
                    safe_th = str(th).replace("/", "_").replace("\\", "_")
                    render_stock_aggrid(
                        mem_df,
                        on_stock_click=click_fn,
                        height=480,
                        searchable=True,
                        csv_filename=f"concept_members_{safe_th}_{sel_d}.csv",
                    )

        def _open_theme_modal(th: str, sync_series: bool = True) -> None:
            t = str(th or "").strip()
            if not t:
                return
            state["modal_theme"] = t
            if sync_series and t in themes and state["theme"] != t:
                state["theme"] = t
                if theme_select_ref["el"] is not None:
                    theme_select_ref["el"].set_value(t)
                series_panel.refresh()
            _render_members_modal_content(t)
            members_dialog.open()

        def _on_table_theme_click(row: dict[str, Any]) -> None:
            th = str(row.get("概念题材") or "").strip()
            if th:
                _open_theme_modal(th, sync_series=True)

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            ui.label(f"概念主线趋势宽度表 — {sel_d}").classes("text-sm font-bold text-slate-700")
            render_stock_aggrid(
                snap,
                on_cell_click=_on_table_theme_click,
                click_cols={"概念题材"},
                click_hint="💡 点击「概念题材」弹窗查看成分股与 K 线",
                height=420,
                searchable=True,
                csv_filename=f"concept_breadth_{sel_d}.csv",
            )

        with ui.card().classes("ms-card w-full p-3 gap-2"):
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                ui.label("单概念近 60 日宽度与资金趋势").classes("text-sm font-bold text-slate-700")
                sel_el = ui.select(
                    options=themes,
                    value=state["theme"],
                    label="选择概念题材",
                    with_input=True,
                    on_change=lambda e: (state.__setitem__("theme", e.value), series_panel.refresh()) if e.value and e.value != state["theme"] else None,
                ).props("dense outlined options-dense").classes("w-60")
                theme_select_ref["el"] = sel_el
                ui.button(
                    "查看成分股明细",
                    icon="list_alt",
                    on_click=lambda: _open_theme_modal(str(state["theme"] or ""), sync_series=False),
                ).props("outline dense size=sm color=primary")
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
            _render_market_radar_tab(con_id, db_path, open_kline=open_kline)
        elif state["view"] == "concept":
            _render_concept_breadth_tab(con_id, db_path, open_kline=open_kline)
        else:
            _render_industry_breadth_tab(con_id, db_path)

    render_view_tabs(
        opts,
        value=state["view"],
        on_change=lambda v: (state.__setitem__("view", v), view_body.refresh()),
    )
    view_body()
