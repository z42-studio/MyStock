"""全市场择时雷达与通达信二级行业市场宽度页面。"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import streamlit as st

from ui.db_state import _L2_FILTER, _load_market_radar_cfg, get_con
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import apply_plotly_theme, render_date_nav, render_page_header

_BREADTH_COL_CFG = {
    "行业":        st.column_config.TextColumn("行业", width="medium"),
    "成员数":      st.column_config.NumberColumn("成员数", format="%d"),
    "新高":        st.column_config.NumberColumn("新高", format="%d"),
    "新低":        st.column_config.NumberColumn("新低", format="%d"),
    "NH-NL":       st.column_config.NumberColumn("NH-NL", format="%d"),
    "HL指数":      st.column_config.NumberColumn("HL指数", format="%.1f"),
    "HL指数MA10":  st.column_config.NumberColumn("HL指数MA10", format="%.1f"),
    "MA20占比":    st.column_config.NumberColumn("MA20占比", format="%.1f%%"),
    "MA20上方家数": st.column_config.NumberColumn("MA20上方家数", format="%d"),
}


@st.cache_data(ttl=300)
def load_breadth_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    try:
        rows = con.execute(
            "SELECT DISTINCT trade_date FROM block_breadth_daily ORDER BY trade_date DESC LIMIT 250"
        ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=300)
def load_breadth_l2(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """每个二级行业当日的宽度指标。"""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT
                b.block_name                    AS 行业,
                b.member_count                  AS 成员数,
                b.new_high_count                AS 新高,
                b.new_low_count                 AS 新低,
                b.nh_nl                         AS "NH-NL",
                ROUND(b.high_low_index, 1)      AS "HL指数",
                ROUND(b.high_low_index_ma10, 1) AS "HL指数MA10",
                ROUND(b.breadth_ma20, 1)        AS "MA20占比",
                b.above_ma20_count              AS "MA20上方家数"
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            WHERE b.trade_date = $1 AND {_L2_FILTER}
            ORDER BY b.breadth_ma20 DESC
        """, [trade_date]).df()
    except Exception as e:
        st.error(f"查询失败: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_breadth_series(_con_id: int, db_path: str, block_name: str) -> pd.DataFrame:
    """单个二级行业的宽度时间序列。"""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT
                b.trade_date                    AS 日期,
                b.nh_nl                          AS "NH-NL",
                ROUND(b.high_low_index, 1)      AS "HL指数",
                ROUND(b.high_low_index_ma10, 1) AS "HL指数MA10",
                ROUND(b.breadth_ma20, 1)        AS "MA20占比"
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            WHERE i.block_name = $1 AND {_L2_FILTER}
            ORDER BY b.trade_date
        """, [block_name]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_trin_series(_con_id: int, db_path: str, market: str, end_date: str, n_days: int = 120) -> pd.DataFrame:
    """全市场 / 分市场 TRIN 时间序列（截至 end_date 的最近 n_days 个交易日）。"""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT
                trade_date                 AS 日期,
                adv_count                  AS 上涨家数,
                dec_count                  AS 下跌家数,
                flat_count                 AS 平盘家数,
                ROUND(ad_ratio, 3)         AS 涨跌比,
                ROUND(trin, 3)             AS TRIN,
                ROUND(trin_amt, 3)         AS "TRIN(成交额)",
                ROUND(trin_ma10, 3)        AS "TRIN MA10",
                ROUND(trin_open10, 3)      AS "Open-10 TRIN"
            FROM market_trin_daily
            WHERE market = $1 AND trade_date <= $2
            ORDER BY trade_date DESC
            LIMIT {int(n_days)}
        """, [market, end_date]).df().sort_values("日期")
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_breadth_heatmap(_con_id: int, db_path: str, metric_col: str, end_date: str | None = None, n_days: int = 30) -> pd.DataFrame:
    """Last n_days up to end_date × 二级行业 pivot table for one breadth metric."""
    _metric_map = {
        "MA20占比":   "ROUND(b.breadth_ma20, 1)",
        "NH-NL":      "b.nh_nl",
        "HL指数":     "ROUND(b.high_low_index, 1)",
        "HL指数MA10": "ROUND(b.high_low_index_ma10, 1)",
        "新高":       "b.new_high_count",
        "新低":       "b.new_low_count",
    }
    expr = _metric_map.get(metric_col, "ROUND(b.breadth_ma20, 1)")
    date_filter = f"WHERE trade_date <= '{end_date}'" if end_date else ""
    con = get_con(db_path)
    try:
        df = con.execute(f"""
            WITH latest AS (
                SELECT DISTINCT trade_date FROM block_breadth_daily
                {date_filter}
                ORDER BY trade_date DESC LIMIT {n_days}
            )
            SELECT
                b.trade_date::VARCHAR   AS 日期,
                i.block_name            AS 行业,
                {expr}                  AS val
            FROM block_breadth_daily b
            JOIN raw_tdx_blocks_info i ON i.block_code = b.block_code
            JOIN latest l              ON l.trade_date  = b.trade_date
            WHERE {_L2_FILTER}
        """).df()
        if df.empty:
            return pd.DataFrame()
        pivot = df.pivot(index="日期", columns="行业", values="val")
        pivot = pivot.sort_index(ascending=True)
        return pivot
    except Exception as e:
        st.error(f"pivot 失败: {e}")
        return pd.DataFrame()


def _render_trin(con_id: int, db_path: str, selected_date: str) -> None:
    """全市场 TRIN（阿姆斯指标）概览 + 走势。"""
    st.divider()
    st.subheader("TRIN（阿姆斯指标）")
    _mkt_map = {"全A": "ALL", "沪市": "SH", "深市": "SZ", "北交所": "BJ"}
    tc1, tc2 = st.columns([2, 3])
    mkt_label = tc1.radio("市场", list(_mkt_map), horizontal=True, key="trin_mkt")
    n_days = tc2.slider("走势天数", 20, 250, 120, step=10, key="trin_days")
    trin = load_trin_series(con_id, db_path, _mkt_map[mkt_label], selected_date, n_days)
    if trin.empty:
        st.info("market_trin_daily 暂无数据，请先运行每日更新或 `--init-history`")
        return

    last = trin.iloc[-1]
    prev = trin.iloc[-2] if len(trin) > 1 else None

    def _fmt(v) -> str:
        return "—" if pd.isna(v) else f"{v:.2f}"

    def _delta(col: str):
        if prev is None or pd.isna(last[col]) or pd.isna(prev[col]):
            return None
        return f"{last[col] - prev[col]:+.2f}"

    m1, m2, m3, m4, m5 = st.columns(5)
    # TRIN 越低越强：delta 颜色反转
    m1.metric("TRIN", _fmt(last["TRIN"]), _delta("TRIN"), delta_color="inverse")
    m2.metric("TRIN MA10", _fmt(last["TRIN MA10"]), _delta("TRIN MA10"), delta_color="inverse")
    m3.metric("Open-10 TRIN", _fmt(last["Open-10 TRIN"]), _delta("Open-10 TRIN"), delta_color="inverse")
    m4.metric("TRIN(成交额)", _fmt(last["TRIN(成交额)"]), _delta("TRIN(成交额)"), delta_color="inverse")
    m5.metric("涨 / 跌 / 平", f"{int(last['上涨家数'])} / {int(last['下跌家数'])} / {int(last['平盘家数'])}")
    st.caption(
        f"数据日期 {str(last['日期'])[:10]}。TRIN = (上涨家数/下跌家数) ÷ (上涨成交量/下跌成交量)。"
        "≈1 多空均衡；<1 资金集中流入上涨股（买方强）；>1 资金集中流向下跌股（卖方强）。"
        "单日 >2 常见于恐慌抛售（超卖），<0.5 常见于普涨亢奋（超买）；趋势判断看 MA10 / Open-10。"
    )

    chart = trin.set_index("日期")
    cc1, cc2 = st.columns(2)
    with cc1:
        st.caption("TRIN / MA10 / Open-10（1 为多空分界）")
        st.line_chart(chart[["TRIN", "TRIN MA10", "Open-10 TRIN"]], height=300)
    with cc2:
        st.caption("涨跌比（上涨家数 / 下跌家数）")
        st.bar_chart(chart[["涨跌比"]], height=300)


@st.cache_data(ttl=1800)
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


@st.cache_data(ttl=300)
def load_radar_benchmark(_con_id: int, db_path: str) -> tuple[str, pd.DataFrame]:
    from core.market_radar import load_benchmark_series
    return load_benchmark_series(get_con(db_path))


@st.cache_data(ttl=1800)
def _load_gap_stress_snapshot(_con_id: int, db_path: str, target_date: str) -> pd.DataFrame:
    from core.market_radar import load_gap_stress_snapshot
    return load_gap_stress_snapshot(get_con(db_path), target_date)


@st.cache_data(ttl=1800)
def _load_dual_pioneer_pools(
    _con_id: int, db_path: str, target_date: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    from core.market_radar import load_dual_pioneer_pools
    return load_dual_pioneer_pools(get_con(db_path), target_date, db_path=db_path)


def _render_market_radar_tab(con_id: int, db_path: str) -> None:
    """Tab 1：全市场宽度全景图与 2026 双极值择时雷达。"""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    from core.market_radar import (
        calc_extreme_episodes,
        calc_first_dip_event_stats,
        calc_historical_rank,
        calc_ma50_bucket_odds,
        classify_radar_regime,
        detect_panic_divergence,
        find_similar_history_days,
        get_historical_extremes,
    )

    df_all = load_market_breadth_all(con_id, db_path)
    if df_all.empty:
        st.warning(
            "market_breadth_daily 暂无全市场择时宽度数据。"
            "请到 ⚙️ 数据管理 点击「📡 仅补算全市场择时宽度」或执行日常刷新 / 初始化历史。"
        )
        return

    radar_cfg = _load_market_radar_cfg()
    hist_start = str(radar_cfg.get("history_start_date") or "2005-01-01")
    min_elig_250 = int(radar_cfg.get("min_eligible_250", 500))
    df_modern = df_all[df_all["trade_date"] >= hist_start].reset_index(drop=True)
    if not df_modern.empty:
        df_all = df_modern

    dates_desc = df_all["trade_date"].iloc[::-1].tolist()
    if st.session_state.get("radar_date") not in dates_desc:
        st.session_state["radar_date"] = dates_desc[0]
    idx = dates_desc.index(st.session_state["radar_date"])

    c1, c2, c3, c4, c5, c6 = st.columns([0.85, 0.85, 1.8, 0.75, 1.35, 1.65])
    if c1.button("◀ 前一日", use_container_width=True, key="radar_prev",
                 disabled=idx >= len(dates_desc) - 1):
        st.session_state["radar_date"] = dates_desc[idx + 1]
        st.rerun()
    if c2.button("后一日 ▶", use_container_width=True, key="radar_next",
                 disabled=idx <= 0):
        st.session_state["radar_date"] = dates_desc[idx - 1]
        st.rerun()
    if c4.button("最新", use_container_width=True, key="radar_latest", disabled=idx == 0):
        st.session_state["radar_date"] = dates_desc[0]
        st.rerun()
    selected_date = c3.selectbox("日期", dates_desc, key="radar_date", label_visibility="collapsed")
    span_label = c5.selectbox(
        "全景窗口", ["近1年 (250日)", "近2年 (500日)", "近3年 (750日)", "全部历史"],
        index=1, key="radar_span", label_visibility="collapsed",
    )
    stat_scope_label = c6.selectbox(
        "统计基准期",
        ["2015-07 至今（现代口径）", "2005 至今（含2008极值）"],
        index=0,
        key="radar_stat_scope",
        label_visibility="collapsed",
    )

    # 统计基准期切片（若所选日期早于 2015-07 或库内无 2015-07 之后样本，自动回退全库）
    if stat_scope_label.startswith("2015-07") and selected_date >= "2015-07-01":
        _sub = df_all[df_all["trade_date"] >= "2015-07-01"].reset_index(drop=True)
        df_stat = _sub if not _sub.empty else df_all
        stat_scope_short = "2015-07 至今"
    else:
        df_stat = df_all
        stat_scope_short = f"{str(df_stat['trade_date'].iloc[0])[:7]} 至今"

    df_upto = df_all[df_all["trade_date"] <= selected_date].reset_index(drop=True)
    cur = df_upto.iloc[-1]
    prev = df_upto.iloc[-2] if len(df_upto) > 1 else None
    bench_label, bench_df = load_radar_benchmark(con_id, db_path)

    def _fmt_pct(v) -> str:
        return "—" if v is None or pd.isna(v) else f"{float(v):.1f}%"

    def _delta_pct(col: str) -> str | None:
        if prev is None or pd.isna(cur[col]) or pd.isna(prev[col]):
            return None
        return f"{float(cur[col]) - float(prev[col]):+.1f}%"

    # ── 顶部状态横幅 + 恐慌底背离提示 + 核心指标卡 ──────────────────────
    badge, level, desc = classify_radar_regime(cur, radar_cfg)
    if level == "extreme_low":
        st.error(f"**{badge}** — {desc}")
    elif level == "reversal":
        st.success(f"**{badge}** — {desc}")
    elif level in ("overheat", "extreme_hot"):
        st.warning(f"**{badge}** — {desc}")
    else:
        st.info(f"**{badge}** — {desc}")

    div_info = detect_panic_divergence(df_all, bench_df, selected_date)
    if div_info is not None:
        low_txt = "再创新低" if div_info["is_price_new_low"] else "二次探底"
        p_date = div_info["prior_price_low_date"]
        p_close = div_info["prior_price_low_close"]
        t_date = div_info["prior_date"]
        trough_ref = f"前恐慌谷底 {t_date}" if t_date != p_date else f"前低 {t_date}"
        st.success(
            f"**🟢 恐慌底背离（双底右侧特征）** — 基准指数（{bench_label}）{low_txt}"
            f"（{div_info['cur_close']} vs 前低 {p_date} 的 {p_close}），"
            f"但 250 日 NH-NL% 较{trough_ref}浅了 **+{div_info['shallow_diff']:.1f}pct**"
            f"（{div_info['cur_nhnl']:.1f}% vs {div_info['prior_nhnl']:.1f}%），"
            "符合「价格创新低、恐慌不创新低」的双底结构。"
        )

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("站上 MA50 占比", _fmt_pct(cur["pct_above_ma50"]), _delta_pct("pct_above_ma50"))
    nh_delta = None if pd.isna(cur["nh_nl_250_delta1d"]) else f"{float(cur['nh_nl_250_delta1d']):+.1f}pct"
    k2.metric("250日净新高 NH-NL%", _fmt_pct(cur["nh_nl_250_pct"]), nh_delta)
    k3.metric("强势股占比 (≥90%年高)", _fmt_pct(cur["strong_250_pct"]), _delta_pct("strong_250_pct"))
    k4.metric("二阶段趋势占比", _fmt_pct(cur["stage2_pct"]), _delta_pct("stage2_pct"))
    k5.metric(
        "有效样本 (全A / 满250日)",
        f"{int(cur['eligible_total'] or 0)} / {int(cur['eligible_250_total'] or 0)}",
    )

    rank_info = calc_historical_rank(df_stat, selected_date, min_eligible_250=min_elig_250)
    rank_parts: list[str] = []
    if rank_info["ma50_lower_days"] is not None:
        m_pct = rank_info["ma50_pct_rank"]
        if m_pct <= 25.0:
            m_desc = f"仅 **{rank_info['ma50_lower_days']}** 天更低"
        elif m_pct >= 75.0:
            m_desc = f"仅 **{rank_info['ma50_higher_days']}** 天更高"
        else:
            m_desc = f"有 **{rank_info['ma50_lower_days']}** 天更低"
        rank_parts.append(
            f"MA50 占比在 {stat_scope_short} 共 {rank_info['total_days']} 日中{m_desc}（{m_pct:.1f}% 分位）"
        )
    if rank_info["nhnl_lower_days"] is not None:
        n_pct = rank_info["nhnl_pct_rank"]
        if n_pct <= 25.0:
            n_desc = f"仅 **{rank_info['nhnl_lower_days']}** 天更惨"
        elif n_pct >= 75.0:
            n_desc = f"仅 **{rank_info['nhnl_higher_days']}** 天更强"
        else:
            n_desc = f"有 **{rank_info['nhnl_lower_days']}** 天更低"
        rank_parts.append(f"250日 NH-NL% {n_desc}（{n_pct:.1f}% 分位）")
    if rank_parts:
        st.caption("📍 历史排位：" + " ｜ ".join(rank_parts))

    st.caption(
        f"统计日期 {selected_date} · 沪深非 ST/非北交所分指标独立动态分母（MA50 满50日 / 强势股 满61日 / 二阶段与250日NH-NL 满251日，"
        f"比通达信统一 MA50>0 分母更精确，二阶段占比约高 1%~2%）；"
        f"当日 250 日新高 {int(cur['nh250_count'] or 0)} 只 / 新低 {int(cur['nl250_count'] or 0)} 只"
        f"（净差 {int(cur['nh_nl_250_diff'] or 0):+d}）。"
    )

    # ── 全景四联图（共享时间横轴）───────────────────────────────────────
    span_map = {"近1年 (250日)": 250, "近2年 (500日)": 500, "近3年 (750日)": 750, "全部历史": None}
    n_show = span_map[span_label]
    plot_df = df_upto.tail(n_show).reset_index(drop=True) if n_show else df_upto
    if not bench_df.empty:
        plot_df = plot_df.merge(bench_df[["trade_date", "close"]], on="trade_date", how="left")
    else:
        plot_df["close"] = np.nan

    x_dates = plot_df["trade_date"]
    fig = make_subplots(
        rows=4, cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.24, 0.22, 0.26, 0.28],
        subplot_titles=(
            f"① 基准走势：{bench_label}",
            "② 强势股占比 & 二阶段占比（%）",
            "③ 250日归一化净新高 NH-NL%（极值线 -50%）",
            "④ 四均线宽度：MA20 / MA50 / MA120 / MA250（%）",
        ),
    )

    if plot_df["close"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=x_dates, y=plot_df["close"], name=bench_label,
                mode="lines", line=dict(color="#1E293B", width=1.8),
            ),
            row=1, col=1,
        )

    fig.add_trace(
        go.Scatter(
            x=x_dates, y=plot_df["strong_250_pct"], name="强势股占比%",
            mode="lines", line=dict(color="#EF4444", width=1.8),
        ),
        row=2, col=1,
    )
    fig.add_trace(
        go.Scatter(
            x=x_dates, y=plot_df["stage2_pct"], name="二阶段占比%",
            mode="lines", line=dict(color="#8B5CF6", width=1.5),
        ),
        row=2, col=1,
    )
    fig.add_hline(
        y=6.0, line_dash="dot", line_color="#16A34A", opacity=0.7, row=2, col=1,
        annotation_text="6% 冰点", annotation_position="top right",
        annotation_font=dict(size=10, color="#16A34A"),
    )
    fig.add_hline(
        y=20.0, line_dash="dot", line_color="#DC2626", opacity=0.7, row=2, col=1,
        annotation_text="20% 活跃", annotation_position="top right",
        annotation_font=dict(size=10, color="#DC2626"),
    )

    nh_vals = plot_df["nh_nl_250_pct"].fillna(0.0)
    bar_colors = ["#EF4444" if v >= 0 else "#10B981" for v in nh_vals]
    nh_custom = np.column_stack([
        plot_df["nh250_count"].fillna(0).astype(int),
        plot_df["nl250_count"].fillna(0).astype(int),
        plot_df["nh_nl_250_diff"].fillna(0).astype(int),
    ])
    fig.add_trace(
        go.Bar(
            x=x_dates, y=plot_df["nh_nl_250_pct"], name="250日NH-NL%",
            marker_color=bar_colors, opacity=0.85,
            customdata=nh_custom,
            hovertemplate="250日NH-NL%: %{y:.1f}% (新高 %{customdata[0]} / 新低 %{customdata[1]} / 净差 %{customdata[2]:+d})<extra></extra>",
        ),
        row=3, col=1,
    )
    db_pts = plot_df[(plot_df["is_double_break_same"] == 1) | (plot_df["is_double_break_3d"] == 1)]
    if not db_pts.empty:
        fig.add_trace(
            go.Scatter(
                x=db_pts["trade_date"], y=db_pts["nh_nl_250_pct"],
                name="双破极值共振",
                mode="markers",
                marker=dict(color="#F59E0B", size=8, symbol="diamond", line=dict(color="#78350F", width=1)),
            ),
            row=3, col=1,
        )
    nh_low = float(radar_cfg["nh_nl_extreme_low"])
    fig.add_hline(
        y=nh_low,
        line_dash="dash", line_color="#DC2626", opacity=0.75, row=3, col=1,
        annotation_text=f"{nh_low:g}% 极值", annotation_position="bottom right",
        annotation_font=dict(size=10, color="#DC2626"),
    )

    for col_name, lbl, clr, w in (
        ("pct_above_ma20", "MA20占比%", "#94A3B8", 1.2),
        ("pct_above_ma50", "MA50占比%", "#2563EB", 2.1),
        ("pct_above_ma120", "MA120占比%", "#F59E0B", 1.5),
        ("pct_above_ma250", "MA250占比%", "#10B981", 1.5),
    ):
        fig.add_trace(
            go.Scatter(
                x=x_dates, y=plot_df[col_name], name=lbl,
                mode="lines", line=dict(color=clr, width=w),
            ),
            row=4, col=1,
        )
    ma50_val = float(radar_cfg["ma50_value_zone"])
    ma50_hot = float(radar_cfg["ma50_overheat"])
    fig.add_hline(
        y=ma50_val, line_dash="dot", line_color="#16A34A", opacity=0.7, row=4, col=1,
        annotation_text=f"{ma50_val:g}% 极低", annotation_position="bottom right",
        annotation_font=dict(size=10, color="#16A34A"),
    )
    fig.add_hline(
        y=25.0, line_dash="dot", line_color="#64748B", opacity=0.5, row=4, col=1,
        annotation_text="25% 低位", annotation_position="top right",
        annotation_font=dict(size=10, color="#64748B"),
    )
    fig.add_hline(
        y=ma50_hot, line_dash="dot", line_color="#DC2626", opacity=0.7, row=4, col=1,
        annotation_text=f"{ma50_hot:g}% 过热", annotation_position="top right",
        annotation_font=dict(size=10, color="#DC2626"),
    )

    fig.update_layout(
        height=800,
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.05, xanchor="left", x=0),
        margin=dict(l=48, r=20, t=82, b=30),
    )
    apply_plotly_theme(fig)
    fig.update_xaxes(type="category", nticks=10)
    st.plotly_chart(fig, use_container_width=True)

    st.divider()

    # ── 底部左右卡片：历史赔率 & 相似日 | 次日低开缓冲压力推演 ──────────
    left_col, right_col = st.columns([1.35, 1.0])

    with left_col:
        st.markdown(f"##### 📊 MA50 占比五档历史赔率表（{stat_scope_short}）")
        odds_df = calc_ma50_bucket_odds(
            df_stat, bench_df,
            min_eligible_250=min_elig_250,
            current_ma50=cur.get("pct_above_ma50"),
        )
        if odds_df.empty:
            st.info("历史样本或基准数据不足，暂无法统计五档赔率。")
        else:
            st.dataframe(odds_df, use_container_width=True, hide_index=True)

        dip_th = float(radar_cfg.get("ma50_value_zone", 10.0))
        dip_stats = calc_first_dip_event_stats(
            df_stat, bench_df, threshold=dip_th, min_eligible_250=min_elig_250
        )
        if dip_stats["event_count"] > 0 and dip_stats["win_rate_60d"] is not None:
            matured_txt = (
                f"（其中 {dip_stats['valid_60d']} 次满 60 日）"
                if dip_stats["valid_60d"] < dip_stats["event_count"]
                else ""
            )
            loss_yr_txt = (
                f"；60日亏损年份：{', '.join(dip_stats['loss_years_60d'])}"
                if dip_stats["loss_years_60d"]
                else "；60日无亏损年份"
            )
            st.caption(
                f"📌 独立事件统计（去重）：共 **{dip_stats['event_count']}** 次「首次跌破 {dip_th:g}%」{matured_txt}"
                f"→ 后 60 日胜率 **{dip_stats['win_rate_60d']:.1f}%**、均值 **{dip_stats['avg_ret_60d']:+.2f}%**"
                f"{loss_yr_txt}。（极低区 = 高赔率区域，不等于精确见底）"
            )
        elif dip_stats["event_count"] > 0 and dip_stats["win_rate_20d"] is not None:
            st.caption(
                f"📌 独立事件统计（去重）：共 **{dip_stats['event_count']}** 次「首次跌破 {dip_th:g}%」"
                f"（满 20 日 {dip_stats['valid_20d']} 次）→ 后 20 日胜率 **{dip_stats['win_rate_20d']:.1f}%**、"
                f"均值 **{dip_stats['avg_ret_20d']:+.2f}%**。（极低区 = 高赔率区域，不等于精确见底）"
            )

        st.markdown(f"##### 🔎 Top-5 历史最相似日及前瞻表现（{stat_scope_short}）")
        sim_df = find_similar_history_days(
            df_stat, bench_df, selected_date,
            top_n=5, exclude_recent=15, min_eligible_250=min_elig_250,
        )
        if sim_df.empty:
            st.info("历史样本不足（需距今超过 15 个交易日且具备有效 250 日宽度）。")
        else:
            st.dataframe(sim_df, use_container_width=True, hide_index=True)
            st.caption(f"前瞻收益率基准：{bench_label}（已自动排除距 {selected_date} 近 15 个交易日内的重叠样本）。")

    with right_col:
        st.markdown("##### 🛡️ 盘后次日低开缓冲分布压力推演")
        custom_gap = st.slider(
            "自定义情景涨跌幅 (%)",
            min_value=-10.0, max_value=5.0, value=-5.0, step=0.5,
            key="radar_custom_gap",
        )
        base_gaps = [float(g) for g in radar_cfg.get("gap_scenarios_pct", [-1.5, -2.5, -3.5])]
        all_gaps = tuple(sorted(set(base_gaps + [float(custom_gap)]), reverse=True))
        from core.market_radar import eval_gap_stress_from_snapshot
        snap_df = _load_gap_stress_snapshot(con_id, db_path, selected_date)
        stress_df = eval_gap_stress_from_snapshot(snap_df, gap_pcts=all_gaps, cfg=radar_cfg)
        if stress_df.empty:
            st.info(f"{selected_date} 暂无可用于次日缓冲推演的个股快照。")
        else:
            show_stress = stress_df[
                ["假设涨跌幅", "预估MA50占比%", "预估250日NH-NL%", "nh250_count", "nl250_count", "极值触发预判"]
            ].rename(columns={"nh250_count": "预估新高数", "nl250_count": "预估新低数"})
            st.dataframe(show_stress, use_container_width=True, hide_index=True)
            st.caption(
                f"基于 {selected_date} 收盘精确恒等式 `c_next > sum49_close / 49.0` 推算次日全市场同步涨跌后的宽度落点"
                f"（双破阈值：MA50<{radar_cfg['ma50_extreme_low']:g}% 且 NH-NL%<{radar_cfg['nh_nl_extreme_low']:g}%）。"
            )

    # ── 底部扩展区：历史极值段聚合复盘 & 历史最惨 Top-10 排行榜 ──────────
    st.divider()
    st.markdown(f"##### 📜 历史极值段聚合复盘与极端 Top-10 排行（{stat_scope_short}）")
    ep_tab1, ep_tab2, ep_tab3 = st.tabs([
        "🔴 双破极值段（3日滚动共振）",
        f"🟡 单指标 MA50 < {radar_cfg['ma50_extreme_low']:g}% 极值段",
        "🏆 历史最惨 Top-10 交易日",
    ])
    with ep_tab1:
        ep_db = calc_extreme_episodes(
            df_stat, bench_df, mode="double_3d", cfg=radar_cfg, min_eligible_250=min_elig_250
        )
        if ep_db.empty:
            st.info(f"{stat_scope_short} 内暂无双破极值共振段。")
        else:
            st.dataframe(ep_db, use_container_width=True, hide_index=True)
            st.caption("将间隔 ≤ 5 个交易日的双破共振日自动归并为独立历史段；后 10/20/60 日收益按每段起始日测算（重叠首日通常非精确底，底常落在第 3~7 天）。")
    with ep_tab2:
        ep_ma = calc_extreme_episodes(
            df_stat, bench_df, mode="ma50_low", cfg=radar_cfg, min_eligible_250=min_elig_250
        )
        if ep_ma.empty:
            st.info(f"{stat_scope_short} 内暂无 MA50 < {radar_cfg['ma50_extreme_low']:g}% 极值段。")
        else:
            st.dataframe(ep_ma, use_container_width=True, hide_index=True)
            st.caption("单看 MA50 占比极低时，需对照「NH-NL最低%」：若 NH-NL 未同步跌破极值线，往往只是下跌中继而非恐慌出清。")
    with ep_tab3:
        ex1, ex2 = st.columns(2)
        with ex1:
            st.markdown("**250日 NH-NL% 最惨 Top-10**")
            ext_nh = get_historical_extremes(
                df_stat, bench_df, col="nh_nl_250_pct", top_n=10, min_eligible_250=min_elig_250
            )
            if ext_nh.empty:
                st.info("暂无数据")
            else:
                st.dataframe(ext_nh, use_container_width=True, hide_index=True)
        with ex2:
            st.markdown("**MA50 占比最低 Top-10**")
            ext_ma = get_historical_extremes(
                df_stat, bench_df, col="pct_above_ma50", top_n=10, min_eligible_250=min_elig_250
            )
            if ext_ma.empty:
                st.info("暂无数据")
            else:
                st.dataframe(ext_ma, use_container_width=True, hide_index=True)

    # ── 底部扩展区 2：新老双先手池（依赖 dragon-engine Feed，离线自动降级） ──
    st.divider()
    st.markdown(f"##### 🧭 冰点/蓄势新老双先手池（{selected_date} · 叙事主线 × 技术形态正交）")
    pool_a, pool_b = _load_dual_pioneer_pools(con_id, db_path, selected_date)
    pool_clicked = None
    pool_list: list[tuple[str, str]] = []
    p_col1, p_col2 = st.columns(2)
    with p_col1:
        st.markdown("**🔥 池 A：老主线休眠二波池（曾强主线 + 回踩收敛）**")
        if pool_a.empty:
            st.caption("当日暂无命中标的（或尚未同步 dragon-engine Feed）。")
        else:
            pa_tbl = pool_a.reset_index(drop=True)
            c_pa = render_stock_table(pa_tbl, key="radar_pool_a_tbl", height=360, searchable=False)
            if c_pa and not pool_clicked:
                pool_clicked, pool_list = c_pa, _extract_stock_list(pa_tbl)
    with p_col2:
        st.markdown("**⚡ 池 B：冰点逆势新破局池（1波破局/混沌 + 口袋支点/月反/新强）**")
        if pool_b.empty:
            st.caption("当日暂无命中标的（或尚未同步 dragon-engine Feed）。")
        else:
            pb_tbl = pool_b.reset_index(drop=True)
            c_pb = render_stock_table(pb_tbl, key="radar_pool_b_tbl", height=360, searchable=False)
            if c_pb and not pool_clicked:
                pool_clicked, pool_list = c_pb, _extract_stock_list(pb_tbl)
    if pool_clicked:
        _kline_dialog(
            con_id, db_path, pool_clicked[0], pool_clicked[1], selected_date, stock_list=pool_list
        )


def _coolwarm_hex(val: float, *, reverse: bool = False) -> str:
    """纯 Python 近似 Moreland coolwarm 色阶（替代 ~110MB matplotlib 依赖）。"""
    if val is None or np.isnan(val):
        return "#f7f7f7"
    t = max(0.0, min(1.0, float(val)))
    if reverse:
        t = 1.0 - t
    # 蓝 (#3b4cc0) -> 浅灰 (#f7f7f7) -> 红 (#b40426)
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


def _render_industry_breadth_tab(con_id: int, db_path: str) -> None:
    import datetime
    import streamlit.components.v1 as components

    dates = load_breadth_dates(con_id, db_path)
    if not dates:
        st.warning("block_breadth_daily 暂无数据，请先运行 `--init-history`")
        return

    date_objs = sorted({datetime.date.fromisoformat(d) for d in dates})
    min_d, max_d = date_objs[0], date_objs[-1]
    date_set = {d.isoformat() for d in date_objs}

    # ── 顶部控件行 ─────────────────────────────────────────────────────
    tc1, tc2 = st.columns([2, 3])
    picked = tc1.date_input(
        "日期", value=max_d, min_value=min_d, max_value=max_d, key="bw_date",
    )
    # 若选中日期不在数据中，向前找最近有效日期
    selected_date = picked.isoformat()
    if selected_date not in date_set:
        valid = [d for d in sorted(date_set) if d <= selected_date]
        selected_date = valid[-1] if valid else sorted(date_set)[-1]

    hm_metric = tc2.selectbox(
        "热力表指标", ["MA20占比", "NH-NL", "HL指数MA10", "HL指数", "新高", "新低"],
        index=0, key="bw_hm_metric",
    )

    # ── 全市场统计概览 ─────────────────────────────────────────────────
    df = load_breadth_l2(con_id, db_path, selected_date)
    if df.empty:
        st.info(f"{selected_date} 暂无市场宽度数据")
        return

    total_members = int(df["成员数"].sum())
    total_nh      = int(df["新高"].sum())
    total_nl      = int(df["新低"].sum())
    total_above   = int(df["MA20上方家数"].sum())
    mkt_ma20 = total_above / total_members * 100 if total_members else 0
    mkt_hl   = total_nh / (total_nh + total_nl) * 100 if (total_nh + total_nl) else 0

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("二级行业数", len(df))
    m2.metric("全市场新高", total_nh)
    m3.metric("全市场新低", total_nl)
    m4.metric("全市场 NH-NL", total_nh - total_nl)
    m5.metric("全市场 MA20 宽度", f"{mkt_ma20:.1f}%")
    st.caption(f"全市场 High-Low Index ≈ {mkt_hl:.1f}")

    _render_trin(con_id, db_path, selected_date)

    st.divider()

    # ── 热力表（统计下方）─────────────────────────────────────────────
    pivot = load_breadth_heatmap(con_id, db_path, hm_metric, end_date=selected_date)
    if not pivot.empty:
        t = pivot.T
        t.columns = [d[5:] for d in t.columns]
        rev_cmap = (hm_metric == "新低")
        vals = t.values.astype(float)
        colors = []
        for ci in range(vals.shape[1]):
            col = vals[:, ci]
            vmin, vmax = np.nanmin(col), np.nanmax(col)
            denom = vmax - vmin if vmax > vmin else 1.0
            normed = (col - vmin) / denom
            colors.append([_coolwarm_hex(float(v), reverse=rev_cmap) for v in normed])
        colors_t = [[colors[ci][ri] for ci in range(len(colors))] for ri in range(len(t))]

        rows_json   = json.dumps(t.index.tolist())
        cols_json   = json.dumps(t.columns.tolist())
        vals_json   = json.dumps([[int(v) if not np.isnan(v) else None for v in row] for row in vals])
        colors_json = json.dumps(colors_t)
        n_rows = len(t)
        hdr_h, row_h = 70, 18
        total_h = hdr_h + n_rows * row_h + 20

        html = f"""
<style>
  #hm-wrap {{font-family:monospace;font-size:10px;width:100%;overflow:hidden}}
  #hm-table {{border-collapse:collapse;width:100%}}
  #hm-table td {{padding:0 3px;line-height:{row_h}px;height:{row_h}px;text-align:center;white-space:nowrap;cursor:default}}
  #hm-table th.idx {{padding:0 4px;text-align:left;vertical-align:bottom;white-space:nowrap;height:{hdr_h}px}}
  #hm-table th.col-hdr {{height:{hdr_h}px;padding:0;vertical-align:bottom;text-align:left;cursor:pointer;white-space:nowrap}}
  #hm-table th.col-hdr div {{transform:rotate(-45deg);transform-origin:left bottom;width:1.5em;margin-left:8px;padding-bottom:2px}}
  #hm-table th.col-hdr.asc::after  {{content:" ▲";font-size:8px}}
  #hm-table th.col-hdr.desc::after {{content:" ▼";font-size:8px}}
  #hm-table tr:hover td {{outline:1px solid #888}}
</style>
<div id="hm-wrap"><table id="hm-table"><thead><tr id="hdr-row"></tr></thead><tbody id="body"></tbody></table></div>
<script>
(function(){{
  const rows   = {rows_json};
  const cols   = {cols_json};
  const vals   = {vals_json};
  const colors = {colors_json};
  let sortCol = cols.length - 1;
  let sortAsc = true;
  function contrast(hex) {{
    const r=parseInt(hex.slice(1,3),16), g=parseInt(hex.slice(3,5),16), b=parseInt(hex.slice(5,7),16);
    return (0.299*r + 0.587*g + 0.114*b) / 255 > 0.55 ? '#000' : '#fff';
  }}
  function render() {{
    const hdr = document.getElementById('hdr-row');
    hdr.innerHTML = '';
    const th0 = document.createElement('th');
    th0.className = 'idx';
    hdr.appendChild(th0);
    cols.forEach((c, ci) => {{
      const th = document.createElement('th');
      th.className = 'col-hdr' + (ci===sortCol ? (sortAsc?' asc':' desc') : '');
      th.innerHTML = '<div>' + c + '</div>';
      th.onclick = () => {{
        if (sortCol === ci) {{ sortAsc = !sortAsc; }}
        else {{ sortCol = ci; sortAsc = true; }}
        render();
      }};
      hdr.appendChild(th);
    }});
    const order = rows.map((_, i) => i).sort((a, b) => {{
      const av = vals[a][sortCol], bv = vals[b][sortCol];
      if (av===null && bv===null) return 0;
      if (av===null) return 1;
      if (bv===null) return -1;
      return sortAsc ? av - bv : bv - av;
    }});
    const tbody = document.getElementById('body');
    tbody.innerHTML = '';
    order.forEach(ri => {{
      const tr = document.createElement('tr');
      const td0 = document.createElement('td');
      td0.style.textAlign = 'left';
      td0.textContent = rows[ri];
      tr.appendChild(td0);
      vals[ri].forEach((v, ci) => {{
        const td = document.createElement('td');
        td.style.background = colors[ri][ci];
        td.style.color = contrast(colors[ri][ci]);
        td.textContent = v === null ? '' : v;
        tr.appendChild(td);
      }});
      tbody.appendChild(tr);
    }});
  }}
  render();
}})();
</script>
"""
        components.html(html, height=total_h, scrolling=False)

    st.divider()

    # ── 行业明细表 ─────────────────────────────────────────────────────
    metric_choice = st.selectbox(
        "明细排序", ["MA20占比", "NH-NL", "HL指数MA10", "新高", "新低"],
        index=0, key="bw_metric",
    )
    st.dataframe(
        df.sort_values(metric_choice, ascending=False).reset_index(drop=True),
        use_container_width=True,
        height=480,
        column_config=_BREADTH_COL_CFG,
        hide_index=True,
    )
    csv = df.to_csv(index=False, encoding="utf-8-sig")
    st.download_button("下载 CSV", data=csv,
                       file_name=f"breadth_l2_{selected_date}.csv", mime="text/csv")

    st.divider()

    # ── 单行业时间序列 ─────────────────────────────────────────────────
    st.subheader("行业宽度走势")
    industries = df.sort_values("MA20占比", ascending=False)["行业"].tolist()
    sel = st.selectbox("选择二级行业", industries, index=0, key="bw_series")
    series = load_breadth_series(con_id, db_path, sel)
    if series.empty:
        st.info("无走势数据")
        return

    series = series.set_index("日期")
    cc1, cc2 = st.columns(2)
    with cc1:
        st.caption("HL指数 / HL指数MA10 / MA20占比")
        st.line_chart(series[["HL指数", "HL指数MA10", "MA20占比"]], height=300)
    with cc2:
        st.caption("NH-NL（新高 - 新低）")
        st.bar_chart(series[["NH-NL"]], height=300)


@st.cache_data(ttl=600)
def _load_concept_dates(_con_id: int, db_path: str) -> list[str]:
    from core.concept_breadth import load_concept_breadth_dates
    return load_concept_breadth_dates(get_con(db_path), db_path=db_path, limit=120)


@st.cache_data(ttl=600)
def _load_concept_snapshot(_con_id: int, db_path: str, trade_date: str, min_members: int) -> pd.DataFrame:
    from core.concept_breadth import load_concept_breadth_snapshot
    return load_concept_breadth_snapshot(
        get_con(db_path), trade_date, db_path=db_path, min_members=int(min_members)
    )


@st.cache_data(ttl=600)
def _load_concept_series(_con_id: int, db_path: str, theme: str, end_date: str, lookback_days: int = 60) -> tuple[pd.DataFrame, bool]:
    from core.concept_breadth import load_concept_breadth_series
    return load_concept_breadth_series(
        get_con(db_path), theme, end_date, lookback_days=int(lookback_days), db_path=db_path
    )


def _render_concept_breadth_tab(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go
    from core.concept_breadth import has_dragon_feed_data

    if not has_dragon_feed_data(get_con(db_path), db_path=db_path):
        st.info(
            "本地尚未同步 `dragon_feed` 概念主线数据。"
            "请前往左侧 **⚙️ 数据管理 → 同步 Dragon Feed** 拉取最新 Feed 后即可查看概念趋势宽度与资金走势。"
        )
        return

    dates = _load_concept_dates(con_id, db_path)
    if not dates:
        st.info("本地行情日期与 `dragon_feed` 尚无交集日期，请先在「⚙️ 数据管理」同步行情与 Dragon Feed。")
        return

    c_nav, c_min = st.columns([3.2, 1.2])
    with c_nav:
        selected_date = render_date_nav(dates, "cb_date", key_prefix="cb")
    with c_min:
        min_members = st.number_input(
            "最小成分股数",
            min_value=1,
            max_value=50,
            value=5,
            step=1,
            key="cb_min_members",
        )

    snap = _load_concept_snapshot(con_id, db_path, selected_date, int(min_members))
    if snap.empty:
        st.info(f"{selected_date} 暂无满足「成分股数 ≥ {int(min_members)}」的概念题材数据（可尝试调低最小成分股数）。")
        return

    st.subheader(f"概念主线趋势宽度表 — {selected_date}")
    st.dataframe(
        snap,
        use_container_width=True,
        height=440,
        hide_index=True,
        column_config={
            "概念题材": st.column_config.TextColumn("概念题材", width="medium"),
            "当前阶段": st.column_config.TextColumn("当前阶段", width="small"),
            "动作桶": st.column_config.TextColumn("动作桶", width="small"),
            "成分股数": st.column_config.NumberColumn("成分股数", format="%d"),
            "MA20占比%": st.column_config.ProgressColumn("MA20占比%", min_value=0, max_value=100, format="%.1f%%"),
            "MA50占比%": st.column_config.ProgressColumn("MA50占比%", min_value=0, max_value=100, format="%.1f%%"),
            "NH-NL%": st.column_config.NumberColumn("NH-NL%", format="%+.1f%%"),
            "成交额占比%": st.column_config.NumberColumn("成交额占比%", format="%.2f%%"),
            "趋势信号数": st.column_config.NumberColumn("趋势信号数", format="%d"),
        },
    )
    csv = snap.to_csv(index=False, encoding="utf-8-sig")
    st.download_button(
        "下载 CSV",
        data=csv,
        file_name=f"concept_breadth_{selected_date}.csv",
        mime="text/csv",
        key="cb_dl_csv",
    )

    st.divider()
    st.subheader("单概念近 60 日宽度与资金趋势")
    themes = snap["概念题材"].tolist()
    sel_theme = st.selectbox("选择概念题材", themes, index=0, key="cb_sel_theme")
    series_df, used_static_backfill = _load_concept_series(con_id, db_path, sel_theme, selected_date, lookback_days=60)
    if series_df.empty:
        st.info(f"概念「{sel_theme}」暂无近 60 日走势数据。")
        return

    x_dates = series_df["日期"].astype(str)
    g1, g2, g3 = st.columns(3)
    with g1:
        fig1 = go.Figure()
        fig1.add_trace(go.Scatter(x=x_dates, y=series_df["MA20占比%"], name="MA20占比%", mode="lines", line=dict(color="#EF4444", width=2)))
        fig1.add_trace(go.Scatter(x=x_dates, y=series_df["MA50占比%"], name="MA50占比%", mode="lines", line=dict(color="#3B82F6", width=2)))
        fig1.update_layout(title="MA20% / MA50% 趋势宽度", height=320, margin=dict(l=10, r=10, t=36, b=10), legend=dict(orientation="h", y=1.08), hovermode="x unified")
        apply_plotly_theme(fig1)
        st.plotly_chart(fig1, use_container_width=True)
    with g2:
        fig2 = go.Figure()
        fig2.add_trace(go.Scatter(x=x_dates, y=series_df["成交额占比%"], name="成交额占比%", mode="lines", line=dict(color="#F59E0B", width=1.6)))
        fig2.add_trace(go.Scatter(x=x_dates, y=series_df["成交额占比MA5%"], name="成交额占比MA5%", mode="lines", line=dict(color="#7C3AED", width=2.2)))
        fig2.update_layout(title="成交额占比% 与 MA5", height=320, margin=dict(l=10, r=10, t=36, b=10), legend=dict(orientation="h", y=1.08), hovermode="x unified")
        apply_plotly_theme(fig2)
        st.plotly_chart(fig2, use_container_width=True)
    with g3:
        fig3 = go.Figure()
        fig3.add_trace(go.Bar(x=x_dates, y=series_df["趋势信号数"], name="趋势信号数", marker_color="#10B981"))
        fig3.update_layout(title="趋势信号堆积数", height=320, margin=dict(l=10, r=10, t=36, b=10), hovermode="x unified")
        apply_plotly_theme(fig3)
        st.plotly_chart(fig3, use_container_width=True)

    if used_static_backfill:
        st.caption("注：历史区间未覆盖部分采用最新成分股口径回溯，仅用于趋势观察，不参与 PIT 回测。")


def render_breadth(con_id: int, db_path: str) -> None:
    from core.concept_breadth import show_legacy_l2_breadth_enabled

    views = [
        "📡 择时雷达与大盘全景图",
        "🔥 概念主线宽度与资金趋势",
    ]
    if show_legacy_l2_breadth_enabled():
        views.append("🔥 二级行业宽度与板块效应热力表")

    if st.session_state.get("bw_active_view") not in views:
        st.session_state["bw_active_view"] = views[0]

    view = st.radio(
        "市场宽度视图",
        views,
        horizontal=True,
        label_visibility="collapsed",
        key="bw_active_view",
    )
    if view == "📡 择时雷达与大盘全景图":
        _render_market_radar_tab(con_id, db_path)
    elif view == "🔥 概念主线宽度与资金趋势":
        _render_concept_breadth_tab(con_id, db_path)
    else:
        _render_industry_breadth_tab(con_id, db_path)

