"""情绪周期：涨跌停/炸板股池同步（东方财富 Push2Ex 直连，零 akshare 依赖）。

东方财富的 zt/dt/zbgc 股池只保留近期数据（一般 ~60 天），需尽早抓取存档。
symbol 统一转成交易所前缀格式（sh/sz/bj + 6 位），与 raw_* 表一致以便 JOIN。

用法：
    from core.db import get_connection, init_tables
    from core.sentiment_sync import sync_pools, sync_pools_range
    con = get_connection("your.duckdb"); init_tables(con)
    sync_pools(con, "20260613")                       # 单日
    sync_pools_range(con, "20260101", "20260613")     # 区间（优先按本地日线交易日历过滤）
"""
from __future__ import annotations

from datetime import date as _date, timedelta
import json
import time
from typing import Any
import urllib.parse
import urllib.request

import duckdb
import pandas as pd

_EM_UT = "7eea3edcaed734bea9cbfc24409ed989"
_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}


def _to_prefixed(code: str) -> str:
    """6 位代码 → 交易所前缀格式，与 raw_* 表一致。

    6/5/9(科创+沪B) 688 → sh；0/2/3 → sz；4/8/92 三板/北交 → bj。
    """
    code = str(code).zfill(6)
    head = code[0]
    if head in ("6", "5"):
        return "sh" + code
    if code.startswith("688") or code.startswith("900"):
        return "sh" + code
    if head in ("0", "2", "3"):
        return "sz" + code
    if head in ("4", "8", "9"):
        return "bj" + code
    return "sh" + code  # 兜底


def _num(series):
    """转数值，'-'/空 → NULL。"""
    return pd.to_numeric(series, errors="coerce")


def _fmt_hhmmss(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    s = str(raw).strip()
    if s.isdigit():
        return s.zfill(6)
    return s


def _fmt_zttj(raw: Any) -> str:
    if isinstance(raw, dict):
        days = raw.get("days")
        ct = raw.get("ct")
        if days is not None and ct is not None:
            return f"{days}/{ct}"
    return "" if raw is None else str(raw)


def _fetch_em_pool(endpoint: str, date_ymd: str, sort: str, timeout: float = 15.0) -> list[dict[str, Any]] | None:
    params = urllib.parse.urlencode({
        "ut": _EM_UT,
        "dpt": "wz.ztzt",
        "Pageindex": "0",
        "pagesize": "10000",
        "sort": sort,
        "date": str(date_ymd).replace("-", ""),
    })
    url = f"https://push2ex.eastmoney.com/{endpoint}?{params}"
    req = urllib.request.Request(url, headers=_EM_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    pool = data.get("pool")
    return pool if isinstance(pool, list) else None


def _parse_zt_pool(pool: list[dict[str, Any]], date_ymd: str) -> pd.DataFrame:
    if not pool:
        return pd.DataFrame()
    rows = []
    iso = _to_date(date_ymd)
    for item in pool:
        p_raw = item.get("p")
        rows.append({
            "trade_date": iso,
            "symbol": _to_prefixed(str(item.get("c", ""))),
            "name": str(item.get("n") or ""),
            "close": (float(p_raw) / 1000.0) if p_raw is not None else None,
            "pct_change": item.get("zdp"),
            "amount": item.get("amount"),
            "floatmv": item.get("ltsz"),
            "turnover": item.get("hs"),
            "seal_amount": item.get("fund"),
            "first_seal_time": _fmt_hhmmss(item.get("fbt")),
            "last_seal_time": _fmt_hhmmss(item.get("lbt")),
            "open_count": item.get("zbc"),
            "zt_stat": _fmt_zttj(item.get("zttj")),
            "consecutive": item.get("lbc"),
            "industry": str(item.get("hybk") or ""),
        })
    out = pd.DataFrame(rows)
    for c in ("close", "pct_change", "amount", "floatmv", "turnover", "seal_amount"):
        out[c] = _num(out[c])
    for c in ("open_count", "consecutive"):
        out[c] = _num(out[c]).astype("Int64")
    return out


def _parse_dt_pool(pool: list[dict[str, Any]], date_ymd: str) -> pd.DataFrame:
    if not pool:
        return pd.DataFrame()
    rows = []
    iso = _to_date(date_ymd)
    for item in pool:
        p_raw = item.get("p")
        rows.append({
            "trade_date": iso,
            "symbol": _to_prefixed(str(item.get("c", ""))),
            "name": str(item.get("n") or ""),
            "close": (float(p_raw) / 1000.0) if p_raw is not None else None,
            "pct_change": item.get("zdp"),
            "amount": item.get("amount"),
            "floatmv": item.get("ltsz"),
            "turnover": item.get("hs"),
            "seal_amount": item.get("fund"),
            "last_seal_time": _fmt_hhmmss(item.get("lbt")),
            "consecutive_dt": item.get("days"),
            "open_count": item.get("oc"),
            "industry": str(item.get("hybk") or ""),
        })
    out = pd.DataFrame(rows)
    for c in ("close", "pct_change", "amount", "floatmv", "turnover", "seal_amount"):
        out[c] = _num(out[c])
    for c in ("consecutive_dt", "open_count"):
        out[c] = _num(out[c]).astype("Int64")
    return out


def _parse_zbgc_pool(pool: list[dict[str, Any]], date_ymd: str) -> pd.DataFrame:
    if not pool:
        return pd.DataFrame()
    rows = []
    iso = _to_date(date_ymd)
    for item in pool:
        p_raw = item.get("p")
        rows.append({
            "trade_date": iso,
            "symbol": _to_prefixed(str(item.get("c", ""))),
            "name": str(item.get("n") or ""),
            "close": (float(p_raw) / 1000.0) if p_raw is not None else None,
            "pct_change": item.get("zdp"),
            "amount": item.get("amount"),
            "floatmv": item.get("ltsz"),
            "turnover": item.get("hs"),
            "speed": item.get("zs"),
            "first_seal_time": _fmt_hhmmss(item.get("fbt")),
            "open_count": item.get("zbc"),
            "zt_stat": _fmt_zttj(item.get("zttj")),
            "amplitude": item.get("zf"),
            "industry": str(item.get("hybk") or ""),
        })
    out = pd.DataFrame(rows)
    for c in ("close", "pct_change", "amount", "floatmv", "turnover", "speed", "amplitude"):
        out[c] = _num(out[c])
    out["open_count"] = _num(out["open_count"]).astype("Int64")
    return out


def _sync_zt(con: duckdb.DuckDBPyConnection, date: str) -> int:
    pool = _fetch_em_pool("getTopicZTPool", date, sort="fbt:asc")
    if pool is None:
        return 0
    out = _parse_zt_pool(pool, date)
    return _insert(con, "zt_pool_daily", out, date)


def _sync_dt(con: duckdb.DuckDBPyConnection, date: str) -> int:
    pool = _fetch_em_pool("getTopicDTPool", date, sort="fund:asc")
    if pool is None:
        return 0
    out = _parse_dt_pool(pool, date)
    return _insert(con, "dt_pool_daily", out, date)


def _sync_zbgc(con: duckdb.DuckDBPyConnection, date: str) -> int:
    pool = _fetch_em_pool("getTopicZBPool", date, sort="fbt:asc")
    if pool is None:
        return 0
    out = _parse_zbgc_pool(pool, date)
    return _insert(con, "zbgc_pool_daily", out, date)


def _to_date(date: str) -> str:
    """'20260613' → '2026-06-13'."""
    s = str(date).replace("-", "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def _insert(con: duckdb.DuckDBPyConnection, table: str, df: pd.DataFrame, date: str) -> int:
    """幂等写入：事务内先删当日再按 symbol 去重后插入（空池亦清空旧行）。"""
    from core.db import duckdb_transaction

    iso = _to_date(date)
    clean_df = df.drop_duplicates(subset=["symbol"], keep="last").reset_index(drop=True) if not df.empty else df
    with duckdb_transaction(con):
        con.execute(f"DELETE FROM {table} WHERE trade_date = CAST($1 AS DATE)", [iso])
        if clean_df.empty:
            return 0
        con.register("_tmp_pool", clean_df)
        try:
            con.execute(f"INSERT INTO {table} SELECT * FROM _tmp_pool")
        finally:
            con.unregister("_tmp_pool")
    return len(clean_df)


def sync_pools(con: duckdb.DuckDBPyConnection, date: str) -> dict[str, int]:
    """同步单日三张股池，返回各表写入行数。date 格式 'YYYYMMDD'。"""
    return {
        "zt":   _sync_zt(con, date),
        "dt":   _sync_dt(con, date),
        "zbgc": _sync_zbgc(con, date),
    }


def _resolve_trade_days(con: duckdb.DuckDBPyConnection, start_iso: str, end_iso: str) -> list[str]:
    """优先从本地 raw_kline_daily 提取真实交易日历，缺失时回退工作日列表。"""
    try:
        rows = con.execute(
            """
            SELECT DISTINCT CAST(date AS VARCHAR) AS d
            FROM raw_kline_daily
            WHERE date BETWEEN CAST($1 AS DATE) AND CAST($2 AS DATE)
            ORDER BY d
            """,
            [start_iso, end_iso],
        ).fetchall()
        if rows:
            return [str(r[0])[:10] for r in rows]
    except Exception:
        pass
    d = _date.fromisoformat(start_iso)
    end_d = _date.fromisoformat(end_iso)
    days: list[str] = []
    while d <= end_d:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    return days


def sync_pools_range(
    con: duckdb.DuckDBPyConnection,
    start: str,
    end: str,
    sleep: float = 0.5,
) -> dict[str, int]:
    """按交易日历遍历区间同步。start/end 格式 'YYYYMMDD'。"""
    s, e = _to_date(start), _to_date(end)
    days = _resolve_trade_days(con, s, e)
    total = {"zt": 0, "dt": 0, "zbgc": 0}
    for d in days:
        ymd = str(d).replace("-", "")
        try:
            r = sync_pools(con, ymd)
            for k in total:
                total[k] += r[k]
            print(f"[{ymd}] zt={r['zt']} dt={r['dt']} zbgc={r['zbgc']}")
        except Exception as exc:  # noqa: BLE001
            print(f"[{ymd}] failed: {exc}")
        time.sleep(sleep)
    return total
