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
    """加载 target_date 当日全市场合格个股的 49 日收盘和与 250 日高低边界快照（便于缓存复用）。

    使用独立 cursor 避免 Streamlit 并发 rerun 共享同一 DuckDB 连接时结果集串台；
    先筛选当日有有效成交的合格标的，再在 450 自然日窗口内倒序截取每只股最近 250 根 K 线
    做单遍 GROUP BY 聚合，避免对全窗口数百万行逐行计算 4 个 250 日滚动窗口函数。
    """
    cur = con.cursor()
    try:
        return cur.execute(
            """
            WITH eligible AS (
                SELECT sp.symbol
                FROM stock_pool sp
                JOIN raw_kline_daily k
                  ON k.symbol = sp.symbol
                 AND k.date   = CAST($1 AS DATE)
                WHERE (RIGHT(sp.symbol, 6) LIKE '6%' OR RIGHT(sp.symbol, 6) LIKE '0%' OR RIGHT(sp.symbol, 6) LIKE '3%')
                  AND sp.name IS NOT NULL
                  AND sp.name NOT LIKE '%ST%'
                  AND sp.name NOT LIKE '%退%'
                  AND k.volume > 0
            ),
            ranked AS (
                SELECT
                    q.symbol,
                    q.date                  AS q_date,
                    CAST(q.close AS DOUBLE) AS close_qfq,
                    CAST(q.high  AS DOUBLE) AS high_qfq,
                    CAST(q.low   AS DOUBLE) AS low_qfq,
                    ROW_NUMBER() OVER (PARTITION BY q.symbol ORDER BY q.date DESC) AS rn
                FROM v_stock_qfq q
                JOIN eligible        e ON e.symbol = q.symbol
                JOIN raw_kline_daily k ON k.symbol = q.symbol AND k.date = q.date
                WHERE k.volume > 0
                  AND q.close  > 0
                  AND k.date  >= CAST($1 AS DATE) - INTERVAL 550 DAY
                  AND k.date  <= CAST($1 AS DATE)
                  AND q.date  >= CAST($1 AS DATE) - INTERVAL 550 DAY
                  AND q.date  <= CAST($1 AS DATE)
                QUALIFY rn <= 250
            )
            SELECT
                MAX(close_qfq) FILTER (WHERE rn = 1)     AS close_t,
                COUNT(*)                                  AS bar_cnt,
                SUM(close_qfq) FILTER (WHERE rn <= 49)   AS sum49_close,
                MIN(low_qfq)                              AS llv250_incl,
                MAX(high_qfq)  FILTER (WHERE rn <= 249)  AS hhv249_incl
            FROM ranked
            GROUP BY symbol
            HAVING MAX(q_date) = CAST($1 AS DATE)
            """,
            [target_date],
        ).df()
    finally:
        cur.close()


_SNAPSHOT_REQUIRED_COLS = {"close_t", "bar_cnt", "sum49_close", "llv250_incl", "hhv249_incl"}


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
    if not gaps or snap is None or snap.empty or not _SNAPSHOT_REQUIRED_COLS.issubset(snap.columns):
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
    date_cond = "AND date <= CAST($3 AS DATE)" if end_date else ""
    base_params = [end_date] if end_date else []

    cur = con.cursor()
    try:
        for code, label in _BENCHMARK_CANDIDATES:
            cand_params = [code.lower(), code.upper()] + base_params
            try:
                df = cur.execute(
                    f"""
                    SELECT date AS trade_date, CAST(close AS DOUBLE) AS close
                    FROM raw_kline_daily
                    WHERE symbol IN ($1, $2)
                      AND close > 0
                      {date_cond}
                    ORDER BY date
                    """,
                    cand_params,
                ).df()
                if len(df) >= 20:
                    return label, _attach_forward_returns(df)
            except Exception:
                continue

        # 回退：基于 raw_basic_daily + raw_kline_daily(volume>0) 沪深非 ST 等权日涨幅合成全 A 基准净值
        try:
            date_cond_b = "AND b.date <= CAST($1 AS DATE)" if end_date else ""
            eq = cur.execute(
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
                base_params,
            ).df()
            if not eq.empty:
                eq["avg_pct"] = eq["avg_pct"].clip(-20.0, 20.0)
                eq["close"] = 1000.0 * (1.0 + eq["avg_pct"] / 100.0).cumprod()
                return "全A等权合成基准（基点1000）", _attach_forward_returns(eq[["trade_date", "close"]])
        except Exception:
            pass
    finally:
        cur.close()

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


def _norm_bench_dates(bench_df: pd.DataFrame) -> pd.DataFrame:
    """确保 bench_df 的 trade_date 为 YYYY-MM-DD 字符串，避免与 breadth_df 合并时类型不匹配。"""
    if bench_df.empty or "trade_date" not in bench_df.columns:
        return bench_df
    if pd.api.types.is_string_dtype(bench_df["trade_date"]):
        return bench_df
    out = bench_df.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"]).dt.strftime("%Y-%m-%d")
    return out


def calc_ma50_bucket_odds(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    *,
    min_eligible_250: int = 0,
    current_ma50: float | None = None,
) -> pd.DataFrame:
    """按 pct_above_ma50 划分五档历史赔率统计表，可选标记当前所在档位。"""
    if breadth_df.empty or bench_df.empty:
        return pd.DataFrame()

    b = _filter_min_eligible(breadth_df.copy(), min_eligible_250)
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    bench = _norm_bench_dates(bench_df)
    merged = b.merge(bench, on="trade_date", how="inner")
    merged = merged.dropna(subset=["pct_above_ma50"])
    if merged.empty:
        return pd.DataFrame()

    cur_v = float(current_ma50) if current_ma50 is not None and not pd.isna(current_ma50) else None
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
            is_cur = cur_v is not None and (lo <= cur_v <= hi)
        else:
            sub = merged[(merged["pct_above_ma50"] >= lo) & (merged["pct_above_ma50"] < hi)]
            is_cur = cur_v is not None and (lo <= cur_v < hi)
        s20 = sub["ret_20d"].dropna()
        s60 = sub["ret_60d"].dropna()
        rows.append(
            {
                "MA50占比档位": f"👉 {label}（当前）" if is_cur else label,
                "样本天数": int(len(sub)),
                "后20日均收益%": round(float(s20.mean()), 2) if len(s20) else None,
                "后20日胜率%": round(float((s20 > 0).mean() * 100.0), 1) if len(s20) else None,
                "后60日均收益%": round(float(s60.mean()), 2) if len(s60) else None,
                "后60日胜率%": round(float((s60 > 0).mean() * 100.0), 1) if len(s60) else None,
            }
        )
    return pd.DataFrame(rows)


def calc_first_dip_event_stats(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    *,
    threshold: float = 10.0,
    min_eligible_250: int = 0,
) -> dict:
    """按独立事件统计「首次跌破 threshold%（默认 10%）」的后 20/60 日胜率与均值。

    避免熊市连续多日停留在 10% 以下被重复计数。
    """
    empty = {
        "threshold": float(threshold),
        "event_count": 0,
        "valid_20d": 0,
        "valid_60d": 0,
        "win_rate_20d": None,
        "avg_ret_20d": None,
        "win_rate_60d": None,
        "avg_ret_60d": None,
        "loss_years_60d": [],
    }
    if breadth_df.empty or bench_df.empty:
        return empty

    b = _filter_min_eligible(breadth_df.copy(), min_eligible_250)
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    b = b.sort_values("trade_date").dropna(subset=["pct_above_ma50"]).reset_index(drop=True)
    if b.empty:
        return empty

    below = b["pct_above_ma50"] < float(threshold)
    prev_below = below.shift(1, fill_value=False)
    events = b[below & (~prev_below)].copy()
    if events.empty:
        return empty

    bench = _norm_bench_dates(bench_df)
    merged = events.merge(bench[["trade_date", "ret_20d", "ret_60d"]], on="trade_date", how="left")
    s20 = merged["ret_20d"].dropna()
    s60 = merged["ret_60d"].dropna()
    loss_rows = merged[merged["ret_60d"].notna() & (merged["ret_60d"] < 0)]
    loss_years = sorted({str(d)[:4] for d in loss_rows["trade_date"]}, reverse=True)

    return {
        "threshold": float(threshold),
        "event_count": int(len(events)),
        "valid_20d": int(len(s20)),
        "valid_60d": int(len(s60)),
        "win_rate_20d": round(float((s20 > 0).mean() * 100.0), 1) if len(s20) else None,
        "avg_ret_20d": round(float(s20.mean()), 2) if len(s20) else None,
        "win_rate_60d": round(float((s60 > 0).mean() * 100.0), 1) if len(s60) else None,
        "avg_ret_60d": round(float(s60.mean()), 2) if len(s60) else None,
        "loss_years_60d": loss_years,
    }


def calc_historical_rank(
    breadth_df: pd.DataFrame,
    target_date: str,
    *,
    min_eligible_250: int = 0,
) -> dict:
    """计算 target_date 当日 MA50 占比与 250 日 NH-NL% 在截至当日历史序列中的排位与分位。"""
    out = {
        "total_days": 0,
        "ma50_lower_days": None,
        "ma50_higher_days": None,
        "ma50_pct_rank": None,
        "nhnl_total_days": 0,
        "nhnl_lower_days": None,
        "nhnl_higher_days": None,
        "nhnl_pct_rank": None,
    }
    if breadth_df.empty:
        return out

    b = breadth_df.copy()
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    t_str = str(target_date)[:10]
    b_upto = b[b["trade_date"] <= t_str].sort_values("trade_date").reset_index(drop=True)
    if b_upto.empty:
        return out

    cur = b_upto.iloc[-1]
    if str(cur["trade_date"]) != t_str:
        return out
    pool = _filter_min_eligible(b_upto, min_eligible_250, reference_df=b)

    ma50_series = pool["pct_above_ma50"].dropna()
    if not ma50_series.empty and pd.notna(cur.get("pct_above_ma50")):
        cur_m = float(cur["pct_above_ma50"])
        lower_m = int((ma50_series < cur_m).sum())
        higher_m = int((ma50_series > cur_m).sum())
        out["total_days"] = int(len(ma50_series))
        out["ma50_lower_days"] = lower_m
        out["ma50_higher_days"] = higher_m
        out["ma50_pct_rank"] = round(lower_m * 100.0 / len(ma50_series), 1)

    nhnl_series = pool["nh_nl_250_pct"].dropna()
    if not nhnl_series.empty and pd.notna(cur.get("nh_nl_250_pct")):
        cur_n = float(cur["nh_nl_250_pct"])
        lower_n = int((nhnl_series < cur_n).sum())
        higher_n = int((nhnl_series > cur_n).sum())
        out["nhnl_total_days"] = int(len(nhnl_series))
        out["nhnl_lower_days"] = lower_n
        out["nhnl_higher_days"] = higher_n
        out["nhnl_pct_rank"] = round(lower_n * 100.0 / len(nhnl_series), 1)

    return out


def get_historical_extremes(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    *,
    col: str = "nh_nl_250_pct",
    top_n: int = 10,
    min_eligible_250: int = 0,
) -> pd.DataFrame:
    """列出历史最极端的 Top-N 交易日（按 MA50 占比或 250 日 NH-NL% 从低到高）及后 20/60 日走势。"""
    if breadth_df.empty or col not in breadth_df.columns:
        return pd.DataFrame()

    b = _filter_min_eligible(breadth_df.copy(), min_eligible_250)
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    b = b.dropna(subset=[col])
    if b.empty:
        return pd.DataFrame()

    top = b.nsmallest(int(top_n), col).copy()
    if not bench_df.empty:
        bench = _norm_bench_dates(bench_df)
        top = top.merge(bench[["trade_date", "ret_20d", "ret_60d"]], on="trade_date", how="left")
    else:
        top["ret_20d"] = np.nan
        top["ret_60d"] = np.nan

    return pd.DataFrame(
        {
            "日期": top["trade_date"].values,
            "MA50占比%": top["pct_above_ma50"].round(1).values,
            "250日NH-NL%": top["nh_nl_250_pct"].round(1).values,
            "新高/新低": [
                f"{int(nh or 0)} / {int(nl or 0)}"
                for nh, nl in zip(
                    top["nh250_count"].fillna(0) if "nh250_count" in top.columns else [0] * len(top),
                    top["nl250_count"].fillna(0) if "nl250_count" in top.columns else [0] * len(top),
                )
            ],
            "后20日%": top["ret_20d"].round(2).values,
            "后60日%": top["ret_60d"].round(2).values,
        }
    )


def calc_extreme_episodes(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    *,
    mode: str = "double_3d",
    gap_merge_days: int = 5,
    cfg: dict | None = None,
    min_eligible_250: int = 0,
) -> pd.DataFrame:
    """将连续（或间隔 <= gap_merge_days 个交易日）的极值交易日归并为独立历史极值段。

    Args:
        mode: "double_3d"（3日滚动双破）| "double_same"（同日双破）| "ma50_low"（单指标 MA50 < 极值线）
    """
    if breadth_df.empty:
        return pd.DataFrame()

    c = {**DEFAULT_RADAR_CFG, **(cfg or {})}
    b = _filter_min_eligible(breadth_df.copy(), min_eligible_250)
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    b = b.sort_values("trade_date").reset_index(drop=True)
    if b.empty:
        return pd.DataFrame()

    same_s = (
        b["is_double_break_same"].fillna(0).astype(int) == 1
        if "is_double_break_same" in b.columns
        else pd.Series(False, index=b.index)
    )
    d3_s = (
        b["is_double_break_3d"].fillna(0).astype(int) == 1
        if "is_double_break_3d" in b.columns
        else pd.Series(False, index=b.index)
    )

    if mode == "double_same":
        flag = same_s
    elif mode == "ma50_low":
        flag = b["pct_above_ma50"].notna() & (b["pct_above_ma50"] < float(c["ma50_extreme_low"]))
    else:
        flag = d3_s | same_s

    hit_idx = np.flatnonzero(flag.to_numpy())
    if hit_idx.size == 0:
        return pd.DataFrame()

    # 将交易日序号间隔 <= gap_merge_days 的触发点归入同一段
    episodes: list[list[int]] = [[int(hit_idx[0])]]
    for idx_pos in hit_idx[1:]:
        if int(idx_pos) - episodes[-1][-1] <= int(gap_merge_days):
            episodes[-1].append(int(idx_pos))
        else:
            episodes.append([int(idx_pos)])

    ret_lookup: dict[str, tuple[float | None, float | None, float | None]] = {}
    if not bench_df.empty:
        bench = _norm_bench_dates(bench_df)
        r10_col = bench["ret_10d"] if "ret_10d" in bench.columns else pd.Series(np.nan, index=bench.index)
        r20_col = bench["ret_20d"] if "ret_20d" in bench.columns else pd.Series(np.nan, index=bench.index)
        r60_col = bench["ret_60d"] if "ret_60d" in bench.columns else pd.Series(np.nan, index=bench.index)
        for d, v10, v20, v60 in zip(bench["trade_date"], r10_col, r20_col, r60_col):
            ret_lookup[str(d)[:10]] = (
                None if pd.isna(v10) else round(float(v10), 2),
                None if pd.isna(v20) else round(float(v20), 2),
                None if pd.isna(v60) else round(float(v60), 2),
            )

    rows: list[dict] = []
    for ep in episodes:
        seg = b.iloc[ep[0] : ep[-1] + 1]
        start_d = str(seg["trade_date"].iloc[0])
        end_d = str(seg["trade_date"].iloc[-1])
        span_days = int(ep[-1] - ep[0] + 1)
        min_ma50 = seg["pct_above_ma50"].min()
        min_nhnl = seg["nh_nl_250_pct"].min()
        has_same = bool(same_s.iloc[ep[0] : ep[-1] + 1].any())
        r10, r20, r60 = ret_lookup.get(start_d, (None, None, None))
        rows.append(
            {
                "起始日": start_d,
                "结束日": end_d,
                "持续天数": span_days,
                "MA50最低%": round(float(min_ma50), 1) if pd.notna(min_ma50) else None,
                "NH-NL最低%": round(float(min_nhnl), 1) if pd.notna(min_nhnl) else None,
                "含同日双破": "是" if has_same else "否",
                "后10日%": r10,
                "后20日%": r20,
                "后60日%": r60,
            }
        )

    return pd.DataFrame(rows).iloc[::-1].reset_index(drop=True)


def detect_panic_divergence(
    breadth_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    target_date: str,
    *,
    lookback_days: int = 60,
    min_gap_days: int = 5,
    min_nhnl_shallow_pct: float = 5.0,
    panic_ceiling: float = -20.0,
) -> dict | None:
    """检测「价格创新低（或二次探底）、恐慌不创新低」的双底右侧背离特征。

    判定口径（复刻 2008-09-18 vs 2008-10-28 1664 双底结构）：
    1. target_date 当日具备有效基准收盘价与 250 日 NH-NL%，且收盘创近 lookback_days 日新低（或距前低 <= 0.5% 二次探底）；
    2. 在至少 min_gap_days 个交易日之前曾出现过显著恐慌谷底（nh_nl_250_pct <= panic_ceiling）；
    3. 当日 nh_nl_250_pct 仍 < 0，但较该前低谷底明显变浅（差值 >= min_nhnl_shallow_pct 个百分点）。
    """
    if breadth_df.empty or bench_df.empty:
        return None

    b = breadth_df[["trade_date", "nh_nl_250_pct", "pct_above_ma50"]].copy()
    b["trade_date"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
    bench = _norm_bench_dates(bench_df)
    m = b.merge(bench[["trade_date", "close"]], on="trade_date", how="inner")
    m = m.sort_values("trade_date").dropna(subset=["close", "nh_nl_250_pct"]).reset_index(drop=True)

    t_str = str(target_date)[:10]
    m_upto = m[m["trade_date"] <= t_str].tail(int(lookback_days)).reset_index(drop=True)
    if len(m_upto) <= int(min_gap_days) + 1:
        return None

    cur = m_upto.iloc[-1]
    if str(cur["trade_date"]) != t_str:
        return None
    prior = m_upto.iloc[: -int(min_gap_days)]
    if prior.empty:
        return None

    cur_close = float(cur["close"])
    cur_nhnl = float(cur["nh_nl_250_pct"])
    price_low_idx = int(prior["close"].idxmin())
    price_low_row = prior.loc[price_low_idx]
    prior_min_close = float(price_low_row["close"])
    if prior_min_close <= 0:
        return None

    # 条件 1：价格创新低或二次探底（<= 前低 * 1.005）
    if cur_close > prior_min_close * 1.005:
        return None

    # 条件 2：前期存在显著恐慌谷底
    trough_idx = int(prior["nh_nl_250_pct"].idxmin())
    trough = prior.loc[trough_idx]
    prior_nhnl = float(trough["nh_nl_250_pct"])
    if prior_nhnl > float(panic_ceiling):
        return None

    # 条件 3：当前仍处于弱势区（< 0）但恐慌显著变浅（>= min_nhnl_shallow_pct）
    shallow_diff = cur_nhnl - prior_nhnl
    if cur_nhnl >= 0.0 or shallow_diff < float(min_nhnl_shallow_pct):
        return None

    return {
        "cur_date": str(cur["trade_date"]),
        "cur_close": round(cur_close, 2),
        "cur_nhnl": round(cur_nhnl, 1),
        "prior_date": str(trough["trade_date"]),
        "prior_close": round(float(trough["close"]), 2),
        "prior_price_low_date": str(price_low_row["trade_date"]),
        "prior_price_low_close": round(prior_min_close, 2),
        "prior_nhnl": round(prior_nhnl, 1),
        "shallow_diff": round(shallow_diff, 1),
        "is_price_new_low": cur_close <= prior_min_close,
    }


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


def load_dual_pioneer_pools(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    *,
    db_path: str | None = None,
    feed_dir: str | None = None,
    lookback_days: int = 20,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """加载择时雷达「新老双先手池」（依赖 dragon-engine Feed，缺失时返回空 DataFrame）：

    - 池 A（老主线休眠二波池）：近 lookback_days 个交易日内曾进入 BREAKOUT/FERMENT/CLIMAX、
      当日未处于 VETO/EBB/AFTERSHOCK，且核心/归属股触发 PULLBACK 族信号的标的；
    - 池 B（冰点逆势新破局池）：wave_num = 1 且 stage IN ('CHAOS', 'BREAKOUT') 且非 VETO，
      并触发 pocket_pivot / strong_new_entry / monthly_reversal 的新周期先锋。
    """
    from core.dragon_feed import open_dragon_cursor

    t_str = str(target_date)[:10]
    empty_cols = [
        "代码", "名称", "主线题材", "题材阶段", "动作桶",
        "角色", "触发形态", "RPS120", "涨幅%", "可买性", "说明",
    ]
    _day_enriched_cte = """
        home_day AS (
            SELECT
                RIGHT(CAST(symbol AS VARCHAR), 6) AS code6,
                home_theme
            FROM dragon_stock_home_themes
            WHERE trade_date = CAST($1 AS DATE)
              AND TRIM(COALESCE(home_theme, '')) != ''
              AND COALESCE(home_share, 1.0) >= 0.35
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY RIGHT(CAST(symbol AS VARCHAR), 6)
                ORDER BY home_theme ASC
            ) = 1
        ),
        best_member_day AS (
            SELECT
                RIGHT(CAST(m.symbol AS VARCHAR), 6) AS code6,
                m.theme,
                m.role,
                m.action_bucket AS member_bucket,
                m.action_score,
                m.buyability,
                m.is_vetoed
            FROM dragon_theme_members m
            LEFT JOIN home_day h
                   ON h.code6 = RIGHT(CAST(m.symbol AS VARCHAR), 6)
            WHERE m.trade_date = CAST($1 AS DATE)
              AND (
                  TRIM(COALESCE(m.role, '')) != ''
                  OR m.action_score IS NOT NULL
                  OR COALESCE(m.is_vetoed, FALSE) = TRUE
                  OR TRIM(COALESCE(m.veto_code, '')) != ''
              )
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY RIGHT(CAST(m.symbol AS VARCHAR), 6)
                ORDER BY
                    CASE WHEN UPPER(COALESCE(m.role, '')) = 'LONE_WOLF' THEN 1 ELSE 0 END ASC,
                    CASE WHEN h.home_theme IS NOT NULL AND m.theme = h.home_theme THEN 0 ELSE 1 END ASC,
                    COALESCE(m.action_score, -1.0) DESC,
                    m.theme ASC
            ) = 1
        ),
        day_enriched AS (
            SELECT
                s.symbol,
                s.name,
                s.strategy,
                s.rps120,
                s.change_pct,
                s.signal_note,
                COALESCE(m.theme, h.home_theme) AS primary_theme,
                m.role AS dragon_role,
                m.action_score AS dragon_action_score,
                m.buyability AS dragon_buyability,
                COALESCE(m.is_vetoed, FALSE) AS dragon_is_vetoed,
                c.stage AS theme_stage,
                c.stage_cn AS theme_stage_cn,
                COALESCE(c.action_bucket, m.member_bucket, 'UNMAPPED') AS action_bucket,
                c.wave_num AS theme_wave_num
            FROM strategy_signals_daily s
            LEFT JOIN dragon_stock_home_themes h
                   ON h.trade_date = CAST($1 AS DATE)
                  AND RIGHT(CAST(h.symbol AS VARCHAR), 6) = RIGHT(CAST(s.symbol AS VARCHAR), 6)
            LEFT JOIN best_member_day m
                   ON m.code6 = RIGHT(CAST(s.symbol AS VARCHAR), 6)
            LEFT JOIN dragon_theme_cycle c
                   ON c.trade_date = CAST($1 AS DATE)
                  AND c.theme = COALESCE(m.theme, h.home_theme)
            WHERE s.trade_date = CAST($1 AS DATE)
        )
    """
    with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
        try:
            has_feed = cur.execute("SELECT 1 FROM dragon_theme_cycle LIMIT 1").fetchone() is not None
        except Exception:
            has_feed = False
        if not has_feed:
            return pd.DataFrame(columns=empty_cols), pd.DataFrame(columns=empty_cols)

        try:
            pool_a = cur.execute(
                f"""
                WITH recent_dates AS (
                    SELECT DISTINCT trade_date
                    FROM dragon_theme_cycle
                    WHERE trade_date <= CAST($1 AS DATE)
                    ORDER BY trade_date DESC
                    LIMIT $2
                ),
                old_leaders AS (
                    SELECT DISTINCT c.theme
                    FROM dragon_theme_cycle c
                    JOIN recent_dates rd ON rd.trade_date = c.trade_date
                    WHERE c.trade_date < CAST($1 AS DATE)
                      AND c.stage IN ('BREAKOUT', 'FERMENT', 'CLIMAX')
                ),
                {_day_enriched_cte}
                SELECT
                    e.symbol                                   AS "代码",
                    e.name                                     AS "名称",
                    e.primary_theme                            AS "主线题材",
                    COALESCE(e.theme_stage_cn, e.theme_stage)  AS "题材阶段",
                    e.action_bucket                            AS "动作桶",
                    COALESCE(e.dragon_role, '')                AS "角色",
                    e.strategy                                 AS "触发形态",
                    ROUND(e.rps120, 1)                         AS "RPS120",
                    ROUND(e.change_pct, 2)                     AS "涨幅%",
                    COALESCE(e.dragon_buyability, '')          AS "可买性",
                    COALESCE(e.signal_note, '')                AS "说明"
                FROM day_enriched e
                JOIN old_leaders ol ON ol.theme = e.primary_theme
                WHERE e.strategy IN ('rps_pullback', 'vcp_contraction', 'high_tight_flag', 'midterm_adjust')
                  AND COALESCE(e.theme_stage, '') NOT IN ('EBB', 'AFTERSHOCK')
                  AND e.action_bucket != 'VETO'
                  AND COALESCE(e.dragon_is_vetoed, FALSE) = FALSE
                ORDER BY
                    CASE WHEN e.dragon_role IN ('SPACE_DRAGON', 'CAPACITY_CORE', 'TREND_CORE') THEN 0 ELSE 1 END,
                    COALESCE(e.dragon_action_score, 0.0) DESC,
                    COALESCE(e.rps120, 0.0) DESC,
                    e.symbol ASC,
                    e.strategy ASC
                LIMIT 30
                """,
                [t_str, int(lookback_days) + 1],
            ).df()
        except Exception:
            pool_a = pd.DataFrame(columns=empty_cols)

        try:
            pool_b = cur.execute(
                f"""
                WITH {_day_enriched_cte}
                SELECT
                    e.symbol                                   AS "代码",
                    e.name                                     AS "名称",
                    e.primary_theme                            AS "主线题材",
                    COALESCE(e.theme_stage_cn, e.theme_stage)  AS "题材阶段",
                    e.action_bucket                            AS "动作桶",
                    COALESCE(e.dragon_role, '')                AS "角色",
                    e.strategy                                 AS "触发形态",
                    ROUND(e.rps120, 1)                         AS "RPS120",
                    ROUND(e.change_pct, 2)                     AS "涨幅%",
                    COALESCE(e.dragon_buyability, '')          AS "可买性",
                    COALESCE(e.signal_note, '')                AS "说明"
                FROM day_enriched e
                WHERE COALESCE(e.theme_wave_num, 0) = 1
                  AND e.theme_stage IN ('CHAOS', 'BREAKOUT')
                  AND e.action_bucket != 'VETO'
                  AND e.strategy IN ('pocket_pivot', 'strong_new_entry', 'monthly_reversal')
                  AND COALESCE(e.dragon_is_vetoed, FALSE) = FALSE
                ORDER BY
                    COALESCE(e.dragon_action_score, 0.0) DESC,
                    COALESCE(e.rps120, 0.0) DESC,
                    e.symbol ASC,
                    e.strategy ASC
                LIMIT 30
                """,
                [t_str],
            ).df()
        except Exception:
            pool_b = pd.DataFrame(columns=empty_cols)

    return pool_a, pool_b

