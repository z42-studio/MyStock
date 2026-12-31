"""Sequoia-X 形态选股信号与历史趋势页面。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core.pattern_strategies import STRATEGY_META as _PATTERN_META
from ui.db_state import (
    _COL_CFG,
    _attach_industry,
    _table_columns,
    apply_dragon_tag_filter,
    get_con,
    load_industry,
)
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import (
    apply_plotly_theme,
    render_date_nav,
    render_page_header,
    render_strategy_chips,
)

_PATTERN_COL_CFG = {
    **_COL_CFG,
    "触发策略": st.column_config.TextColumn("触发策略", width="medium"),
    "命中数":   st.column_config.NumberColumn("命中数", format="%d"),
    "形态摘要": st.column_config.TextColumn("形态摘要", width="large"),
    "成交额亿": st.column_config.NumberColumn("成交额(亿)", format="%.2f"),
    "三线红":   st.column_config.CheckboxColumn("三线红"),
    "放量":     st.column_config.CheckboxColumn("放量"),
}


_PATTERN_COLORS = {
    # 西湖趋势买点（7）
    "stage2_trend":       "#2563EB",
    "pocket_pivot":       "#06B6D4",
    "rps_pullback":       "#14B8A6",
    "midterm_adjust":     "#84CC16",
    "monthly_reversal":   "#F97316",
    "strong_new_entry":   "#E11D48",
    "vcp_contraction":    "#7C3AED",
    # Sequoia-X 形态（7）
    "turtle":             "#3B82F6",
    "ma_volume":          "#F59E0B",
    "high_tight_flag":    "#8B5CF6",
    "limit_up_shakeout":  "#EF4444",
    "uptrend_limit_down": "#10B981",
    "rps_breakout":       "#EC4899",
    "backtrace_ma250":    "#6366F1",
}


@st.cache_data(ttl=1800)
def load_pattern_dates(_con_id: int, db_path: str) -> list[str]:
    """返回 strategy_signals_daily 最近 120 个有数据的交易日（降序）。"""
    con = get_con(db_path)
    try:
        rows = con.execute("""
            SELECT DISTINCT trade_date
            FROM strategy_signals_daily
            ORDER BY trade_date DESC
            LIMIT 120
        """).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=1800)
def load_pattern_counts(_con_id: int, db_path: str, trade_date: str) -> dict[str, int]:
    """当日各策略命中家数。"""
    con = get_con(db_path)
    counts = {k: 0 for k in _PATTERN_META}
    try:
        rows = con.execute("""
            SELECT strategy, COUNT(*)
            FROM strategy_signals_daily
            WHERE trade_date = $1
            GROUP BY strategy
        """, [trade_date]).fetchall()
        for strat, cnt in rows:
            counts[str(strat)] = int(cnt)
    except Exception:
        pass
    return counts


@st.cache_data(ttl=1800)
def load_pattern_signals(
    _con_id: int, db_path: str, trade_date: str, strategy: str | None = None
) -> pd.DataFrame:
    """加载某日形态选股结果，叠加三线红(strict)与放量标记。"""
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
    try:
        return con.execute(f"""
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


@st.cache_data(ttl=1800)
def load_pattern_trend(
    _con_id: int, db_path: str, end_date: str, n_days: int = 60
) -> pd.DataFrame:
    """近 N 个交易日各形态策略每日命中家数走势。"""
    con = get_con(db_path)
    lookback_days = max(int(n_days) * 3, 180)
    try:
        return con.execute(f"""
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


def render_patterns(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go

    dates = load_pattern_dates(con_id, db_path)
    if not dates:
        st.warning(
            "strategy_signals_daily 暂无形态选股数据。"
            "请先到 ⚙️ 数据管理 点击「🎯 仅补算形态选股」或执行日常刷新 / 初始化历史。"
        )
        return

    # ── 顶部日期切换 ────────────────────────────────────────────────────
    selected_date = render_date_nav(dates, "pt_date", key_prefix="pt")

    xihu_keys = [k for k, v in _PATTERN_META.items() if v.get("group") == "xihu"]
    seq_keys = [k for k, v in _PATTERN_META.items() if v.get("group") != "xihu"]

    st.caption(
        f"共 {len(_PATTERN_META)} 个策略：西湖趋势买点（{len(xihu_keys)}）+ Sequoia-X 形态（{len(seq_keys)}），"
        "基于前复权 OHLC，已剔除北交所、ST/退与停牌日。"
    )

    # ── 当日各策略命中家数概览（按西湖 / Sequoia-X 分组卡片展示，不截断标签）──
    counts = load_pattern_counts(con_id, db_path, selected_date)
    render_strategy_chips(
        f"西湖趋势买点（{len(xihu_keys)}）",
        [(_PATTERN_META[k]["label"], counts.get(k, 0)) for k in xihu_keys],
    )
    render_strategy_chips(
        f"Sequoia-X K线形态（{len(seq_keys)}）",
        [(_PATTERN_META[k]["label"], counts.get(k, 0)) for k in seq_keys],
    )

    tab_list, tab_trend = st.tabs([
        "📋 策略选股明细",
        "📈 近60日命中走势",
    ])

    # ── Tab 1: 选股明细 + 分组多选 + 多策略共振 + K 线弹窗 ──────────────
    with tab_list:
        all_keys = list(_PATTERN_META.keys())
        if "pt_selected_strats" not in st.session_state:
            st.session_state["pt_selected_strats"] = list(xihu_keys)

        p1, p2, p3, p4 = st.columns([1.2, 1.2, 1.3, 2.3])
        if p1.button("🌊 西湖买点全选", use_container_width=True, key="pt_preset_xihu"):
            st.session_state["pt_selected_strats"] = list(xihu_keys)
            st.rerun()
        if p2.button("⚡ 全部14策略", use_container_width=True, key="pt_preset_all"):
            st.session_state["pt_selected_strats"] = list(all_keys)
            st.rerun()
        if p3.button("🌲 Sequoia-X全选", use_container_width=True, key="pt_preset_seq"):
            st.session_state["pt_selected_strats"] = list(seq_keys)
            st.rerun()
        only_resonance = p4.checkbox(
            "🔥 仅看多策略共振（命中 ≥ 2）", value=False, key="pt_only_resonance"
        )

        def _fmt_strat(k: str) -> str:
            m = _PATTERN_META[k]
            tag = "西湖" if m.get("group") == "xihu" else "形态"
            return f"[{tag}] {m['label']} ({counts.get(k, 0)})"

        selected_strats = st.multiselect(
            "选择策略（支持跨组多选合并共振）",
            options=all_keys,
            format_func=_fmt_strat,
            key="pt_selected_strats",
        )

        if not selected_strats:
            st.info("请在上方至少勾选 1 个策略。")
        else:
            single_mode = len(selected_strats) == 1
            raw_all = load_pattern_signals(
                con_id, db_path, selected_date,
                strategy=selected_strats[0] if single_mode else None,
            )
            raw = (
                raw_all[raw_all["strategy_key"].isin(selected_strats)].copy()
                if not raw_all.empty else raw_all
            )
            industry_df = load_industry(con_id, db_path)

            if single_mode:
                st.caption(f"策略说明：{_PATTERN_META[selected_strats[0]]['desc']}")

            if raw.empty:
                st.info(f"{selected_date} 当前所选策略无命中个股")
            else:
                raw["触发策略"] = raw["strategy_key"].map(
                    lambda k: _PATTERN_META.get(k, {}).get("label", k)
                )

                if not single_mode:
                    agg = (
                        raw.groupby("代码", as_index=False)
                        .agg({
                            "名称": "first",
                            "触发策略": lambda s: " / ".join(dict.fromkeys(s)),
                            "strategy_key": "nunique",
                            "形态摘要": lambda s: "；".join(dict.fromkeys(s.dropna().astype(str))),
                            "现价": "first",
                            "涨跌幅": "first",
                            "成交额亿": "first",
                            "换手率": "first",
                            "流通市值亿": "first",
                            "RPS50": "first",
                            "RPS120": "first",
                            "RPS250": "first",
                            "三线红": "any",
                            "放量": "any",
                        })
                        .rename(columns={"strategy_key": "命中数"})
                    )
                    df = _attach_industry(agg, industry_df)
                    sort_opts = ["命中数", "成交额亿", "流通市值亿", "涨跌幅", "RPS250", "RPS120", "RPS50", "换手率"]
                    default_sort = "命中数"
                else:
                    df = _attach_industry(raw.drop(columns=["strategy_key", "触发策略"]), industry_df)
                    sort_opts = ["流通市值亿", "成交额亿", "涨跌幅", "RPS250", "RPS120", "RPS50", "换手率"]
                    default_sort = _PATTERN_META[selected_strats[0]]["default_sort"]

                s2, s3, s4, s5 = st.columns([2.0, 1.6, 1.0, 1.0])
                ind_opts = ["全部"] + sorted(
                    {x for s in df["所属行业"].dropna().astype(str) for x in s.split(" / ") if x}
                )
                ind_filter = s2.selectbox("行业筛选", ind_opts, key="pt_ind")
                sort_idx = sort_opts.index(default_sort) if default_sort in sort_opts else 0
                sort_key = f"pt_sort_{'multi' if not single_mode else selected_strats[0]}"
                sort_col = s3.selectbox("排序列", sort_opts, index=sort_idx, key=sort_key)
                only_szh = s4.checkbox("仅三线红", value=False, key="pt_only_szh")
                only_surge = s5.checkbox("仅放量", value=False, key="pt_only_surge")

                view = df.copy()
                if only_resonance:
                    if "命中数" in view.columns:
                        view = view[view["命中数"] >= 2]
                    else:
                        st.caption("提示：当前仅勾选了 1 个策略，「多策略共振（命中 ≥ 2）」需至少勾选 2 个策略才会生效。")
                if ind_filter != "全部":
                    view = view[view["所属行业"].fillna("").apply(
                        lambda s: ind_filter in s.split(" / ")
                    )]
                if only_szh:
                    view = view[view["三线红"] == True]
                if only_surge:
                    view = view[view["放量"] == True]
                if sort_col in view.columns:
                    secondary = "成交额亿" if sort_col != "成交额亿" else "流通市值亿"
                    view = view.sort_values(
                        [sort_col, secondary], ascending=[False, False], na_position="last"
                    )
                view = view.reset_index(drop=True)
                view = apply_dragon_tag_filter(
                    con_id, db_path, view, selected_date, key_prefix="pt", code_col="代码"
                )

                if view.empty:
                    st.info("当前筛选条件下无符合个股")
                else:
                    clicked = render_stock_table(view, key="pt_tbl", height=560)

                    c_sp, c_dl = st.columns([4, 1])
                    csv = view.to_csv(index=False, encoding="utf-8-sig")
                    fname_tag = selected_strats[0] if single_mode else f"multi_{len(selected_strats)}"
                    c_dl.download_button(
                        label="下载 CSV",
                        data=csv,
                        file_name=f"patterns_{fname_tag}_{selected_date}.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )

                    if clicked:
                        _kline_dialog(
                            con_id, db_path, clicked[0], clicked[1], selected_date,
                            stock_list=_extract_stock_list(view),
                        )

    # ── Tab 2: 近 60 日各策略命中走势 ──────────────────────────────────
    with tab_trend:
        trend = load_pattern_trend(con_id, db_path, selected_date, n_days=60)
        if trend.empty:
            st.info("暂无历史形态选股走势数据（请先执行历史回填或「🎯 仅补算形态选股」）")
        else:
            piv = (
                trend.pivot(index="trade_date", columns="strategy", values="cnt")
                .fillna(0)
                .sort_index()
            )
            x_dates = piv.index.astype(str)
            pfig = go.Figure()
            for skey, meta in _PATTERN_META.items():
                if skey in piv.columns:
                    pfig.add_trace(go.Scatter(
                        x=x_dates,
                        y=piv[skey],
                        name=meta["label"],
                        mode="lines+markers",
                        line=dict(color=_PATTERN_COLORS.get(skey, "#3B82F6"), width=2),
                        marker=dict(size=4),
                    ))
            pfig.update_layout(
                height=440,
                margin=dict(l=10, r=10, t=30, b=10),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
                yaxis_title="命中家数",
                hovermode="x unified",
            )
            apply_plotly_theme(pfig)
            st.plotly_chart(pfig, use_container_width=True)
            st.caption("点击图例可单独隐藏/显示某一策略曲线，观察不同市场阶段各形态的信号密度。")

