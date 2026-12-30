"""技术形态选股策略引擎（西湖趋势买点 7 策略 + Sequoia-X K 线形态 7 策略）。

基于 MyStock 本地 DuckDB（v_stock_qfq 前复权 OHLC + raw_kline_daily 量额 + stock_pool，
自动剔除北交所、ST/退市整理股与无成交日），一条向量化 SQL 扫出全部 14 个策略信号并落库到
strategy_signals_daily。

西湖趋势买点（group="xihu"）：
  - stage2_trend       股票魔法师二阶段：均线多头排列 + MA200 连续 20 日上行 + 距低/近高位置过滤
  - pocket_pivot       欧奈尔口袋支点：真涨阳线 + 量超前 10 日最大阴量（前 10 日全阳不触发）+ RPS 强势 + 贴近均线
  - rps_pullback       RPS 翻红回踩：双线/三线 RPS 翻红 + 收盘贴近 MA10/20/30/50 均线容差带
  - midterm_adjust     强势股中期调整：RPS120/250 ≥ 90 且 RPS50 < 90 + 贴近 MA50 支撑潜伏
  - monthly_reversal   月线反转：RPS50 ≥ 85 + 站上 MA250（30 日内站上 3~29 天）+ 30 日内创 50 日新高 + 接近 120 日高点
  - strong_new_entry   强势股每日新增：上市 > 60 日，由 250 日最高价 90% 下方首次进入 90% 强势区
  - vcp_contraction    VCP 波动收窄：RPS120 ≥ 85 + 距 120 日高 ≥ 85% + 10 日振幅较 30 日收窄 + 5 日缩量

Sequoia-X 形态（group="sequoia"）：
  - turtle             海龟突破：20日新高 + 成交额过亿 + 实体阳线且真涨
  - ma_volume          均线放量：MA5 上穿 MA20 + 当日成交量 > 20日均量 × 1.5
  - high_tight_flag    高窄旗形：40日涨幅 > 60% + 10日振幅 < 15% + 回撤不超20% + 缩量 < 前20日均量60%
  - limit_up_shakeout  涨停洗盘：昨日涨停(≥9.5%) + 今日收阴 + 量 > 昨2倍 + 最低价不破昨收
  - uptrend_limit_down 上升跌停：昨日 MA20 > MA60 + 今日跌停(≤-9.5%) + 量 > 20日均量2倍
  - rps_breakout       RPS 突破：RPS120 ≥ 90 + 收盘价 ≥ 120日最高价 × 90%
  - backtrace_ma250    回踩年线：60日内由 MA250 下方突破后缩量回踩年线不破

单日计算 = 历史区间计算的子集，保证增量日更与历史回填结果完全一致。
"""
from __future__ import annotations

from typing import Any

import duckdb

STRATEGY_META: dict[str, dict[str, str]] = {
    # ── 西湖趋势买点（7 个）────────────────────────────────────────────
    "stage2_trend": {
        "label": "二阶段趋势",
        "group": "xihu",
        "desc": "股票魔法师二阶段：C>MA50>MA150>MA200 + MA200 连续20日抬升 + 高于200日低30%且在250日高75%以上",
        "default_sort": "RPS120",
    },
    "pocket_pivot": {
        "label": "口袋支点",
        "group": "xihu",
        "desc": "欧奈尔口袋支点：真涨阳线 + 量超前10日最大阴量（前10日全阳不误触发）+ RPS50/120≥85 + 贴近MA10/20/50",
        "default_sort": "RPS120",
    },
    "rps_pullback": {
        "label": "RPS翻红回踩",
        "group": "xihu",
        "desc": "RPS50/120/250 至少双线翻红(≥90) + 收盘回踩 MA10/20/30/50 均线容差带，自动标注10日内首踩/再踩",
        "default_sort": "RPS120",
    },
    "midterm_adjust": {
        "label": "中期调整潜伏",
        "group": "xihu",
        "desc": "长强短休：RPS120/RPS250 独立高强且 RPS50 < 90 + 贴近 MA50 支撑位（显示正负偏离）",
        "default_sort": "RPS250",
    },
    "monthly_reversal": {
        "label": "月线反转",
        "group": "xihu",
        "desc": "RPS50 ≥ 85 + 满年线后站上 MA250(近30日站上3~29天) + 近30日创50日新高 + 接近120日高点，标注30日首现/延续",
        "default_sort": "RPS50",
    },
    "strong_new_entry": {
        "label": "强势股新增",
        "group": "xihu",
        "desc": "上市满60日，今日首次从 250日最高价 90% 下方进入强势区",
        "default_sort": "成交额亿",
    },
    "vcp_contraction": {
        "label": "VCP波动收窄",
        "group": "xihu",
        "desc": "RPS120 ≥ 85 + 距120日高 ≥ 85% + 近10日振幅较30日明显收窄 + 近5日缩量",
        "default_sort": "RPS120",
    },
    # ── Sequoia-X K 线形态（7 个）─────────────────────────────────────
    "turtle": {
        "label": "海龟突破",
        "group": "sequoia",
        "desc": "收盘突破前20日最高价 + 成交额 > 1亿 + 实体阳线且真涨",
        "default_sort": "流通市值亿",
    },
    "ma_volume": {
        "label": "均线放量",
        "group": "sequoia",
        "desc": "MA5 金叉 MA20 + 当日成交量 > 20日均量 × 1.5",
        "default_sort": "成交额亿",
    },
    "high_tight_flag": {
        "label": "高窄旗形",
        "group": "sequoia",
        "desc": "40日涨幅 > 60% + 10日振幅 < 15% + 高位回撤 ≤ 20% + 缩量至前20日均量 60% 以下",
        "default_sort": "RPS120",
    },
    "limit_up_shakeout": {
        "label": "涨停洗盘",
        "group": "sequoia",
        "desc": "昨日涨停(≥9.5%) + 今日收阴 + 放量 > 昨日2倍 + 最低价不破昨收",
        "default_sort": "成交额亿",
    },
    "uptrend_limit_down": {
        "label": "上升跌停",
        "group": "sequoia",
        "desc": "昨日 MA20 > MA60 + 今日跌停(≤-9.5%) + 放量 > 20日均量2倍",
        "default_sort": "成交额亿",
    },
    "rps_breakout": {
        "label": "RPS突破",
        "group": "sequoia",
        "desc": "RPS120 ≥ 90 + 收盘价 ≥ 120日最高价 × 90%",
        "default_sort": "RPS120",
    },
    "backtrace_ma250": {
        "label": "回踩年线",
        "group": "sequoia",
        "desc": "60日内由年线下方突破后缩量回踩 MA250 不破（较峰值回撤 ≥ 20%，量 < 峰值 50%）",
        "default_sort": "成交额亿",
    },
}

DEFAULT_PATTERN_CFG: dict[str, float] = {
    # Sequoia-X 参数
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
    "ma250_back_ratio_max": 0.80,
    "ma250_vol_ratio_min": 2.0,
    # 西湖选股与买点策略参数（P0-A）
    "stage2_up_days": 20,
    "stage2_above_low_min": 1.30,
    "stage2_near_high_min": 0.75,
    "pocket_pivot_rps_min": 85.0,
    "pocket_pivot_ma_dist_max": 8.0,
    "pullback_rps_min": 90.0,
    "pullback_ma_tol_pct": 2.0,
    "midterm_rps120_min": 90.0,
    "midterm_rps250_min": 90.0,
    "midterm_rps50_max": 90.0,
    "midterm_ma50_tol_pct": 3.5,
    "monthly_rev_rps50_min": 85.0,
    "monthly_rev_near_h120": 0.90,
    "strong_new_high_ratio": 0.90,
    "vcp_rps120_min": 85.0,
    "vcp_near_h120": 0.85,
    "vcp_short_amp_ratio": 0.55,
    "vcp_vol_shrink_max": 0.65,
}

# 750 自然日 ≈ 500 个交易日（2 倍年线缓冲），确保单日增量计算在长假/较长停牌下也能完整覆盖：
# - MA250 + 60 日窗口（回踩年线需 309 根 K 线）
# - 月线反转 30 日首现回看（279 + 30 = 309 根 K 线）
_SQL_PATTERN_STRATEGIES_TMPL = """
WITH full_bars AS (
    -- 按全历史有成交日线计算个股真实上市交易日数 true_bar_cnt，避免局部日期回看截断上市天数
    SELECT
        k.symbol,
        k.date                                                                 AS trade_date,
        ROW_NUMBER() OVER (PARTITION BY k.symbol ORDER BY k.date)              AS true_bar_cnt
    FROM raw_kline_daily k
    JOIN stock_pool sp ON sp.symbol = k.symbol
    WHERE (RIGHT(sp.symbol, 6) LIKE '6%' OR RIGHT(sp.symbol, 6) LIKE '0%' OR RIGHT(sp.symbol, 6) LIKE '3%')
      AND sp.name IS NOT NULL
      AND sp.name NOT LIKE '%ST%'
      AND sp.name NOT LIKE '%退%'
      AND k.volume > 0
      AND k.close  > 0
      AND k.date  <= CAST($end_date AS DATE)
),
base AS (
    SELECT
        q.date                                                                 AS trade_date,
        q.symbol,
        sp.name,
        fb.true_bar_cnt,
        CAST(q.open   AS DOUBLE)                                               AS open_qfq,
        CAST(q.high   AS DOUBLE)                                               AS high_qfq,
        CAST(q.low    AS DOUBLE)                                               AS low_qfq,
        CAST(q.close  AS DOUBLE)                                               AS close_qfq,
        CAST(k.volume AS DOUBLE)                                               AS volume,
        CAST(k.amount AS DOUBLE)                                               AS amount
    FROM v_stock_qfq q
    JOIN stock_pool      sp ON sp.symbol = q.symbol
    JOIN raw_kline_daily k  ON k.symbol  = q.symbol AND k.date = q.date
    JOIN full_bars       fb ON fb.symbol = q.symbol AND fb.trade_date = q.date
    WHERE q.date BETWEEN CAST($start_date AS DATE) - INTERVAL 750 DAY AND CAST($end_date AS DATE)
      AND (RIGHT(sp.symbol, 6) LIKE '6%' OR RIGHT(sp.symbol, 6) LIKE '0%' OR RIGHT(sp.symbol, 6) LIKE '3%')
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
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 20  PRECEDING AND 1 PRECEDING)    AS prev_high_20,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 4   PRECEDING AND CURRENT ROW)   AS ma5,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 9   PRECEDING AND CURRENT ROW)   AS ma10,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 19  PRECEDING AND CURRENT ROW)   AS ma20,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 29  PRECEDING AND CURRENT ROW)   AS ma30,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 49  PRECEDING AND CURRENT ROW)   AS ma50,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 59  PRECEDING AND CURRENT ROW)   AS ma60,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 149 PRECEDING AND CURRENT ROW)   AS ma150,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 199 PRECEDING AND CURRENT ROW)   AS ma200,
        AVG(b.close_qfq) OVER (w ROWS BETWEEN 249 PRECEDING AND CURRENT ROW)   AS ma250,
        CASE WHEN ROW_NUMBER() OVER w >= 250
             THEN AVG(b.close_qfq) OVER (w ROWS BETWEEN 249 PRECEDING AND CURRENT ROW)
        END                                                                    AS ma250_full,
        AVG(b.volume)   OVER (w ROWS BETWEEN 4   PRECEDING AND CURRENT ROW)    AS vol_ma5,
        AVG(b.volume)   OVER (w ROWS BETWEEN 19  PRECEDING AND CURRENT ROW)    AS vol_ma20,
        AVG(b.volume)   OVER (w ROWS BETWEEN 20  PRECEDING AND 1 PRECEDING)    AS vol_ma20_prev,
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 9   PRECEDING AND CURRENT ROW)    AS high10,
        MIN(b.low_qfq)  OVER (w ROWS BETWEEN 9   PRECEDING AND CURRENT ROW)    AS low10,
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 29  PRECEDING AND CURRENT ROW)    AS high30,
        MIN(b.low_qfq)  OVER (w ROWS BETWEEN 29  PRECEDING AND CURRENT ROW)    AS low30,
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 39  PRECEDING AND CURRENT ROW)    AS high40,
        MIN(b.low_qfq)  OVER (w ROWS BETWEEN 39  PRECEDING AND CURRENT ROW)    AS low40,
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 49  PRECEDING AND CURRENT ROW)    AS high50,
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 119 PRECEDING AND CURRENT ROW)    AS high120,
        MIN(b.low_qfq)  OVER (w ROWS BETWEEN 199 PRECEDING AND CURRENT ROW)    AS low200,
        MAX(b.high_qfq) OVER (w ROWS BETWEEN 249 PRECEDING AND CURRENT ROW)    AS high250
    FROM base b
    WINDOW w AS (PARTITION BY b.symbol ORDER BY b.trade_date)
),
win2 AS (
    SELECT
        w1.*,
        LAG(w1.ma5,     1) OVER w2                                             AS prev_ma5,
        LAG(w1.ma20,    1) OVER w2                                             AS prev_ma20,
        LAG(w1.ma60,    1) OVER w2                                             AS prev_ma60,
        LAG(w1.high250, 1) OVER w2                                             AS prev_high250,
        -- MA200 单日斜率（供二阶段连续 N 日抬升校验）
        w1.ma200 - LAG(w1.ma200, 1) OVER w2                                    AS ma200_diff,
        -- 月线反转辅助标志：严格使用满 250 日的 ma250_full，杜绝未满年线的伪年线污染 30 日计数
        CASE WHEN w1.ma250_full IS NOT NULL AND w1.close_qfq > w1.ma250_full
             THEN 1 ELSE 0 END                                                 AS is_above_ma250,
        CASE WHEN w1.high_qfq >= w1.high50 THEN 1 ELSE 0 END                   AS is_nh50,
        -- 口袋支点：前 10 个交易日内真跌日(close < prev_close)的最大成交量；
        -- 前 10 日全阳时返回 NULL（严禁回退为 0，避免零值边界误触发）
        MAX(CASE WHEN w1.close_qfq < w1.prev_close THEN w1.volume END) OVER (
            w2 ROWS BETWEEN 10 PRECEDING AND 1 PRECEDING
        )                                                                      AS max_down_vol_10d,
        -- 回踩年线（60 交易日窗口内由 MA250 下方突破至峰值后缩量回踩不破年线）
        LAG(w1.close_qfq,  59) OVER w2                                         AS close_59_ago,
        LAG(w1.ma250_full, 59) OVER w2                                         AS ma250_59_ago,
        MAX(w1.close_qfq) OVER (w2 ROWS BETWEEN 59 PRECEDING AND CURRENT ROW)  AS peak_close_60,
        ARG_MAX(w1.volume,  w1.close_qfq) OVER (w2 ROWS BETWEEN 59 PRECEDING AND CURRENT ROW) AS peak_vol_60,
        ARG_MAX(w1.bar_cnt, w1.close_qfq) OVER (w2 ROWS BETWEEN 59 PRECEDING AND CURRENT ROW) AS peak_bar_60,
        MAX(CASE WHEN w1.ma250_full IS NOT NULL AND w1.close_qfq < w1.ma250_full
                 THEN w1.bar_cnt END) OVER (
            w2 ROWS BETWEEN 59 PRECEDING AND CURRENT ROW
        )                                                                      AS last_below_ma250_bar_60
    FROM win1 w1
    WINDOW w2 AS (PARTITION BY w1.symbol ORDER BY w1.trade_date)
),
win3 AS (
    SELECT
        w2.*,
        MIN(w2.ma200_diff) OVER (
            w3 ROWS BETWEEN {stage2_up_preceding} PRECEDING AND CURRENT ROW
        )                                                                      AS min_ma200_diff_nd,
        SUM(w2.is_above_ma250) OVER (
            w3 ROWS BETWEEN 29 PRECEDING AND CURRENT ROW
        )                                                                      AS above_ma250_cnt_30d,
        SUM(w2.is_nh50) OVER (
            w3 ROWS BETWEEN 29 PRECEDING AND CURRENT ROW
        )                                                                      AS nh50_cnt_30d
    FROM win2 w2
    WINDOW w3 AS (PARTITION BY w2.symbol ORDER BY w2.trade_date)
),
win_rps AS (
    -- 额外回看 100 自然日（≈68 个交易日，跨春节+停牌仍稳覆 30 交易日）关联 RPS，以便计算：
    -- 1. 月线反转 30 日首现（西湖公式 9：BARSSINCEN(cond, 30) = 0）
    -- 2. RPS 翻红回踩 10 日首踩（解决通达信无法区分首次/再踩的痛点）
    SELECT
        w3.*,
        COALESCE(r.close_bfq,  bfq.close)      AS close_bfq,
        COALESCE(r.change_pct, bfq.change_pct) AS change_pct,
        COALESCE(r.turnover,   bfq.turnover)   AS turnover,
        COALESCE(r.floatmv,    bfq.floatmv)    AS floatmv,
        r.rps50,
        r.rps120,
        r.rps250,
        CASE WHEN w3.true_bar_cnt >= 279 AND w3.bar_cnt >= 279
              AND r.rps50 >= $monthly_rev_rps50_min
              AND w3.ma250_full IS NOT NULL AND w3.close_qfq > w3.ma250_full
              AND w3.nh50_cnt_30d >= 1
              AND w3.above_ma250_cnt_30d BETWEEN 3 AND 29
              AND w3.high120 > 0
              AND w3.high_qfq >= w3.high120 * $monthly_rev_near_h120
             THEN 1 ELSE 0 END                 AS is_monthly_rev_day,
        CASE WHEN w3.bar_cnt >= 50
              AND w3.ma10 > 0 AND w3.ma20 > 0 AND w3.ma30 > 0 AND w3.ma50 > 0
              AND (
                    CASE WHEN COALESCE(r.rps50,  0) >= $pullback_rps_min THEN 1 ELSE 0 END
                  + CASE WHEN COALESCE(r.rps120, 0) >= $pullback_rps_min THEN 1 ELSE 0 END
                  + CASE WHEN COALESCE(r.rps250, 0) >= $pullback_rps_min THEN 1 ELSE 0 END
              ) >= 2
              AND LEAST(
                      ABS(w3.close_qfq / w3.ma10 - 1),
                      ABS(w3.close_qfq / w3.ma20 - 1),
                      ABS(w3.close_qfq / w3.ma30 - 1),
                      ABS(w3.close_qfq / w3.ma50 - 1)
                  ) * 100 <= $pullback_ma_tol_pct
             THEN 1 ELSE 0 END                 AS is_rps_pullback_day
    FROM win3 w3
    LEFT JOIN rps_stock_daily r
           ON r.symbol = w3.symbol AND r.trade_date = w3.trade_date
    LEFT JOIN v_stock_bfq bfq
           ON bfq.symbol = w3.symbol AND bfq.date = w3.trade_date
    WHERE w3.trade_date BETWEEN CAST($start_date AS DATE) - INTERVAL 100 DAY AND CAST($end_date AS DATE)
),
feat_win AS (
    SELECT
        wr.*,
        COALESCE(SUM(wr.is_monthly_rev_day) OVER (
            PARTITION BY wr.symbol ORDER BY wr.trade_date
            ROWS BETWEEN 29 PRECEDING AND 1 PRECEDING
        ), 0)                                                                  AS monthly_rev_prev_29d,
        COALESCE(SUM(wr.is_rps_pullback_day) OVER (
            PARTITION BY wr.symbol ORDER BY wr.trade_date
            ROWS BETWEEN 9 PRECEDING AND 1 PRECEDING
        ), 0)                                                                  AS rps_pullback_prev_9d
    FROM win_rps wr
),
feat AS (
    SELECT *
    FROM feat_win
    WHERE trade_date BETWEEN CAST($start_date AS DATE) AND CAST($end_date AS DATE)
),
signals AS (
    -- =======================================================================
    -- 西湖趋势买点（7 个策略）
    -- =======================================================================

    -- 1. 股票魔法师二阶段（与 market_breadth_daily.stage2_count 严格同口径）
    SELECT
        trade_date, 'stage2_trend' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '二阶段 · 距年高' || CAST(ROUND(close_qfq / NULLIF(high250, 0) * 100, 1) AS VARCHAR) || '%'
            AS signal_note
    FROM feat
    WHERE true_bar_cnt >= {stage2_min_bars} AND bar_cnt >= {stage2_min_bars}
      AND close_qfq > ma50 AND ma50 > ma150 AND ma150 > ma200
      AND min_ma200_diff_nd > 0
      AND low200 > 0 AND high250 > 0
      AND close_qfq >= low200  * $stage2_above_low_min
      AND close_qfq >= high250 * $stage2_near_high_min

    UNION ALL

    -- 2. 欧奈尔口袋支点（严格防止前 10 日全阳时 max_down_vol_10d = 0 误触发）
    SELECT
        trade_date, 'pocket_pivot' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '口袋支点 · 量超10日阴量' || CAST(ROUND(volume / NULLIF(max_down_vol_10d, 0), 2) AS VARCHAR) || 'x'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 50
      AND prev_close > 0
      AND close_qfq > open_qfq
      AND close_qfq > prev_close
      AND max_down_vol_10d IS NOT NULL
      AND max_down_vol_10d > 0
      AND volume > max_down_vol_10d
      AND GREATEST(COALESCE(rps50, 0), COALESCE(rps120, 0)) >= $pocket_pivot_rps_min
      AND ma10 > 0 AND ma20 > 0 AND ma50 > 0
      AND close_qfq >= LEAST(ma10, ma20, ma50)
      AND LEAST(
              ABS(low_qfq / ma10 - 1),
              ABS(low_qfq / ma20 - 1),
              ABS(low_qfq / ma50 - 1)
          ) * 100 <= $pocket_pivot_ma_dist_max

    UNION ALL

    -- 3. RPS 翻红回踩均线买点（区分 10 日内首踩 / 再踩，并标注三线红回踩 MA50 偏弱提示）
    SELECT
        trade_date, 'rps_pullback' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        CASE WHEN rps_pullback_prev_9d = 0 THEN '首踩 · ' ELSE '再踩 · ' END
        || CASE WHEN COALESCE(rps50, 0)  >= $pullback_rps_min
                 AND COALESCE(rps120, 0) >= $pullback_rps_min
                 AND COALESCE(rps250, 0) >= $pullback_rps_min
                THEN '三线红回踩' ELSE '双线红回踩' END
        || CASE
             WHEN ABS(close_qfq / ma10 - 1) <= ABS(close_qfq / ma20 - 1)
              AND ABS(close_qfq / ma10 - 1) <= ABS(close_qfq / ma30 - 1)
              AND ABS(close_qfq / ma10 - 1) <= ABS(close_qfq / ma50 - 1)
             THEN 'MA10 (' || CASE WHEN close_qfq >= ma10 THEN '+' ELSE '' END
                  || CAST(ROUND((close_qfq / ma10 - 1) * 100, 1) AS VARCHAR) || '%)'
             WHEN ABS(close_qfq / ma20 - 1) <= ABS(close_qfq / ma30 - 1)
              AND ABS(close_qfq / ma20 - 1) <= ABS(close_qfq / ma50 - 1)
             THEN 'MA20 (' || CASE WHEN close_qfq >= ma20 THEN '+' ELSE '' END
                  || CAST(ROUND((close_qfq / ma20 - 1) * 100, 1) AS VARCHAR) || '%)'
             WHEN ABS(close_qfq / ma30 - 1) <= ABS(close_qfq / ma50 - 1)
             THEN 'MA30 (' || CASE WHEN close_qfq >= ma30 THEN '+' ELSE '' END
                  || CAST(ROUND((close_qfq / ma30 - 1) * 100, 1) AS VARCHAR) || '%)'
             ELSE 'MA50 (' || CASE WHEN close_qfq >= ma50 THEN '+' ELSE '' END
                  || CAST(ROUND((close_qfq / ma50 - 1) * 100, 1) AS VARCHAR) || '%)'
                  || CASE WHEN COALESCE(rps50, 0)  >= $pullback_rps_min
                           AND COALESCE(rps120, 0) >= $pullback_rps_min
                           AND COALESCE(rps250, 0) >= $pullback_rps_min
                          THEN '[偏弱]' ELSE '' END
           END
            AS signal_note
    FROM feat
    WHERE is_rps_pullback_day = 1

    UNION ALL

    -- 4. 强势股中期调整潜伏（RPS120 / RPS250 独立可配 + 显式标注 MA50 正负偏离）
    SELECT
        trade_date, 'midterm_adjust' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '长强短休(RPS50=' || CAST(ROUND(rps50, 1) AS VARCHAR) || ') · MA50 ('
        || CASE WHEN close_qfq >= ma50 THEN '+' ELSE '' END
        || CAST(ROUND((close_qfq / ma50 - 1) * 100, 1) AS VARCHAR) || '%)'
            AS signal_note
    FROM feat
    WHERE true_bar_cnt >= 250 AND bar_cnt >= 50
      AND ma50 > 0
      AND rps120 >= $midterm_rps120_min
      AND rps250 >= $midterm_rps250_min
      AND rps50  <  $midterm_rps50_max
      AND ABS(close_qfq / ma50 - 1) * 100 <= $midterm_ma50_tol_pct

    UNION ALL

    -- 5. 月线反转（严格 ma250_full + 满 279 根 K 线 + 标注 30 日首现/延续）
    SELECT
        trade_date, 'monthly_reversal' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        CASE WHEN monthly_rev_prev_29d = 0 THEN '首现 · ' ELSE '延续 · ' END
        || '站上年线' || CAST(above_ma250_cnt_30d AS VARCHAR) || '天 · RPS50='
        || CAST(ROUND(rps50, 1) AS VARCHAR)
            AS signal_note
    FROM feat
    WHERE is_monthly_rev_day = 1

    UNION ALL

    -- 6. 强势股每日新增
    SELECT
        trade_date, 'strong_new_entry' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '新进一年高90%区 (' || CAST(ROUND(close_qfq / NULLIF(high250, 0) * 100, 1) AS VARCHAR) || '%)'
            AS signal_note
    FROM feat
    WHERE true_bar_cnt > 60 AND bar_cnt > 60
      AND prev_high250 > 0 AND high250 > 0
      AND prev_close < prev_high250 * $strong_new_high_ratio
      AND close_qfq >= high250 * $strong_new_high_ratio

    UNION ALL

    -- 7. VCP 波动收窄（全部阈值由 YAML 配置驱动）
    SELECT
        trade_date, 'vcp_contraction' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        'VCP收窄 · 10日幅' || CAST(ROUND((high10 / NULLIF(low10, 0) - 1) * 100, 1) AS VARCHAR) || '% · '
        || '5日量缩' || CAST(ROUND(vol_ma5 / NULLIF(vol_ma20_prev, 0), 2) AS VARCHAR) || 'x'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 120
      AND COALESCE(rps120, 0) >= $vcp_rps120_min
      AND high120 > 0
      AND close_qfq >= high120 * $vcp_near_h120
      AND low10 > 0 AND low30 > 0 AND high30 > low30
      AND (high10 / low10 - 1) <= (high30 / low30 - 1) * $vcp_short_amp_ratio
      AND vol_ma20_prev > 0
      AND vol_ma5 <= vol_ma20_prev * $vcp_vol_shrink_max

    UNION ALL

    -- =======================================================================
    -- Sequoia-X K 线形态（7 个策略）
    -- =======================================================================

    -- 8. 海龟突破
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

    -- 9. 均线放量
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

    -- 10. 高窄旗形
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

    -- 11. 涨停洗盘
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

    -- 12. 上升趋势跌停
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

    -- 13. RPS 动量突破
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

    -- 14. 回踩年线（源自 Sequoia-X v1 backtrace_ma250）
    SELECT
        trade_date, 'backtrace_ma250' AS strategy, symbol, name,
        close_bfq, change_pct, turnover, amount, floatmv, rps50, rps120, rps250,
        '回撤' || CAST(ROUND((1 - close_qfq / NULLIF(peak_close_60, 0)) * 100, 1) AS VARCHAR) || '%'
        || ' · 缩量' || CAST(ROUND(peak_vol_60 / NULLIF(volume, 0), 1) AS VARCHAR) || 'x'
        || ' · 距年线+' || CAST(ROUND((close_qfq / NULLIF(ma250_full, 0) - 1) * 100, 1) AS VARCHAR) || '%'
            AS signal_note
    FROM feat
    WHERE bar_cnt >= 309
      AND ma250_full IS NOT NULL AND ma250_full > 0
      AND ma250_59_ago IS NOT NULL AND close_59_ago < ma250_59_ago
      AND last_below_ma250_bar_60 IS NOT NULL
      AND last_below_ma250_bar_60 < peak_bar_60
      AND (bar_cnt - peak_bar_60) BETWEEN 7 AND 40
      AND peak_close_60 > 0 AND peak_vol_60 > 0
      AND close_qfq >= ma250_full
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


def _resolve_params(
    start_date: str, end_date: str, cfg: dict[str, Any] | None
) -> tuple[str, dict[str, Any]]:
    raw_cfg = dict(cfg or {})
    # 兼容旧配置键 midterm_rps_long_min
    if "midterm_rps_long_min" in raw_cfg:
        raw_cfg.setdefault("midterm_rps120_min", raw_cfg["midterm_rps_long_min"])
        raw_cfg.setdefault("midterm_rps250_min", raw_cfg["midterm_rps_long_min"])
    merged = {**DEFAULT_PATTERN_CFG, **raw_cfg}
    stage2_up_days = max(1, int(merged["stage2_up_days"]))
    stage2_min_bars = max(251, 200 + stage2_up_days)
    sql = _SQL_PATTERN_STRATEGIES_TMPL.format(
        stage2_up_preceding=stage2_up_days - 1,
        stage2_min_bars=stage2_min_bars,
    )
    params = {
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
        "ma250_back_ratio_max": float(merged["ma250_back_ratio_max"]),
        "ma250_vol_ratio_min": float(merged["ma250_vol_ratio_min"]),
        "stage2_above_low_min": float(merged["stage2_above_low_min"]),
        "stage2_near_high_min": float(merged["stage2_near_high_min"]),
        "pocket_pivot_rps_min": float(merged["pocket_pivot_rps_min"]),
        "pocket_pivot_ma_dist_max": float(merged["pocket_pivot_ma_dist_max"]),
        "pullback_rps_min": float(merged["pullback_rps_min"]),
        "pullback_ma_tol_pct": float(merged["pullback_ma_tol_pct"]),
        "midterm_rps120_min": float(merged["midterm_rps120_min"]),
        "midterm_rps250_min": float(merged["midterm_rps250_min"]),
        "midterm_rps50_max": float(merged["midterm_rps50_max"]),
        "midterm_ma50_tol_pct": float(merged["midterm_ma50_tol_pct"]),
        "monthly_rev_rps50_min": float(merged["monthly_rev_rps50_min"]),
        "monthly_rev_near_h120": float(merged["monthly_rev_near_h120"]),
        "strong_new_high_ratio": float(merged["strong_new_high_ratio"]),
        "vcp_rps120_min": float(merged["vcp_rps120_min"]),
        "vcp_near_h120": float(merged["vcp_near_h120"]),
        "vcp_short_amp_ratio": float(merged["vcp_short_amp_ratio"]),
        "vcp_vol_shrink_max": float(merged["vcp_vol_shrink_max"]),
    }
    return sql, params


def calc_pattern_strategies_history(
    con: duckdb.DuckDBPyConnection,
    start_date: str,
    end_date: str,
    cfg: dict[str, Any] | None = None,
) -> int:
    """计算区间内全部 14 个形态与买点策略信号，写入 strategy_signals_daily。"""
    con.execute(
        "DELETE FROM strategy_signals_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    )
    sql, params = _resolve_params(start_date, end_date, cfg)
    con.execute(sql, params)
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
