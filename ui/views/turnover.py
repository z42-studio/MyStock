"""全市场成交额分布与资金主力区进退榜页面。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import streamlit as st

from ui.db_state import REPO_ROOT, get_con
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import apply_plotly_theme, render_date_nav, render_page_header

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


@st.cache_data(ttl=1800)
def load_turnover_dates(_con_id: int, db_path: str) -> list[str]:
    con = get_con(db_path)
    rows = con.execute(
        """
        SELECT DISTINCT date
        FROM raw_kline_daily
        WHERE date >= (SELECT MAX(date) FROM raw_kline_daily) - INTERVAL 220 DAY
        ORDER BY date DESC
        LIMIT 120
        """
    ).fetchall()
    return [str(r[0]) for r in rows]


@st.cache_data(ttl=1800)
def load_turnover_values(_con_id: int, db_path: str, trade_date: str) -> np.ndarray:
    """当天所有股票成交额（亿），用于对数分布与分位数分析。"""
    con = get_con(db_path)
    rows = con.execute("""
        SELECT k.amount / 1e8 AS amt_yi
        FROM raw_kline_daily k
        JOIN stock_pool sp ON sp.symbol = k.symbol
        WHERE k.date = $1 AND k.amount > 0
        ORDER BY amt_yi
    """, [trade_date]).fetchall()
    return np.array([r[0] for r in rows], dtype=float)


@st.cache_data(ttl=1800)
def load_active_stocks(_con_id: int, db_path: str, trade_date: str,
                       min_amt_yi: float) -> pd.DataFrame:
    """成交额 ≥ 门槛的股票清单，交叉 RPS（若已计算）。"""
    con = get_con(db_path)
    sql = """
        SELECT k.symbol AS 代码,
               sp.name   AS 名称,
               ROUND(k.amount / 1e8, 2) AS 成交额亿,
               ROUND(r.rps50, 1)  AS rps50,
               ROUND(r.rps120, 1) AS rps120,
               ROUND(r.rps250, 1) AS rps250,
               ROUND(r.change_pct, 2) AS 涨跌幅,
               ROUND(r.close_bfq, 2)  AS 现价,
               ROUND(r.floatmv / 1e8, 1) AS 流通市值亿
        FROM raw_kline_daily k
        JOIN stock_pool sp ON sp.symbol = k.symbol
        LEFT JOIN rps_stock_daily r
               ON r.symbol = k.symbol AND r.trade_date = k.date
        WHERE k.date = $1 AND k.amount / 1e8 >= $2
        ORDER BY k.amount DESC
    """
    return con.execute(sql, [trade_date, min_amt_yi]).df()


@st.cache_data(ttl=1800)
def load_knee_trend(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """最近 60 个交易日的拐点门槛走势（读 active_threshold_daily，需先刷新）。"""
    con = get_con(db_path)
    try:
        df = con.execute("""
            SELECT trade_date, knee_amt, pareto_amt
            FROM active_threshold_daily
            WHERE trade_date <= $1
            ORDER BY trade_date DESC LIMIT 60
        """, [trade_date]).df()
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_active_pool(_con_id: int, db_path: str, trade_date: str, zone: str) -> pd.DataFrame:
    """某日某分区在榜个股（含连续天数），标注是否新进榜。"""
    con = get_con(db_path)
    try:
        return con.execute("""
            WITH win AS (   -- 最近 60 个交易日
                SELECT trade_date FROM active_threshold_daily
                WHERE trade_date <= $1 ORDER BY trade_date DESC LIMIT 60
            ),
            stats60 AS (
                SELECT
                    symbol,
                    COUNT(*)                                     AS days60,
                    COUNT(*) FILTER (WHERE consecutive_days = 1) AS times60
                FROM active_pool_daily
                WHERE zone = $2 AND trade_date IN (SELECT trade_date FROM win)
                GROUP BY symbol
            ),
            ind AS (   -- 通达信二级行业
                SELECT bm.stock_symbol AS symbol,
                       STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS 二级行业
                FROM raw_tdx_blocks_member bm
                JOIN raw_tdx_blocks_info i ON i.block_code = bm.block_code
                WHERE i.block_type = 'tdx_research' AND i.block_level = 2
                GROUP BY bm.stock_symbol
            )
            SELECT p.symbol AS 代码, p.name AS 名称,
                   ind.二级行业,
                   p.amount_yi AS 成交额亿,
                   p.rps50, p.rps120, p.rps250,
                   p.change_pct AS 涨跌幅, p.close_bfq AS 现价,
                   p.consecutive_days AS 连续天数,
                   COALESCE(s60.days60, 0)  AS "60日在榜",
                   COALESCE(s60.times60, 0) AS "60日上榜次数",
                   p.join_date AS 本轮进榜,
                   (p.consecutive_days = 1) AS 新进榜
            FROM active_pool_daily p
            LEFT JOIN stats60 s60 ON s60.symbol = p.symbol
            LEFT JOIN ind ON ind.symbol = p.symbol
            WHERE p.trade_date = $1 AND p.zone = $2
            ORDER BY p.amount_yi DESC
        """, [trade_date, zone]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_active_exits(_con_id: int, db_path: str, trade_date: str, zone: str) -> pd.DataFrame:
    """退榜：上一交易日在榜、今日不在榜。"""
    con = get_con(db_path)
    try:
        prev = con.execute("""
            SELECT MAX(trade_date) FROM active_pool_daily
            WHERE trade_date < $1 AND zone = $2
        """, [trade_date, zone]).fetchone()
        if not prev or not prev[0]:
            return pd.DataFrame()
        return con.execute("""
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


@st.cache_data(ttl=1800)
def load_turnover_dist(_con_id: int, db_path: str, trade_date: str) -> pd.DataFrame:
    """直接基于 load_turnover_values 内存分桶，避免重复扫描 raw_kline_daily。"""
    vals = load_turnover_values(_con_id, db_path, trade_date)
    rows = []
    for lo, hi, label in _AMT_BUCKETS:
        if hi is None:
            mask = vals >= lo
        else:
            mask = (vals >= lo) & (vals < hi)
        rows.append({
            "区间": label,
            "家数": int(np.sum(mask)),
            "成交额亿": round(float(np.sum(vals[mask])), 1) if vals.size else 0.0,
        })
    return pd.DataFrame(rows)


def render_turnover(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go

    dates = load_turnover_dates(con_id, db_path)
    if not dates:
        st.warning("raw_kline_daily 暂无数据，请先到 ⚙️ 数据管理 初始化行情")
        return

    selected_date = render_date_nav(dates, "tv_date", key_prefix="tv")

    vals = load_turnover_values(con_id, db_path, selected_date)
    if vals.size == 0:
        st.info(f"{selected_date} 无成交数据")
        return

    total_amt = float(vals.sum())
    total_cnt = int(vals.size)

    # 分位数（找活跃门槛用）
    pcts = {p: float(np.percentile(vals, p)) for p in (50, 80, 90, 95, 99)}

    # 门槛计算（各 tab 共用；与 active_pool 落库逻辑一致）
    from core.active_pool import compute_thresholds, _HIST_BINS
    pareto_v, knee_v, _tot, _cnt = compute_thresholds(vals)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("全市场成交额", f"{total_amt/1e4:.2f} 万亿" if total_amt >= 1e4 else f"{total_amt:.0f} 亿")
    m2.metric("有成交个股", f"{total_cnt}")
    m3.metric("拐点", f"{knee_v:.2f} 亿" if knee_v else "—")
    m4.metric("前10% 门槛 P90", f"{pcts[90]:.2f} 亿")

    # 资金主力区固定门槛（配置）
    import yaml
    fixed_amt = 20.0
    try:
        _cfgp = REPO_ROOT / "config" / "thresholds.yaml"
        fixed_amt = float(yaml.safe_load(open(_cfgp, encoding="utf-8"))
                          .get("active_pool", {}).get("fixed_amt_yi", 20.0))
    except Exception:
        pass

    tab_p, tab_chart, tab_fix = st.tabs([
        f"🟠 资金主力区（≥{fixed_amt:g}亿）",
        "对数分布（找门槛）",
        "固定档位",
    ])

    def _render_pool_section(zone: str) -> None:
        """某分区的进退榜（读 active_pool_daily，需先 run_daily 刷新）。"""
        st.markdown("**跨日进退榜**")
        st.caption("连续在榜天数 / 新进榜 / 退榜。数据来自 active_pool_daily，"
                   "需先在 ⚙️ 数据管理 执行刷新。")
        pool = load_active_pool(con_id, db_path, selected_date, zone)
        exits = load_active_exits(con_id, db_path, selected_date, zone)
        if pool.empty and exits.empty:
            st.info("该日无数据（未刷新或当天该分区为空）")
            return
        new_in = pool[pool["新进榜"] == True] if not pool.empty else pool
        pool_show = pool.drop(columns=["新进榜"]) if not pool.empty else pool
        st.markdown(f"在榜 {len(pool)} 只（新进榜 {len(new_in)}）")
        clicked = None
        clicked_list: list[tuple[str, str]] = []
        if not pool_show.empty:
            main_tbl = pool_show.reset_index(drop=True)
            clicked = render_stock_table(
                main_tbl, key=f"tv_tbl_{zone}", height=520
            )
            if clicked:
                clicked_list = _extract_stock_list(main_tbl)

        e1, e2 = st.columns(2)
        with e1:
            st.markdown(f"🆕 今日新进榜（{len(new_in)}）")
            if new_in.empty:
                st.caption("无")
            else:
                new_tbl = new_in.drop(columns=["新进榜"]).reset_index(drop=True)
                c_new = render_stock_table(
                    new_tbl,
                    key=f"tv_new_{zone}", height=340, searchable=False,
                )
                if c_new and not clicked:
                    clicked, clicked_list = c_new, _extract_stock_list(new_tbl)
        with e2:
            st.markdown(f"🚪 今日退榜（{len(exits)}）")
            if exits.empty:
                st.caption("无")
            else:
                exit_tbl = exits.reset_index(drop=True)
                c_exit = render_stock_table(
                    exit_tbl,
                    key=f"tv_exit_{zone}", height=340, searchable=False,
                )
                if c_exit and not clicked:
                    clicked, clicked_list = c_exit, _extract_stock_list(exit_tbl)

        if clicked:
            _kline_dialog(
                con_id, db_path, clicked[0], clicked[1], selected_date, stock_list=clicked_list
            )

    # ── 对数刻度直方图 + 各门槛竖线 ────────────────────────────────────
    with tab_chart:
        st.caption("成交额取对数后作直方图：长尾被拉直，主峰/肩部/波谷即天然分界；"
                   "竖线为各门槛（每日自适应总量能）。")
        logv = np.log10(vals)
        nbins = _HIST_BINS  # 与 active_pool 落库口径共用同一分箱数
        lo, hi = logv.min(), logv.max()
        edges = np.linspace(lo, hi, nbins + 1)
        counts, _ = np.histogram(logv, bins=edges)
        centers = (edges[:-1] + edges[1:]) / 2
        lows = 10 ** edges[:-1]
        highs = 10 ** edges[1:]
        hover = [f"{lo_:.2f}–{hi_:.2f} 亿<br>%d 只" % c
                 for lo_, hi_, c in zip(lows, highs, counts)]

        accent = "#3B82F6"
        fig = go.Figure(go.Bar(
            x=centers, y=counts, marker_color=accent, marker_line_width=0,
            width=(edges[1] - edges[0]) * 0.95,
            hovertext=hover, hovertemplate="%{hovertext}<extra></extra>",
        ))
        # 分位数竖线（顶部标注）
        pct_colors = {50: "#94A3B8", 80: "#F59E0B", 90: "#EF4444", 95: "#B91C1C", 99: "#7F1D1D"}
        for p, v in pcts.items():
            x = np.log10(v)
            fig.add_vline(x=x, line_width=1.5, line_dash="dash", line_color=pct_colors[p])
            fig.add_annotation(x=x, yref="paper", y=1.0,
                               text=f"P{p}<br>{v:.1f}亿", showarrow=False,
                               font=dict(size=10, color=pct_colors[p]), yanchor="bottom")

        # μ+1σ / μ+2σ（对数空间）——实线，底部标注
        mu_log, sd_log = float(logv.mean()), float(logv.std())
        for label, xlog, color in [("μ+1σ", mu_log + sd_log, "#10B981"),
                                    ("μ+2σ", mu_log + 2 * sd_log, "#059669")]:
            fig.add_vline(x=xlog, line_width=1.5, line_color=color)
            fig.add_annotation(x=xlog, yref="paper", y=0.0,
                               text=f"{label}<br>{10**xlog:.1f}亿", showarrow=False,
                               font=dict(size=10, color=color), yanchor="top")

        # Pareto50%（紫点线）
        px = np.log10(pareto_v)
        fig.add_vline(x=px, line_width=2, line_dash="dot", line_color="#8B5CF6")
        fig.add_annotation(x=px, yref="paper", y=0.5, text=f"Pareto50%<br>{pareto_v:.1f}亿",
                           showarrow=False, font=dict(size=10, color="#8B5CF6"),
                           bgcolor="rgba(255,255,255,0.6)")
        # 拐点（橙实线）
        if knee_v:
            kx = np.log10(knee_v)
            fig.add_vline(x=kx, line_width=2, line_color="#F97316")
            fig.add_annotation(x=kx, yref="paper", y=0.85, text=f"拐点<br>{knee_v:.1f}亿",
                               showarrow=False, font=dict(size=10, color="#F97316"),
                               bgcolor="rgba(255,255,255,0.6)")

        ticks_yi = [0.1, 0.3, 1, 3, 10, 30, 100, 300]
        ticks_yi = [t for t in ticks_yi if lo <= np.log10(t) <= hi]
        fig.update_xaxes(tickvals=[np.log10(t) for t in ticks_yi],
                         ticktext=[f"{t:g}亿" for t in ticks_yi],
                         title="成交额（对数刻度）")
        fig.update_yaxes(title="个股数", gridcolor="rgba(128,128,128,0.2)")
        fig.update_layout(height=440, margin=dict(l=10, r=10, t=40, b=10))
        apply_plotly_theme(fig)
        st.plotly_chart(fig, use_container_width=True)
        st.caption(
            f"P50={pcts[50]:.2f} · P90={pcts[90]:.2f} · P95={pcts[95]:.2f}亿 ｜ "
            f"μ+1σ={10**(mu_log+sd_log):.2f} · μ+2σ={10**(mu_log+2*sd_log):.2f}亿 ｜ "
            f"Pareto50%={pareto_v:.2f}亿"
            + (f" ｜ 拐点≈{knee_v:.2f}亿" if knee_v else "")
        )

        # ── 近60日拐点走势 ────────────────────────────────────────────
        st.divider()
        st.markdown("**近 60 日拐点走势**")
        trend = load_knee_trend(con_id, db_path, selected_date)
        if trend.empty or trend["knee_amt"].notna().sum() == 0:
            st.info("暂无历史门槛数据（需先在 ⚙️ 数据管理 执行刷新）")
        else:
            tfig = go.Figure(go.Scatter(
                x=trend["trade_date"].astype(str), y=trend["knee_amt"],
                mode="lines+markers", line=dict(color="#F97316", width=2),
                marker=dict(size=5), connectgaps=False,
                hovertemplate="%{x}<br>拐点 %{y:.2f}亿<extra></extra>",
            ))
            tfig.update_layout(
                height=260, margin=dict(l=10, r=10, t=10, b=10),
                yaxis_title="拐点（亿）", xaxis_title="",
            )
            apply_plotly_theme(tfig)
            st.plotly_chart(tfig, use_container_width=True)
            st.caption("断点表示当天未检出有效拐点（分布无明显肩部）。")

    # ── 资金主力区：在榜 + 进退榜 ─────────────────────────────────────
    with tab_p:
        _render_pool_section("fixed")

    # ── 固定档位柱状图（参考）──────────────────────────────────────────
    with tab_fix:
        df = load_turnover_dist(con_id, db_path, selected_date)
        metric = st.radio("统计口径", ["家数", "成交额亿"], horizontal=True, key="tv_metric")
        txt = df[metric].map(lambda v: f"{v:.0f}")
        fig2 = go.Figure(go.Bar(
            x=df["区间"], y=df[metric], text=txt, textposition="outside",
            marker_color="#3B82F6", marker_line_width=0,
            hovertemplate="%{x}<br>%{y}<extra></extra>",
        ))
        fig2.update_layout(
            height=420, margin=dict(l=10, r=10, t=30, b=10),
            yaxis_title=metric, xaxis_title="成交额区间",
        )
        apply_plotly_theme(fig2)
        st.plotly_chart(fig2, use_container_width=True)
        with st.expander("明细表"):
            st.dataframe(df, use_container_width=True, hide_index=True)

