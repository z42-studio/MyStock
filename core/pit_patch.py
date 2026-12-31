"""离线准 PIT 历史补丁包：历史 ST/*ST 区间（v_pit_st_intervals）与退市股日线视图（v_pit_delisted_kline）。

设计原则：
1. 补丁文件以 ZSTD Parquet 存放在 <db_dir>/pit_patch/，低频冷数据按需更新，日常 run_daily 零联网；
2. 统一以 CREATE OR REPLACE TEMP VIEW 注册，兼容只读连接（Streamlit）与 :memory: 内存库，缺文件时自动降级为空视图；
3. 历史某交易日 d 判定 ST 时，若 v_pit_st_intervals 有记录则按真实时点区间精确判定，消除最新静态 *ST 名称穿透历史造成的幸存者偏差。
"""

from __future__ import annotations

from datetime import date, timedelta
import os
from pathlib import Path
import re
from typing import Iterable, Sequence

import duckdb
import pandas as pd

PIT_ST_FILE = "pit_st_intervals.parquet"
PIT_DELISTED_FILE = "pit_delisted_daily.parquet"

_DIGITS6_RE = re.compile(r"(\d{6})$")


def normalize_code6(raw: object) -> str:
    if raw is None:
        return ""
    s = str(raw).strip().upper()
    if not s or s in ("NONE", "NAN", "NULL"):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    m = _DIGITS6_RE.search(s)
    if m:
        return m.group(1)
    if s.isdigit() and len(s) <= 6:
        return s.zfill(6)
    return ""


def resolve_pit_dir(db_path: str | Path | None = None, pit_dir: str | Path | None = None) -> Path | None:
    if pit_dir is not None and str(pit_dir).strip():
        return Path(pit_dir)
    env_dir = os.environ.get("MYSTOCK_PIT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if db_path is not None:
        s = str(db_path).strip()
        if s and s != ":memory:":
            p = Path(s)
            base = p if p.is_dir() else p.parent
            return base / "pit_patch"
    return None


def _sql_quote(path: Path) -> str:
    return str(path.resolve()).replace("'", "''")


_EMPTY_PIT_ST_SQL = """
CREATE OR REPLACE TEMP VIEW v_pit_st_intervals AS
SELECT
    CAST(NULL AS VARCHAR) AS code6,
    CAST(NULL AS DATE)    AS st_start,
    CAST(NULL AS DATE)    AS st_end
WHERE 1 = 0
"""

_EMPTY_PIT_DELISTED_SQL = """
CREATE OR REPLACE TEMP VIEW v_pit_delisted_kline AS
SELECT
    CAST(NULL AS VARCHAR) AS symbol,
    CAST(NULL AS DATE)    AS date,
    CAST(NULL AS DOUBLE)  AS open,
    CAST(NULL AS DOUBLE)  AS high,
    CAST(NULL AS DOUBLE)  AS low,
    CAST(NULL AS DOUBLE)  AS close,
    CAST(NULL AS DOUBLE)  AS amount,
    CAST(NULL AS BIGINT)  AS volume
WHERE 1 = 0
"""


def register_pit_views(
    con: duckdb.DuckDBPyConnection,
    pit_dir: str | Path | None = None,
) -> dict[str, bool]:
    """在当前 DuckDB 会话中以 TEMP VIEW 注册 v_pit_st_intervals 与 v_pit_delisted_kline。"""
    pdir = Path(pit_dir) if pit_dir is not None and str(pit_dir).strip() else None
    loaded: dict[str, bool] = {}

    for view_name, fname, empty_sql in (
        ("v_pit_st_intervals", PIT_ST_FILE, _EMPTY_PIT_ST_SQL),
        ("v_pit_delisted_kline", PIT_DELISTED_FILE, _EMPTY_PIT_DELISTED_SQL),
    ):
        fpath = (pdir / fname) if pdir is not None else None
        if fpath is not None and fpath.is_file():
            try:
                con.execute(
                    f"CREATE OR REPLACE TEMP VIEW {view_name} AS SELECT * FROM read_parquet('{_sql_quote(fpath)}', hive_partitioning=false)"
                )
                loaded[view_name] = True
                continue
            except Exception:
                pass
        con.execute(empty_sql)
        loaded[view_name] = False
    return loaded


def has_pit_st_data(con: duckdb.DuckDBPyConnection) -> bool:
    try:
        cnt = con.execute("SELECT COUNT(*) FROM v_pit_st_intervals").fetchone()[0]
        return int(cnt or 0) > 0
    except Exception:
        return False


def is_symbol_pit_st(
    con: duckdb.DuckDBPyConnection,
    symbol: str,
    trade_date: str | date,
    *,
    fallback_name: str | None = None,
) -> bool:
    """判断股票在 trade_date 当日是否处于 ST/*ST 状态。

    - 若当前会话已加载非空 v_pit_st_intervals：严格按 [st_start, COALESCE(st_end, 2099-12-31)] 时点判定；
    - 否则优雅退化为检查 fallback_name 是否含 ST/退。
    """
    code6 = normalize_code6(symbol)
    if not code6:
        return False
    d_str = str(trade_date)[:10]
    if has_pit_st_data(con):
        hit = con.execute(
            """
            SELECT 1
            FROM v_pit_st_intervals
            WHERE code6 = $1
              AND CAST($2 AS DATE) BETWEEN st_start AND COALESCE(st_end, DATE '2099-12-31')
            LIMIT 1
            """,
            [code6, d_str],
        ).fetchone()
        return hit is not None
    if fallback_name:
        nm = str(fallback_name).upper()
        return ("ST" in nm) or ("退" in nm)
    return False


def _is_st_name(name: str) -> bool:
    nm = str(name or "").strip().upper()
    return ("ST" in nm) or ("退" in nm)


def parse_used_names_to_st_intervals(
    code6: str,
    name_changes: Sequence[tuple[str | date, str]],
) -> list[dict]:
    """将按时间变更的股票简称历史 [(change_date, new_name), ...] 还原为 ST 区间列表。

    支持多次「戴帽 ST -> 摘帽 -> 再次戴帽 ST」周期；若最后一条仍为 ST，st_end 置为 None（至今仍 ST）。
    """
    c6 = normalize_code6(code6)
    if not c6 or not name_changes:
        return []

    parsed: list[tuple[date, str]] = []
    for dt_raw, nm_raw in name_changes:
        try:
            dt = pd.to_datetime(dt_raw).date()
        except Exception:
            continue
        parsed.append((dt, str(nm_raw or "").strip()))
    if not parsed:
        return []
    parsed.sort(key=lambda x: x[0])

    intervals: list[dict] = []
    cur_start: date | None = None
    for dt, nm in parsed:
        if _is_st_name(nm):
            if cur_start is None:
                cur_start = dt
        else:
            if cur_start is not None:
                st_end = max(cur_start, dt - timedelta(days=1))
                intervals.append({"code6": c6, "st_start": cur_start, "st_end": st_end})
                cur_start = None
    if cur_start is not None:
        intervals.append({"code6": c6, "st_start": cur_start, "st_end": None})
    return intervals


def write_pit_st_parquet(df: pd.DataFrame, out_dir: Path) -> Path:
    """规范化并原子写出 pit_st_intervals.parquet (ZSTD)。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / PIT_ST_FILE
    tmp = target.with_suffix(".parquet.tmp")

    rows: list[dict] = []
    if df is not None and not df.empty:
        col_code = "code6" if "code6" in df.columns else ("symbol" if "symbol" in df.columns else None)
        if col_code is None or "st_start" not in df.columns:
            raise ValueError("ST interval DataFrame must contain 'code6' (or 'symbol') and 'st_start'")
        for _, r in df.iterrows():
            c6 = normalize_code6(r[col_code])
            if not c6 or pd.isna(r["st_start"]):
                continue
            s_dt = pd.to_datetime(r["st_start"]).date()
            e_raw = r.get("st_end") if "st_end" in df.columns else None
            e_dt = None if (e_raw is None or pd.isna(e_raw) or str(e_raw).strip() == "") else pd.to_datetime(e_raw).date()
            rows.append({"code6": c6, "st_start": s_dt, "st_end": e_dt})

    clean = pd.DataFrame(rows, columns=["code6", "st_start", "st_end"])
    if not clean.empty:
        clean = clean.drop_duplicates(subset=["code6", "st_start", "st_end"]).sort_values(["code6", "st_start"])

    mem = duckdb.connect(":memory:")
    try:
        mem.execute("CREATE TABLE st_tbl (code6 VARCHAR, st_start DATE, st_end DATE)")
        if not clean.empty:
            mem.register("_src", clean)
            mem.execute("INSERT INTO st_tbl SELECT code6, st_start, st_end FROM _src")
        mem.execute(f"COPY st_tbl TO '{_sql_quote(tmp)}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        mem.close()
    os.replace(tmp, target)
    return target


def import_st_intervals_from_csv(csv_path: str | Path, out_dir: str | Path) -> Path:
    """从本地 CSV/Parquet 导入历史 ST 区间并转换为标准 pit_st_intervals.parquet。"""
    src = Path(csv_path)
    if src.suffix.lower() == ".parquet":
        df = pd.read_parquet(src)
    else:
        df = pd.read_csv(src, dtype=str)
    return write_pit_st_parquet(df, Path(out_dir))
