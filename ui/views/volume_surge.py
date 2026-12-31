"""成交额 IQR 放量异动个股、行业聚集与走势页面。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.db_state import (
    _COL_CFG,
    _L2_FILTER,
    _attach_industry,
    apply_dragon_tag_filter,
    get_con,
    load_industry,
)
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import apply_plotly_theme, render_date_nav, render_page_header

_VOL_SURGE_COL_CFG = {
    **_COL_CFG,
    "成交额亿":    st.column_config.NumberColumn("成交额(亿)", format="%.2f"),
    "IQR上界亿":   st.column_config.NumberColumn("IQR上界(亿)", format="%.2f"),
    "放量倍数":    st.column_config.NumberColumn("放量倍数", format="%.2fx"),
    "Tukey倍数":   st.column_config.NumberColumn("Tukey倍数", format="%.2fx"),
    "线性倍数":    st.column_config.NumberColumn("线性倍数", format="%.2fx"),
    "三线红":      st.column_config.CheckboxColumn("三线红"),
    "主力区":      st.column_config.CheckboxColumn("主力区"),
}


_VOL_IND_COL_CFG = {
    "行业":        st.column_config.TextColumn("行业", width="medium"),
    "放量家数":    st.column_config.NumberColumn("放量家数", format="%d"),
    "行业成员数":  st.column_config.NumberColumn("行业成员数", format="%d"),
    "放量占比":    st.column_config.NumberColumn("放量占比", format="%.1f%%"),
    "放量上涨":    st.column_config.NumberColumn("放量上涨", format="%d"),
    "平均放量倍数": st.column_config.NumberColumn("平均放量倍数", format="%.2fx"),
    "平均涨跌幅":  st.column_config.NumberColumn("平均涨跌幅", format="%.2f%%"),
}


_VOL_SURGE_METHODS = {
    "tukey":  ("Tukey 二分法", "amt_iqr_upper_tukey", "is_volume_surge_tukey"),
    "linear": ("线性插值 (R-7)", "amt_iqr_upper", "is_volume_surge"),
}


def _vol_surge_cols(method: str) -> tuple[str, str]:
    _, upper_col, flag_col = _VOL_SURGE_METHODS.get(method, _VOL_SURGE_METHODS["linear"])
    return upper_col, flag_col


@st.cache_data(ttl=1800)
def load_volume_surge_dates(_con_id: int, db_path: str, method: str = "linear") -> list[str]:
    """返回已计算对应放量标志位的最近 120 个交易日（降序）。"""
    con = get_con(db_path)
    _, flag_col = _vol_surge_cols(method)
    try:
        rows = con.execute(f"""
            SELECT DISTINCT trade_date
            FROM rps_stock_daily
            WHERE {flag_col} IS NOT NULL
            ORDER BY trade_date DESC
            LIMIT 120
        """).fetchall()
        return [str(r[0]) for r in rows]
    except Exception:
        return []


@st.cache_data(ttl=1800)
def load_volume_surge_summary(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> dict[str, int]:
    """当日有效股票总数（用于计算全市场放量占比）。"""
    con = get_con(db_path)
    upper_col, _ = _vol_surge_cols(method)
    st_filter = "AND name NOT LIKE '%ST%' AND name NOT LIKE '%退%'" if exclude_st else ""
    try:
        row = con.execute(f"""
            SELECT
                COUNT(*) AS total_cnt,
                COUNT(*) FILTER (WHERE {upper_col} IS NOT NULL) AS eligible_cnt
            FROM rps_stock_daily
            WHERE trade_date = $1
              {st_filter}
        """, [trade_date]).fetchone()
        return {
            "total": int(row[0]) if row and row[0] else 0,
            "eligible": int(row[1]) if row and row[1] else 0,
        }
    except Exception:
        return {"total": 0, "eligible": 0}


@st.cache_data(ttl=1800)
def load_volume_surge_stocks(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    """加载某日全部放量个股，并关联三线红(strict)、资金主力区(fixed)与另一种口径的对照倍数。"""
    con = get_con(db_path)
    upper_col, flag_col = _vol_surge_cols(method)
    other_upper, other_alias = (
        ("amt_iqr_upper", "线性倍数") if method == "tukey" else ("amt_iqr_upper_tukey", "Tukey倍数")
    )
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""

    # 兼容尚未迁移 Tukey 列的老库
    try:
        cols = {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'rps_stock_daily'"
            ).fetchall()
        }
    except Exception:
        cols = set()
    other_select = (
        f"ROUND(r.amount / NULLIF(r.{other_upper}, 0), 2) AS {other_alias},"
        if other_upper in cols
        else ""
    )

    try:
        return con.execute(f"""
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
                   ON s.symbol = r.symbol
                  AND s.trade_date = r.trade_date
                  AND s.formula_version = 'strict'
            LEFT JOIN active_pool_daily ap
                   ON ap.symbol = r.symbol
                  AND ap.trade_date = r.trade_date
                  AND ap.zone = 'fixed'
            WHERE r.trade_date = $1
              AND r.{flag_col} = 1
              {st_filter}
            ORDER BY 放量倍数 DESC NULLS LAST, r.amount DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def load_volume_surge_industry(
    _con_id: int, db_path: str, trade_date: str, exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    """按通达信二级行业汇总当日放量聚集度。"""
    con = get_con(db_path)
    upper_col, flag_col = _vol_surge_cols(method)
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""
    try:
        return con.execute(f"""
            SELECT
                i.block_name                                                         AS 行业,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1)                             AS 放量家数,
                COUNT(*)                                                             AS 行业成员数,
                ROUND(
                    COUNT(*) FILTER (WHERE r.{flag_col} = 1) * 100.0
                    / NULLIF(COUNT(*), 0),
                    1
                )                                                                    AS 放量占比,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1 AND r.change_pct > 0)        AS 放量上涨,
                ROUND(
                    AVG(r.amount / NULLIF(r.{upper_col}, 0))
                    FILTER (WHERE r.{flag_col} = 1),
                    2
                )                                                                    AS 平均放量倍数,
                ROUND(
                    AVG(r.change_pct) FILTER (WHERE r.{flag_col} = 1),
                    2
                )                                                                    AS 平均涨跌幅
            FROM rps_stock_daily r
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = r.symbol
            JOIN raw_tdx_blocks_info   i  ON i.block_code    = bm.block_code
            WHERE r.trade_date = $1
              AND {_L2_FILTER}
              {st_filter}
            GROUP BY i.block_name
            HAVING COUNT(*) FILTER (WHERE r.{flag_col} = 1) > 0
            ORDER BY 放量家数 DESC, 放量占比 DESC
        """, [trade_date]).df()
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=600)
def _load_volume_surge_concepts_cached(
    _con_id: int,
    db_path: str,
    selected_date: str,
    exclude_st: bool,
    upper_col: str,
    flag_col: str,
) -> pd.DataFrame:
    from core.concept_breadth import load_volume_surge_concepts

    return load_volume_surge_concepts(
        get_con(db_path),
        selected_date,
        exclude_st=exclude_st,
        upper_col=upper_col,
        flag_col=flag_col,
        db_path=db_path,
    )


@st.cache_data(ttl=1800)
def load_volume_surge_trend(
    _con_id: int, db_path: str, end_date: str, n_days: int = 60,
    exclude_st: bool = True, method: str = "linear"
) -> pd.DataFrame:
    """近 N 个交易日全市场放量家数与占比走势。"""
    con = get_con(db_path)
    _, flag_col = _vol_surge_cols(method)
    st_filter = "AND name NOT LIKE '%ST%' AND name NOT LIKE '%退%'" if exclude_st else ""
    lookback_days = max(int(n_days) * 3, 180)
    try:
        df = con.execute(f"""
            SELECT
                trade_date,
                COUNT(*)                                                             AS total_cnt,
                COUNT(*) FILTER (WHERE {flag_col} = 1)                               AS surge_cnt,
                COUNT(*) FILTER (WHERE {flag_col} = 1 AND change_pct > 0)            AS surge_up,
                COUNT(*) FILTER (WHERE {flag_col} = 1
                                   AND COALESCE(change_pct, 0) <= 0)                 AS surge_down,
                ROUND(
                    COUNT(*) FILTER (WHERE {flag_col} = 1) * 100.0
                    / NULLIF(COUNT(*), 0),
                    2
                )                                                                    AS surge_pct
            FROM rps_stock_daily
            WHERE trade_date <= CAST($1 AS DATE)
              AND trade_date >= CAST($1 AS DATE) - INTERVAL '{lookback_days} DAY'
              AND {flag_col} IS NOT NULL
              {st_filter}
            GROUP BY trade_date
            ORDER BY trade_date DESC
            LIMIT $2
        """, [end_date, n_days]).df()
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


def render_volume_surge(con_id: int, db_path: str) -> None:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    # ── 分位数口径与过滤选项（放在判空前，便于在老库上切换回线性口径）──
    opt1, opt2 = st.columns([2.5, 1.5])
    method = opt1.radio(
        "分位数口径",
        list(_VOL_SURGE_METHODS.keys()),
        format_func=lambda k: _VOL_SURGE_METHODS[k][0],
        horizontal=True,
        key="vs_method",
    )
    exclude_st = opt2.checkbox("排除 ST / 退市整理股", value=True, key="vs_excl_st")

    dates = load_volume_surge_dates(con_id, db_path, method=method)
    if not dates:
        method_label = _VOL_SURGE_METHODS[method][0]
        st.warning(
            f"rps_stock_daily 暂无「{method_label}」放量指标数据。"
            "请先到 ⚙️ 数据管理 执行日常刷新或初始化历史。"
        )
        return

    # ── 顶部日期切换（前一日 / 后一日 / 下拉 / 最新）────────────────────
    selected_date = render_date_nav(dates, "vs_date", key_prefix="vs")

    if method == "tukey":
        st.caption(
            "口径（Tukey 二分法）：近 20 根有成交日线（含当日）排序后平分前 10 / 后 10 各自取中位数作 Q1 / Q3，"
            "当日成交额 > Q3 + 1.5 × IQR（样本不足 20 根不计）。"
        )
    else:
        st.caption(
            "口径（线性插值 R-7）：近 20 根有成交日线（含当日）按 QUANTILE_CONT(0.25/0.75) 算 Q1 / Q3，"
            "当日成交额 > Q3 + 1.5 × IQR（样本不足 20 根不计）。"
        )

    raw_df = load_volume_surge_stocks(
        con_id, db_path, selected_date, exclude_st=exclude_st, method=method
    )
    summary = load_volume_surge_summary(
        con_id, db_path, selected_date, exclude_st=exclude_st, method=method
    )
    industry_df = load_industry(con_id, db_path)
    df = _attach_industry(raw_df, industry_df) if not raw_df.empty else raw_df

    # ── 概览指标 ────────────────────────────────────────────────────────
    surge_cnt = len(df)
    eligible = summary["eligible"] or summary["total"]
    surge_ratio = (surge_cnt * 100.0 / eligible) if eligible > 0 else 0.0
    up_cnt = int((df["涨跌幅"] > 0).sum()) if not df.empty else 0
    dn_cnt = int((df["涨跌幅"] < 0).sum()) if not df.empty else 0
    szh_cnt = int(df["三线红"].sum()) if not df.empty else 0
    ap_cnt = int(df["主力区"].sum()) if not df.empty else 0

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("放量家数", f"{surge_cnt}", delta=f"全市场 {surge_ratio:.1f}%", delta_color="off")
    m2.metric("放量上涨", f"{up_cnt}")
    m3.metric("放量下跌", f"{dn_cnt}")
    m4.metric("叠加三线红", f"{szh_cnt}")
    m5.metric("叠加资金主力区", f"{ap_cnt}")

    tab_list, tab_ind, tab_trend = st.tabs([
        "📋 放量个股",
        "🔥 概念聚集",
        "📈 近60日放量走势",
    ])

    # ── Tab 1: 放量个股明细 + 筛选 + K线弹窗 ────────────────────────────
    with tab_list:
        if df.empty:
            st.info(f"{selected_date} 无放量个股")
        else:
            ind_opts = ["全部"] + sorted(
                {x for s in df["所属行业"].dropna().astype(str) for x in s.split(" / ") if x}
            )
            f1, f2, f3, f4, f5 = st.columns([1.4, 1.8, 1.3, 1.5, 1.2])
            dir_filter = f1.selectbox("涨跌方向", ["全部", "放量上涨 (>0%)", "放量下跌 (<0%)"],
                                      key="vs_dir")
            ind_filter = f2.selectbox("行业筛选", ind_opts, key="vs_ind")
            min_amt = f3.number_input("最低成交额(亿)", min_value=0.0, value=0.0,
                                      step=1.0, format="%.1f", key="vs_min_amt")
            sort_col = f4.selectbox(
                "排序列",
                ["放量倍数", "成交额亿", "涨跌幅", "换手率", "RPS50", "RPS120", "流通市值亿"],
                index=0, key="vs_sort",
            )
            only_szh = f5.checkbox("仅看三线红", value=False, key="vs_only_szh")

            view = df.copy()
            if dir_filter == "放量上涨 (>0%)":
                view = view[view["涨跌幅"] > 0]
            elif dir_filter == "放量下跌 (<0%)":
                view = view[view["涨跌幅"] < 0]
            if ind_filter != "全部":
                view = view[view["所属行业"].fillna("").apply(
                    lambda s: ind_filter in s.split(" / ")
                )]
            if min_amt > 0:
                view = view[view["成交额亿"] >= min_amt]
            if only_szh:
                view = view[view["三线红"] == True]
            if sort_col in view.columns:
                view = view.sort_values(sort_col, ascending=False, na_position="last")
            view = view.reset_index(drop=True)
            view = apply_dragon_tag_filter(
                con_id, db_path, view, selected_date, key_prefix="vs", code_col="代码"
            )

            if view.empty:
                st.info("当前筛选条件下无符合个股")
            else:
                clicked = render_stock_table(view, key="vs_tbl", height=560)

                c_sp, c_dl = st.columns([4, 1])
                csv = view.to_csv(index=False, encoding="utf-8-sig")
                c_dl.download_button(
                    label="下载 CSV",
                    data=csv,
                    file_name=f"volume_surge_{method}_{selected_date}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )

                if clicked:
                    _kline_dialog(
                        con_id, db_path, clicked[0], clicked[1], selected_date,
                        stock_list=_extract_stock_list(view),
                    )

    # ── Tab 2: 概念题材聚集（优先 Dragon Feed 概念，仅无 Feed 且开启旧开关时回退二级行业）──
    with tab_ind:
        from core.concept_breadth import show_legacy_l2_breadth_enabled
        from ui.db_state import _has_dragon_feed_cached

        has_feed = _has_dragon_feed_cached(con_id, db_path)
        if has_feed:
            upper_col, flag_col = _vol_surge_cols(method)
            concept_agg = _load_volume_surge_concepts_cached(
                con_id, db_path, selected_date, bool(exclude_st), upper_col, flag_col
            )
            if concept_agg.empty:
                st.info(f"{selected_date} 暂无概念题材放量聚集数据")
            else:
                rank_by = st.radio(
                    "排行口径", ["放量家数", "放量占比"], horizontal=True, key="vs_ind_rank"
                )
                ranked_c = concept_agg.sort_values(
                    [rank_by, "放量家数", "概念题材"], ascending=[False, False, True]
                ).reset_index(drop=True)
                top = ranked_c.head(20).iloc[::-1]

                x_vals = top[rank_by]
                x_text = [f"{v:.1f}%" if rank_by == "放量占比" else f"{int(v)}" for v in x_vals]
                bar_fig = go.Figure(go.Bar(
                    x=x_vals,
                    y=top["概念题材"],
                    orientation="h",
                    text=x_text,
                    textposition="outside",
                    marker_color="#3B82F6",
                    hovertemplate=(
                        "%{y}<br>放量家数: %{customdata[0]} / %{customdata[1]}"
                        "<br>放量占比: %{customdata[2]:.1f}%"
                        "<br>平均放量倍数: %{customdata[3]:.2f}x"
                        "<br>平均涨跌幅: %{customdata[4]:+.2f}%<extra></extra>"
                    ),
                    customdata=top[["放量家数", "概念成员数", "放量占比", "平均放量倍数", "平均涨跌幅"]].values,
                ))
                bar_fig.update_layout(
                    height=max(360, len(top) * 26 + 60),
                    margin=dict(l=10, r=40, t=20, b=20),
                    xaxis_title="放量占比 (%)" if rank_by == "放量占比" else "放量家数",
                    yaxis_title="",
                )
                apply_plotly_theme(bar_fig)
                bar_fig.update_xaxes(showgrid=True, gridcolor="#F1F5F9")
                bar_fig.update_yaxes(showgrid=False)
                st.plotly_chart(bar_fig, use_container_width=True)

                st.dataframe(
                    ranked_c,
                    use_container_width=True,
                    height=420,
                    column_config={
                        "概念题材": st.column_config.TextColumn("概念题材", width="medium"),
                        "当前阶段": st.column_config.TextColumn("当前阶段", width="small"),
                        "动作桶": st.column_config.TextColumn("动作桶", width="small"),
                        "放量家数": st.column_config.NumberColumn("放量家数", format="%d"),
                        "概念成员数": st.column_config.NumberColumn("概念成员数", format="%d"),
                        "放量占比": st.column_config.NumberColumn("放量占比%", format="%.1f%%"),
                        "放量上涨": st.column_config.NumberColumn("放量上涨", format="%d"),
                        "平均放量倍数": st.column_config.NumberColumn("平均放量倍数", format="%.2fx"),
                        "平均涨跌幅": st.column_config.NumberColumn("平均涨跌幅%", format="%+.2f%%"),
                    },
                    hide_index=True,
                )
        elif show_legacy_l2_breadth_enabled():
            ind_agg = load_volume_surge_industry(
                con_id, db_path, selected_date, exclude_st=exclude_st, method=method
            )
            if ind_agg.empty:
                st.info(f"{selected_date} 暂无行业放量聚集数据")
            else:
                rank_by = st.radio(
                    "排行口径", ["放量家数", "放量占比"], horizontal=True, key="vs_ind_rank"
                )
                ranked_ind = ind_agg.sort_values(
                    [rank_by, "放量家数"], ascending=[False, False]
                ).reset_index(drop=True)
                top = ranked_ind.head(20).iloc[::-1]

                x_vals = top[rank_by]
                x_text = [f"{v:.1f}%" if rank_by == "放量占比" else f"{int(v)}" for v in x_vals]
                bar_fig = go.Figure(go.Bar(
                    x=x_vals,
                    y=top["行业"],
                    orientation="h",
                    text=x_text,
                    textposition="outside",
                    marker_color="#3B82F6",
                    hovertemplate=(
                        "%{y}<br>放量家数: %{customdata[0]} / %{customdata[1]}"
                        "<br>放量占比: %{customdata[2]:.1f}%"
                        "<br>平均放量倍数: %{customdata[3]:.2f}x"
                        "<br>平均涨跌幅: %{customdata[4]:+.2f}%<extra></extra>"
                    ),
                    customdata=top[["放量家数", "行业成员数", "放量占比", "平均放量倍数", "平均涨跌幅"]].values,
                ))
                bar_fig.update_layout(
                    height=max(360, len(top) * 26 + 60),
                    margin=dict(l=10, r=40, t=20, b=20),
                    xaxis_title="放量占比 (%)" if rank_by == "放量占比" else "放量家数",
                    yaxis_title="",
                )
                apply_plotly_theme(bar_fig)
                bar_fig.update_xaxes(showgrid=True, gridcolor="#F1F5F9")
                bar_fig.update_yaxes(showgrid=False)
                st.plotly_chart(bar_fig, use_container_width=True)

                st.dataframe(
                    ranked_ind,
                    use_container_width=True,
                    height=420,
                    column_config=_VOL_IND_COL_CFG,
                    hide_index=True,
                )
        else:
            st.info(
                "本地尚未同步 `dragon_feed` 概念数据。请前往左侧 **⚙️ 数据管理 → 同步 Dragon Feed** 后即可查看概念题材放量聚集。"
            )

    # ── Tab 3: 近 60 日放量家数与占比走势 ───────────────────────────────
    with tab_trend:
        trend = load_volume_surge_trend(
            con_id, db_path, selected_date, n_days=60, exclude_st=exclude_st, method=method
        )
        if trend.empty:
            st.info("暂无历史放量走势数据（请先执行历史回填）")
        else:
            x_dates = trend["trade_date"].astype(str)
            tfig = make_subplots(specs=[[{"secondary_y": True}]])
            tfig.add_trace(
                go.Bar(
                    x=x_dates, y=trend["surge_up"], name="放量上涨",
                    marker_color="#EF4444", opacity=0.85,
                ),
                secondary_y=False,
            )
            tfig.add_trace(
                go.Bar(
                    x=x_dates, y=trend["surge_down"], name="放量下跌/平盘",
                    marker_color="#10B981", opacity=0.85,
                ),
                secondary_y=False,
            )
            tfig.add_trace(
                go.Scatter(
                    x=x_dates, y=trend["surge_pct"], name="放量占比 (%)",
                    mode="lines+markers", line=dict(color="#3B82F6", width=2),
                    marker=dict(size=4),
                ),
                secondary_y=True,
            )
            tfig.update_layout(
                barmode="stack",
                height=420,
                margin=dict(l=10, r=10, t=30, b=10),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
                hovermode="x unified",
            )
            apply_plotly_theme(tfig)
            tfig.update_yaxes(title_text="放量家数", secondary_y=False)
            tfig.update_yaxes(title_text="全市场放量占比 (%)", showgrid=False, secondary_y=True)
            st.plotly_chart(tfig, use_container_width=True)
            st.caption("堆叠柱：当日放量上涨（红）与放量下跌/平盘（绿）家数；蓝线：放量家数占当日全市场个股比例。")

