"""dragon-engine 特征总线（只读 TEMP VIEW 注册、离线优雅降级、Release 幂等同步与高纯度题材 RPS）。

设计不变量：
1. 始终使用 CREATE OR REPLACE TEMP VIEW，兼容读写与 read_only=True（Streamlit）连接，绝不把绝对文件路径硬编码写入 .duckdb。
2. 所有与外部 6 位代码 Parquet 的关联严格使用 RIGHT(symbol, 6) 对齐，兼容 sh603169 / SH603169 / 603169。
3. 离线、缺文件或 :memory: 连接自动降级为同列名同类型的 WHERE 1=0 空视图，纯量价模式 100% 独立可用。
4. 14 形态策略折叠为 4 大正交形态族：BREAKOUT / PULLBACK / TREND_REVERSAL / EXTREME_SHAKEOUT。
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Iterator
import urllib.parse
import urllib.request

import duckdb
import pandas as pd

FEED_CYCLE_FILE = "dragon_theme_cycle.parquet"
FEED_MEMBERS_FILE = "dragon_theme_members.parquet"
FEED_HOME_FILE = "dragon_stock_home_themes.parquet"
FEED_MOOD_FILE = "dragon_market_mood.parquet"
FEED_MANIFEST_FILE = "manifest.json"
REQUIRED_FEED_FILES = (FEED_CYCLE_FILE, FEED_MEMBERS_FILE, FEED_HOME_FILE)
OPTIONAL_FEED_FILES = (FEED_MOOD_FILE,)
FEED_PARQUET_FILES = REQUIRED_FEED_FILES + OPTIONAL_FEED_FILES

DRAGON_ROLE_CN: dict[str, str] = {
    "SPACE_DRAGON": "空间龙",
    "CAPACITY_CORE": "容量中军",
    "TREND_CORE": "趋势核心",
    "PIONEER": "日内先锋",
    "FOLLOWER": "跟风",
    "LONE_WOLF": "孤狼",
}
_DIGITS6_RE = re.compile(r"(\d{6})$")

DEFAULT_FEED_REPO = "z42-studio/dragon-engine"
DEFAULT_FEED_TAG = "mystock-feed-latest"

PATTERN_FAMILY_MAP: dict[str, str] = {
    # 突破类
    "turtle": "BREAKOUT",
    "rps_breakout": "BREAKOUT",
    "strong_new_entry": "BREAKOUT",
    "pocket_pivot": "BREAKOUT",
    "ma_volume": "BREAKOUT",
    # 回踩/收敛类
    "rps_pullback": "PULLBACK",
    "vcp_contraction": "PULLBACK",
    "high_tight_flag": "PULLBACK",
    "midterm_adjust": "PULLBACK",
    # 趋势与反转类
    "stage2_trend": "TREND_REVERSAL",
    "monthly_reversal": "TREND_REVERSAL",
    "backtrace_ma250": "TREND_REVERSAL",
    # 极端洗盘类
    "limit_up_shakeout": "EXTREME_SHAKEOUT",
    "uptrend_limit_down": "EXTREME_SHAKEOUT",
}


def get_pattern_family(strategy: str) -> str:
    return PATTERN_FAMILY_MAP.get(str(strategy or "").strip(), "EXTREME_SHAKEOUT")


def normalize_theme_stage_group(stage: str | None) -> str:
    """将 10 态单题材周期折叠为 5 档归因场景组（缺失/未知归为 UNMAPPED）。"""
    s = str(stage or "").strip().upper()
    if s in ("BREAKOUT", "FERMENT"):
        return "STARTUP_FERMENT"
    if s == "REPAIR":
        return "REPAIR"
    if s in ("DIVERGENCE", "CONSOLIDATION", "CHAOS"):
        return "DIVERGENCE"
    if s in ("CLIMAX", "CATCHUP"):
        return "CLIMAX_CATCHUP"
    if s in ("EBB", "AFTERSHOCK"):
        return "EBB"
    return "UNMAPPED"


def normalize_role_group(role: str | None) -> str:
    """将个股题材角色折叠为 CORE / PIONEER / FOLLOW / UNMAPPED 四档。"""
    r = str(role or "").strip().upper()
    if not r:
        return "UNMAPPED"
    if r in ("SPACE_DRAGON", "CAPACITY_CORE", "TREND_CORE"):
        return "CORE"
    if r == "PIONEER":
        return "PIONEER"
    return "FOLLOW"


def _sql_quote(path: Path) -> str:
    return str(path.resolve()).replace("'", "''")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_feed_dir(db_path: str | Path | None = None, feed_dir: str | Path | None = None) -> Path | None:
    """按显式参数 -> 环境变量 DRAGON_FEED_DIR -> <db_dir>/dragon_feed 顺序解析 Feed 目录。"""
    if feed_dir is not None and str(feed_dir).strip():
        return Path(feed_dir)
    env_dir = os.environ.get("DRAGON_FEED_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if db_path is not None:
        s = str(db_path).strip()
        if s and s != ":memory:":
            p = Path(s)
            base = p if p.is_dir() else p.parent
            return base / "dragon_feed"
    return None


class _StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跨主机重定向（如 api.github.com -> objects.githubusercontent.com）时剥离 Authorization 头，避免 S3/Azure 报 400。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            orig_host = urllib.parse.urlparse(req.full_url).netloc.lower()
            new_host = urllib.parse.urlparse(new_req.full_url).netloc.lower()
            if orig_host != new_host:
                new_req.remove_header("Authorization")
        return new_req


def _http_get_bytes(url: str, *, token: str = "", timeout: float = 20.0) -> bytes:
    headers = {"User-Agent": "MyStock-DragonFeed/1.1", "Accept": "application/octet-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_StripAuthRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_json(url: str, *, token: str = "", timeout: float = 15.0) -> dict:
    headers = {"User-Agent": "MyStock-DragonFeed/1.1", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _local_feed_matches_manifest(target_dir: Path, manifest: dict) -> bool:
    files_meta = manifest.get("files") or {}
    for fname in REQUIRED_FEED_FILES:
        fpath = target_dir / fname
        if not fpath.is_file():
            return False
        want_sha = (files_meta.get(fname) or {}).get("sha256")
        if want_sha and _sha256_file(fpath) != want_sha:
            return False
    for fname in OPTIONAL_FEED_FILES:
        if fname not in files_meta:
            continue
        fpath = target_dir / fname
        if not fpath.is_file():
            return False
        want_sha = (files_meta.get(fname) or {}).get("sha256")
        if want_sha and _sha256_file(fpath) != want_sha:
            return False
    return True


def sync_dragon_feed(
    db_path: str | Path | None = None,
    *,
    feed_dir: str | Path | None = None,
    repo: str | None = None,
    tag: str | None = None,
    base_url: str | None = None,
    token: str | None = None,
    timeout: float = 20.0,
) -> dict:
    """按 DRAGON_FEED_DIR -> GitHub Release (mystock-feed-latest) -> DRAGON_FEED_BASE_URL 同步 Feed。

    通过 manifest.json sha256 实现幂等秒级跳过；断网或未发布时静默降级不抛异常。
    """
    env_local = os.environ.get("DRAGON_FEED_DIR", "").strip()
    if feed_dir is None and env_local:
        local_p = Path(env_local)
        has_all = all((local_p / fn).is_file() for fn in REQUIRED_FEED_FILES)
        return {"status": "local_dir" if has_all else "local_incomplete", "feed_dir": str(local_p)}

    target_dir = resolve_feed_dir(db_path=db_path, feed_dir=feed_dir)
    if target_dir is None:
        return {"status": "no_target_dir", "feed_dir": None}
    target_dir.mkdir(parents=True, exist_ok=True)

    eff_repo = (repo or os.environ.get("DRAGON_FEED_REPO") or DEFAULT_FEED_REPO).strip()
    eff_tag = (tag or os.environ.get("DRAGON_FEED_TAG") or DEFAULT_FEED_TAG).strip()
    eff_base_url = (base_url or os.environ.get("DRAGON_FEED_BASE_URL") or "").strip().rstrip("/")
    eff_token = (token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()

    # 路径 1：显式 Base URL 同步
    if eff_base_url:
        try:
            remote_manifest_bytes = _http_get_bytes(f"{eff_base_url}/{FEED_MANIFEST_FILE}", token=eff_token, timeout=timeout)
            remote_manifest = json.loads(remote_manifest_bytes.decode("utf-8"))
            if _local_feed_matches_manifest(target_dir, remote_manifest):
                return {"status": "up_to_date", "feed_dir": str(target_dir), "as_of_date": remote_manifest.get("as_of_date")}
            staged: list[tuple[Path, Path]] = []
            files_meta = remote_manifest.get("files") or {}
            to_download = list(REQUIRED_FEED_FILES) + [
                fn for fn in OPTIONAL_FEED_FILES if fn in files_meta
            ]
            try:
                for fname in to_download:
                    raw = _http_get_bytes(f"{eff_base_url}/{fname}", token=eff_token, timeout=timeout)
                    want_sha = (files_meta.get(fname) or {}).get("sha256")
                    if want_sha and hashlib.sha256(raw).hexdigest() != want_sha:
                        raise ValueError(f"{fname} sha256 校验失败，已中止切换")
                    tmp = target_dir / f"{fname}.tmp"
                    tmp.write_bytes(raw)
                    staged.append((tmp, target_dir / fname))
                tmp_m = target_dir / f"{FEED_MANIFEST_FILE}.tmp"
                tmp_m.write_bytes(remote_manifest_bytes)
                staged.append((tmp_m, target_dir / FEED_MANIFEST_FILE))
                for tmp_p, dst_p in staged:
                    os.replace(tmp_p, dst_p)
            except Exception:
                for tmp_p, _ in staged:
                    tmp_p.unlink(missing_ok=True)
                raise
            return {"status": "downloaded", "feed_dir": str(target_dir), "as_of_date": remote_manifest.get("as_of_date")}
        except Exception as exc:
            return {"status": "offline_fallback", "feed_dir": str(target_dir), "error": str(exc)}

    # 路径 2：GitHub Release API（支持 GITHUB_TOKEN 鉴权）
    if eff_repo:
        api_url = f"https://api.github.com/repos/{eff_repo}/releases/tags/{eff_tag}"
        try:
            rel = _http_get_json(api_url, token=eff_token, timeout=timeout)
            assets = {a["name"]: a for a in (rel.get("assets") or []) if a.get("name")}
            if FEED_MANIFEST_FILE in assets:
                m_asset = assets[FEED_MANIFEST_FILE]
                m_url = m_asset["url"] if eff_token else m_asset["browser_download_url"]
                remote_manifest_bytes = _http_get_bytes(m_url, token=eff_token, timeout=timeout)
                remote_manifest = json.loads(remote_manifest_bytes.decode("utf-8"))
                if _local_feed_matches_manifest(target_dir, remote_manifest):
                    return {"status": "up_to_date", "feed_dir": str(target_dir), "as_of_date": remote_manifest.get("as_of_date")}
                staged: list[tuple[Path, Path]] = []
                files_meta = remote_manifest.get("files") or {}
                try:
                    for fname in REQUIRED_FEED_FILES:
                        if fname not in assets:
                            raise ValueError(f"Release 缺少必需文件: {fname}")
                        a_meta = assets[fname]
                        dl_url = a_meta["url"] if eff_token else a_meta["browser_download_url"]
                        raw = _http_get_bytes(dl_url, token=eff_token, timeout=timeout)
                        want_sha = (files_meta.get(fname) or {}).get("sha256")
                        if want_sha and hashlib.sha256(raw).hexdigest() != want_sha:
                            raise ValueError(f"{fname} sha256 校验失败，已中止切换")
                        tmp = target_dir / f"{fname}.tmp"
                        tmp.write_bytes(raw)
                        staged.append((tmp, target_dir / fname))
                    for fname in OPTIONAL_FEED_FILES:
                        if fname not in files_meta or fname not in assets:
                            continue
                        a_meta = assets[fname]
                        dl_url = a_meta["url"] if eff_token else a_meta["browser_download_url"]
                        raw = _http_get_bytes(dl_url, token=eff_token, timeout=timeout)
                        want_sha = (files_meta.get(fname) or {}).get("sha256")
                        if want_sha and hashlib.sha256(raw).hexdigest() != want_sha:
                            raise ValueError(f"{fname} sha256 校验失败，已中止切换")
                        tmp = target_dir / f"{fname}.tmp"
                        tmp.write_bytes(raw)
                        staged.append((tmp, target_dir / fname))
                    tmp_m = target_dir / f"{FEED_MANIFEST_FILE}.tmp"
                    tmp_m.write_bytes(remote_manifest_bytes)
                    staged.append((tmp_m, target_dir / FEED_MANIFEST_FILE))
                    for tmp_p, dst_p in staged:
                        os.replace(tmp_p, dst_p)
                except Exception:
                    for tmp_p, _ in staged:
                        tmp_p.unlink(missing_ok=True)
                    raise
                return {"status": "downloaded", "feed_dir": str(target_dir), "as_of_date": remote_manifest.get("as_of_date")}
        except Exception as api_exc:
            # 私有仓库无 GITHUB_TOKEN 时尝试本地已登录的 gh CLI
            if shutil.which("gh"):
                try:
                    proc = subprocess.run(
                        ["gh", "release", "download", eff_tag, "-R", eff_repo, "-D", str(target_dir), "--clobber"],
                        capture_output=True,
                        text=True,
                        timeout=max(30, int(timeout)),
                    )
                    if proc.returncode == 0 and (target_dir / FEED_MANIFEST_FILE).is_file():
                        m = json.loads((target_dir / FEED_MANIFEST_FILE).read_text(encoding="utf-8"))
                        return {"status": "downloaded_gh", "feed_dir": str(target_dir), "as_of_date": m.get("as_of_date")}
                except Exception:
                    pass
            return {"status": "offline_fallback", "feed_dir": str(target_dir), "error": str(api_exc)}

    return {"status": "not_configured", "feed_dir": str(target_dir)}


_EMPTY_CYCLE_SQL = """
CREATE OR REPLACE TEMP VIEW dragon_theme_cycle AS
SELECT
    CAST(NULL AS DATE)    AS trade_date,
    CAST(NULL AS VARCHAR) AS theme,
    CAST(NULL AS VARCHAR) AS stage,
    CAST(NULL AS VARCHAR) AS stage_cn,
    CAST(NULL AS VARCHAR) AS action_bucket,
    CAST(NULL AS INTEGER) AS wave_num,
    CAST(NULL AS INTEGER) AS streak_in_wave,
    CAST(NULL AS VARCHAR) AS sub_tag,
    CAST(NULL AS DOUBLE)  AS confidence,
    CAST(NULL AS VARCHAR) AS space_anchor_code,
    CAST(NULL AS VARCHAR) AS space_anchor_name,
    CAST(NULL AS VARCHAR) AS capacity_anchor_code,
    CAST(NULL AS VARCHAR) AS capacity_anchor_name
WHERE 1 = 0
"""

_EMPTY_MEMBERS_SQL = """
CREATE OR REPLACE TEMP VIEW dragon_theme_members AS
SELECT
    CAST(NULL AS DATE)    AS trade_date,
    CAST(NULL AS VARCHAR) AS theme,
    CAST(NULL AS VARCHAR) AS symbol,
    CAST(NULL AS VARCHAR) AS name,
    CAST(NULL AS VARCHAR) AS role,
    CAST(NULL AS VARCHAR) AS theme_stage,
    CAST(NULL AS VARCHAR) AS action_bucket,
    CAST(NULL AS DOUBLE)  AS action_score,
    CAST(NULL AS VARCHAR) AS buyability,
    CAST(NULL AS BOOLEAN) AS is_vetoed,
    CAST(NULL AS VARCHAR) AS veto_code
WHERE 1 = 0
"""

_EMPTY_HOME_SQL = """
CREATE OR REPLACE TEMP VIEW dragon_stock_home_themes AS
SELECT
    CAST(NULL AS DATE)    AS trade_date,
    CAST(NULL AS VARCHAR) AS symbol,
    CAST(NULL AS VARCHAR) AS home_theme,
    CAST(NULL AS DOUBLE)  AS home_share,
    CAST(NULL AS VARCHAR) AS all_themes,
    CAST(NULL AS DATE)    AS latest_reason_date,
    CAST(NULL AS VARCHAR) AS latest_reason_type
WHERE 1 = 0
"""

_EMPTY_MOOD_SQL = """
CREATE OR REPLACE TEMP VIEW dragon_market_mood AS
SELECT
    CAST(NULL AS DATE)    AS trade_date,
    CAST(NULL AS VARCHAR) AS stage,
    CAST(NULL AS VARCHAR) AS stage_cn,
    CAST(NULL AS INTEGER) AS stage_score,
    CAST(NULL AS INTEGER) AS zt_count,
    CAST(NULL AS INTEGER) AS dt_count,
    CAST(NULL AS INTEGER) AS zb_count,
    CAST(NULL AS DOUBLE)  AS zb_rate,
    CAST(NULL AS DOUBLE)  AS promotion_rate,
    CAST(NULL AS DOUBLE)  AS yesterday_zt_ret,
    CAST(NULL AS INTEGER) AS max_boards,
    CAST(NULL AS DOUBLE)  AS market_amount_yi
WHERE 1 = 0
"""

_ENRICHED_SIGNALS_VIEW_SQL = """
CREATE OR REPLACE TEMP VIEW v_strategy_signals_enriched AS
WITH home_one AS (
    SELECT
        trade_date,
        RIGHT(CAST(symbol AS VARCHAR), 6) AS code6,
        home_theme
    FROM dragon_stock_home_themes
    WHERE TRIM(COALESCE(home_theme, '')) != ''
      AND COALESCE(home_share, 1.0) >= 0.35
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY trade_date, RIGHT(CAST(symbol AS VARCHAR), 6)
        ORDER BY home_theme ASC
    ) = 1
),
best_member AS (
    SELECT
        m.trade_date,
        RIGHT(CAST(m.symbol AS VARCHAR), 6) AS code6,
        m.theme,
        m.role,
        m.action_bucket AS member_bucket,
        m.action_score,
        m.buyability,
        m.is_vetoed,
        m.veto_code
    FROM dragon_theme_members m
    LEFT JOIN home_one h
           ON h.trade_date = m.trade_date
          AND h.code6 = RIGHT(CAST(m.symbol AS VARCHAR), 6)
    WHERE TRIM(COALESCE(m.role, '')) != ''
       OR m.action_score IS NOT NULL
       OR COALESCE(m.is_vetoed, FALSE) = TRUE
       OR TRIM(COALESCE(m.veto_code, '')) != ''
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY m.trade_date, RIGHT(CAST(m.symbol AS VARCHAR), 6)
        ORDER BY
            CASE WHEN UPPER(COALESCE(m.role, '')) = 'LONE_WOLF' THEN 1 ELSE 0 END ASC,
            CASE WHEN h.home_theme IS NOT NULL AND m.theme = h.home_theme THEN 0 ELSE 1 END ASC,
            COALESCE(m.action_score, -1.0) DESC,
            m.theme ASC
    ) = 1
)
SELECT
    s.*,
    RIGHT(CAST(s.symbol AS VARCHAR), 6) AS code6,
    CASE
        WHEN s.strategy IN ('turtle', 'rps_breakout', 'strong_new_entry', 'pocket_pivot', 'ma_volume')
            THEN 'BREAKOUT'
        WHEN s.strategy IN ('rps_pullback', 'vcp_contraction', 'high_tight_flag', 'midterm_adjust')
            THEN 'PULLBACK'
        WHEN s.strategy IN ('stage2_trend', 'monthly_reversal', 'backtrace_ma250')
            THEN 'TREND_REVERSAL'
        ELSE 'EXTREME_SHAKEOUT'
    END AS pattern_family,
    r.rps5,
    r.rps10,
    r.rps20,
    r.is_above_ma20,
    r.is_volume_surge_tukey,
    h.home_theme,
    h.home_share,
    h.all_themes,
    h.latest_reason_date,
    h.latest_reason_type,
    COALESCE(m.theme, h.home_theme) AS primary_theme,
    m.role AS dragon_role,
    m.action_score AS dragon_action_score,
    m.buyability AS dragon_buyability,
    COALESCE(m.is_vetoed, FALSE) AS dragon_is_vetoed,
    COALESCE(m.veto_code, '') AS dragon_veto_code,
    c.stage AS theme_stage,
    c.stage_cn AS theme_stage_cn,
    COALESCE(c.action_bucket, m.member_bucket, 'UNMAPPED') AS action_bucket,
    c.wave_num AS theme_wave_num,
    c.streak_in_wave AS theme_streak_in_wave
FROM strategy_signals_daily s
LEFT JOIN rps_stock_daily r
       ON r.trade_date = s.trade_date AND r.symbol = s.symbol
LEFT JOIN dragon_stock_home_themes h
       ON h.trade_date = s.trade_date AND RIGHT(CAST(h.symbol AS VARCHAR), 6) = RIGHT(CAST(s.symbol AS VARCHAR), 6)
LEFT JOIN best_member m
       ON m.trade_date = s.trade_date AND m.code6 = RIGHT(CAST(s.symbol AS VARCHAR), 6)
LEFT JOIN dragon_theme_cycle c
       ON c.trade_date = s.trade_date AND c.theme = COALESCE(m.theme, h.home_theme)
"""


def _table_exists(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    try:
        con.execute(f"SELECT 1 FROM {name} LIMIT 0")
        return True
    except Exception:
        return False


def register_dragon_views(
    con: duckdb.DuckDBPyConnection,
    feed_dir: str | Path | None = None,
) -> dict[str, bool]:
    """在当前 DuckDB 连接/游标会话中以 TEMP VIEW 注册 dragon_* 与 v_strategy_signals_enriched。

    兼容读写与 read_only=True 连接；缺失 Parquet 时自动退化为同结构空视图。
    """
    fdir = Path(feed_dir) if feed_dir is not None and str(feed_dir).strip() else None
    loaded: dict[str, bool] = {}

    for view_name, fname, empty_sql in (
        ("dragon_theme_cycle", FEED_CYCLE_FILE, _EMPTY_CYCLE_SQL),
        ("dragon_theme_members", FEED_MEMBERS_FILE, _EMPTY_MEMBERS_SQL),
        ("dragon_stock_home_themes", FEED_HOME_FILE, _EMPTY_HOME_SQL),
        ("dragon_market_mood", FEED_MOOD_FILE, _EMPTY_MOOD_SQL),
    ):
        fpath = (fdir / fname) if fdir is not None else None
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

    if _table_exists(con, "strategy_signals_daily") and _table_exists(con, "rps_stock_daily"):
        con.execute(_ENRICHED_SIGNALS_VIEW_SQL)
        loaded["v_strategy_signals_enriched"] = True
    else:
        loaded["v_strategy_signals_enriched"] = False

    return loaded


@contextmanager
def open_dragon_cursor(
    con: duckdb.DuckDBPyConnection,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """为 Streamlit/并发读取创建独立游标并自动注册 TEMP VIEW（退出时关闭游标）。"""
    cur = con.cursor()
    try:
        register_dragon_views(cur, resolve_feed_dir(db_path=db_path, feed_dir=feed_dir))
        yield cur
    finally:
        cur.close()


def _normalize_code6(raw: object) -> str:
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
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


def load_dragon_tag_lookup(
    con: duckdb.DuckDBPyConnection,
    trade_date: str,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
) -> dict[str, tuple[str, str, str, str, str, bool]]:
    """按 trade_date 一次性加载当日全市场 Dragon 题材/阶段/角色/排雷映射表（供前端按日缓存复用）。"""
    td_str = str(trade_date or "").strip()[:10]
    if not td_str:
        return {}
    lookup: dict[str, tuple[str, str, str, str, str, bool]] = {}
    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            rows = cur.execute(
                """
                WITH home_one AS (
                    SELECT
                        trade_date,
                        RIGHT(CAST(symbol AS VARCHAR), 6) AS code6,
                        home_theme
                    FROM dragon_stock_home_themes
                    WHERE trade_date = CAST($1 AS DATE)
                      AND TRIM(COALESCE(home_theme, '')) != ''
                      AND COALESCE(home_share, 1.0) >= 0.35
                    QUALIFY ROW_NUMBER() OVER (
                        PARTITION BY trade_date, RIGHT(CAST(symbol AS VARCHAR), 6)
                        ORDER BY home_theme ASC
                    ) = 1
                ),
                best_member AS (
                    SELECT
                        m.trade_date,
                        RIGHT(CAST(m.symbol AS VARCHAR), 6) AS code6,
                        m.theme,
                        m.role,
                        m.action_bucket AS member_bucket,
                        m.action_score,
                        m.is_vetoed,
                        m.veto_code
                    FROM dragon_theme_members m
                    LEFT JOIN home_one h
                           ON h.code6 = RIGHT(CAST(m.symbol AS VARCHAR), 6)
                    WHERE m.trade_date = CAST($1 AS DATE)
                      AND (
                          TRIM(COALESCE(m.role, '')) != ''
                          OR m.action_score IS NOT NULL
                          OR COALESCE(m.is_vetoed, FALSE) = TRUE
                          OR TRIM(COALESCE(m.veto_code, '')) != ''
                      )
                    QUALIFY ROW_NUMBER() OVER (
                        PARTITION BY m.trade_date, RIGHT(CAST(m.symbol AS VARCHAR), 6)
                        ORDER BY
                            CASE WHEN UPPER(COALESCE(m.role, '')) = 'LONE_WOLF' THEN 1 ELSE 0 END ASC,
                            CASE WHEN h.home_theme IS NOT NULL AND m.theme = h.home_theme THEN 0 ELSE 1 END ASC,
                            COALESCE(m.action_score, -1.0) DESC,
                            m.theme ASC
                    ) = 1
                ),
                all_codes AS (
                    SELECT code6 FROM best_member
                    UNION
                    SELECT code6 FROM home_one
                )
                SELECT
                    a.code6,
                    COALESCE(m.theme, h.home_theme, '')            AS primary_theme,
                    COALESCE(c.stage_cn, '')                       AS stage_cn,
                    COALESCE(c.action_bucket, m.member_bucket, '') AS action_bucket,
                    COALESCE(m.role, '')                           AS dragon_role,
                    COALESCE(m.is_vetoed, FALSE)                   AS is_vetoed,
                    COALESCE(m.veto_code, '')                      AS veto_code
                FROM all_codes a
                LEFT JOIN best_member m ON m.code6 = a.code6
                LEFT JOIN home_one h ON h.code6 = a.code6
                LEFT JOIN dragon_theme_cycle c
                       ON c.trade_date = CAST($1 AS DATE)
                      AND c.theme = COALESCE(m.theme, h.home_theme)
                """,
                [td_str],
            ).fetchall()
        for c6, p_theme, st_cn, bucket, role, is_v, v_code in rows:
            c6_s = str(c6 or "").strip()
            if not c6_s:
                continue
            p_th = str(p_theme or "").strip()
            st_s = str(st_cn or "").strip()
            bk_s = str(bucket or "").strip().upper()
            if st_s and bk_s:
                stage_disp = f"{st_s} · {bk_s}"
            else:
                stage_disp = st_s or bk_s
            role_disp = DRAGON_ROLE_CN.get(str(role or "").strip().upper(), "")
            veto_s = str(v_code or "").strip()
            vetoed_b = bool(is_v) or bool(veto_s)
            lookup[c6_s] = (p_th, stage_disp, role_disp, veto_s, bk_s, vetoed_b)
    except Exception:
        lookup = {}
    return lookup


def enrich_df_with_dragon_tags(
    con: duckdb.DuckDBPyConnection,
    df: pd.DataFrame,
    trade_date: str,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
    code_col: str = "symbol",
    tag_lookup: dict[str, tuple[str, str, str, str, str, bool]] | None = None,
) -> pd.DataFrame:
    """为任意含股票代码列的 DataFrame 按 trade_date 挂接 dragon-engine 题材/阶段/角色/排雷标签。

    使用独立游标 open_dragon_cursor()，绝不污染主连接会话；缺失 Feed 或无匹配时优雅降级为空串。
    同时保留内部辅助列 `_action_bucket` 与 `_is_vetoed` 供前端过滤后隐藏。
    """
    if df is None:
        return pd.DataFrame(
            columns=["主线题材", "题材阶段", "题材角色", "排雷标记", "_action_bucket", "_is_vetoed"]
        )
    out = df.copy()
    if out.empty or code_col not in out.columns or not str(trade_date or "").strip():
        out["主线题材"] = ""
        out["题材阶段"] = ""
        out["题材角色"] = ""
        out["排雷标记"] = ""
        out["_action_bucket"] = ""
        out["_is_vetoed"] = False
        return out

    lookup = (
        tag_lookup
        if tag_lookup is not None
        else load_dragon_tag_lookup(con, trade_date, db_path=db_path, feed_dir=feed_dir)
    )

    themes: list[str] = []
    stages: list[str] = []
    roles: list[str] = []
    vetos: list[str] = []
    buckets: list[str] = []
    vetoed_flags: list[bool] = []
    for raw_code in out[code_col]:
        c6 = _normalize_code6(raw_code)
        hit = lookup.get(c6)
        if hit is not None:
            themes.append(hit[0])
            stages.append(hit[1])
            roles.append(hit[2])
            vetos.append(hit[3])
            buckets.append(hit[4])
            vetoed_flags.append(hit[5])
        else:
            themes.append("")
            stages.append("")
            roles.append("")
            vetos.append("")
            buckets.append("")
            vetoed_flags.append(False)

    out["主线题材"] = themes
    out["题材阶段"] = stages
    out["题材角色"] = roles
    out["排雷标记"] = vetos
    out["_action_bucket"] = buckets
    out["_is_vetoed"] = vetoed_flags
    return out


def load_stock_theme_provenance(
    con: duckdb.DuckDBPyConnection,
    symbol: str,
    trade_date: str,
    *,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
) -> dict:
    """查询单只股票在指定交易日的题材归属溯源信息（来源、评分、归属纯度、最近催化、同题材龙头与通达信二级行业）。"""
    c6 = _normalize_code6(symbol)
    td_str = str(trade_date or "").strip()[:10]
    info: dict = {
        "source": "none",
        "primary_theme": "",
        "stage_cn": "",
        "action_bucket": "",
        "role_cn": "",
        "action_score": None,
        "veto_code": "",
        "home_theme": "",
        "home_share": None,
        "all_themes": "",
        "latest_reason_date": "",
        "latest_reason_type": "",
        "anchors": "",
        "tdx_industry": "",
        "summary_text": "",
    }
    if not c6 or not td_str:
        return info

    try:
        with open_dragon_cursor(con, db_path=db_path, feed_dir=feed_dir) as cur:
            row = cur.execute(
                """
                WITH home_one AS (
                    SELECT
                        RIGHT(CAST(symbol AS VARCHAR), 6) AS code6,
                        home_theme,
                        home_share,
                        COALESCE(all_themes, '') AS all_themes,
                        CAST(latest_reason_date AS VARCHAR) AS latest_reason_date,
                        COALESCE(latest_reason_type, '') AS latest_reason_type
                    FROM dragon_stock_home_themes
                    WHERE trade_date = CAST($1 AS DATE)
                      AND RIGHT(CAST(symbol AS VARCHAR), 6) = $2
                      AND TRIM(COALESCE(home_theme, '')) != ''
                    QUALIFY ROW_NUMBER() OVER (ORDER BY home_theme ASC) = 1
                ),
                best_member AS (
                    SELECT
                        m.theme,
                        m.role,
                        m.action_bucket AS member_bucket,
                        m.action_score,
                        COALESCE(m.veto_code, '') AS veto_code
                    FROM dragon_theme_members m
                    LEFT JOIN home_one h ON h.code6 = $2
                    WHERE m.trade_date = CAST($1 AS DATE)
                      AND RIGHT(CAST(m.symbol AS VARCHAR), 6) = $2
                      AND (
                          TRIM(COALESCE(m.role, '')) != ''
                          OR m.action_score IS NOT NULL
                          OR COALESCE(m.is_vetoed, FALSE) = TRUE
                          OR TRIM(COALESCE(m.veto_code, '')) != ''
                      )
                    QUALIFY ROW_NUMBER() OVER (
                        ORDER BY
                            CASE WHEN UPPER(COALESCE(m.role, '')) = 'LONE_WOLF' THEN 1 ELSE 0 END ASC,
                            CASE WHEN h.home_theme IS NOT NULL AND m.theme = h.home_theme THEN 0 ELSE 1 END ASC,
                            COALESCE(m.action_score, -1.0) DESC,
                            m.theme ASC
                    ) = 1
                ),
                picked AS (
                    SELECT
                        CASE
                            WHEN m.theme IS NOT NULL THEN 'ladder'
                            WHEN h.home_theme IS NOT NULL THEN 'home'
                            ELSE 'none'
                        END AS src,
                        COALESCE(m.theme, h.home_theme, '') AS primary_theme,
                        COALESCE(m.role, '') AS role,
                        m.action_score,
                        COALESCE(m.member_bucket, '') AS member_bucket,
                        COALESCE(m.veto_code, '') AS veto_code,
                        COALESCE(h.home_theme, '') AS home_theme,
                        h.home_share,
                        COALESCE(h.all_themes, '') AS all_themes,
                        COALESCE(h.latest_reason_date, '') AS latest_reason_date,
                        COALESCE(h.latest_reason_type, '') AS latest_reason_type
                    FROM (SELECT 1 AS _one) dummy
                    LEFT JOIN best_member m ON TRUE
                    LEFT JOIN home_one h ON TRUE
                )
                SELECT
                    p.src,
                    p.primary_theme,
                    COALESCE(c.stage_cn, '') AS stage_cn,
                    COALESCE(c.action_bucket, p.member_bucket, '') AS action_bucket,
                    p.role,
                    p.action_score,
                    p.veto_code,
                    p.home_theme,
                    p.home_share,
                    p.all_themes,
                    p.latest_reason_date,
                    p.latest_reason_type,
                    COALESCE(c.space_anchor_name, '') AS space_anchor_name,
                    COALESCE(c.capacity_anchor_name, '') AS capacity_anchor_name
                FROM picked p
                LEFT JOIN dragon_theme_cycle c
                       ON c.trade_date = CAST($1 AS DATE)
                      AND c.theme = p.primary_theme
                """,
                [td_str, c6],
            ).fetchone()

            if row:
                (
                    src, p_th, st_cn, bucket, role, score, v_code,
                    h_th, h_share, all_th, r_date, r_type, sp_anc, cap_anc,
                ) = row
                info["source"] = str(src or "none")
                info["primary_theme"] = str(p_th or "").strip()
                info["stage_cn"] = str(st_cn or "").strip()
                info["action_bucket"] = str(bucket or "").strip().upper()
                info["role_cn"] = DRAGON_ROLE_CN.get(str(role or "").strip().upper(), "")
                info["action_score"] = None if score is None or pd.isna(score) else round(float(score), 2)
                info["veto_code"] = str(v_code or "").strip()
                info["home_theme"] = str(h_th or "").strip()
                info["home_share"] = None if h_share is None or pd.isna(h_share) else round(float(h_share), 4)
                info["all_themes"] = str(all_th or "").strip()
                info["latest_reason_date"] = str(r_date or "")[:10]
                info["latest_reason_type"] = str(r_type or "").strip()
                anc_list = [x for x in dict.fromkeys([str(sp_anc or "").strip(), str(cap_anc or "").strip()]) if x]
                info["anchors"] = " / ".join(anc_list)

            # 补充本地通达信二级行业做交叉印证
            if _table_exists(cur, "raw_tdx_blocks_member") and _table_exists(cur, "raw_tdx_blocks_info"):
                ind_row = cur.execute(
                    """
                    SELECT STRING_AGG(i.block_name, ' / ' ORDER BY i.block_name)
                    FROM raw_tdx_blocks_member bm
                    JOIN raw_tdx_blocks_info i ON i.block_code = bm.block_code
                    WHERE RIGHT(CAST(bm.stock_symbol AS VARCHAR), 6) = $1
                      AND i.block_type = 'tdx_research' AND i.block_level = 2
                    """,
                    [c6],
                ).fetchone()
                if ind_row and ind_row[0]:
                    info["tdx_industry"] = str(ind_row[0]).strip()
    except Exception:
        return info

    # 拼装紧凑一行溯源文案
    parts: list[str] = []
    if info["source"] == "ladder":
        sc_txt = f"({info['action_score']:.2f})" if info["action_score"] is not None else ""
        head = f"当日梯队{sc_txt}：{info['primary_theme']}"
        if info["role_cn"]:
            head += f" · {info['role_cn']}"
        if info["stage_cn"] or info["action_bucket"]:
            st_disp = f"{info['stage_cn']}·{info['action_bucket']}" if (info["stage_cn"] and info["action_bucket"]) else (info["stage_cn"] or info["action_bucket"])
            head += f" · {st_disp}"
        parts.append(head)
        if info["anchors"]:
            parts.append(f"龙头：{info['anchors']}")
        if info["home_theme"]:
            sh_txt = f"({info['home_share'] * 100:.0f}%)" if info["home_share"] is not None else ""
            parts.append(f"归属：{info['home_theme']}{sh_txt}")
    elif info["source"] == "home":
        sh_txt = f"纯度{info['home_share'] * 100:.0f}%" if info["home_share"] is not None else "历史归属"
        head = f"历史归属({sh_txt})：{info['primary_theme']}"
        if info["stage_cn"] or info["action_bucket"]:
            st_disp = f"{info['stage_cn']}·{info['action_bucket']}" if (info["stage_cn"] and info["action_bucket"]) else (info["stage_cn"] or info["action_bucket"])
            head += f" · {st_disp}"
        parts.append(head)
        if info["anchors"]:
            parts.append(f"龙头：{info['anchors']}")

    if info["latest_reason_type"]:
        dt_pref = f"{info['latest_reason_date']} " if info["latest_reason_date"] else ""
        parts.append(f"近期催化：{dt_pref}{info['latest_reason_type']}")
    if info["all_themes"] and info["all_themes"].count("%") > 1:
        parts.append(f"全部：{info['all_themes']}")
    if info["veto_code"]:
        parts.append(f"排雷：{info['veto_code']}")
    if info["tdx_industry"]:
        parts.append(f"行业：{info['tdx_industry']}")

    info["summary_text"] = " ｜ ".join(parts)
    return info


_SQL_THEME_RPS_TMPL = """
WITH member_ret AS (
    SELECT
        m.trade_date,
        m.theme,
        RIGHT(CAST(m.symbol AS VARCHAR), 6) AS code6,
        m.role,
        r.pct_10d,
        r.pct_20d
    FROM dragon_theme_members m
    JOIN rps_stock_daily r
      ON r.trade_date = m.trade_date
     AND RIGHT(CAST(r.symbol AS VARCHAR), 6) = RIGHT(CAST(m.symbol AS VARCHAR), 6)
    WHERE {date_filter}
),
agg AS (
    SELECT
        trade_date,
        theme,
        COUNT(DISTINCT code6)                                                  AS member_count,
        COUNT(DISTINCT CASE WHEN role IN ('SPACE_DRAGON', 'CAPACITY_CORE', 'TREND_CORE') THEN code6 END)
                                                                               AS core_count,
        AVG(pct_10d)                                                           AS pct_10d,
        AVG(pct_20d)                                                           AS pct_20d,
        AVG(CASE WHEN role IN ('SPACE_DRAGON', 'CAPACITY_CORE', 'TREND_CORE') THEN pct_10d END)
                                                                               AS core_pct_10d,
        AVG(CASE WHEN role IN ('SPACE_DRAGON', 'CAPACITY_CORE', 'TREND_CORE') THEN pct_20d END)
                                                                               AS core_pct_20d
    FROM member_ret
    GROUP BY trade_date, theme
),
ranked AS (
    SELECT
        a.*,
        CASE WHEN a.pct_10d IS NOT NULL
             THEN PERCENT_RANK() OVER (PARTITION BY a.trade_date, (a.pct_10d IS NOT NULL) ORDER BY a.pct_10d) * 100.0
             END AS theme_rps10,
        CASE WHEN a.pct_20d IS NOT NULL
             THEN PERCENT_RANK() OVER (PARTITION BY a.trade_date, (a.pct_20d IS NOT NULL) ORDER BY a.pct_20d) * 100.0
             END AS theme_rps20,
        CASE WHEN a.core_pct_10d IS NOT NULL
             THEN PERCENT_RANK() OVER (PARTITION BY a.trade_date, (a.core_pct_10d IS NOT NULL) ORDER BY a.core_pct_10d) * 100.0
             END AS core_rps10
    FROM agg a
)
INSERT INTO rps_theme_daily (
    trade_date, theme, member_count, core_count,
    pct_10d, pct_20d, core_pct_10d, core_pct_20d,
    theme_rps10, theme_rps20, core_rps10,
    stage, action_bucket, wave_num
)
SELECT
    rk.trade_date,
    rk.theme,
    rk.member_count,
    rk.core_count,
    rk.pct_10d,
    rk.pct_20d,
    rk.core_pct_10d,
    rk.core_pct_20d,
    rk.theme_rps10,
    rk.theme_rps20,
    rk.core_rps10,
    c.stage,
    c.action_bucket,
    c.wave_num
FROM ranked rk
LEFT JOIN dragon_theme_cycle c
       ON c.trade_date = rk.trade_date AND c.theme = rk.theme
"""


def calc_theme_rps(
    con: duckdb.DuckDBPyConnection,
    target_date: str,
    *,
    feed_dir: str | Path | None = None,
) -> int:
    """计算单日高纯度因果主线题材 RPS（含全成员 vs 前排核心梯队双口径），写入 rps_theme_daily。"""
    if feed_dir is not None or not _table_exists(con, "dragon_theme_members"):
        register_dragon_views(con, feed_dir)
    con.execute("DELETE FROM rps_theme_daily WHERE trade_date = $1", [target_date])
    con.execute(_SQL_THEME_RPS_TMPL.format(date_filter="m.trade_date = $target_date"), {"target_date": target_date})
    row = con.execute("SELECT COUNT(*) FROM rps_theme_daily WHERE trade_date = $1", [target_date]).fetchone()
    return int(row[0]) if row else 0


def calc_theme_rps_history(
    con: duckdb.DuckDBPyConnection,
    start_date: str,
    end_date: str,
    *,
    feed_dir: str | Path | None = None,
) -> int:
    """批量计算区间内高纯度因果主线题材 RPS，写入 rps_theme_daily。"""
    if feed_dir is not None or not _table_exists(con, "dragon_theme_members"):
        register_dragon_views(con, feed_dir)
    con.execute("DELETE FROM rps_theme_daily WHERE trade_date BETWEEN $1 AND $2", [start_date, end_date])
    con.execute(
        _SQL_THEME_RPS_TMPL.format(date_filter="m.trade_date BETWEEN $start_date AND $end_date"),
        {"start_date": start_date, "end_date": end_date},
    )
    row = con.execute(
        "SELECT COUNT(*) FROM rps_theme_daily WHERE trade_date BETWEEN $1 AND $2",
        [start_date, end_date],
    ).fetchone()
    return int(row[0]) if row else 0
