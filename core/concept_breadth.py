"""概念题材趋势宽度与近 60 日资金趋势计算模块（依托 dragon-engine 特征总线）。

职责：
1. 以 `dragon_theme_members`（按 `theme`）∪ `dragon_stock_home_themes`（按 `home_theme`）构建概念成分股口径，
   剔除 ST / 退市 / 当日无成交标的。
2. 向量化计算概念当日趋势宽度快照（MA20占比%、MA50占比%、NH-NL%、成交额占比%、趋势信号数），
   按动作桶优先级 + 成交额占比 + MA20占比 + 概念名确定性排序。
3. 计算单个概念近 N 日（默认 60 日）量价宽度与资金占比走势；当上游成分股历史不足时，
   自动用最新有效日成分股并集回溯量价宽度并返回 `used_static_backfill = True`。
4. 提供按概念题材聚合成交额异动（放量）个股的 helper，供放量异动页面替代旧二级行业分组。
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd
import yaml

from core.dragon_feed import open_dragon_cursor

_DEFAULT_ENABLED_STRATEGIES: tuple[str, ...] = (
    "ma_volume",
    "strong_new_entry",
    "vcp_contraction",
    "rps_breakout",
    "stage2_trend",
)

_BUCKET_PRIORITY: dict[str, int] = {
    "OFFENSE": 0,
    "PROBE": 1,
    "VETO": 2,
}

SNAPSHOT_COLUMNS: list[str] = [
    "概念题材",
    "当前阶段",
    "动作桶",
    "成分股数",
    "MA20占比%",
    "MA50占比%",
    "NH-NL%",
    "成交额占比%",
    "趋势信号数",
]

SERIES_COLUMNS: list[str] = [
    "日期",
    "MA20占比%",
    "MA50占比%",
    "成交额占比%",
    "成交额占比MA5%",
    "趋势信号数",
]


def _load_thresholds_yaml() -> dict:
    cfg_path = Path(__file__).resolve().parent.parent / "config" / "thresholds.yaml"
    try:
        with open(cfg_path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def get_enabled_strategies(strategies: Iterable[str] | None = None) -> list[str]:
    if strategies is not None:
        return [str(s).strip() for s in strategies if str(s).strip()]
    cfg = _load_thresholds_yaml()
    live = cfg.get("swing_live") or {}
    vals = live.get("enabled_strategies") or _DEFAULT_ENABLED_STRATEGIES
    return [str(s).strip() for s in vals if str(s).strip()]


def show_legacy_l2_breadth_enabled() -> bool:
    cfg = _load_thresholds_yaml()
    ui_cfg = cfg.get("ui") or {}
    return bool(ui_cfg.get("show_legacy_l2_breadth", False))


def _table_exists(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    try:
        con.execute(f"SELECT 1 FROM {name} LIMIT 0").fetchall()
        return True
    except Exception:
        return False


def has_dragon_feed_data(
    con: duckdb.DuckDBPyConnection,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
) -> bool:
    """检查当前环境是否已挂载非空的 dragon_theme_members 或 dragon_stock_home_themes。"""
    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            r1 = cur.execute("SELECT 1 FROM dragon_theme_members LIMIT 1").fetchall()
            if r1:
                return True
            r2 = cur.execute("SELECT 1 FROM dragon_stock_home_themes LIMIT 1").fetchall()
            return bool(r2)
    except Exception:
        return False


def load_concept_breadth_dates(
    con: duckdb.DuckDBPyConnection,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
    limit: int = 120,
) -> list[str]:
    """返回本地行情与 Dragon Feed 交集的最近交易日列表（降序）。"""
    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            rows = cur.execute(
                """
                WITH feed_dates AS (
                    SELECT DISTINCT CAST(trade_date AS DATE) AS d FROM dragon_theme_members
                    UNION
                    SELECT DISTINCT CAST(trade_date AS DATE) AS d FROM dragon_stock_home_themes
                ),
                bounds AS (
                    SELECT MIN(d) AS min_d, MAX(d) AS max_d FROM feed_dates
                ),
                k_dates AS (
                    SELECT DISTINCT date AS d
                    FROM raw_kline_daily
                    WHERE date BETWEEN (SELECT min_d FROM bounds) AND (SELECT max_d FROM bounds)
                )
                SELECT CAST(f.d AS VARCHAR) AS dt
                FROM feed_dates f
                JOIN k_dates k
                  ON k.d = f.d
                ORDER BY f.d DESC
                LIMIT $1
                """,
                [int(limit)],
            ).fetchall()
            return [str(r[0])[:10] for r in rows if r and r[0]]
    except Exception:
        return []


def load_concept_breadth_snapshot(
    con: duckdb.DuckDBPyConnection,
    trade_date: str,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
    min_members: int = 5,
    enabled_strategies: Iterable[str] | None = None,
) -> pd.DataFrame:
    """计算指定交易日各概念题材的趋势宽度与资金占比快照。

    列：概念题材、当前阶段、动作桶、成分股数、MA20占比%、MA50占比%、NH-NL%、成交额占比%、趋势信号数。
    排序：动作桶优先级(OFFENSE=0, PROBE=1, VETO=2, 其他=3) ASC, 成交额占比% DESC, MA20占比% DESC, 概念题材 ASC。
    """
    if not str(trade_date or "").strip():
        return pd.DataFrame(columns=SNAPSHOT_COLUMNS)

    td_str = str(trade_date).strip()[:10]
    strats = get_enabled_strategies(enabled_strategies)

    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            has_name_tbl = _table_exists(cur, "raw_symbol_name")
            has_sig_tbl = _table_exists(cur, "strategy_signals_daily")
            has_pool_tbl = _table_exists(cur, "stock_pool") and bool(
                cur.execute("SELECT 1 FROM stock_pool LIMIT 1").fetchall()
            )
            if not _table_exists(cur, "v_stock_qfq") or not _table_exists(cur, "raw_kline_daily"):
                return pd.DataFrame(columns=SNAPSHOT_COLUMNS)

            pool_join = "JOIN stock_pool sp ON sp.symbol = k.symbol" if has_pool_tbl else ""
            st_join = (
                "LEFT JOIN raw_symbol_name n ON n.symbol = k.symbol"
                if has_name_tbl
                else ""
            )
            st_where = (
                "AND COALESCE(n.name, '') NOT LIKE '%ST%' AND COALESCE(n.name, '') NOT LIKE '%退%'"
                if has_name_tbl
                else ""
            )

            if has_sig_tbl and strats:
                strat_sql = ", ".join("'" + s.replace("'", "''") + "'" for s in strats)
                sig_cte = f"""
                sig_hits AS (
                    SELECT DISTINCT RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                    FROM strategy_signals_daily
                    WHERE trade_date = CAST($1 AS DATE)
                      AND strategy IN ({strat_sql})
                )
                """
            else:
                sig_cte = """
                sig_hits AS (
                    SELECT CAST(NULL AS VARCHAR) AS code6 WHERE 1 = 0
                )
                """

            sql = f"""
            WITH raw_members AS (
                SELECT DISTINCT
                    TRIM(CAST(theme AS VARCHAR)) AS theme,
                    RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                FROM dragon_theme_members
                WHERE trade_date = CAST($1 AS DATE)
                  AND COALESCE(TRIM(theme), '') != ''
                UNION
                SELECT DISTINCT
                    TRIM(CAST(home_theme AS VARCHAR)) AS theme,
                    RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                FROM dragon_stock_home_themes
                WHERE trade_date = CAST($1 AS DATE)
                  AND COALESCE(TRIM(home_theme), '') != ''
            ),
            active_k AS (
                SELECT
                    k.symbol,
                    RIGHT(CAST(k.symbol AS VARCHAR), 6) AS code6,
                    k.amount
                FROM raw_kline_daily k
                {pool_join}
                {st_join}
                WHERE k.date = CAST($1 AS DATE)
                  AND COALESCE(k.amount, 0) > 0
                  AND COALESCE(k.volume, 0) > 0
                  {st_where}
            ),
            mkt_amt AS (
                SELECT COALESCE(SUM(k.amount), 0.0) AS total_amount
                FROM raw_kline_daily k
                {pool_join}
                WHERE k.date = CAST($1 AS DATE)
                  AND COALESCE(k.amount, 0) > 0
            ),
            valid_members AS (
                SELECT DISTINCT m.theme, k.symbol, m.code6, k.amount
                FROM raw_members m
                JOIN active_k k ON k.code6 = m.code6
            ),
            needed_syms AS (
                SELECT DISTINCT symbol FROM valid_members
            ),
            qfq_win AS (
                SELECT
                    q.symbol,
                    q.date,
                    q.close,
                    q.high,
                    q.low,
                    COUNT(*) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
                    ) AS cnt20,
                    AVG(q.close) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
                    ) AS ma20,
                    COUNT(*) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
                    ) AS cnt50,
                    AVG(q.close) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
                    ) AS ma50,
                    COUNT(*) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 249 PRECEDING AND CURRENT ROW
                    ) AS cnt250,
                    MAX(q.high) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 249 PRECEDING AND CURRENT ROW
                    ) AS hhv250,
                    MIN(q.low) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 249 PRECEDING AND CURRENT ROW
                    ) AS llv250
                FROM v_stock_qfq q
                JOIN needed_syms ns ON ns.symbol = q.symbol
                WHERE q.date <= CAST($1 AS DATE)
                  AND q.date >= CAST($1 AS DATE) - INTERVAL '550 DAY'
            ),
            qfq_today AS (
                SELECT
                    symbol,
                    CASE WHEN cnt20 >= 20 THEN 1 ELSE 0 END AS elig20,
                    CASE WHEN cnt20 >= 20 AND close > ma20 THEN 1 ELSE 0 END AS above_ma20,
                    CASE WHEN cnt50 >= 50 THEN 1 ELSE 0 END AS elig50,
                    CASE WHEN cnt50 >= 50 AND close > ma50 THEN 1 ELSE 0 END AS above_ma50,
                    CASE WHEN cnt250 >= 250 THEN 1 ELSE 0 END AS elig250,
                    CASE WHEN cnt250 >= 250 AND high >= hhv250 THEN 1 ELSE 0 END AS is_nh250,
                    CASE WHEN cnt250 >= 250 AND low <= llv250 THEN 1 ELSE 0 END AS is_nl250
                FROM qfq_win
                WHERE date = CAST($1 AS DATE)
            ),
            {sig_cte},
            cyc AS (
                SELECT
                    TRIM(CAST(theme AS VARCHAR)) AS theme,
                    COALESCE(stage_cn, '') AS stage_cn,
                    UPPER(COALESCE(action_bucket, '')) AS action_bucket
                FROM dragon_theme_cycle
                WHERE trade_date = CAST($1 AS DATE)
                QUALIFY ROW_NUMBER() OVER (PARTITION BY TRIM(CAST(theme AS VARCHAR)) ORDER BY theme) = 1
            ),
            agg AS (
                SELECT
                    vm.theme AS "概念题材",
                    COALESCE(c.stage_cn, '') AS "当前阶段",
                    COALESCE(c.action_bucket, '') AS "动作桶",
                    COUNT(DISTINCT vm.symbol) AS "成分股数",
                    ROUND(
                        COALESCE(SUM(q.above_ma20) * 100.0 / NULLIF(SUM(q.elig20), 0), 0.0),
                        1
                    ) AS "MA20占比%",
                    ROUND(
                        COALESCE(SUM(q.above_ma50) * 100.0 / NULLIF(SUM(q.elig50), 0), 0.0),
                        1
                    ) AS "MA50占比%",
                    ROUND(
                        COALESCE((SUM(q.is_nh250) - SUM(q.is_nl250)) * 100.0 / NULLIF(SUM(q.elig250), 0), 0.0),
                        1
                    ) AS "NH-NL%",
                    ROUND(
                        COALESCE(SUM(vm.amount) * 100.0 / NULLIF(MAX(ma.total_amount), 0), 0.0),
                        2
                    ) AS "成交额占比%",
                    COUNT(DISTINCT CASE WHEN sh.code6 IS NOT NULL THEN vm.symbol END) AS "趋势信号数"
                FROM valid_members vm
                LEFT JOIN qfq_today q ON q.symbol = vm.symbol
                LEFT JOIN sig_hits sh ON sh.code6 = vm.code6
                LEFT JOIN cyc c ON c.theme = vm.theme
                CROSS JOIN mkt_amt ma
                GROUP BY vm.theme, c.stage_cn, c.action_bucket
                HAVING COUNT(DISTINCT vm.symbol) >= $2
            )
            SELECT * FROM agg
            ORDER BY
                CASE "动作桶"
                    WHEN 'OFFENSE' THEN 0
                    WHEN 'PROBE' THEN 1
                    WHEN 'VETO' THEN 2
                    ELSE 3
                END ASC,
                "成交额占比%" DESC,
                "MA20占比%" DESC,
                "概念题材" ASC
            """
            df = cur.execute(sql, [td_str, int(min_members)]).df()
            if df.empty:
                return pd.DataFrame(columns=SNAPSHOT_COLUMNS)
            return df[SNAPSHOT_COLUMNS].reset_index(drop=True)
    except Exception:
        return pd.DataFrame(columns=SNAPSHOT_COLUMNS)


def load_concept_breadth_series(
    con: duckdb.DuckDBPyConnection,
    theme: str,
    end_date: str,
    *,
    lookback_days: int = 60,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
    enabled_strategies: Iterable[str] | None = None,
) -> tuple[pd.DataFrame, bool]:
    """计算单个概念题材近 lookback_days 交易日的量价宽度与资金趋势。

    返回 `(series_df, used_static_backfill)`：
    - `series_df` 按 `日期 ASC` 包含：`日期`、`MA20占比%`、`MA50占比%`、`成交额占比%`、`成交额占比MA5%`、`趋势信号数`。
    - 当 `dragon_theme_members` / `dragon_stock_home_themes` 覆盖天数不足 `lookback_days` 时，
      自动取该概念最新有效日的成分股并集回溯计算未覆盖交易日的量价宽度，并置 `used_static_backfill = True`。
    """
    theme_clean = str(theme or "").strip()
    if not theme_clean or not str(end_date or "").strip():
        return pd.DataFrame(columns=SERIES_COLUMNS), False

    end_str = str(end_date).strip()[:10]
    n_days = max(1, int(lookback_days))
    strats = get_enabled_strategies(enabled_strategies)

    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            if not _table_exists(cur, "v_stock_qfq") or not _table_exists(cur, "raw_kline_daily"):
                return pd.DataFrame(columns=SERIES_COLUMNS), False

            date_rows = cur.execute(
                """
                SELECT DISTINCT CAST(date AS DATE) AS d
                FROM raw_kline_daily
                WHERE date <= CAST($1 AS DATE)
                ORDER BY d DESC
                LIMIT $2
                """,
                [end_str, n_days],
            ).fetchall()
            if not date_rows:
                return pd.DataFrame(columns=SERIES_COLUMNS), False
            trading_dates = sorted(pd.to_datetime(r[0]).date() for r in date_rows if r and r[0] is not None)
            if not trading_dates:
                return pd.DataFrame(columns=SERIES_COLUMNS), False

            min_d = trading_dates[0]
            max_d = trading_dates[-1]

            # 1. 拉取区间内该概念的 PIT 成分股映射（members ∪ home_themes）
            pit_rows = cur.execute(
                """
                SELECT DISTINCT CAST(trade_date AS DATE) AS d, RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                FROM dragon_theme_members
                WHERE TRIM(CAST(theme AS VARCHAR)) = $1
                  AND trade_date >= CAST($2 AS DATE)
                  AND trade_date <= CAST($3 AS DATE)
                UNION
                SELECT DISTINCT CAST(trade_date AS DATE) AS d, RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                FROM dragon_stock_home_themes
                WHERE TRIM(CAST(home_theme AS VARCHAR)) = $1
                  AND trade_date >= CAST($2 AS DATE)
                  AND trade_date <= CAST($3 AS DATE)
                """,
                [theme_clean, min_d.isoformat(), max_d.isoformat()],
            ).fetchall()

            pit_by_date: dict = {}
            for d_raw, c6 in pit_rows:
                if d_raw is None or not c6:
                    continue
                pit_by_date.setdefault(pd.to_datetime(d_raw).date(), set()).add(str(c6).strip())

            # 检查是否所有交易日均有 PIT 成分股覆盖
            missing_dates = [d for d in trading_dates if d not in pit_by_date]
            used_static_backfill = len(missing_dates) > 0

            static_codes: set[str] = set()
            if used_static_backfill:
                # 找 <= end_date 最近一个存在该概念成分股的日期
                latest_rows = cur.execute(
                    """
                    SELECT MAX(d) FROM (
                        SELECT CAST(trade_date AS DATE) AS d
                        FROM dragon_theme_members
                        WHERE TRIM(CAST(theme AS VARCHAR)) = $1 AND trade_date <= CAST($2 AS DATE)
                        UNION ALL
                        SELECT CAST(trade_date AS DATE) AS d
                        FROM dragon_stock_home_themes
                        WHERE TRIM(CAST(home_theme AS VARCHAR)) = $1 AND trade_date <= CAST($2 AS DATE)
                    )
                    """,
                    [theme_clean, max_d.isoformat()],
                ).fetchall()
                if not latest_rows or latest_rows[0][0] is None:
                    return pd.DataFrame(columns=SERIES_COLUMNS), False
                latest_d = pd.to_datetime(latest_rows[0][0]).date()
                if latest_d in pit_by_date:
                    static_codes = set(pit_by_date[latest_d])
                else:
                    s_rows = cur.execute(
                        """
                        SELECT DISTINCT RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                        FROM dragon_theme_members
                        WHERE TRIM(CAST(theme AS VARCHAR)) = $1 AND trade_date = CAST($2 AS DATE)
                        UNION
                        SELECT DISTINCT RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                        FROM dragon_stock_home_themes
                        WHERE TRIM(CAST(home_theme AS VARCHAR)) = $1 AND trade_date = CAST($2 AS DATE)
                        """,
                        [theme_clean, latest_d.isoformat()],
                    ).fetchall()
                    static_codes = {str(r[0]).strip() for r in s_rows if r and r[0]}
                if not static_codes:
                    return pd.DataFrame(columns=SERIES_COLUMNS), False

            # 构建完整的 (date, code6) 成员表
            pair_records: list[tuple] = []
            for d in trading_dates:
                codes = pit_by_date.get(d) or static_codes
                for c6 in codes:
                    pair_records.append((d, c6))
            if not pair_records:
                return pd.DataFrame(columns=SERIES_COLUMNS), False

            pairs_df = pd.DataFrame(pair_records, columns=["trade_date", "code6"])
            cur.register("_cb_pairs", pairs_df)

            has_name_tbl = _table_exists(cur, "raw_symbol_name")
            has_sig_tbl = _table_exists(cur, "strategy_signals_daily")
            has_pool_tbl = _table_exists(cur, "stock_pool") and bool(
                cur.execute("SELECT 1 FROM stock_pool LIMIT 1").fetchall()
            )
            pool_join = "JOIN stock_pool sp ON sp.symbol = k.symbol" if has_pool_tbl else ""
            st_join = "LEFT JOIN raw_symbol_name n ON n.symbol = k.symbol" if has_name_tbl else ""
            st_where = (
                "AND COALESCE(n.name, '') NOT LIKE '%ST%' AND COALESCE(n.name, '') NOT LIKE '%退%'"
                if has_name_tbl
                else ""
            )

            if has_sig_tbl and strats:
                strat_sql = ", ".join("'" + s.replace("'", "''") + "'" for s in strats)
                sig_cte = f"""
                sig_hits AS (
                    SELECT DISTINCT CAST(trade_date AS DATE) AS d, RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                    FROM strategy_signals_daily
                    WHERE trade_date >= CAST($1 AS DATE)
                      AND trade_date <= CAST($2 AS DATE)
                      AND strategy IN ({strat_sql})
                )
                """
            else:
                sig_cte = """
                sig_hits AS (
                    SELECT CAST(NULL AS DATE) AS d, CAST(NULL AS VARCHAR) AS code6 WHERE 1 = 0
                )
                """

            sql = f"""
            WITH pairs AS (
                SELECT CAST(trade_date AS DATE) AS d, CAST(code6 AS VARCHAR) AS code6
                FROM _cb_pairs
            ),
            needed_codes AS (
                SELECT DISTINCT code6 FROM pairs
            ),
            mkt_amt AS (
                SELECT CAST(k.date AS DATE) AS d, COALESCE(SUM(k.amount), 0.0) AS total_amount
                FROM raw_kline_daily k
                {pool_join}
                WHERE k.date >= CAST($1 AS DATE)
                  AND k.date <= CAST($2 AS DATE)
                  AND COALESCE(k.amount, 0) > 0
                GROUP BY CAST(k.date AS DATE)
            ),
            k_sub AS (
                SELECT
                    CAST(k.date AS DATE) AS d,
                    k.symbol,
                    RIGHT(CAST(k.symbol AS VARCHAR), 6) AS code6,
                    k.amount
                FROM raw_kline_daily k
                JOIN needed_codes nc ON nc.code6 = RIGHT(CAST(k.symbol AS VARCHAR), 6)
                {pool_join}
                {st_join}
                WHERE k.date >= CAST($1 AS DATE)
                  AND k.date <= CAST($2 AS DATE)
                  AND COALESCE(k.amount, 0) > 0
                  AND COALESCE(k.volume, 0) > 0
                  {st_where}
            ),
            needed_syms AS (
                SELECT DISTINCT symbol FROM k_sub
            ),
            qfq_win AS (
                SELECT
                    CAST(q.date AS DATE) AS d,
                    q.symbol,
                    q.close,
                    COUNT(*) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
                    ) AS cnt20,
                    AVG(q.close) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
                    ) AS ma20,
                    COUNT(*) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
                    ) AS cnt50,
                    AVG(q.close) OVER (
                        PARTITION BY q.symbol ORDER BY q.date
                        ROWS BETWEEN 49 PRECEDING AND CURRENT ROW
                    ) AS ma50
                FROM v_stock_qfq q
                JOIN needed_syms ns ON ns.symbol = q.symbol
                WHERE q.date <= CAST($2 AS DATE)
                  AND q.date >= CAST($1 AS DATE) - INTERVAL '120 DAY'
            ),
            {sig_cte},
            joined AS (
                SELECT
                    p.d,
                    k.symbol,
                    p.code6,
                    k.amount,
                    CASE WHEN q.cnt20 >= 20 THEN 1 ELSE 0 END AS elig20,
                    CASE WHEN q.cnt20 >= 20 AND q.close > q.ma20 THEN 1 ELSE 0 END AS above_ma20,
                    CASE WHEN q.cnt50 >= 50 THEN 1 ELSE 0 END AS elig50,
                    CASE WHEN q.cnt50 >= 50 AND q.close > q.ma50 THEN 1 ELSE 0 END AS above_ma50,
                    CASE WHEN sh.code6 IS NOT NULL THEN 1 ELSE 0 END AS has_sig
                FROM pairs p
                JOIN k_sub k ON k.d = p.d AND k.code6 = p.code6
                LEFT JOIN qfq_win q ON q.d = k.d AND q.symbol = k.symbol
                LEFT JOIN sig_hits sh ON sh.d = p.d AND sh.code6 = p.code6
            )
            SELECT
                CAST(j.d AS VARCHAR) AS "日期",
                ROUND(COALESCE(SUM(j.above_ma20) * 100.0 / NULLIF(SUM(j.elig20), 0), 0.0), 1) AS "MA20占比%",
                ROUND(COALESCE(SUM(j.above_ma50) * 100.0 / NULLIF(SUM(j.elig50), 0), 0.0), 1) AS "MA50占比%",
                ROUND(COALESCE(SUM(j.amount) * 100.0 / NULLIF(MAX(ma.total_amount), 0), 0.0), 2) AS "成交额占比%",
                COUNT(DISTINCT CASE WHEN j.has_sig = 1 THEN j.symbol END) AS "趋势信号数"
            FROM joined j
            LEFT JOIN mkt_amt ma ON ma.d = j.d
            GROUP BY j.d
            ORDER BY j.d ASC
            """
            df = cur.execute(sql, [min_d.isoformat(), max_d.isoformat()]).df()
            if df.empty:
                return pd.DataFrame(columns=SERIES_COLUMNS), used_static_backfill
            df["成交额占比MA5%"] = df["成交额占比%"].rolling(5, min_periods=1).mean().round(2)
            return df[SERIES_COLUMNS].reset_index(drop=True), used_static_backfill
    except Exception:
        return pd.DataFrame(columns=SERIES_COLUMNS), False


MEMBER_DETAIL_COLUMNS = [
    "代码",
    "名称",
    "来源",
    "角色",
    "归属纯度%",
    "成交额亿",
    "概念内占比%",
    "涨跌幅%",
    "站上MA20",
    "站上MA50",
    "所属行业",
]


def load_concept_members_detail(
    con: duckdb.DuckDBPyConnection,
    theme: str,
    trade_date: str,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
) -> pd.DataFrame:
    """加载指定概念题材在指定交易日的全部有效成分股明细（按成交额降序，用于核验成分纯度与大盘股占比）。"""
    from core.dragon_feed import DRAGON_ROLE_CN

    th_str = str(theme or "").strip()
    td_str = str(trade_date or "").strip()[:10]
    if not th_str or not td_str:
        return pd.DataFrame(columns=MEMBER_DETAIL_COLUMNS)

    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            if not _table_exists(cur, "raw_kline_daily") or not _table_exists(cur, "v_stock_qfq"):
                return pd.DataFrame(columns=MEMBER_DETAIL_COLUMNS)

            has_pool = False
            if _table_exists(cur, "stock_pool"):
                try:
                    has_pool = cur.execute("SELECT 1 FROM stock_pool LIMIT 1").fetchone() is not None
                except Exception:
                    has_pool = False
            has_name = _table_exists(cur, "raw_symbol_name")
            has_basic = _table_exists(cur, "raw_basic_daily")
            has_ind = _table_exists(cur, "raw_tdx_blocks_member") and _table_exists(cur, "raw_tdx_blocks_info")

            if has_pool:
                excl_cte = """
                excluded_codes AS (
                    SELECT DISTINCT RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                    FROM stock_pool
                    WHERE name IS NULL OR name LIKE '%ST%' OR name LIKE '%退%'
                )"""
                pool_join = "JOIN stock_pool sp ON sp.symbol = k.symbol"
                name_expr = "COALESCE(sp.name, m_name, k.symbol)"
            elif has_name:
                excl_cte = """
                excluded_codes AS (
                    SELECT DISTINCT RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                    FROM raw_symbol_name
                    WHERE name IS NULL OR name LIKE '%ST%' OR name LIKE '%退%'
                )"""
                pool_join = "LEFT JOIN raw_symbol_name sn ON sn.symbol = k.symbol"
                name_expr = "COALESCE(sn.name, m_name, k.symbol)"
            else:
                excl_cte = "excluded_codes AS (SELECT CAST(NULL AS VARCHAR) AS code6 WHERE 1 = 0)"
                pool_join = ""
                name_expr = "COALESCE(m_name, k.symbol)"

            chg_join = (
                "LEFT JOIN raw_basic_daily bd ON bd.symbol = k.symbol AND CAST(bd.date AS DATE) = CAST($2 AS DATE)"
                if has_basic
                else ""
            )
            chg_expr = "ROUND(CAST(bd.change_pct AS DOUBLE), 2)" if has_basic else "NULL::DOUBLE"

            if has_ind:
                ind_cte = """
                ind_map AS (
                    SELECT
                        RIGHT(CAST(bm.stock_symbol AS VARCHAR), 6) AS code6,
                        STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS ind_name
                    FROM raw_tdx_blocks_member bm
                    JOIN raw_tdx_blocks_info i ON i.block_code = bm.block_code
                    WHERE i.block_type = 'tdx_research' AND i.block_level = 2
                    GROUP BY RIGHT(CAST(bm.stock_symbol AS VARCHAR), 6)
                )"""
                ind_join = "LEFT JOIN ind_map im ON im.code6 = k.code6"
                ind_expr = "COALESCE(im.ind_name, '')"
            else:
                ind_cte = "ind_map AS (SELECT CAST(NULL AS VARCHAR) AS code6, CAST('' AS VARCHAR) AS ind_name WHERE 1 = 0)"
                ind_join = "LEFT JOIN ind_map im ON im.code6 = k.code6"
                ind_expr = "''"

            sql = f"""
            WITH {excl_cte},
            {ind_cte},
            m_day AS (
                SELECT
                    RIGHT(CAST(symbol AS VARCHAR), 6) AS code6,
                    COALESCE(name, '') AS m_name,
                    COALESCE(role, '') AS role,
                    action_score,
                    COALESCE(is_vetoed, FALSE) AS is_vetoed,
                    COALESCE(veto_code, '') AS veto_code
                FROM dragon_theme_members
                WHERE trade_date = CAST($2 AS DATE)
                  AND TRIM(CAST(theme AS VARCHAR)) = $1
                QUALIFY ROW_NUMBER() OVER (
                    PARTITION BY RIGHT(CAST(symbol AS VARCHAR), 6)
                    ORDER BY COALESCE(action_score, -1.0) DESC
                ) = 1
            ),
            h_day AS (
                SELECT
                    RIGHT(CAST(symbol AS VARCHAR), 6) AS code6,
                    home_share
                FROM dragon_stock_home_themes
                WHERE trade_date = CAST($2 AS DATE)
                  AND TRIM(CAST(home_theme AS VARCHAR)) = $1
                QUALIFY ROW_NUMBER() OVER (
                    PARTITION BY RIGHT(CAST(symbol AS VARCHAR), 6)
                    ORDER BY COALESCE(home_share, -1.0) DESC
                ) = 1
            ),
            u_codes AS (
                SELECT code6 FROM m_day
                UNION
                SELECT code6 FROM h_day
            ),
            active_k AS (
                SELECT
                    k.symbol,
                    RIGHT(CAST(k.symbol AS VARCHAR), 6) AS code6,
                    CAST(k.amount AS DOUBLE) AS amount,
                    {name_expr} AS stock_name,
                    {chg_expr} AS chg_pct
                FROM raw_kline_daily k
                {pool_join}
                LEFT JOIN (SELECT code6, m_name FROM m_day) mn ON mn.code6 = RIGHT(CAST(k.symbol AS VARCHAR), 6)
                {chg_join}
                WHERE k.date = CAST($2 AS DATE)
                  AND k.volume > 0
                  AND k.amount > 0
                  AND RIGHT(CAST(k.symbol AS VARCHAR), 6) NOT IN (SELECT code6 FROM excluded_codes)
                  AND RIGHT(CAST(k.symbol AS VARCHAR), 6) IN (SELECT code6 FROM u_codes)
                QUALIFY ROW_NUMBER() OVER (PARTITION BY RIGHT(CAST(k.symbol AS VARCHAR), 6) ORDER BY k.amount DESC, k.symbol ASC) = 1
            ),
            qfq_win AS (
                SELECT
                    q.symbol,
                    CAST(q.date AS DATE) AS d,
                    CAST(q.close AS DOUBLE) AS close,
                    AVG(CAST(q.close AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
                    COUNT(*) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS cnt20,
                    AVG(CAST(q.close AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS ma50,
                    COUNT(*) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS cnt50
                FROM v_stock_qfq q
                WHERE q.symbol IN (SELECT symbol FROM active_k)
                  AND q.date <= CAST($2 AS DATE)
                  AND q.date >= CAST($2 AS DATE) - INTERVAL '180 DAY'
                  AND q.close > 0
            ),
            qfq_td AS (
                SELECT symbol, close, ma20, cnt20, ma50, cnt50
                FROM qfq_win
                WHERE d = CAST($2 AS DATE)
            ),
            tot AS (
                SELECT SUM(amount) AS sum_amt FROM active_k
            )
            SELECT
                k.symbol AS "代码",
                k.stock_name AS "名称",
                CASE
                    WHEN m.code6 IS NOT NULL AND (
                        TRIM(COALESCE(m.role, '')) != ''
                        OR m.action_score IS NOT NULL
                        OR m.is_vetoed = TRUE
                        OR TRIM(COALESCE(m.veto_code, '')) != ''
                    ) THEN '当日梯队'
                    WHEN m.code6 IS NOT NULL THEN '广义扩边'
                    ELSE '历史归属'
                END AS "来源",
                COALESCE(m.role, '') AS _role_raw,
                ROUND(h.home_share * 100.0, 0) AS "归属纯度%",
                ROUND(k.amount / 1e8, 2) AS "成交额亿",
                ROUND(k.amount * 100.0 / NULLIF((SELECT sum_amt FROM tot), 0), 1) AS "概念内占比%",
                k.chg_pct AS "涨跌幅%",
                CASE WHEN q.cnt20 >= 20 AND q.close > q.ma20 THEN '是' WHEN q.cnt20 >= 20 THEN '否' ELSE '—' END AS "站上MA20",
                CASE WHEN q.cnt50 >= 50 AND q.close > q.ma50 THEN '是' WHEN q.cnt50 >= 50 THEN '否' ELSE '—' END AS "站上MA50",
                {ind_expr} AS "所属行业"
            FROM active_k k
            LEFT JOIN m_day m ON m.code6 = k.code6
            LEFT JOIN h_day h ON h.code6 = k.code6
            LEFT JOIN qfq_td q ON q.symbol = k.symbol
            {ind_join}
            ORDER BY k.amount DESC, k.symbol ASC
            """
            df = cur.execute(sql, [th_str, td_str]).df()
            if df.empty:
                return pd.DataFrame(columns=MEMBER_DETAIL_COLUMNS)
            df["角色"] = [DRAGON_ROLE_CN.get(str(r or "").strip().upper(), "") for r in df["_role_raw"]]
            return df[MEMBER_DETAIL_COLUMNS].reset_index(drop=True)
    except Exception:
        return pd.DataFrame(columns=MEMBER_DETAIL_COLUMNS)


def load_volume_surge_concepts(
    con: duckdb.DuckDBPyConnection,
    trade_date: str,
    *,
    exclude_st: bool = True,
    upper_col: str = "amt_iqr_upper_tukey",
    flag_col: str = "is_volume_surge_tukey",
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
) -> pd.DataFrame:
    """按概念题材（dragon_theme_members ∪ dragon_stock_home_themes）聚合成交额异动个股。"""
    if not str(trade_date or "").strip():
        return pd.DataFrame()
    td_str = str(trade_date).strip()[:10]
    st_filter = "AND r.name NOT LIKE '%ST%' AND r.name NOT LIKE '%退%'" if exclude_st else ""
    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            if not _table_exists(cur, "rps_stock_daily"):
                return pd.DataFrame()
            sql = f"""
            WITH raw_members AS (
                SELECT DISTINCT
                    TRIM(CAST(theme AS VARCHAR)) AS theme,
                    RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                FROM dragon_theme_members
                WHERE trade_date = CAST($1 AS DATE)
                  AND COALESCE(TRIM(theme), '') != ''
                UNION
                SELECT DISTINCT
                    TRIM(CAST(home_theme AS VARCHAR)) AS theme,
                    RIGHT(CAST(symbol AS VARCHAR), 6) AS code6
                FROM dragon_stock_home_themes
                WHERE trade_date = CAST($1 AS DATE)
                  AND COALESCE(TRIM(home_theme), '') != ''
            ),
            cyc AS (
                SELECT
                    TRIM(CAST(theme AS VARCHAR)) AS theme,
                    COALESCE(stage_cn, '') AS stage_cn,
                    UPPER(COALESCE(action_bucket, '')) AS action_bucket
                FROM dragon_theme_cycle
                WHERE trade_date = CAST($1 AS DATE)
                QUALIFY ROW_NUMBER() OVER (PARTITION BY TRIM(CAST(theme AS VARCHAR)) ORDER BY theme) = 1
            )
            SELECT
                m.theme                                                              AS 概念题材,
                COALESCE(c.stage_cn, '')                                             AS 当前阶段,
                COALESCE(c.action_bucket, '')                                        AS 动作桶,
                COUNT(*) FILTER (WHERE r.{flag_col} = 1)                             AS 放量家数,
                COUNT(*)                                                             AS 概念成员数,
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
            FROM raw_members m
            JOIN rps_stock_daily r
              ON r.trade_date = CAST($1 AS DATE)
             AND RIGHT(CAST(r.symbol AS VARCHAR), 6) = m.code6
            LEFT JOIN cyc c ON c.theme = m.theme
            WHERE 1 = 1
              {st_filter}
            GROUP BY m.theme, c.stage_cn, c.action_bucket
            HAVING COUNT(*) FILTER (WHERE r.{flag_col} = 1) > 0
            ORDER BY 放量家数 DESC, 放量占比 DESC, 概念题材 ASC
            """
            return cur.execute(sql, [td_str]).df()
    except Exception:
        return pd.DataFrame()
