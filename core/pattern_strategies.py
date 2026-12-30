"""技术形态选股策略引擎（整合自 Sequoia-X 的 K 线形态策略 + 口袋支点/回踩年线）。

基于 MyStock 本地 DuckDB（v_stock_qfq 前复权 OHLC + raw_kline_daily 量额 + stock_pool，
自动排除 ST/退市整理股与无成交日），一条向量化 SQL 扫出全部 8 个策略信号并落库到
strategy_signals_daily。

策略清单：
  - turtle             海龟突破：20日新高 + 成交额过亿 + 实体阳线且真涨
  - ma_volume          均线放量：MA5 上穿 MA20 + 当日成交量 > 20日均量 × 1.5
  - high_tight_flag    高窄旗形：40日涨幅 > 60% + 10日振幅 < 15% + 回撤不超20% + 缩量 < 前20日均量60%
  - limit_up_shakeout  涨停洗盘：昨日涨停(≥9.5%) + 今日收阴 + 量 > 昨2倍 + 最低价不破昨收
  - uptrend_limit_down 上升跌停：昨日 MA20 > MA60 + 今日跌停(≤-9.5%) + 量 > 20日均量2倍
  - rps_breakout       RPS 突破：RPS120 ≥ 90 + 收盘价 ≥ 120日最高价 × 90%
  - pocket_pivot       口袋支点：真涨阳线(≥3%) + 成交量 > 前10日最大阴量（前10日全阳不触发）+ 贴近 MA10/MA50 起爆
  - backtrace_ma250    回踩年线：60日内由 MA250 下方突破后缩量回踩年线不破（峰值后回撤≥20%、量缩至峰值半以下）

单日计算 = 历史区间计算的子集，保证增量日更与历史回填结果完全一致。
"""
from __future__ import annotations

from typing import Any

import duckdb

STRATEGY_META: dict[str, dict[str, str]] = {
    "turtle": {
        "label": "海龟突破",
        "desc": "收盘突破前20日最高价 + 成交额 > 1亿 + 实体阳线且真涨",
        "default_sort": "流通市值亿",
    },
    "ma_volume": {
        "label": "均线放量",
        "desc": "MA5 金叉 MA20 + 当日成交量 > 20日均量 × 1.5",
        "default_sort": "成交额亿",
    },
    "high_tight_flag": {
        "label": "高窄旗形",
        "desc": "40日涨幅 > 60% + 10日振幅 < 15% + 高位回撤 ≤ 20% + 缩量至前20日均量 60% 以下",
        "default_sort": "RPS120",
    },
    "limit_up_shakeout": {
        "label": "涨停洗盘",
        "desc": "昨日涨停(≥9.5%) + 今日收阴 + 放量 > 昨日2倍 + 最低价不破昨收",
        "default_sort": "成交额亿",
    },
    "uptrend_limit_down": {
        "label": "上升跌停",
        "desc": "昨日 MA20 > MA60 + 今日跌停(≤-9.5%) + 放量 > 20日均量2倍",
        "default_sort": "成交额亿",
    },
    "rps_breakout": {
        "label": "RPS 突破",
        "desc": "RPS120 ≥ 90 + 收盘价 ≥ 120日最高价 × 90%",
        "default_sort": "RPS120",
    },
    "pocket_pivot": {
        "label": "口袋支点",
        "desc": "真涨阳线(≥3%) + 成交量 > 前10日最大阴量（前10日全阳不误触发）+ 站上并贴近 MA10/MA50",
        "default_sort": "RPS120",
    },
    "backtrace_ma250": {
        "label": "回踩年线",
        "desc": "60日内由年线下方突破后缩量回踩 MA250 不破（较峰值回撤 ≥ 20%，量 < 峰值 50%）",
        "default_sort": "成交额亿",
    },
}

DEFAULT_PATTERN_CFG: dict[str, float] = {
    "turtle_min_amount_yi": 1.0,
    "ma_volume_ratio": 1.5,
    "flag_momentum_min": 1.6,
    "flag_range_max": 1.15,
    "flag_high_level_min": 0.8,
    "flag_shrink_max": 0.6,
    "shakeout_zt_ratio": 1.095,
    "shakeout_vol_ratio": 2.0,
    "limit_down_ratio": 0.905,
    "limit_down_vol_ratio": 2.0,
    "rps_breakout_min": 90.0,
    "rps_breakout_high_ratio": 0.90,
    "pp_min_gain_ratio": 1.03,
    "pp_ma_dist_max": 1.05,
    "ma250_back_ratio_max": 0.80,
    "ma250_vol_ratio_min": 2.0,
}

# 550 自然日 ≈ 360 个交易日，确保单日增量计算也能完整覆盖 MA250 + 60 日窗口（309 根 K 线）及节假日/停牌缓冲
_SQL_PATTERN_STRATEGIES = """
WITH base AS (
    SELECT
        q.date                                                                 AS trade_date,
        q.symbol,
        sp.name,
        CAST(q.open   AS DOUBLE)                                               AS open_qfq,
        CAST(q.high   AS DOUBLE)                                               AS high_qfq,
        CAST(q.low    AS DOUBLE)                                               AS low_qfq,
        CAST(q.close  AS DOUBLE)                                               AS close_qfq,
        CAST(k.volume AS DOUBLE)                                               AS volume,
        CAST(k.amount AS DOUBLE)                                               AS amount
    FROM v_stock_qfq q
    JOIN stock_pool      sp ON sp.symbol = q.symbol
    JOIN raw_kline_daily k  ON k.symbol  = q.symbol AND k.date = q.date
    WHERE q.date BETWEEN CAST($start_date AS DATE) - INTERVAL 550 DAY AND CAST($end_date AS DATE)
      AND sp.name IS NOT NULL
      AND sp.name NOT LIKE '%ST%'
      AND sp.name NOT LIKE '%退%'
      AND k.volume > 0
      AND q.close  > 0
),
win1 AS (
    SELECT
        b.*,
        ROW_NUMBER() OVER w                                                    AS bar_cnt,
        LAG(b.close_qfq, 1) OVER w                                             AS prev_close,
        LAG(b.close_qfq, 2) OVER w                                             AS prev2_close,
        LAG(b.volume,    1) OVER w                                             AS prev_vol,
        MAX(b.high_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
        )                                                                      AS prev_high_20,
        AVG(b.close_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
        )                                                                      AS ma5,
        AVG(b.close_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 9 PRECEDING AND CURRENT ROW
        )                                                                      AS ma10,
        AVG(b.close_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
        )                                                                      AS ma20,
        AVG(b.close_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
        )                                                                      AS ma50,
        AVG(b.close_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 59 PRECEDING AND CURRENT ROW
        )                                                                      AS ma60,
        CASE WHEN ROW_NUMBER() OVER w >= 250
             THEN AVG(b.close_qfq) OVER (
                 PARTITION BY b.symbol ORDER BY b.trade_date
                 ROWS BETWEEN 249 PRECEDING AND CURRENT ROW
             )
        END                                                                    AS ma250,
        AVG(b.volume) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
        )                                                                      AS vol_ma20,
        AVG(b.volume) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
        )                                                                      AS vol_ma20_prev,
        MAX(b.high_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 39 PRECEDING AND CURRENT ROW
        )                                                                      AS high40,
        MIN(b.low_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 39 PRECEDING AND CURRENT ROW
        )                                                                      AS low40,
        MAX(b.high_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 9 PRECEDING AND CURRENT ROW
        )                                                                      AS high10,
        MIN(b.low_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 9 PRECEDING AND CURRENT ROW
        )                                                                      AS low10,
        MAX(b.high_qfq) OVER (
            PARTITION BY b.symbol ORDER BY b.trade_date
            ROWS BETWEEN 119 PRECEDING AND CURRENT ROW
        )                                                                      AS high120
    FROM base b
    WINDOW w AS (PARTITION BY b.symbol ORDER BY b.trade_date)
),
win2 AS (
    SELECT
        w1.*,
        LAG(w1.ma5,  1) OVER w2                                                AS prev_ma5,
        LAG(w1.ma20, 1) OVER w2                                                AS prev_ma20,
        LAG(w1.ma60, 1) OVER w2                                                AS prev_ma60,
        -- 口袋支点：前 10 个交易日内真跌日(close < prev_close)的最大成交量；
        -- 前 10 日全阳时返回 NULL（严禁 COALESCE 为 0，避免零值边界误触发）
        MAX(CASE WHEN w1.close_qfq < w1.prev_close THEN w1.volume END) OVER (
            PARTITION BY w1.symbol ORDER BY w1.trade_date
            ROWS BETWEEN 10 PRECEDING AND 1 PRECEDING
        )                                                                      AS max_down_vol_10,
        -- 回踩年线（60 交易日窗口内由 MA250 下方突破至峰值后缩量回踩不破年线）
        LAG(w1.close_qfq, 59) OVER w2                                          AS close_59_ago,
        LAG(w1.ma250,     59) OVER w2                                          AS ma250_59_ago,
        MAX(w1.close_qfq) OVER (
            PARTITION BY w1.symbol ORDER BY w1.trade_date
            ROWS BETWEEN 59 PRECEDING AND CURRENT ROW
        )                                                                      AS peak_close_60,
        ARG_MAX(w1.volume, w1.close_qfq) OVER (
            PARTITION BY w1.symbol ORDER BY w1.trade_date
            ROWS BETWEEN 59 PRECEDING AND CURRENT ROW
        )                                                                      AS peak_vol_60,
        ARG_MAX(w1.bar_cnt, w1.close_qfq) OVER (
            PARTITION BY w1.symbol ORDER BY w1.trade_date
            ROWS BETWEEN 59 PRECEDING AND CURRENT ROW
        )                                                                      AS peak_bar_60,
        MAX(CASE WHEN w1.ma250 IS NOT NULL AND w1.close_qfq < w1.ma250
                 THEN w1.bar_cnt END) OVER (
            PARTITION BY w1.symbol ORDER BY w1.trade_date
            ROWS BETWEEN 59 PRECEDING AND CURRENT ROW
        )                                                                      AS last_below_ma250_bar_60
    FROM win1 w1
    WINDOW w2 AS (PARTITION BY w1.symbol ORDER BY w1.trade_date)
),
feat AS (
    SELECT
        w2.*,
        COALESCE(r.close_bfq,  bfq.close)      AS close_bfq,
        COALESCE(r.change_pct, bfq.change_pct) AS change_pct,
        COALESCE(r.turnover,   bfq.turnover)   AS turnover,
        COALESCE(r.floatmv,    bfq.floatmv)    AS floatmv,
        r.rps50,
        r.rps120,
        r.rps250
    FROM win2 w2
    LEFT JOIN rps_stock_daily r
           ON r.symbol = w2.symbol AND r.trade_date = w2.trade_date
    LEFT JOIN v_stock_bfq bfq
           ON bfq.symbol = w2.symbol AND bfq.date = w2.trade_date
    WHERE w2.trade_date BETWEEN CAST($start_date AS DATE) AND CAST($end_date AS DATE)
),
signals AS (
    -- 1. 海龟突破
    SELECT
        trade_date, 'turtle' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '破20日高 +' || CAST(ROUND((close_qfq / NULLIF(prev_high_20, 0) - 1) * 100, 1) AS VARCHAR) || '%'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 21
      AND prev_high_20 > 0
      AND close_qfq > prev_high_20
      AND amount > $turtle_min_amount
      AND close_qfq > open_qfq
      AND close_qfq > prev_close

    UNION ALL

    -- 2. 均线放量
    SELECT
        trade_date, 'ma_volume' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        'MA5金叉MA20 · 量比' || CAST(ROUND(volume / NULLIF(vol_ma20, 0), 2) AS VARCHAR) || 'x'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 21
      AND prev_ma5 < prev_ma20
      AND ma5 > ma20
      AND vol_ma20 > 0
      AND volume > vol_ma20 * $ma_volume_ratio

    UNION ALL

    -- 3. 高窄旗形
    SELECT
        trade_date, 'high_tight_flag' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '40日+' || CAST(ROUND((high40 / NULLIF(low40, 0) - 1) * 100, 0) AS VARCHAR) || '% / '
        || '10日幅' || CAST(ROUND((high10 / NULLIF(low10, 0) - 1) * 100, 1) AS VARCHAR) || '% / '
        || '缩量' || CAST(ROUND(volume / NULLIF(vol_ma20_prev, 0), 2) AS VARCHAR) || 'x'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 40
      AND low40 > 0 AND low10 > 0 AND vol_ma20_prev > 0
      AND high40 / low40 > $flag_momentum_min
      AND high10 / low10 < $flag_range_max
      AND low10 >= high40 * $flag_high_level_min
      AND volume < vol_ma20_prev * $flag_shrink_max

    UNION ALL

    -- 4. 涨停洗盘
    SELECT
        trade_date, 'limit_up_shakeout' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '昨涨停 · 量比昨' || CAST(ROUND(volume / NULLIF(prev_vol, 0), 2) AS VARCHAR) || 'x'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 3
      AND prev2_close > 0 AND prev_vol > 0
      AND prev_close >= prev2_close * $shakeout_zt_ratio
      AND close_qfq < open_qfq
      AND volume > prev_vol * $shakeout_vol_ratio
      AND low_qfq >= prev_close

    UNION ALL

    -- 5. 上升趋势跌停
    SELECT
        trade_date, 'uptrend_limit_down' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        'MA20>MA60 · 量比20日' || CAST(ROUND(volume / NULLIF(vol_ma20, 0), 2) AS VARCHAR) || 'x'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 61
      AND prev_ma20 > prev_ma60
      AND prev_close > 0 AND vol_ma20 > 0
      AND close_qfq <= prev_close * $limit_down_ratio
      AND volume > vol_ma20 * $limit_down_vol_ratio

    UNION ALL

    -- 6. RPS 动量突破
    SELECT
        trade_date, 'rps_breakout' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        'RPS120 ' || CAST(ROUND(rps120, 1) AS VARCHAR)
        || ' · 近120高' || CAST(ROUND(close_qfq / NULLIF(high120, 0) * 100, 1) AS VARCHAR) || '%'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 60
      AND rps120 >= $rps_breakout_min
      AND high120 > 0
      AND close_qfq >= high120 * $rps_breakout_high_ratio

    UNION ALL

    -- 7. 口袋支点（严格要求前 10 日存在阴线日，避免全阳零值边界误触发）
    SELECT
        trade_date, 'pocket_pivot' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '量超前10阴量 ' || CAST(ROUND(volume / NULLIF(max_down_vol_10, 0), 2) AS VARCHAR) || 'x · +'
        || CAST(ROUND((close_qfq / NULLIF(prev_close, 0) - 1) * 100, 1) AS VARCHAR) || '%'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 50
      AND prev_close > 0
      AND close_qfq > open_qfq
      AND close_qfq >= prev_close * $pp_min_gain_ratio
      AND max_down_vol_10 IS NOT NULL
      AND max_down_vol_10 > 0
      AND volume > max_down_vol_10
      AND close_qfq >= ma10
      AND close_qfq >= ma50
      AND low_qfq <= GREATEST(ma10, ma50) * $pp_ma_dist_max

    UNION ALL

    -- 8. 回踩年线（源自 Sequoia-X v1 backtrace_ma250）
    SELECT
        trade_date, 'backtrace_ma250' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '回撤' || CAST(ROUND((1 - close_qfq / NULLIF(peak_close_60, 0)) * 100, 1) AS VARCHAR) || '%'
        || ' · 缩量' || CAST(ROUND(peak_vol_60 / NULLIF(volume, 0), 1) AS VARCHAR) || 'x'
        || ' · 距年线+' || CAST(ROUND((close_qfq / NULLIF(ma250, 0) - 1) * 100, 1) AS VARCHAR) || '%'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 309
      AND ma250 IS NOT NULL AND ma250 > 0
      AND ma250_59_ago IS NOT NULL AND close_59_ago < ma250_59_ago
      AND last_below_ma250_bar_60 IS NOT NULL
      AND last_below_ma250_bar_60 < peak_bar_60
      AND (bar_cnt - peak_bar_60) BETWEEN 7 AND 40
      AND peak_close_60 > 0 AND peak_vol_60 > 0
      AND close_qfq >= ma250
      AND close_qfq / peak_close_60 < $ma250_back_ratio_max
      AND peak_vol_60 / volume > $ma250_vol_ratio_min
)
INSERT INTO strategy_signals_daily (
    trade_date, strategy, symbol, name,
    close_bfq, change_pct, turnover, amount, floatmv,
    rps50, rps120, rps250, signal_note
)
SELECT
    trade_date, strategy, symbol, name,
    close_bfq, change_pct, turnover, amount, floatmv,
    rps50, rps120, rps250, signal_note
FROM signals
"""


def _resolve_params(start_date: str, end_date: str, cfg: dict[str, Any] | None) -> dict[str, Any]:
    merged = {**DEFAULT_PATTERN_CFG, **(cfg or {})}
    return {
        "start_date": start_date,
        "end_date": end_date,
        "turtle_min_amount": float(merged["turtle_min_amount_yi"]) * 1e8,
        "ma_volume_ratio": float(merged["ma_volume_ratio"]),
        "flag_momentum_min": float(merged["flag_momentum_min"]),
        "flag_range_max": float(merged["flag_range_max"]),
        "flag_high_level_min": float(merged["flag_high_level_min"]),
        "flag_shrink_max": float(merged["flag_shrink_max"]),
        "shakeout_zt_ratio": float(merged["shakeout_zt_ratio"]),
        "shakeout_vol_ratio": float(merged["shakeout_vol_ratio"]),
        "limit_down_ratio": float(merged["limit_down_ratio"]),
        "limit_down_vol_ratio": float(merged["limit_down_vol_ratio"]),
        "rps_breakout_min": float(merged["rps_breakout_min"]),
        "rps_breakout_high_ratio": float(merged["rps_breakout_high_ratio"]),
        "pp_min_gain_ratio": float(merged["pp_min_gain_ratio"]),
        "pp_ma_dist_max": float(merged["pp_ma_dist_max"]),
        "ma250_back_ratio_max": float(merged["ma250_back_ratio_max"]),
        "ma250_vol_ratio_min": float(merged["ma250_vol_ratio_min"]),
    }


def calc_pattern_strategies_history(
    con: duckdb.DuckDBPyConnection,
    start_date: str,
    end_date: str,
    cfg: dict[str, Any] | None = None,
) -> int:
    """计算区间内全部 8 个形态选股策略信号，写入 strategy_signals_daily。"""
    con.execute(
        "DELETE FROM strategy_signals_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    )
    con.execute(_SQL_PATTERN_STRATEGIES, _resolve_params(start_date, end_date, cfg))
    row = con.execute(
        "SELECT COUNT(*) FROM strategy_signals_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0


def calc_pattern_strategies(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    cfg: dict[str, Any] | None = None,
) -> int:
    """单日计算 = 历史区间计算的单日子集，保证增量与回填完全一致。"""
    return calc_pattern_strategies_history(con, target_date, target_date, cfg=cfg)
