"""Stock and block RPS calculation.

Data flow:
  [static caches, refreshed on data sync]
    stock_pool          ← refresh_stock_pool()

  [daily cache, refreshed once per trading day]
    block_daily_pct     ← calc_block_daily_pct() / calc_block_daily_pct_history()

  [final outputs]
    rps_stock_daily     ← calc_stock_rps() / calc_stock_rps_history()
    rps_block_daily     ← calc_block_rps() / calc_block_rps_history()
    block_breadth_daily ← calc_block_breadth() / calc_block_breadth_history()
                          (reads per-stock flags from rps_stock_daily, run after it)
    market_trin_daily   ← calc_market_trin() / calc_market_trin_history()
                          (全市场 TRIN / 阿姆斯指标，直接读 raw 表)
"""
from __future__ import annotations

import duckdb

# ---------------------------------------------------------------------------
# Step 1a: block_daily_pct — expensive JOIN done once per day
# ---------------------------------------------------------------------------

_SQL_BLOCK_DAILY_PCT_SINGLE = """
INSERT INTO block_daily_pct
SELECT
    bd.date                                                                  AS trade_date,
    bm.block_code,
    bi.block_name,
    bi.block_type,
    SUM(CASE WHEN bd.turnover > 0 THEN bd.change_pct * bd.floatmv END)
        / NULLIF(SUM(CASE WHEN bd.turnover > 0 THEN bd.floatmv END), 0)       AS block_pct_1d,
    COUNT(bd.symbol)                                                         AS member_count,
    SUM(CASE WHEN bd.change_pct > 0 THEN 1 ELSE 0 END)                      AS rising_count,
    SUM(CASE
            WHEN RIGHT(bd.symbol,6) LIKE '9%'
                THEN (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.3  * 100) / 100 THEN 1 ELSE 0 END)
            WHEN RIGHT(bd.symbol,6) LIKE '688%' OR RIGHT(bd.symbol,6) LIKE '3%'
                THEN (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.2  * 100) / 100 THEN 1 ELSE 0 END)
            WHEN sp.name LIKE '%ST%'
                THEN (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.05 * 100) / 100 THEN 1 ELSE 0 END)
            ELSE      (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.1  * 100) / 100 THEN 1 ELSE 0 END)
        END)                                                                 AS limit_up_count
FROM raw_tdx_blocks_member bm
JOIN raw_tdx_blocks_info   bi ON bi.block_code = bm.block_code
JOIN stock_pool            sp ON sp.symbol = bm.stock_symbol
JOIN raw_basic_daily       bd ON bd.symbol = bm.stock_symbol AND bd.date = $target_date
GROUP BY bd.date, bm.block_code, bi.block_name, bi.block_type
"""

_SQL_BLOCK_DAILY_PCT_HISTORY = """
INSERT INTO block_daily_pct
SELECT
    bd.date                                                                  AS trade_date,
    bm.block_code,
    bi.block_name,
    bi.block_type,
    SUM(CASE WHEN bd.turnover > 0 THEN bd.change_pct * bd.floatmv END)
        / NULLIF(SUM(CASE WHEN bd.turnover > 0 THEN bd.floatmv END), 0)       AS block_pct_1d,
    COUNT(bd.symbol)                                                         AS member_count,
    SUM(CASE WHEN bd.change_pct > 0 THEN 1 ELSE 0 END)                      AS rising_count,
    SUM(CASE
            WHEN RIGHT(bd.symbol,6) LIKE '9%'
                THEN (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.3  * 100) / 100 THEN 1 ELSE 0 END)
            WHEN RIGHT(bd.symbol,6) LIKE '688%' OR RIGHT(bd.symbol,6) LIKE '3%'
                THEN (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.2  * 100) / 100 THEN 1 ELSE 0 END)
            WHEN sp.name LIKE '%ST%'
                THEN (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.05 * 100) / 100 THEN 1 ELSE 0 END)
            ELSE      (CASE WHEN bd.close >= FLOOR(bd.preclose * 1.1  * 100) / 100 THEN 1 ELSE 0 END)
        END)                                                                 AS limit_up_count
FROM raw_tdx_blocks_member bm
JOIN raw_tdx_blocks_info   bi ON bi.block_code = bm.block_code
JOIN stock_pool            sp ON sp.symbol = bm.stock_symbol
JOIN raw_basic_daily       bd ON bd.symbol = bm.stock_symbol
WHERE bd.date BETWEEN $start_date AND $end_date
GROUP BY bd.date, bm.block_code, bi.block_name, bi.block_type
"""

# ---------------------------------------------------------------------------
# Step 1b: rps_block_daily — pure window functions on block_daily_pct
# ---------------------------------------------------------------------------

_SQL_BLOCK_RPS_SINGLE = """
WITH block_returns AS (
    SELECT
        p.*,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 4  PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_5d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 9  PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_10d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 14 PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_15d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 19 PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_20d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 49 PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_50d
    FROM block_daily_pct p
    WHERE p.member_count <= $max_member_count
),
ranked AS (
    SELECT
        r.*,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_5d  NULLS FIRST) * 100 AS bkrps5,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_10d NULLS FIRST) * 100 AS bkrps10,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_15d NULLS FIRST) * 100 AS bkrps15,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_20d NULLS FIRST) * 100 AS bkrps20,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_50d NULLS FIRST) * 100 AS bkrps50
    FROM block_returns r
    WHERE r.trade_date = $target_date
)
INSERT INTO rps_block_daily
SELECT
    r.trade_date, r.block_code, r.block_name, r.block_type,
    r.bkrps5, r.bkrps10, r.bkrps15, r.bkrps20, r.bkrps50,
    r.block_pct_1d, r.block_pct_5d, r.block_pct_10d, r.block_pct_20d, r.block_pct_50d,
    r.member_count, r.rising_count, r.limit_up_count
FROM ranked r
"""

_SQL_BLOCK_RPS_HISTORY = """
WITH block_returns AS (
    SELECT
        p.*,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 4  PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_5d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 9  PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_10d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 14 PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_15d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 19 PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_20d,
        (EXP(SUM(LN(GREATEST(1 + p.block_pct_1d / 100, 0.01)))
            OVER (PARTITION BY p.block_code ORDER BY p.trade_date
                  ROWS BETWEEN 49 PRECEDING AND CURRENT ROW)) - 1) * 100    AS block_pct_50d
    FROM block_daily_pct p
    WHERE p.member_count <= $max_member_count
),
ranked AS (
    SELECT
        r.*,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_5d  NULLS FIRST) * 100 AS bkrps5,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_10d NULLS FIRST) * 100 AS bkrps10,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_15d NULLS FIRST) * 100 AS bkrps15,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_20d NULLS FIRST) * 100 AS bkrps20,
        PERCENT_RANK() OVER (PARTITION BY r.trade_date ORDER BY r.block_pct_50d NULLS FIRST) * 100 AS bkrps50
    FROM block_returns r
    WHERE r.trade_date BETWEEN $start_date AND $end_date
)
INSERT INTO rps_block_daily
SELECT
    r.trade_date, r.block_code, r.block_name, r.block_type,
    r.bkrps5, r.bkrps10, r.bkrps15, r.bkrps20, r.bkrps50,
    r.block_pct_1d, r.block_pct_5d, r.block_pct_10d, r.block_pct_20d, r.block_pct_50d,
    r.member_count, r.rising_count, r.limit_up_count
FROM ranked r
"""

# ---------------------------------------------------------------------------
# Step 1c: block_breadth_daily — market breadth aggregated from per-stock flags
#   reads is_new_high_60 / is_new_low_60 / is_above_ma20 from rps_stock_daily,
#   so calc_stock_rps* must run first.
# ---------------------------------------------------------------------------

_BLOCK_BREADTH_CTE = """
WITH raw AS (
    SELECT
        s.trade_date,
        bm.block_code,
        bi.block_name,
        bi.block_type,
        COUNT(*)                                                       AS member_count,
        SUM(s.is_new_high_60)                                          AS new_high_count,
        SUM(s.is_new_low_60)                                           AS new_low_count,
        SUM(s.is_above_ma20)                                           AS above_ma20_count
    FROM rps_stock_daily        s
    JOIN raw_tdx_blocks_member  bm ON bm.stock_symbol = s.symbol
    JOIN raw_tdx_blocks_info    bi ON bi.block_code    = bm.block_code
    GROUP BY s.trade_date, bm.block_code, bi.block_name, bi.block_type
),
indexed AS (
    SELECT
        r.*,
        (r.new_high_count - r.new_low_count)                           AS nh_nl,
        CASE WHEN (r.new_high_count + r.new_low_count) > 0
             THEN r.new_high_count * 100.0 / (r.new_high_count + r.new_low_count)
             END                                                       AS high_low_index,
        CASE WHEN r.member_count > 0
             THEN r.above_ma20_count * 100.0 / r.member_count
             END                                                       AS breadth_ma20
    FROM raw r
),
smoothed AS (
    SELECT
        i.*,
        AVG(i.high_low_index) OVER (
            PARTITION BY i.block_code ORDER BY i.trade_date
            ROWS BETWEEN 9 PRECEDING AND CURRENT ROW)                  AS high_low_index_ma10
    FROM indexed i
)
INSERT INTO block_breadth_daily
SELECT
    trade_date, block_code, block_name, block_type,
    member_count, new_high_count, new_low_count,
    nh_nl, high_low_index, high_low_index_ma10,
    above_ma20_count, breadth_ma20
FROM smoothed
WHERE {date_filter}
"""

_SQL_BLOCK_BREADTH_SINGLE = _BLOCK_BREADTH_CTE.format(date_filter="trade_date = $target_date")
_SQL_BLOCK_BREADTH_HISTORY = _BLOCK_BREADTH_CTE.format(date_filter="trade_date BETWEEN $start_date AND $end_date")

# ---------------------------------------------------------------------------
# Step 2: rps_stock_daily — uses stock_pool cache instead of repeated filter JOIN
# ---------------------------------------------------------------------------

_STOCK_RPS_CTE = """
WITH returns AS (
    SELECT
        q.date,
        q.symbol,
        q.close                                                               AS close_qfq,
        q.high                                                                AS high_qfq,
        q.low                                                                 AS low_qfq,
        AVG(q.close) OVER (PARTITION BY q.symbol ORDER BY q.date
            ROWS BETWEEN 19  PRECEDING AND CURRENT ROW)                       AS ma20_qfq,
        MIN(q.low)  OVER (PARTITION BY q.symbol ORDER BY q.date
            ROWS BETWEEN 59  PRECEDING AND CURRENT ROW)                       AS llv60_qfq,
        (q.close / NULLIF(LAG(q.close, 5)   OVER w, 0) - 1) * 100           AS pct_5d,
        (q.close / NULLIF(LAG(q.close, 10)  OVER w, 0) - 1) * 100           AS pct_10d,
        (q.close / NULLIF(LAG(q.close, 20)  OVER w, 0) - 1) * 100           AS pct_20d,
        (q.close / NULLIF(LAG(q.close, 50)  OVER w, 0) - 1) * 100           AS pct_50d,
        (q.close / NULLIF(LAG(q.close, 120) OVER w, 0) - 1) * 100           AS pct_120d,
        (q.close / NULLIF(LAG(q.close, 250) OVER w, 0) - 1) * 100           AS pct_250d,
        MAX(q.high) OVER (PARTITION BY q.symbol ORDER BY q.date
            ROWS BETWEEN 59  PRECEDING AND CURRENT ROW)                      AS hhv60_qfq,
        MAX(q.high) OVER (PARTITION BY q.symbol ORDER BY q.date
            ROWS BETWEEN 149 PRECEDING AND CURRENT ROW)                      AS hhv150_qfq,
        MAX(q.high) OVER (PARTITION BY q.symbol ORDER BY q.date
            ROWS BETWEEN 249 PRECEDING AND CURRENT ROW)                      AS hhv250_qfq
    FROM v_stock_qfq q
    JOIN stock_pool sp ON sp.symbol = q.symbol
    {bse_filter}
    WINDOW w AS (PARTITION BY q.symbol ORDER BY q.date)
),
ranked AS (
    SELECT
        r.*,
        PERCENT_RANK() OVER (PARTITION BY r.date ORDER BY r.pct_5d) * 100 AS rps5,
        CASE WHEN r.pct_10d  IS NOT NULL
             THEN PERCENT_RANK() OVER (
                      PARTITION BY r.date, (r.pct_10d  IS NOT NULL)
                      ORDER BY r.pct_10d ) * 100 END               AS rps10,
        CASE WHEN r.pct_20d  IS NOT NULL
             THEN PERCENT_RANK() OVER (
                      PARTITION BY r.date, (r.pct_20d  IS NOT NULL)
                      ORDER BY r.pct_20d ) * 100 END               AS rps20,
        CASE WHEN r.pct_50d  IS NOT NULL
             THEN PERCENT_RANK() OVER (
                      PARTITION BY r.date, (r.pct_50d  IS NOT NULL)
                      ORDER BY r.pct_50d ) * 100 END               AS rps50,
        CASE WHEN r.pct_120d IS NOT NULL
             THEN PERCENT_RANK() OVER (
                      PARTITION BY r.date, (r.pct_120d IS NOT NULL)
                      ORDER BY r.pct_120d) * 100 END               AS rps120,
        CASE WHEN r.pct_250d IS NOT NULL
             THEN PERCENT_RANK() OVER (
                      PARTITION BY r.date, (r.pct_250d IS NOT NULL)
                      ORDER BY r.pct_250d) * 100 END               AS rps250
    FROM returns r
    WHERE r.pct_5d IS NOT NULL
      AND {date_filter}
),
amt_iqr AS (
    -- 最近 N 根有成交日线（含当日）的成交额分位数，停牌/无成交(amount<=0)不计入窗口
    -- 同时算线性插值(R-7, 0.25/0.75)与 Tukey 二分法（前后半段各自中位数）
    SELECT
        k.symbol,
        k.date,
        CAST(k.amount AS DOUBLE)                                              AS amt,
        COUNT(*) OVER w_amt                                                   AS cnt_w,
        QUANTILE_CONT(CAST(k.amount AS DOUBLE), 0.25) OVER w_amt              AS amt_q1,
        QUANTILE_CONT(CAST(k.amount AS DOUBLE), 0.75) OVER w_amt              AS amt_q3,
        QUANTILE_CONT(CAST(k.amount AS DOUBLE), {tukey_p1}) OVER w_amt        AS amt_tq1,
        QUANTILE_CONT(CAST(k.amount AS DOUBLE), {tukey_p3}) OVER w_amt        AS amt_tq3
    FROM raw_kline_daily k
    JOIN stock_pool sp ON sp.symbol = k.symbol
    WHERE k.amount > 0
      AND {amt_upper_bound}
    WINDOW w_amt AS (
        PARTITION BY k.symbol ORDER BY k.date
        ROWS BETWEEN {amt_preceding} PRECEDING AND CURRENT ROW
    )
    QUALIFY {amt_date_filter}
)
INSERT INTO rps_stock_daily (
    trade_date, symbol, name,
    rps5, rps10, rps20, rps50, rps120, rps250,
    pct_5d, pct_10d, pct_20d, pct_50d, pct_120d, pct_250d,
    close_qfq,
    hhv60_qfq, hhv150_qfq, hhv250_qfq,
    h_div_hhv60, h_div_hhv150, h_div_hhv250,
    close_bfq, floatmv, totalmv, turnover, amount, change_pct,
    is_new_high_60, is_new_low_60, is_above_ma20,
    amt_iqr_upper, is_volume_surge,
    amt_iqr_upper_tukey, is_volume_surge_tukey
)
SELECT
    r.date    AS trade_date,
    r.symbol,
    sp.name,
    r.rps5, r.rps10, r.rps20, r.rps50, r.rps120, r.rps250,
    r.pct_5d, r.pct_10d, r.pct_20d, r.pct_50d, r.pct_120d, r.pct_250d,
    r.close_qfq,
    r.hhv60_qfq, r.hhv150_qfq, r.hhv250_qfq,
    r.high_qfq / NULLIF(r.hhv60_qfq,  0) AS h_div_hhv60,
    r.high_qfq / NULLIF(r.hhv150_qfq, 0) AS h_div_hhv150,
    r.high_qfq / NULLIF(r.hhv250_qfq, 0) AS h_div_hhv250,
    b.close   AS close_bfq,
    b.floatmv, b.totalmv, b.turnover, b.amount, b.change_pct,
    CASE WHEN r.high_qfq  >= r.hhv60_qfq  THEN 1 ELSE 0 END AS is_new_high_60,
    CASE WHEN r.low_qfq   <= r.llv60_qfq  THEN 1 ELSE 0 END AS is_new_low_60,
    CASE WHEN r.close_qfq >= r.ma20_qfq   THEN 1 ELSE 0 END AS is_above_ma20,
    CASE WHEN a.cnt_w = {amt_window}
         THEN a.amt_q3 + $vol_surge_k * (a.amt_q3 - a.amt_q1)
         END                                                  AS amt_iqr_upper,
    CASE WHEN a.cnt_w = {amt_window}
          AND a.amt > a.amt_q3 + $vol_surge_k * (a.amt_q3 - a.amt_q1)
         THEN 1 ELSE 0 END                                    AS is_volume_surge,
    CASE WHEN a.cnt_w = {amt_window}
         THEN a.amt_tq3 + $vol_surge_k * (a.amt_tq3 - a.amt_tq1)
         END                                                  AS amt_iqr_upper_tukey,
    CASE WHEN a.cnt_w = {amt_window}
          AND a.amt > a.amt_tq3 + $vol_surge_k * (a.amt_tq3 - a.amt_tq1)
         THEN 1 ELSE 0 END                                    AS is_volume_surge_tukey
FROM ranked r
JOIN stock_pool sp ON sp.symbol = r.symbol
LEFT JOIN v_stock_bfq b ON b.symbol = r.symbol AND b.date = r.date
LEFT JOIN amt_iqr     a ON a.symbol = r.symbol AND a.date = r.date
"""

_DEFAULT_MAX_MEMBER = 100
_DEFAULT_VOL_SURGE_WINDOW = 20
_DEFAULT_VOL_SURGE_K = 1.5
_HS_ONLY_WHERE = (
    "WHERE (RIGHT(sp.symbol, 6) LIKE '6%' OR RIGHT(sp.symbol, 6) LIKE '0%' OR RIGHT(sp.symbol, 6) LIKE '3%')"
)


def _build_stock_rps_sql(
    *,
    single_date: bool,
    vol_surge_window: int = _DEFAULT_VOL_SURGE_WINDOW,
    exclude_bse: bool = True,
) -> str:
    win = int(vol_surge_window)
    if win < 2:
        raise ValueError(f"vol_surge_window must be >= 2, got {vol_surge_window}")
    # Tukey 二分法：将排序后 N 个样本分为前后各 m=floor(N/2) 个，各取中位数
    # 对应 0-based 线性插值位置 (m-1)/2 与 (N-1)-(m-1)/2，换算为 QUANTILE_CONT 概率 p1 / p3
    half = win // 2
    tukey_p1 = ((half - 1) / 2.0) / (win - 1)
    tukey_p3 = 1.0 - tukey_p1
    if single_date:
        date_filter = "r.date = $target_date"
        amt_upper_bound = "k.date <= $target_date"
        amt_date_filter = "k.date = $target_date"
    else:
        date_filter = "r.date BETWEEN $start_date AND $end_date"
        amt_upper_bound = "k.date <= $end_date"
        amt_date_filter = "k.date BETWEEN $start_date AND $end_date"
    return _STOCK_RPS_CTE.format(
        bse_filter=_HS_ONLY_WHERE if exclude_bse else "",
        date_filter=date_filter,
        amt_upper_bound=amt_upper_bound,
        amt_date_filter=amt_date_filter,
        amt_preceding=win - 1,
        amt_window=win,
        tukey_p1=repr(tukey_p1),
        tukey_p3=repr(tukey_p3),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def calc_block_daily_pct(con: duckdb.DuckDBPyConnection, target_date: str) -> int:
    """Compute and cache block equal-weight daily returns for one date.

    Must be called before calc_block_rps for the same date.
    """
    con.execute("DELETE FROM block_daily_pct WHERE trade_date = $1", [target_date])
    con.execute(_SQL_BLOCK_DAILY_PCT_SINGLE, {"target_date": target_date})
    row = con.execute(
        "SELECT COUNT(*) FROM block_daily_pct WHERE trade_date = $1", [target_date]
    ).fetchone()
    return row[0] if row else 0


def calc_block_daily_pct_history(
    con: duckdb.DuckDBPyConnection, start_date: str, end_date: str
) -> int:
    """Bulk compute and cache block daily returns for a date range."""
    con.execute("DELETE FROM block_daily_pct WHERE trade_date BETWEEN $1 AND $2", [start_date, end_date])
    con.execute(_SQL_BLOCK_DAILY_PCT_HISTORY, {"start_date": start_date, "end_date": end_date})
    row = con.execute(
        "SELECT COUNT(*) FROM block_daily_pct WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0


def calc_stock_rps(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    vol_surge_window: int = _DEFAULT_VOL_SURGE_WINDOW,
    vol_surge_k: float = _DEFAULT_VOL_SURGE_K,
    exclude_bse: bool = True,
) -> int:
    con.execute("DELETE FROM rps_stock_daily WHERE trade_date = $1", [target_date])
    sql = _build_stock_rps_sql(
        single_date=True,
        vol_surge_window=vol_surge_window,
        exclude_bse=exclude_bse,
    )
    con.execute(sql, {"target_date": target_date, "vol_surge_k": float(vol_surge_k)})
    row = con.execute(
        "SELECT COUNT(*) FROM rps_stock_daily WHERE trade_date = $1", [target_date]
    ).fetchone()
    return row[0] if row else 0


def calc_stock_rps_history(
    con: duckdb.DuckDBPyConnection,
    start_date: str,
    end_date: str,
    vol_surge_window: int = _DEFAULT_VOL_SURGE_WINDOW,
    vol_surge_k: float = _DEFAULT_VOL_SURGE_K,
    exclude_bse: bool = True,
) -> int:
    con.execute("DELETE FROM rps_stock_daily WHERE trade_date BETWEEN $1 AND $2", [start_date, end_date])
    sql = _build_stock_rps_sql(
        single_date=False,
        vol_surge_window=vol_surge_window,
        exclude_bse=exclude_bse,
    )
    con.execute(sql, {
        "start_date": start_date,
        "end_date": end_date,
        "vol_surge_k": float(vol_surge_k),
    })
    row = con.execute(
        "SELECT COUNT(*) FROM rps_stock_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0


def calc_block_rps(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    max_member_count: int = _DEFAULT_MAX_MEMBER,
) -> int:
    con.execute("DELETE FROM rps_block_daily WHERE trade_date = $1", [target_date])
    con.execute(_SQL_BLOCK_RPS_SINGLE, {"target_date": target_date, "max_member_count": max_member_count})
    row = con.execute(
        "SELECT COUNT(*) FROM rps_block_daily WHERE trade_date = $1", [target_date]
    ).fetchone()
    return row[0] if row else 0


def calc_block_rps_history(
    con: duckdb.DuckDBPyConnection,
    start_date: str,
    end_date: str,
    max_member_count: int = _DEFAULT_MAX_MEMBER,
) -> int:
    con.execute("DELETE FROM rps_block_daily WHERE trade_date BETWEEN $1 AND $2", [start_date, end_date])
    con.execute(_SQL_BLOCK_RPS_HISTORY, {
        "start_date": start_date,
        "end_date": end_date,
        "max_member_count": max_member_count,
    })
    row = con.execute(
        "SELECT COUNT(*) FROM rps_block_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0


def calc_block_breadth(con: duckdb.DuckDBPyConnection, target_date: str) -> int:
    """Compute block market breadth for one date. Requires rps_stock_daily populated.

    high_low_index_ma10 needs the prior 9 trading days present in rps_stock_daily.
    """
    con.execute("DELETE FROM block_breadth_daily WHERE trade_date = $1", [target_date])
    con.execute(_SQL_BLOCK_BREADTH_SINGLE, {"target_date": target_date})
    row = con.execute(
        "SELECT COUNT(*) FROM block_breadth_daily WHERE trade_date = $1", [target_date]
    ).fetchone()
    return row[0] if row else 0


def calc_block_breadth_history(
    con: duckdb.DuckDBPyConnection, start_date: str, end_date: str
) -> int:
    """Bulk compute block market breadth for a date range."""
    con.execute("DELETE FROM block_breadth_daily WHERE trade_date BETWEEN $1 AND $2", [start_date, end_date])
    con.execute(_SQL_BLOCK_BREADTH_HISTORY, {"start_date": start_date, "end_date": end_date})
    row = con.execute(
        "SELECT COUNT(*) FROM block_breadth_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0

# ---------------------------------------------------------------------------
# Step 1d: market_trin_daily — Arms Index (TRIN) for the whole A-share market
#   TRIN = (adv_count / dec_count) / (adv_volume / dec_volume)
#   reads raw_basic_daily (change_pct) + raw_kline_daily (volume/amount),
#   restricted to stock_pool and excluding suspended stocks (volume = 0).
# ---------------------------------------------------------------------------

_SQL_MARKET_TRIN = """
WITH base AS (
    SELECT
        b.date                                                         AS trade_date,
        CASE WHEN RIGHT(b.symbol, 6) LIKE '6%' THEN 'SH'
             WHEN RIGHT(b.symbol, 6) LIKE '0%'
               OR RIGHT(b.symbol, 6) LIKE '3%' THEN 'SZ'
             ELSE 'BJ' END                                             AS exch,
        b.change_pct,
        k.volume,
        k.amount
    FROM raw_basic_daily  b
    JOIN stock_pool       sp ON sp.symbol = b.symbol
    JOIN raw_kline_daily  k  ON k.symbol = b.symbol AND k.date = b.date
    -- 回看 45 个自然日：MA10 / Open-10 需要前 9 个交易日，确保跨春节长假也不截断
    WHERE b.date BETWEEN CAST($start_date AS DATE) - INTERVAL 45 DAY AND CAST($end_date AS DATE)
      AND k.volume > 0
      AND b.change_pct IS NOT NULL
),
agg AS (
    SELECT
        trade_date,
        COALESCE(exch, 'ALL')                                          AS market,
        SUM(CASE WHEN change_pct > 0 THEN 1 ELSE 0 END)                AS adv_count,
        SUM(CASE WHEN change_pct < 0 THEN 1 ELSE 0 END)                AS dec_count,
        SUM(CASE WHEN change_pct = 0 THEN 1 ELSE 0 END)                AS flat_count,
        SUM(CASE WHEN change_pct > 0 THEN volume ELSE 0 END)           AS adv_volume,
        SUM(CASE WHEN change_pct < 0 THEN volume ELSE 0 END)           AS dec_volume,
        SUM(CASE WHEN change_pct > 0 THEN amount ELSE 0 END)           AS adv_amount,
        SUM(CASE WHEN change_pct < 0 THEN amount ELSE 0 END)           AS dec_amount
    FROM base
    GROUP BY GROUPING SETS ((trade_date, exch), (trade_date))
),
ratios AS (
    SELECT
        a.*,
        a.adv_count * 1.0 / NULLIF(a.dec_count, 0)                     AS ad_ratio,
        (a.adv_count * 1.0 / NULLIF(a.dec_count, 0))
            / NULLIF(a.adv_volume / NULLIF(a.dec_volume, 0), 0)        AS trin,
        (a.adv_count * 1.0 / NULLIF(a.dec_count, 0))
            / NULLIF(a.adv_amount / NULLIF(a.dec_amount, 0), 0)        AS trin_amt
    FROM agg a
),
smoothed AS (
    SELECT
        r.*,
        AVG(r.trin) OVER w                                             AS trin_ma10,
        (SUM(r.adv_count) OVER w * 1.0 / NULLIF(SUM(r.dec_count) OVER w, 0))
            / NULLIF(SUM(r.adv_volume) OVER w
                     / NULLIF(SUM(r.dec_volume) OVER w, 0), 0)         AS trin_open10
    FROM ratios r
    WINDOW w AS (PARTITION BY r.market ORDER BY r.trade_date
                 ROWS BETWEEN 9 PRECEDING AND CURRENT ROW)
)
INSERT INTO market_trin_daily
SELECT
    trade_date, market,
    adv_count, dec_count, flat_count,
    adv_volume, dec_volume, adv_amount, dec_amount,
    ad_ratio, trin, trin_amt, trin_ma10, trin_open10
FROM smoothed
WHERE trade_date BETWEEN CAST($start_date AS DATE) AND CAST($end_date AS DATE)
"""


def calc_market_trin_history(
    con: duckdb.DuckDBPyConnection, start_date: str, end_date: str
) -> int:
    """Compute market TRIN (ALL / SH / SZ / BJ) for a date range.

    Independent of rps_stock_daily; MA10 / Open-10 use a 30-calendar-day lookback
    from raw tables, so single-date and history runs give identical results.
    """
    con.execute("DELETE FROM market_trin_daily WHERE trade_date BETWEEN $1 AND $2", [start_date, end_date])
    con.execute(_SQL_MARKET_TRIN, {"start_date": start_date, "end_date": end_date})
    row = con.execute(
        "SELECT COUNT(*) FROM market_trin_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0


def calc_market_trin(con: duckdb.DuckDBPyConnection, target_date: str) -> int:
    """Compute market TRIN for one date (subset of the history calculation)."""
    return calc_market_trin_history(con, target_date, target_date)


# ---------------------------------------------------------------------------
# Full-market breadth & 2026 double-extreme timing radar (market_breadth_daily)
# ---------------------------------------------------------------------------

_SQL_MARKET_BREADTH_TMPL = """
WITH full_bars AS (
    -- 全历史真实上市交易日数 true_bar_cnt，避免增量窗口低估上市天数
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
stock_hist AS (
    -- 回看 750 自然日（≈500 交易日，2 倍年线缓冲）同时覆盖长期停牌、250 日均线/极值、MA200 连续 N 日斜率与 3 日双破窗口，
    -- 单日增量无需全表重扫多年 v_stock_qfq，且与全历史回填严格一致
    SELECT
        q.date                                                                 AS trade_date,
        q.symbol,
        fb.true_bar_cnt,
        CAST(q.close AS DOUBLE)                                                AS close_qfq,
        CAST(q.high  AS DOUBLE)                                                AS high_qfq,
        CAST(q.low   AS DOUBLE)                                                AS low_qfq,
        ROW_NUMBER() OVER w                                                    AS bar_cnt,
        AVG(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 19  PRECEDING AND CURRENT ROW) AS ma20,
        AVG(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 49  PRECEDING AND CURRENT ROW) AS ma50,
        AVG(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS ma120,
        AVG(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 149 PRECEDING AND CURRENT ROW) AS ma150,
        AVG(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 199 PRECEDING AND CURRENT ROW) AS ma200,
        AVG(CAST(q.close AS DOUBLE)) OVER (w ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS ma250,
        MAX(CAST(q.high  AS DOUBLE)) OVER (w ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS hhv250,
        MIN(CAST(q.low   AS DOUBLE)) OVER (w ROWS BETWEEN 199 PRECEDING AND CURRENT ROW) AS llv200,
        MIN(CAST(q.low   AS DOUBLE)) OVER (w ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS prev_llv250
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
    WINDOW w AS (PARTITION BY q.symbol ORDER BY q.date)
),
slope_enriched AS (
    SELECT
        s.*,
        MIN(s.ma200 - s.prev_ma200) OVER (
            PARTITION BY s.symbol ORDER BY s.trade_date
            ROWS BETWEEN {stage2_up_preceding} PRECEDING AND CURRENT ROW
        ) AS min_ma200_slope_nd
    FROM (
        SELECT
            sh.*,
            LAG(sh.ma200, 1) OVER (PARTITION BY sh.symbol ORDER BY sh.trade_date) AS prev_ma200
        FROM stock_hist sh
    ) s
),
daily_agg AS (
    -- 仅聚合 [start_date - 30 天, end_date] 区间，确保跨春节长假后 LAG(1) 与 3 日滚动双破窗口无边界误差
    SELECT
        trade_date,
        COUNT(*)                                                                               AS eligible_total,
        COUNT(*) FILTER (WHERE true_bar_cnt >= 20  AND bar_cnt >= 20)                          AS eligible_ma20_total,
        COUNT(*) FILTER (WHERE true_bar_cnt >= 50  AND bar_cnt >= 50)                          AS eligible_ma50_total,
        COUNT(*) FILTER (WHERE true_bar_cnt >= 120 AND bar_cnt >= 120)                         AS eligible_ma120_total,
        COUNT(*) FILTER (WHERE true_bar_cnt >  60  AND bar_cnt >  60)                          AS eligible_strong_total,
        COUNT(*) FILTER (WHERE true_bar_cnt >  250 AND bar_cnt >  250)                         AS eligible_250_total,
        COUNT(*) FILTER (WHERE true_bar_cnt >= 20  AND bar_cnt >= 20  AND close_qfq > ma20)    AS above_ma20_count,
        COUNT(*) FILTER (WHERE true_bar_cnt >= 50  AND bar_cnt >= 50  AND close_qfq > ma50)    AS above_ma50_count,
        COUNT(*) FILTER (WHERE true_bar_cnt >= 120 AND bar_cnt >= 120 AND close_qfq > ma120)   AS above_ma120_count,
        COUNT(*) FILTER (WHERE true_bar_cnt >  250 AND bar_cnt >  250 AND close_qfq > ma250)   AS above_ma250_count,
        COUNT(*) FILTER (WHERE true_bar_cnt >  250 AND bar_cnt >  250 AND high_qfq >= hhv250)  AS nh250_count,
        COUNT(*) FILTER (WHERE true_bar_cnt >  250 AND bar_cnt >  250 AND low_qfq  <  prev_llv250) AS nl250_count,
        COUNT(*) FILTER (WHERE true_bar_cnt >  60  AND bar_cnt >  60  AND close_qfq >= hhv250 * $strong_high_ratio) AS strong_250_count,
        COUNT(*) FILTER (
            WHERE true_bar_cnt >= {stage2_min_bars} AND bar_cnt >= {stage2_min_bars}
              AND close_qfq > ma50 AND ma50 > ma150 AND ma150 > ma200
              AND min_ma200_slope_nd > 0
              AND llv200 > 0 AND hhv250 > 0
              AND close_qfq >= llv200 * $stage2_above_low_min
              AND close_qfq >= hhv250 * $stage2_near_high_min
        )                                                                                      AS stage2_count
    FROM slope_enriched
    WHERE trade_date >= CAST($start_date AS DATE) - INTERVAL 30 DAY
    GROUP BY trade_date
),
metrics AS (
    SELECT
        a.*,
        above_ma20_count  * 100.0 / NULLIF(eligible_ma20_total,   0)       AS pct_above_ma20,
        above_ma50_count  * 100.0 / NULLIF(eligible_ma50_total,   0)       AS pct_above_ma50,
        above_ma120_count * 100.0 / NULLIF(eligible_ma120_total,  0)       AS pct_above_ma120,
        above_ma250_count * 100.0 / NULLIF(eligible_250_total,    0)       AS pct_above_ma250,
        (nh250_count - nl250_count)                                        AS nh_nl_250_diff,
        (nh250_count - nl250_count) * 100.0 / NULLIF(eligible_250_total, 0) AS nh_nl_250_pct,
        strong_250_count  * 100.0 / NULLIF(eligible_strong_total, 0)       AS strong_250_pct,
        stage2_count      * 100.0 / NULLIF(eligible_250_total,    0)       AS stage2_pct
    FROM daily_agg a
),
radar_flags AS (
    SELECT
        m.*,
        m.nh_nl_250_pct - LAG(m.nh_nl_250_pct, 1) OVER (ORDER BY m.trade_date) AS nh_nl_250_delta1d,
        CASE WHEN m.pct_above_ma50 < $ma50_extreme_low
              AND m.nh_nl_250_pct  < $nh_nl_extreme_low
             THEN 1 ELSE 0 END                                                 AS is_double_break_same,
        CASE WHEN MIN(m.pct_above_ma50) OVER (ORDER BY m.trade_date ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) < $ma50_extreme_low
              AND MIN(m.nh_nl_250_pct)  OVER (ORDER BY m.trade_date ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) < $nh_nl_extreme_low
             THEN 1 ELSE 0 END                                                 AS is_double_break_3d
    FROM metrics m
)
INSERT INTO market_breadth_daily (
    trade_date, eligible_total, eligible_ma50_total, eligible_strong_total, eligible_250_total,
    above_ma20_count, above_ma50_count, above_ma120_count, above_ma250_count,
    pct_above_ma20, pct_above_ma50, pct_above_ma120, pct_above_ma250,
    nh250_count, nl250_count, nh_nl_250_diff, nh_nl_250_pct, nh_nl_250_delta1d,
    strong_250_count, strong_250_pct, stage2_count, stage2_pct,
    is_double_break_same, is_double_break_3d
)
SELECT
    trade_date, eligible_total, eligible_ma50_total, eligible_strong_total, eligible_250_total,
    above_ma20_count, above_ma50_count, above_ma120_count, above_ma250_count,
    pct_above_ma20, pct_above_ma50, pct_above_ma120, pct_above_ma250,
    nh250_count, nl250_count, nh_nl_250_diff, nh_nl_250_pct, nh_nl_250_delta1d,
    strong_250_count, strong_250_pct, stage2_count, stage2_pct,
    is_double_break_same, is_double_break_3d
FROM radar_flags
WHERE trade_date BETWEEN CAST($start_date AS DATE) AND CAST($end_date AS DATE)
"""


def calc_market_breadth_history(
    con: duckdb.DuckDBPyConnection,
    start_date: str,
    end_date: str,
    radar_cfg: dict | None = None,
    pattern_cfg: dict | None = None,
) -> int:
    """计算全市场宽度全景图与双极值择时雷达（market_breadth_daily）。

    剔除北交所、ST/退市整理股，按个股真实上市交易日数动态归一化分母，
    并与 strategy_signals_daily 的 stage2_trend 共享同一套参数与边界口径，
    保证单日增量与全量历史回填结果严格一致。
    """
    rcfg = radar_cfg or {}
    pcfg = pattern_cfg or {}
    ma50_low = float(rcfg.get("ma50_extreme_low", 5.0))
    nh_nl_low = float(rcfg.get("nh_nl_extreme_low", -50.0))
    stage2_up_days = max(1, int(pcfg.get("stage2_up_days", 20)))
    stage2_min_bars = max(251, 200 + stage2_up_days)
    stage2_above_low_min = float(pcfg.get("stage2_above_low_min", 1.30))
    stage2_near_high_min = float(pcfg.get("stage2_near_high_min", 0.75))
    strong_high_ratio = float(pcfg.get("strong_new_high_ratio", 0.90))

    sql = _SQL_MARKET_BREADTH_TMPL.format(
        stage2_up_preceding=stage2_up_days - 1,
        stage2_min_bars=stage2_min_bars,
    )

    con.execute(
        "DELETE FROM market_breadth_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    )
    con.execute(
        sql,
        {
            "start_date": start_date,
            "end_date": end_date,
            "ma50_extreme_low": ma50_low,
            "nh_nl_extreme_low": nh_nl_low,
            "stage2_above_low_min": stage2_above_low_min,
            "stage2_near_high_min": stage2_near_high_min,
            "strong_high_ratio": strong_high_ratio,
        },
    )
    row = con.execute(
        "SELECT COUNT(*) FROM market_breadth_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return row[0] if row else 0


def calc_market_breadth(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    radar_cfg: dict | None = None,
    pattern_cfg: dict | None = None,
) -> int:
    """单日计算 = 历史区间计算的单日子集，保证增量与回填完全一致。"""
    return calc_market_breadth_history(
        con, target_date, target_date, radar_cfg=radar_cfg, pattern_cfg=pattern_cfg
    )

