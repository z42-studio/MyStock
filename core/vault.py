"""不可再生沉淀数据隔离层（user_vault.db）：物理分库、自动无损迁移、滚动备份与开放格式导出。

设计原则：
1. 将「客观发生过的原子事实 & 稀缺外部历史快照」（8 张表）物理隔离至 data/user_vault.db，
   与可随时删除重建的行情/衍生计算库 data/tdx.db 彻底解耦。
2. 对 `:memory:` 连接自动退化为单库模式，100% 兼容现有单元测试。
3. 首次连接老 tdx.db 时，自动将残留的旧沉淀表无损迁移进 user_vault.db 并清理旧副本消除遮蔽。
4. 提供滚动备份（backups/）与标准开放格式导出（CSV / Parquet + manifest.json），避免数据被锁定。
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
from typing import Any

import duckdb

VAULT_FILENAME = "user_vault.db"

VAULT_TABLES: tuple[str, ...] = (
    "zt_pool_daily",
    "dt_pool_daily",
    "zbgc_pool_daily",
    "industry_member",
    "portfolio_positions",
    "trades_ledger",
    "account_nav_daily",
    "swing_order_sheet_daily",
)

_SQL_VAULT = (Path(__file__).parent.parent / "sql" / "02_create_vault_tables.sql").read_text(
    encoding="utf-8"
)

_VAULT_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("portfolio_positions", "ADD COLUMN IF NOT EXISTS entry_hfq_factor DOUBLE DEFAULT 1.0"),
    ("portfolio_positions", "ADD COLUMN IF NOT EXISTS strategy VARCHAR DEFAULT ''"),
    ("portfolio_positions", "ADD COLUMN IF NOT EXISTS primary_theme VARCHAR DEFAULT ''"),
    ("portfolio_positions", "ADD COLUMN IF NOT EXISTS theme_stage_group VARCHAR DEFAULT 'UNMAPPED'"),
    ("portfolio_positions", "ADD COLUMN IF NOT EXISTS role_group VARCHAR DEFAULT 'UNMAPPED'"),
    ("portfolio_positions", "ADD COLUMN IF NOT EXISTS extra_json VARCHAR DEFAULT '{}'"),
    ("trades_ledger", "ADD COLUMN IF NOT EXISTS strategy VARCHAR DEFAULT ''"),
    ("trades_ledger", "ADD COLUMN IF NOT EXISTS primary_theme VARCHAR DEFAULT ''"),
    ("trades_ledger", "ADD COLUMN IF NOT EXISTS theme_stage_group VARCHAR DEFAULT 'UNMAPPED'"),
    ("trades_ledger", "ADD COLUMN IF NOT EXISTS role_group VARCHAR DEFAULT 'UNMAPPED'"),
    ("trades_ledger", "ADD COLUMN IF NOT EXISTS extra_json VARCHAR DEFAULT '{}'"),
    ("account_nav_daily", "ADD COLUMN IF NOT EXISTS extra_json VARCHAR DEFAULT '{}'"),
    ("swing_order_sheet_daily", "ADD COLUMN IF NOT EXISTS strategy VARCHAR DEFAULT ''"),
    ("swing_order_sheet_daily", "ADD COLUMN IF NOT EXISTS theme_stage_group VARCHAR DEFAULT 'UNMAPPED'"),
    ("swing_order_sheet_daily", "ADD COLUMN IF NOT EXISTS role_group VARCHAR DEFAULT 'UNMAPPED'"),
    ("swing_order_sheet_daily", "ADD COLUMN IF NOT EXISTS extra_json VARCHAR DEFAULT '{}'"),
)


def _sql_quote(path: Path) -> str:
    return str(path.resolve()).replace("'", "''")


def resolve_vault_path(db_path: str | Path | None) -> Path | None:
    """将主库路径（如 data/tdx.db）映射为同目录下的 user_vault.db；:memory: 返回 None。"""
    if db_path is None:
        return None
    s = str(db_path).strip()
    if not s or s == ":memory:":
        return None
    p = Path(s)
    base = p if p.is_dir() else p.parent
    return base / VAULT_FILENAME


def has_attached_vault(con: duckdb.DuckDBPyConnection) -> bool:
    try:
        rows = con.execute("PRAGMA database_list").fetchall()
        return any(str(r[1]) == "vault" for r in rows)
    except Exception:
        return False


def init_vault_tables(con: duckdb.DuckDBPyConnection, *, catalog: str | None = None) -> None:
    """初始化 8 张沉淀表并执行向前兼容列迁移（永不 DROP 表）。"""
    prefix = f"{catalog}." if catalog else ""
    for raw_stmt in _SQL_VAULT.split(";"):
        stmt = raw_stmt.strip()
        if not stmt:
            continue
        if prefix:
            stmt = stmt.replace("CREATE TABLE IF NOT EXISTS ", f"CREATE TABLE IF NOT EXISTS {prefix}")
        con.execute(stmt)
    for tbl, alter_clause in _VAULT_MIGRATIONS:
        con.execute(f"ALTER TABLE {prefix}{tbl} {alter_clause}")


def ensure_vault_file(vault_path: Path) -> None:
    """确保 user_vault.db 存在且包含最新沉淀表结构。"""
    vault_path.parent.mkdir(parents=True, exist_ok=True)
    vcon = duckdb.connect(str(vault_path))
    try:
        init_vault_tables(vcon)
    finally:
        vcon.close()


def migrate_legacy_vault_tables(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """将旧主库（main）中残留的沉淀表无损迁移至 vault，并删除 main 中的旧副本消除遮蔽。"""
    if not has_attached_vault(con):
        return {}

    migrated: dict[str, int] = {}
    main_tables = {
        str(r[0])
        for r in con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_catalog = current_database() AND table_schema = 'main' AND table_type = 'BASE TABLE'"
        ).fetchall()
    }
    for tbl in VAULT_TABLES:
        if tbl not in main_tables:
            continue
        # 仅按 main 与 vault 的共同列迁移，确保兼容老 schema
        m_cols = [
            str(r[0])
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_catalog = current_database() AND table_schema = 'main' AND table_name = $1 "
                "ORDER BY ordinal_position",
                [tbl],
            ).fetchall()
        ]
        v_cols = {
            str(r[0])
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_catalog = 'vault' AND table_schema = 'main' AND table_name = $1",
                [tbl],
            ).fetchall()
        }
        common = [c for c in m_cols if c in v_cols]
        cnt_row = con.execute(f"SELECT COUNT(*) FROM main.{tbl}").fetchone()
        n_rows = int(cnt_row[0]) if cnt_row and cnt_row[0] else 0
        if n_rows > 0 and not common:
            # 极端情况下无共同列，拒绝删除旧表以免数据丢失
            continue
        if n_rows > 0 and common:
            col_sql = ", ".join(common)
            con.execute(
                f"INSERT OR IGNORE INTO vault.{tbl} ({col_sql}) SELECT {col_sql} FROM main.{tbl}"
            )
            migrated[tbl] = n_rows
        con.execute(f"DROP TABLE main.{tbl}")
    if migrated:
        try:
            con.execute("CHECKPOINT vault")
        except Exception:
            pass
    return migrated


def attach_vault(
    con: duckdb.DuckDBPyConnection,
    db_path: str | Path | None,
    *,
    read_only: bool = False,
) -> Path | None:
    """将 user_vault.db 挂载为 vault catalog 并设置 search_path='main,vault'。"""
    vault_path = resolve_vault_path(db_path)
    if vault_path is None:
        return None
    # 如果直接打开的就是 user_vault.db 本身，不再自挂载
    try:
        if Path(str(db_path)).resolve() == vault_path.resolve():
            return None
    except Exception:
        pass

    if not read_only and not vault_path.is_file():
        ensure_vault_file(vault_path)
    if read_only and not vault_path.is_file():
        return None

    if not has_attached_vault(con):
        ro_clause = " (READ_ONLY)" if read_only else ""
        con.execute(f"ATTACH '{_sql_quote(vault_path)}' AS vault{ro_clause}")

    con.execute("SET search_path = 'main,vault'")
    if not read_only:
        init_vault_tables(con, catalog="vault")
        migrate_legacy_vault_tables(con)
    return vault_path


def backup_vault(db_path: str | Path | None, *, keep: int = 7) -> Path | None:
    """将 user_vault.db 滚动备份至 <db_dir>/backups/，仅保留最新 keep 份。"""
    vault_path = resolve_vault_path(db_path)
    if vault_path is None or not vault_path.is_file():
        return None
    backup_dir = vault_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst = backup_dir / f"user_vault_{ts}.db"
    tmp = backup_dir / f".user_vault_{ts}.db.tmp"
    shutil.copy2(vault_path, tmp)
    os.replace(tmp, dst)

    existing = sorted(backup_dir.glob("user_vault_*.db"), key=lambda p: p.name, reverse=True)
    for old in existing[max(1, int(keep)):]:
        old.unlink(missing_ok=True)
    return dst


def get_vault_stats(db_path: str | Path | None) -> dict[str, Any]:
    """返回沉淀库路径、体积、各表行数与备份情况（纯只读检查）。"""
    vault_path = resolve_vault_path(db_path)
    if vault_path is None:
        return {"exists": False, "vault_path": "", "size_mb": 0.0, "tables": {}, "backup_count": 0, "latest_backup": None}

    backup_dir = vault_path.parent / "backups"
    backups = sorted(backup_dir.glob("user_vault_*.db"), key=lambda p: p.name, reverse=True) if backup_dir.is_dir() else []
    latest_bk = backups[0].name if backups else None

    if not vault_path.is_file():
        return {
            "exists": False,
            "vault_path": str(vault_path),
            "size_mb": 0.0,
            "tables": {t: 0 for t in VAULT_TABLES},
            "backup_count": len(backups),
            "latest_backup": latest_bk,
        }

    size_mb = round(vault_path.stat().st_size / (1024 * 1024), 2)
    counts: dict[str, int] = {}
    locked = False
    try:
        vcon = duckdb.connect(str(vault_path), read_only=True)
        try:
            for tbl in VAULT_TABLES:
                try:
                    r = vcon.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                    counts[tbl] = int(r[0]) if r and r[0] else 0
                except Exception:
                    counts[tbl] = 0
        finally:
            vcon.close()
    except Exception:
        locked = True

    return {
        "exists": True,
        "locked": locked,
        "vault_path": str(vault_path),
        "size_mb": size_mb,
        "tables": counts,
        "backup_count": len(backups),
        "latest_backup": latest_bk,
    }


def export_vault_archive(
    db_path: str | Path | None,
    *,
    fmt: str = "csv",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """将 user_vault.db 所有沉淀表导出为标准开放格式（CSV 或 Parquet + manifest.json），脱离 DuckDB 绑定。"""
    fmt_low = str(fmt).strip().lower()
    if fmt_low not in ("csv", "parquet"):
        raise ValueError(f"Unsupported export format: {fmt}")

    vault_path = resolve_vault_path(db_path)
    if vault_path is None or not vault_path.is_file():
        raise FileNotFoundError(f"未找到沉淀库文件: {vault_path}")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    target_dir = Path(out_dir) if out_dir is not None else (vault_path.parent / "vault_exports" / f"vault_{fmt_low}_{ts}")
    target_dir.mkdir(parents=True, exist_ok=True)

    exported: dict[str, int] = {}
    vcon = duckdb.connect(str(vault_path), read_only=True)
    try:
        for tbl in VAULT_TABLES:
            try:
                r = vcon.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                cnt = int(r[0]) if r and r[0] else 0
            except Exception:
                continue
            out_file = target_dir / f"{tbl}.{fmt_low}"
            q_out = _sql_quote(out_file)
            if fmt_low == "csv":
                vcon.execute(f"COPY {tbl} TO '{q_out}' (HEADER, DELIMITER ',')")
            else:
                vcon.execute(f"COPY {tbl} TO '{q_out}' (FORMAT PARQUET, COMPRESSION ZSTD)")
            exported[tbl] = cnt
    finally:
        vcon.close()

    manifest = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "format": fmt_low,
        "source_vault": str(vault_path),
        "tables": exported,
    }
    (target_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"out_dir": str(target_dir), "format": fmt_low, "tables": exported}
