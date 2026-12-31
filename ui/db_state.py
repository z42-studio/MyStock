"""进程级 DuckDB 连接池、互斥锁、通用配置与跨页面共享数据加载器。

注意：`_get_db_state`（含 `@st.cache_resource` 与全局 `RLock`）必须唯一定义于本模块，
确保所有页面共享同一份只读连接注册表与读写互斥锁。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

REPO_ROOT: Path = Path(__file__).resolve().parent.parent

_L2_FILTER = "i.block_type = 'tdx_research' AND i.block_level = 2"


@st.cache_resource
def _get_db_state() -> dict:
    """进程级 DuckDB 连接互斥锁与只读连接注册表（跨 Streamlit 热重载保持单例）。"""
    import threading
    return {"lock": threading.RLock(), "ro_conns": {}}


def _norm_db_key(db_path: str) -> str:
    return os.path.normcase(os.path.abspath(str(db_path)))


def _close_ro_conns(db_path: str | None = None) -> None:
    """在互斥锁内显式关闭已注册的只读连接并触发 GC，确保 DuckDB 释放配置与文件锁。"""
    import gc

    state = _get_db_state()
    with state["lock"]:
        conns: dict = state["ro_conns"]
        keys = [_norm_db_key(db_path)] if db_path else list(conns.keys())
        for k in keys:
            c = conns.pop(k, None)
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        if not db_path:
            conns.clear()
        gc.collect()


def get_con(db_path: str) -> duckdb.DuckDBPyConnection:
    """获取进程级复用的只读连接（受互斥锁保护，与写操作严格串行，并自动只读挂载 user_vault.db）。"""
    import gc
    import time
    from core.db import open_readonly_connection

    abs_path = os.path.abspath(str(db_path))
    key = os.path.normcase(abs_path)
    state = _get_db_state()
    with state["lock"]:
        con = state["ro_conns"].get(key)
        if con is not None:
            return con
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                con = open_readonly_connection(abs_path)
                state["ro_conns"][key] = con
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
    """Read --db argument from streamlit's extra args (after --)."""
    args = sys.argv
    try:
        idx = args.index("--db")
        return args[idx + 1]
    except (ValueError, IndexError):
        return None


@st.cache_data(ttl=300)
def _load_latest_trade_date(_con_id: int, db_path: str) -> str | None:
    """Return latest trade date in raw_kline_daily (YYYY-MM-DD), or None."""
    try:
        con = get_con(db_path)
        row = con.execute("SELECT CAST(MAX(date) AS VARCHAR) FROM raw_kline_daily").fetchone()
        return str(row[0])[:10] if row and row[0] else None
    except Exception:
        return None


@st.cache_data(ttl=300)
def _load_recent_trade_dates(_con_id: int, db_path: str, limit: int = 250) -> list[str]:
    """Return recent trade dates in raw_kline_daily descending (YYYY-MM-DD)."""
    cur = get_con(db_path).cursor()
    try:
        rows = cur.execute(
            "SELECT DISTINCT CAST(date AS VARCHAR) AS d FROM raw_kline_daily ORDER BY d DESC LIMIT $1",
            [int(limit)],
        ).fetchall()
        return [str(r[0])[:10] for r in rows if r and r[0]]
    except Exception:
        return []
    finally:
        cur.close()


def _release_db_connections(db_path: str | None = None) -> None:
    """释放 streamlit 持有的只读连接，避免 DuckDB 写锁冲突。"""
    try:
        _close_ro_conns(db_path)
    except Exception:
        pass


def _run_db_write(db_path: str, fn):
    """在进程级互斥锁内释放只读连接 -> 打开短生命周期写连接执行 fn(con) -> 关闭并 GC -> 清理缓存。"""
    import gc
    import time
    from core.db import get_connection, init_tables

    abs_path = os.path.abspath(str(db_path))
    state = _get_db_state()
    with state["lock"]:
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
    try:
        st.cache_data.clear()
    except Exception:
        pass
    return res


def _table_columns(con: duckdb.DuckDBPyConnection, table_name: str) -> set[str]:
    try:
        return {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = $1",
                [table_name],
            ).fetchall()
        }
    except Exception:
        return set()


@st.cache_data(ttl=300)
def load_blocks(_con_id: int, db_path: str, trade_date: str, version: str) -> list[str]:
    """Return sorted list of blocks that contain stocks on this date."""
    con = get_con(db_path)
    try:
        rows = con.execute("""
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


@st.cache_data(ttl=300)
def load_industry(_con_id: int, db_path: str) -> pd.DataFrame:
    """Return symbol → 所属行业 mapping (行业二级)."""
    con = get_con(db_path)
    try:
        return con.execute(f"""
            SELECT bm.stock_symbol AS symbol,
                   STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name) AS 所属行业
            FROM raw_tdx_blocks_member bm
            JOIN raw_tdx_blocks_info   i ON i.block_code = bm.block_code
            WHERE {_L2_FILTER}
            GROUP BY bm.stock_symbol
        """).df()
    except Exception:
        return pd.DataFrame(columns=["symbol", "所属行业"])


def _attach_industry(df: pd.DataFrame, industry_df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.merge(industry_df, left_on="代码", right_on="symbol", how="left").drop(columns=["symbol"])
    cols = df.columns.tolist()
    cols.remove("所属行业")
    cols.insert(cols.index("名称") + 1, "所属行业")
    return df[cols]


_COL_CFG = {
    "代码":         st.column_config.TextColumn("代码", width="small"),
    "名称":         st.column_config.TextColumn("名称", width="small"),
    "所属行业":     st.column_config.TextColumn("所属行业", width="medium"),
    "RPS5":         st.column_config.NumberColumn("RPS5",   format="%.2f"),
    "RPS10":        st.column_config.NumberColumn("RPS10",  format="%.2f"),
    "RPS20":        st.column_config.NumberColumn("RPS20",  format="%.2f"),
    "RPS50":        st.column_config.NumberColumn("RPS50",  format="%.2f"),
    "RPS120":       st.column_config.NumberColumn("RPS120", format="%.2f"),
    "RPS250":       st.column_config.NumberColumn("RPS250", format="%.2f"),
    "近高比":       st.column_config.NumberColumn("近高比", format="%.3f"),
    "近高比60":     st.column_config.NumberColumn("近高比60", format="%.3f"),
    "近高比150":    st.column_config.NumberColumn("近高比150", format="%.3f"),
    "近高比250":    st.column_config.NumberColumn("近高比250", format="%.3f"),
    "连续天数":     st.column_config.NumberColumn("连续天数", format="%d"),
    "离场前连续天数": st.column_config.NumberColumn("离场前连续天数", format="%d"),
    "60日在榜":     st.column_config.NumberColumn("60日在榜", format="%d"),
    "上榜次数":     st.column_config.NumberColumn("上榜次数", format="%d"),
    "本轮入榜":     st.column_config.DateColumn("本轮入榜"),
    "上次离场":     st.column_config.DateColumn("上次离场"),
    "现价":         st.column_config.NumberColumn("现价",   format="%.2f"),
    "涨跌幅":       st.column_config.NumberColumn("涨跌幅", format="%.2f%%"),
    "换手率":       st.column_config.NumberColumn("换手率", format="%.2f%%"),
    "流通市值亿":   st.column_config.NumberColumn("流通市值(亿)", format="%.1f"),
}


@st.cache_data(ttl=300)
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


def _render_feed_sync_notice(res: dict) -> None:
    """按 sync_dragon_feed 返回状态在 UI 展示同步结果或离线降级提示。"""
    status = str(res.get("status") or "unknown")
    as_of = res.get("as_of_date") or "未知"
    fdir = res.get("feed_dir") or "未配置"
    err = res.get("error") or ""
    if status in ("downloaded", "downloaded_gh"):
        src = "gh CLI" if status == "downloaded_gh" else "Release / HTTP"
        st.success(f"Dragon Feed 同步完成（{src}）：最新日期 **{as_of}** ｜ 目录：`{fdir}`")
    elif status == "up_to_date":
        st.info(f"Dragon Feed 已是最新：最新日期 **{as_of}** ｜ 目录：`{fdir}`")
    elif status == "local_dir":
        st.info(f"正在使用本地环境变量 DRAGON_FEED_DIR：`{fdir}`")
    else:
        detail = f"（{err}）" if err else ""
        st.warning(
            f"Dragon Feed 未能在线同步（status=`{status}`）{detail}；"
            f"当前目录：`{fdir}`。纯量价模式仍可离线正常运行。"
        )


_DRAGON_FILTER_OPTIONS = (
    "全部",
    "仅主线(OFFENSE+PROBE)",
    "仅进攻(OFFENSE)",
)


def render_dragon_filter_bar(key_prefix: str) -> tuple[str, bool]:
    """渲染轻量主线题材过滤条，返回 (bucket_mode, hide_vetoed)。"""
    fc1, fc2 = st.columns([3.2, 1.2])
    bucket_mode = fc1.radio(
        "主线过滤",
        _DRAGON_FILTER_OPTIONS,
        horizontal=True,
        key=f"{key_prefix}_dragon_bucket",
    )
    hide_vetoed = fc2.checkbox(
        "🛡️ 隐藏排雷股",
        value=False,
        key=f"{key_prefix}_dragon_hide_veto",
    )
    return str(bucket_mode), bool(hide_vetoed)


@st.cache_data(ttl=600)
def _has_dragon_feed_cached(_con_id: int, db_path: str) -> bool:
    """缓存本地 Dragon Feed 可用性检测，避免每次页面切换重复打开 Parquet 视图。"""
    from core.concept_breadth import has_dragon_feed_data

    return bool(has_dragon_feed_data(get_con(db_path), db_path=db_path))


@st.cache_data(ttl=600)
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


def apply_dragon_tag_filter(
    con_id: int,
    db_path: str,
    df: pd.DataFrame,
    trade_date: str,
    *,
    key_prefix: str,
    code_col: str = "代码",
) -> pd.DataFrame:
    """单表快捷封装：渲染主线过滤条 + 挂标 + 过滤并隐藏内部辅助列。"""
    bucket_mode, hide_vetoed = render_dragon_filter_bar(key_prefix)
    return filter_dragon_tags(
        con_id,
        db_path,
        df,
        trade_date,
        bucket_mode=bucket_mode,
        hide_vetoed=hide_vetoed,
        code_col=code_col,
    )


