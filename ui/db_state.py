"""进程级 DuckDB 连接池、互斥锁、TTL 缓存与跨页面共享数据加载器（无 Streamlit 依赖）。

所有页面共享同一份只读连接注册表、读写互斥锁与 TTL 缓存；
任何写库操作通过 `_run_db_write` 在互斥锁内串行执行并自动清空读缓存。
"""
from __future__ import annotations

import functools
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import duckdb
import pandas as pd

REPO_ROOT: Path = Path(__file__).resolve().parent.parent

_L2_FILTER = "i.block_type = 'tdx_research' AND i.block_level = 2"

_DB_LOCK = threading.RLock()
_RO_CONNS: dict[str, duckdb.DuckDBPyConnection] = {}
_CACHE_LOCK = threading.RLock()
_CACHES: list[dict[Any, tuple[float, Any]]] = []
_CACHE_EPOCH: int = 0
_TABLE_COLS_CACHE: dict[tuple[int, str], set[str]] = {}


def ttl_cache(ttl: float = 300.0):
    """线程安全的轻量 TTL 内存缓存装饰器（替代 st.cache_data，支持统一 clear_all_caches）。"""
    def _decorator(fn: Callable):
        store: dict[Any, tuple[float, Any]] = {}
        with _CACHE_LOCK:
            _CACHES.append(store)

        def _is_cached(*args, **kwargs) -> bool:
            key = (args, tuple(sorted(kwargs.items())))
            now = time.monotonic()
            with _CACHE_LOCK:
                hit = store.get(key)
                return bool(hit is not None and (now - hit[0]) < ttl)

        @functools.wraps(fn)
        def _wrapped(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            now = time.monotonic()
            with _CACHE_LOCK:
                hit = store.get(key)
                if hit is not None and (now - hit[0]) < ttl:
                    val = hit[1]
                    return val.copy() if isinstance(val, pd.DataFrame) else val
            val = fn(*args, **kwargs)
            with _CACHE_LOCK:
                if len(store) > 256:
                    store.clear()
                store[key] = (time.monotonic(), val.copy() if isinstance(val, pd.DataFrame) else val)
            return val

        _wrapped.cache_clear = store.clear  # type: ignore[attr-defined]
        _wrapped.is_cached = _is_cached  # type: ignore[attr-defined]
        return _wrapped
    return _decorator


def get_cache_epoch() -> int:
    """返回当前缓存纪元号；每次写库或清空缓存时递增，用于驱动 Keep-Alive 视图按需失效重绘。"""
    with _CACHE_LOCK:
        return _CACHE_EPOCH


def clear_all_caches() -> None:
    """清空所有页面数据缓存并递增纪元号（在写库或同步完成后调用）。"""
    global _CACHE_EPOCH
    with _CACHE_LOCK:
        _CACHE_EPOCH += 1
        _TABLE_COLS_CACHE.clear()
        for store in _CACHES:
            store.clear()


def _get_db_state() -> dict:
    """进程级 DuckDB 连接互斥锁与只读连接注册表。"""
    return {"lock": _DB_LOCK, "ro_conns": _RO_CONNS}


def _norm_db_key(db_path: str) -> str:
    return os.path.normcase(os.path.abspath(str(db_path)))


def _close_ro_conns(db_path: str | None = None) -> None:
    """在互斥锁内显式关闭已注册的只读连接并触发 GC，确保 DuckDB 释放配置与文件锁。"""
    import gc

    with _DB_LOCK:
        keys = [_norm_db_key(db_path)] if db_path else list(_RO_CONNS.keys())
        for k in keys:
            c = _RO_CONNS.pop(k, None)
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        if not db_path:
            _RO_CONNS.clear()
        with _CACHE_LOCK:
            _TABLE_COLS_CACHE.clear()
        gc.collect()


def get_con(db_path: str) -> duckdb.DuckDBPyConnection:
    """获取进程级复用的只读连接（受互斥锁保护，与写操作严格串行，并自动只读挂载 user_vault.db）。"""
    import gc
    from core.db import open_readonly_connection

    abs_path = os.path.abspath(str(db_path))
    key = os.path.normcase(abs_path)
    with _DB_LOCK:
        con = _RO_CONNS.get(key)
        if con is not None:
            return con
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                con = open_readonly_connection(abs_path)
                _RO_CONNS[key] = con
                return con
            except duckdb.ConnectionException as e:
                last_err = e
                if "different configuration" not in str(e) or attempt == 3:
                    raise
                gc.collect()
                time.sleep(0.1 * (attempt + 1))
        assert last_err is not None
        raise last_err


def _db_path_from_args() -> str | None:
    """Read --db argument from CLI args."""
    args = sys.argv
    try:
        idx = args.index("--db")
        return args[idx + 1]
    except (ValueError, IndexError):
        return None


@ttl_cache(ttl=300)
def _load_latest_trade_date(_con_id: int, db_path: str) -> str | None:
    """Return latest trade date in raw_kline_daily (YYYY-MM-DD), or None."""
    try:
        cur = get_con(db_path).cursor()
        try:
            row = cur.execute("SELECT CAST(MAX(date) AS VARCHAR) FROM raw_kline_daily").fetchone()
            return str(row[0])[:10] if row and row[0] else None
        finally:
            cur.close()
    except Exception:
        return None


@ttl_cache(ttl=300)
def _load_recent_trade_dates(_con_id: int, db_path: str, limit: int = 250) -> list[str]:
    """Return recent trade dates in raw_kline_daily descending (YYYY-MM-DD)."""
    lim = int(limit)
    win_days = max(450, lim * 3)
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            """
            SELECT CAST(d AS VARCHAR)
            FROM (
                SELECT DISTINCT date AS d
                FROM raw_kline_daily
                WHERE date >= (SELECT MAX(date) FROM raw_kline_daily) - ($1 * INTERVAL 1 DAY)
                ORDER BY d DESC
                LIMIT $2
            )
            """,
            [win_days, lim],
        ).fetchall()
        if 0 < len(rows) < lim:
            has_older = cur.execute(
                "SELECT MIN(date) < MAX(date) - ($1 * INTERVAL 1 DAY) FROM raw_kline_daily",
                [win_days],
            ).fetchone()
            if has_older and has_older[0]:
                full_rows = cur.execute(
                    "SELECT CAST(d AS VARCHAR) FROM (SELECT DISTINCT date AS d FROM raw_kline_daily ORDER BY d DESC LIMIT $1)",
                    [lim],
                ).fetchall()
                if len(full_rows) > len(rows):
                    rows = full_rows
        return [str(r[0])[:10] for r in rows if r and r[0]]
    except Exception:
        return []
    finally:
        cur.close()


def _release_db_connections(db_path: str | None = None) -> None:
    """释放持有的只读连接，避免 DuckDB 写锁冲突。"""
    try:
        _close_ro_conns(db_path)
    except Exception:
        pass


def _run_db_write(db_path: str, fn):
    """在进程级互斥锁内释放只读连接 -> 打开短生命周期写连接执行 fn(con) -> 关闭并 GC -> 清理缓存。"""
    import gc
    from core.db import get_connection, init_tables

    abs_path = os.path.abspath(str(db_path))
    with _DB_LOCK:
        _close_ro_conns(abs_path)
        wcon = None
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                wcon = get_connection(abs_path)
                break
            except duckdb.ConnectionException as e:
                last_err = e
                if "different configuration" not in str(e) or attempt == 3:
                    raise
                _close_ro_conns(None)
                time.sleep(0.1 * (attempt + 1))
        if wcon is None:
            assert last_err is not None
            raise last_err
        try:
            init_tables(wcon)
            res = fn(wcon)
        finally:
            try:
                wcon.close()
            finally:
                wcon = None
                gc.collect()
    clear_all_caches()
    return res


def _table_columns(con: duckdb.DuckDBPyConnection, table_name: str) -> set[str]:
    with _DB_LOCK:
        is_managed = any(c is con for c in _RO_CONNS.values())
    cache_key = (id(con), str(table_name))
    if is_managed:
        with _CACHE_LOCK:
            cached = _TABLE_COLS_CACHE.get(cache_key)
            if cached is not None:
                return set(cached)
    cur = con.cursor()
    try:
        cols = {
            r[0]
            for r in cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = $1",
                [table_name],
            ).fetchall()
        }
        if cols and is_managed:
            with _CACHE_LOCK:
                _TABLE_COLS_CACHE[cache_key] = set(cols)
        return cols
    except Exception:
        return set()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def load_blocks(_con_id: int, db_path: str, trade_date: str, version: str) -> list[str]:
    """Return sorted list of blocks that contain stocks on this date."""
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute("""
            SELECT DISTINCT bi.block_name
            FROM sanxianhong_daily s
            JOIN raw_tdx_blocks_member bm ON bm.stock_symbol = s.symbol
            JOIN raw_tdx_blocks_info   bi ON bi.block_code   = bm.block_code
            WHERE s.trade_date = $1 AND s.formula_version = $2
            ORDER BY bi.block_name
        """, [trade_date, version]).fetchall()
        return ["全部"] + [r[0] for r in rows]
    except Exception:
        return ["全部"]
    finally:
        cur.close()


@ttl_cache(ttl=600)
def load_industry(_con_id: int, db_path: str) -> pd.DataFrame:
    """Return symbol -> 所属行业 mapping (行业二级)."""
    cur = get_con(db_path).cursor()
    try:
        return cur.execute(f"""
            SELECT bm.stock_symbol AS symbol,
                   STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS 所属行业
            FROM raw_tdx_blocks_member bm
            JOIN raw_tdx_blocks_info   i ON i.block_code = bm.block_code
            WHERE {_L2_FILTER}
            GROUP BY bm.stock_symbol
        """).df()
    except Exception:
        return pd.DataFrame(columns=["symbol", "所属行业"])
    finally:
        cur.close()


def _attach_industry(df: pd.DataFrame, industry_df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.merge(industry_df, left_on="代码", right_on="symbol", how="left").drop(columns=["symbol"])
    cols = df.columns.tolist()
    cols.remove("所属行业")
    cols.insert(cols.index("名称") + 1, "所属行业")
    return df[cols]


@ttl_cache(ttl=300)
def _load_market_radar_cfg() -> dict:
    from core.market_radar import DEFAULT_RADAR_CFG
    cfg_path = REPO_ROOT / "config" / "thresholds.yaml"
    try:
        import yaml
        with open(cfg_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        return {**DEFAULT_RADAR_CFG, **(raw.get("market_radar") or {})}
    except Exception:
        return dict(DEFAULT_RADAR_CFG)


def _read_local_dragon_feed_status(db_path: str) -> dict:
    """读取本地 dragon_feed/manifest.json 状态，缺失或损坏时优雅返回未同步信息。"""
    from core.dragon_feed import FEED_MANIFEST_FILE, resolve_feed_dir

    feed_dir = resolve_feed_dir(db_path=db_path)
    if feed_dir is None:
        return {"exists": False, "feed_dir": "", "as_of_date": None}
    m_path = feed_dir / FEED_MANIFEST_FILE
    if not m_path.is_file():
        return {"exists": False, "feed_dir": str(feed_dir), "as_of_date": None}
    try:
        meta = json.loads(m_path.read_text(encoding="utf-8"))
        as_of = meta.get("as_of_date") if isinstance(meta, dict) else None
        return {"exists": True, "feed_dir": str(feed_dir), "as_of_date": str(as_of) if as_of else None}
    except Exception:
        return {"exists": False, "feed_dir": str(feed_dir), "as_of_date": None}


def format_feed_sync_notice(res: dict) -> tuple[str, str]:
    """按 sync_dragon_feed 返回状态返回 (severity, message)，供 NiceGUI notify/banner 展示。"""
    status = str(res.get("status") or "unknown")
    as_of = res.get("as_of_date") or "未知"
    fdir = res.get("feed_dir") or "未配置"
    err = res.get("error") or ""
    if status in ("downloaded", "downloaded_gh"):
        src = "gh CLI" if status == "downloaded_gh" else "Release / HTTP"
        return "positive", f"Dragon Feed 同步完成（{src}）：最新日期 {as_of} ｜ 目录：{fdir}"
    if status == "up_to_date":
        return "info", f"Dragon Feed 已是最新：最新日期 {as_of} ｜ 目录：{fdir}"
    if status == "local_dir":
        return "info", f"正在使用本地环境变量 DRAGON_FEED_DIR：{fdir}"
    detail = f"（{err}）" if err else ""
    return (
        "warning",
        f"Dragon Feed 未能在线同步（status={status}）{detail}；当前目录：{fdir}。纯量价模式仍可离线正常运行。",
    )


_DRAGON_FILTER_OPTIONS = (
    "全部",
    "仅主线(OFFENSE+PROBE)",
    "仅进攻(OFFENSE)",
)


@ttl_cache(ttl=600)
def _has_dragon_feed_cached(_con_id: int, db_path: str) -> bool:
    """缓存本地 Dragon Feed 可用性检测，避免每次页面切换重复打开 Parquet 视图。"""
    from core.concept_breadth import has_dragon_feed_data

    return bool(has_dragon_feed_data(get_con(db_path), db_path=db_path))


@ttl_cache(ttl=600)
def _load_dragon_tag_lookup_cached(
    _con_id: int, db_path: str, trade_date: str
) -> dict[str, tuple[str, str, str, str, str, bool]]:
    """按交易日缓存全市场 Dragon 题材/阶段/角色/排雷映射表，跨页面零重复查 Parquet。"""
    from core.dragon_feed import load_dragon_tag_lookup

    return load_dragon_tag_lookup(get_con(db_path), trade_date, db_path=db_path)


def filter_dragon_tags(
    con_id: int,
    db_path: str,
    df: pd.DataFrame,
    trade_date: str,
    *,
    bucket_mode: str = "全部",
    hide_vetoed: bool = False,
    code_col: str = "代码",
) -> pd.DataFrame:
    """挂接 dragon-engine 题材标签并按主线档位与排雷开关过滤，返回隐藏内部辅助列后的展示表。"""
    from core.dragon_feed import enrich_df_with_dragon_tags

    eff_code_col = code_col
    if df is not None and not df.empty and eff_code_col not in df.columns:
        for alt in ("代码", "symbol"):
            if alt in df.columns:
                eff_code_col = alt
                break
    tag_lookup = _load_dragon_tag_lookup_cached(con_id, db_path, str(trade_date or ""))
    enriched = enrich_df_with_dragon_tags(
        get_con(db_path),
        df,
        trade_date,
        db_path=db_path,
        code_col=eff_code_col,
        tag_lookup=tag_lookup,
    )
    if not enriched.empty:
        if bucket_mode == "仅主线(OFFENSE+PROBE)":
            enriched = enriched[enriched["_action_bucket"].isin(["OFFENSE", "PROBE"])]
        elif bucket_mode == "仅进攻(OFFENSE)":
            enriched = enriched[enriched["_action_bucket"] == "OFFENSE"]
        if hide_vetoed:
            enriched = enriched[~enriched["_is_vetoed"].fillna(False)]
    return enriched.drop(columns=["_action_bucket", "_is_vetoed"], errors="ignore").reset_index(drop=True)
