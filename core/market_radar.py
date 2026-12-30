"""全市场择时雷达分析工具（次日低开缓冲推演、五档历史赔率、Top-5 相似日检索）。

均基于只读查询与内存聚合，无需额外落库表，供 Streamlit 看板与单元测试共同调用。
"""
from __future__ import annotations

from typing import Iterable

import duckdb
import numpy as np
import pandas as pd

DEFAULT_RADAR_CFG: dict = {
    "history_start_date": "2005-01-01",
    "min_eligible_250": 500,
    "ma50_extreme_low": 5.0,
    "ma50_value_zone": 10.0,
    "ma50_overheat": 75.0,
    "ma50_extreme_hot": 90.0,
    "nh_nl_extreme_low": -50.0,
    "nh_nl_reversal_jump": 15.0,
    "gap_scenarios_pct": [-1.5, -2.5, -3.5],
}

# 优先检索的本地宽基指数候选（大小写不敏感匹配）
_BENCHMARK_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("sz399106", "深证综指 (sz399106)"),
    ("sh000001", "上证指数 (sh000001)"),
    ("sh000985", "中证全指 (sh000985)"),
    ("sh000300", "沪深300 (sh000300)"),
)


def classify_radar_regime(row: dict | pd.Series, cfg: dict | None = None) -> tuple[str, str, str]:
    """根据当日 market_breadth_daily 记录输出市场所处择时状态。

    Returns:
        (badge_text, level, description)
        level ∈ {"extreme_low", "reversal", "low", "neutral", "overheat", "extreme_hot"}
    """
    c = {**DEFAULT_RADAR_CFG, **(cfg or {})}
    ma50 = row.get("pct_above_ma50")
    nh_nl = row.get("nh_nl_250_pct")
    delta1d = row.get("nh_nl_250_delta1d")
    db_same = int(row.get("is_double_break_same") or 0)
    db_3d = int(row.get("is_double_break_3d") or 0)

    if ma50 is None or pd.isna(ma50):
        return ("数据不足", "neutral", "上市满 50 日有效样本不足，暂无法判定市场状态。")

    ma50_f = float(ma50)
    nh_nl_f = float(nh_nl) if nh_nl is not None and not pd.isna(nh_nl) else None
    delta_f = float(delta1d) if delta1d is not None and not pd.isna(delta1d) else None

    # 极值区右侧暴力修复优先提示
    if (
        delta_f is not None
        and delta_f >= float(c["nh_nl_reversal_jump"])
        and (db_3d == 1 or ma50_f < float(c["ma50_value_zone"]) or (nh_nl_f is not None and nh_nl_f < -20.0))
    ):
        return (
            "🚀 极值区暴力修复确认",
            "reversal",
            f"250日净新高占比单日大幅修复 {delta_f:+.1f}pct（≥+{c['nh_nl_reversal_jump']:g}%），"
            "右侧冰点反转特征明显，可重点跟踪领涨主线与口袋支点买点。",
        )

    if db_same == 1:
        return (
            "🔴 同日双破极值共振（猎底区）",
            "extreme_low",
            f"MA50 占比 {ma50_f:.1f}% < {c['ma50_extreme_low']:g}% 且 250日 NH-NL% {nh_nl_f:.1f}% < {c['nh_nl_extreme_low']:g}%，"
            "全历史罕见双极值恐慌冰点，中线赔率极高。",
        )

    if db_3d == 1:
        return (
            "🟠 3日滚动双破共振（冰点区）",
            "extreme_low",
            f"近 3 个交易日内先后跌破 MA50<{c['ma50_extreme_low']:g}% 与 NH-NL%<{c['nh_nl_extreme_low']:g}%，"
            "密切关注次日净新高单日大幅修复信号。",
        )

    if ma50_f < float(c["ma50_value_zone"]) or (nh_nl_f is not None and nh_nl_f < float(c["nh_nl_extreme_low"])):
        reasons = []
        if ma50_f < float(c["ma50_value_zone"]):
            reasons.append(f"MA50 占比 {ma50_f:.1f}% < {c['ma50_value_zone']:g}%")
        if nh_nl_f is not None and nh_nl_f < float(c["nh_nl_extreme_low"]):
            reasons.append(f"250日 NH-NL% {nh_nl_f:.1f}% < {c['nh_nl_extreme_low']:g}%")
        return (
            "🟡 单指标高赔率极低区",
            "low",
            f"当前触发 {' 且 '.join(reasons)}，"
            "市场处于左侧深跌/筑底区间，可分批观察强势抗跌主线。",
        )

    if ma50_f >= float(c["ma50_extreme_hot"]):
        return (
            "🔥 极度过热区",
            "extreme_hot",
            f"MA50 占比高达 {ma50_f:.1f}%（≥ {c['ma50_extreme_hot']:g}%），"
            "短期一致看多过度拥挤，严控追高仓位、防范获利回吐。",
        )

    if ma50_f > float(c["ma50_overheat"]):
        return (
            "⚠️ 过热警戒区",
            "overheat",
            f"MA50 占比 {ma50_f:.1f}%（> {c['ma50_overheat']:g}%），"
            "多头情绪偏热，只做核心主线回踩买点，警惕高位分歧。",
        )

    if ma50_f < 25.0:
        return (
            "🔵 低位蓄势区",
            "low",
            f"MA50 占比 {ma50_f:.1f}%（10%~25% 低位区间），市场整体偏弱但已具备结构性修复机会。",
        )

    return (
        "🟢 常态多头/震荡区",
        "neutral",
        f"MA50 占比 {ma50_f:.1f}% 处于常态健康区间（25%~{c['ma50_overheat']:g}%），适合按右侧趋势与低风险买点精选个股。",
    )


def load_gap_stress_snapshot(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
) -> pd.DataFrame:
    """加载 target_date 当日全市场合格个股的 49 日收盘和与 250 日高低边界快照（便于缓存复用）。"""
    return con.execute(
        """
        WITH stock_hist AS (
            SELECT
                q.date                                                                   AS trade_date,
                q.symbol,
                CAST(q.close AS DOUBLE)                                                  AS close_t,
                ROW_NUMBER() OVER w                                                      AS bar_cnt,
                SUM(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 48  PRECEDING AND CURRENT ROW) AS sum49_close,
                MIN(CAST(q.low   AS DOUBLE)) OVER (w ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS llv250_incl,
                MAX(CAST(q.high  AS DOUBLE)) OVER (w ROWS BETWEEN 248 PRECEDING AND CURRENT ROW) AS hhv249_incl
            FROM v_stock_qfq q
            JOIN stock_pool      sp ON sp.symbol = q.symbol
            JOIN raw_kline_daily k  ON k.symbol  = q.symbol AND k.date = q.date
            WHERE (RIGHT(sp.symbol, 6) LIKE '6%' OR RIGHT(sp.symbol, 6) LIKE '0%' OR RIGHT(sp.symbol, 6) LIKE '3%')
              AND sp.name IS NOT NULL
              AND sp.name NOT LIKE '%ST%'
              AND sp.name NOT LIKE '%退%'
              AND k.volume > 0
              AND q.close  > 0
              AND q.date  <= CAST($1 AS DATE)
            WINDOW w AS (PARTITION BY q.symbol ORDER BY q.date)
        )
        SELECT close_t, bar_cnt, sum49_close, llv250_incl, hhv249_incl
        FROM stock_hist
        WHERE trade_date = CAST($1 AS DATE)
        """,
        [target_date],
    ).df()


def eval_gap_stress_from_snapshot(
    snap: pd.DataFrame,
    gap_pcts: Iterable[float] = (-1.5, -2.5, -3.5),
    cfg: dict | None = None,
) -> pd.DataFrame:
    """纯 NumPy 毫秒级推演次日不同低开幅度下的 MA50 占比与 250 日 NH-NL%。"""
    c = {**DEFAULT_RADAR_CFG, **(cfg or {})}
    ma50_low = float(c["ma50_extreme_low"])
    nh_nl_low = float(c["nh_nl_extreme_low"])

    gaps = [float(g) for g in gap_pcts]
    if not gaps or snap is None or snap.empty:
        return pd.DataFrame()

    close_t = snap["close_t"].to_numpy(dtype=float)
    bar_cnt = snap["bar_cnt"].to_numpy(dtype=np.int64)
    ma49_today = snap["sum49_close"].to_numpy(dtype=float) / 49.0
    llv250_incl = snap["llv250_incl"].to_numpy(dtype=float)
    hhv249_incl = snap["hhv249_incl"].to_numpy(dtype=float)

    mask_ma50 = bar_cnt >= 49
    mask_250 = bar_cnt >= 250
    denom_ma50 = int(mask_ma50.sum())
    denom_250 = int(mask_250.sum())

    rows: list[dict] = []
    for g in gaps:
        c_next = close_t * (1.0 + g / 100.0)
        above_ma50 = int(np.sum(mask_ma50 & (c_next > ma49_today)))
        nh250 = int(np.sum(mask_250 & (c_next >= hhv249_incl)))
        nl250 = int(np.sum(mask_250 & (c_next < llv250_incl)))

        pct_ma50 = (above_ma50 * 100.0 / denom_ma50) if denom_ma50 > 0 else np.nan
        nh_nl_pct = ((nh250 - nl250) * 100.0 / denom_250) if denom_250 > 0 else np.nan

        if denom_ma50 > 0 and denom_250 > 0 and pct_ma50 < ma50_low and nh_nl_pct < nh_nl_low:
            trigger = "🔴 触发双破"
        elif denom_ma50 > 0 and pct_ma50 < ma50_low:
            trigger = "🟡 破 MA50 极值"
        elif denom_250 > 0 and nh_nl_pct < nh_nl_low:
            trigger = "🟡 破 NH-NL 极值"
        else:
            trigger = "未触发极值"

        rows.append(
            {
                "gap_pct": g,
                "假设涨跌幅": f"{g:+.1f}%",
                "eligible_ma50": denom_ma50,
                "above_ma50_count": above_ma50,
                "预估MA50占比%": round(pct_ma50, 2) if not np.isnan(pct_ma50) else None,
                "eligible_250": denom_250,
                "nh250_count": nh250,
                "nl250_count": nl250,
                "预估250日NH-NL%": round(nh_nl_pct, 2) if not np.isnan(nh_nl_pct) else None,
                "极值触发预判": trigger,
            }
        )

    return pd.DataFrame(rows)


def calc_next_day_gap_stress(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    gap_pcts: Iterable[float] = (-1.5, -2.5, -3.5),
    cfg: dict | None = None,
) -> pd.DataFrame:
    """盘后“次日低开缓冲分布压力推演”精确聚合查询。

    利用恒等式：
      c_next > (sum49_close + c_next) / 50  <==>  c_next > sum49_close / 49.0
    其中 sum49_close 为含 target_date 在内最近 49 根收盘价之和；
    bar_cnt >= 49 精确对应次日 bar_cnt >= 50；
    bar_cnt >= 250 精确对应次日 bar_cnt > 250；
    c_next < llv250_incl_today 精确对应次日 low < prev_llv250；
    c_next >= hhv249_incl_today 精确对应次日 high >= hhv250。
    """
    gaps = [float(g) for g in gap_pcts]
    if not gaps:
        return pd.DataFrame()
    snap = load_gap_stress_snapshot(con, target_date)
    return eval_gap_stress_from_snapshot(snap, gap_pcts=gaps, cfg=cfg)


def load_benchmark_series(
    con: duckdb.DuckDBPyConnection,
    end_date: str | None = None,
) -> tuple[str, pd.DataFrame]:
    """加载大盘基准收盘与后 5/10/20/60 日前瞻收益率。

    优先从 raw_kline_daily 匹配宽基指数（sz399106/sh000001/sh000985/sh000300）；
    若本地未同步指数 K 线，自动回退到沪深非 ST 有成交个股等权全 A 合成净值（基点 1000）。
    """
    date_cond = "AND date <= CAST($1 AS DATE)" if end_date else ""
    params = [end_date] if end_date else []

    for code, label in _BENCHMARK_CANDIDATES:
        try:
            df = con.execute(
                f"""
                SELECT date AS trade_date, CAST(close AS DOUBLE) AS close
                FROM raw_kline_daily
                WHERE LOWER(symbol) = '{code}'
                  AND close > 0
                  {date_cond}
                ORDER BY date
                """,
                params,
            ).df()
            if len(df) >= 20:
                return label, _attach_forward_returns(df)
        except Exception:
            continue

    # 回退：基于 raw_basic_daily + raw_kline_daily(volume>0) 沪深非 ST 等权日涨幅合成全 A 基准净值
    try:
        date_cond_b = "AND b.date <= CAST($1 AS DATE)" if end_date else ""
        eq = con.execute(
            f"""
            SELECT
                b.date AS trade_date,
                AVG(CAST(b.change_pct AS DOUBLE)) AS avg_pct
            FROM raw_basic_daily b
            JOIN stock_pool sp ON sp.symbol = b.symbol
            JOIN raw_kline_daily k ON k.symbol = b.symbol AND k.date = b.date
            WHERE (RIGHT(sp.symbol, 6) LIKE '6%' OR RIGHT(sp.symbol, 6) LIKE '0%' OR RIGHT(sp.symbol, 6) LIKE '3%')
              AND sp.name IS NOT NULL
              AND sp.name NOT LIKE '%ST%'
              AND sp.name NOT LIKE '%退%'
              AND k.volume > 0
              AND b.change_pct IS NOT NULL
              {date_cond_b}
            GROUP BY b.date
            ORDER BY b.date
            """,
            params,
        ).df()
        if not eq.empty:
            eq["avg_pct"] = eq["avg_pct"].clip(-20.0, 20.0)
            eq["close"] = 1000.0 * (1.0 + eq["avg_pct"] / 100.0).cumprod()
            return "全A等权合成基准（基点1000）", _attach_forward_returns(eq[["trade_date", "close"]])
    except Exception:
        pass

    return "无基准数据", pd.DataFrame(columns=["trade_date", "close", "ret_5d", "ret_10d", "ret_20d", "ret_60d"])


def _attach_forward_returns(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"]).dt.strftime("%Y-%m-%d")
    out = out.sort_values("trade_date").drop_duplicates("trade_date").reset_index(drop=True)
    cl = out["close"].astype(float)
    for n in (5, 10, 20, 60):
        out[f"ret_{n}d"] = (cl.shift(-n) / cl - 1.0) * 100.0
    return out


def _filter_min_eligible(
    df: pd.DataFrame,
    min_eligible_250: int,
    *,
    reference_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """过滤早期小样本交易日。

    依据 reference_df（默认 df 本身）判断当前库是否属于全市场量级（存在 >= min_eligible_250 的行）；
    若属于全市场库则严格过滤，绝不回退泄漏古早小样本行；若整个库为精简测试库则宽容保留。
    """
    if min_eligible_250 <= 0 or "eligible_250_total" not in df.columns:
        return df
    ref = reference_df if reference_df is not None else df
    if "eligible_250_total" not in ref.columns:
        return df
    if not (ref["eligible_250_total"].fillna(0) >= int(min_eligible_250)).any():
        return df
    return df[df["eligible_250_total"].fillna(0) >= int(min_eligible_250)]


def calc_ma50_bucket_odds(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    *,
    min_eligible_250: int = 0,
) -> pd.DataFrame:
    """按 pct_above_ma50 划分五档历史赔率统计表。"""
    if breadth_df.empty or bench_df.empty:
        return pd.DataFrame()

    b = _filter_min_eligible(breadth_df.copy(), min_eligible_250)
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    merged = b.merge(bench_df, on="trade_date", how="inner")
    merged = merged.dropna(subset=["pct_above_ma50"])
    if merged.empty:
        return pd.DataFrame()

    buckets = [
        ("[0, 10%) 极低高赔率", 0.0, 10.0, False),
        ("[10%, 25%) 低位区", 10.0, 25.0, False),
        ("[25%, 60%) 中性震荡", 25.0, 60.0, False),
        ("[60%, 90%) 偏热区", 60.0, 90.0, False),
        ("[90%, 100%] 极度过热", 90.0, 100.0, True),
    ]
    rows: list[dict] = []
    for label, lo, hi, incl_hi in buckets:
        if incl_hi:
            sub = merged[(merged["pct_above_ma50"] >= lo) & (merged["pct_above_ma50"] <= hi)]
        else:
            sub = merged[(merged["pct_above_ma50"] >= lo) & (merged["pct_above_ma50"] < hi)]
        s20 = sub["ret_20d"].dropna()
        s60 = sub["ret_60d"].dropna()
        rows.append(
            {
                "MA50占比档位": label,
                "样本天数": int(len(sub)),
                "后20日均收益%": round(float(s20.mean()), 2) if len(s20) else None,
                "后20日胜率%": round(float((s20 > 0).mean() * 100.0), 1) if len(s20) else None,
                "后60日均收益%": round(float(s60.mean()), 2) if len(s60) else None,
                "后60日胜率%": round(float((s60 > 0).mean() * 100.0), 1) if len(s60) else None,
            }
        )
    return pd.DataFrame(rows)


def find_similar_history_days(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    target_date: str,
    *,
    top_n: int = 5,
    exclude_recent: int = 15,
    min_eligible_250: int = 0,
) -> pd.DataFrame:
    """基于 (MA50占比, 250日NH-NL%, 近5日NH-NL变化) 标准化欧氏距离检索 Top-N 历史相似日。"""
    if breadth_df.empty:
        return pd.DataFrame()

    b = breadth_df.copy()
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    b = b.sort_values("trade_date").reset_index(drop=True)
    b["nh_nl_delta5d"] = b["nh_nl_250_pct"] - b["nh_nl_250_pct"].shift(5)

    cur_matches = b.index[b["trade_date"] == str(target_date)[:10]].tolist()
    if not cur_matches:
        return pd.DataFrame()
    cur_idx = cur_matches[-1]
    cur = b.iloc[cur_idx]
    if pd.isna(cur["pct_above_ma50"]) or pd.isna(cur["nh_nl_250_pct"]):
        return pd.DataFrame()

    # 排除目标日及近 exclude_recent 个交易日重叠样本，并按全库量级严格过滤早期小样本交易日
    cutoff_idx = cur_idx - int(exclude_recent)
    if cutoff_idx <= 0:
        return pd.DataFrame()
    hist = b.iloc[:cutoff_idx].dropna(subset=["pct_above_ma50", "nh_nl_250_pct"]).copy()
    hist = _filter_min_eligible(hist, min_eligible_250, reference_df=b)
    if hist.empty:
        return pd.DataFrame()

    d_ma50 = (hist["pct_above_ma50"] - float(cur["pct_above_ma50"])) / 10.0
    d_nhnl = (hist["nh_nl_250_pct"] - float(cur["nh_nl_250_pct"])) / 20.0
    if pd.notna(cur["nh_nl_delta5d"]):
        d_d5 = (hist["nh_nl_delta5d"].fillna(float(cur["nh_nl_delta5d"])) - float(cur["nh_nl_delta5d"])) / 15.0
        hist["dist"] = d_ma50 ** 2 + d_nhnl ** 2 + 0.5 * (d_d5 ** 2)
    else:
        hist["dist"] = d_ma50 ** 2 + d_nhnl ** 2

    top = hist.nsmallest(int(top_n), "dist").copy()
    if not bench_df.empty:
        top = top.merge(bench_df[["trade_date", "ret_5d", "ret_10d", "ret_20d", "ret_60d"]], on="trade_date", how="left")
    else:
        for col in ("ret_5d", "ret_10d", "ret_20d", "ret_60d"):
            top[col] = np.nan

    return pd.DataFrame(
        {
            "历史相似日": top["trade_date"].values,
            "MA50占比%": top["pct_above_ma50"].round(1).values,
            "250日NH-NL%": top["nh_nl_250_pct"].round(1).values,
            "距离": top["dist"].round(2).values,
            "后5日%": top["ret_5d"].round(2).values,
            "后10日%": top["ret_10d"].round(2).values,
            "后20日%": top["ret_20d"].round(2).values,
            "后60日%": top["ret_60d"].round(2).values,
        }
    )
