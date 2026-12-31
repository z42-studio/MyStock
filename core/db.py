import contextlib
import duckdb
from pathlib import Path

from core.vault import (
    attach_vault,
    has_attached_vault,
    init_vault_tables,
    migrate_legacy_vault_tables,
)


@contextlib.contextmanager
def duckdb_transaction(con: duckdb.DuckDBPyConnection):
    """Wrap multi-statement writes in an atomic DuckDB transaction (safe if already inside one)."""
    started = False
    try:
        con.execute("BEGIN TRANSACTION")
        started = True
    except duckdb.TransactionException:
        started = False
    try:
        yield con
        if started:
            con.execute("COMMIT")
    except Exception:
        if started:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
        raise

_SQL_CREATE = (Path(__file__).parent.parent / "sql" / "01_create_tables.sql").read_text(encoding="utf-8")


def get_connection(db_path: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(db_path)
    try:
        # 关掉 DuckDB 查询进度条：捕获 stdout 时它按 \r 刷新会变成刷屏的多行输出
        try:
            con.execute("SET enable_progress_bar=false")
        except Exception:
            pass
        attach_vault(con, db_path, read_only=False)
        return con
    except Exception:
        con.close()
        raise


def open_readonly_connection(db_path: str) -> duckdb.DuckDBPyConnection:
    """打开只读主库并自动只读挂载同目录 user_vault.db（若存在）。"""
    con = duckdb.connect(db_path, read_only=True)
    try:
        attach_vault(con, db_path, read_only=True)
        return con
    except Exception:
        con.close()
        raise


def open_cursor(con: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    """创建独立游标并继承 main,vault 搜索路径，确保隔离游标透明读取沉淀表。"""
    cur = con.cursor()
    if has_attached_vault(con):
        try:
            cur.execute("SET search_path = 'main,vault'")
        except Exception:
            pass
    return cur


_MIGRATIONS = (
    "ALTER TABLE rps_stock_daily ADD COLUMN IF NOT EXISTS h_div_hhv60 DOUBLE",
    "ALTER TABLE rps_stock_daily ADD COLUMN IF NOT EXISTS amt_iqr_upper DOUBLE",
    "ALTER TABLE rps_stock_daily ADD COLUMN IF NOT EXISTS is_volume_surge INTEGER",
    "ALTER TABLE rps_stock_daily ADD COLUMN IF NOT EXISTS amt_iqr_upper_tukey DOUBLE",
    "ALTER TABLE rps_stock_daily ADD COLUMN IF NOT EXISTS is_volume_surge_tukey INTEGER",
    "ALTER TABLE sanxianhong_daily ADD COLUMN IF NOT EXISTS rps5 DOUBLE",
    "ALTER TABLE sanxianhong_daily ADD COLUMN IF NOT EXISTS rps10 DOUBLE",
    "ALTER TABLE sanxianhong_daily ADD COLUMN IF NOT EXISTS rps20 DOUBLE",
    "ALTER TABLE swing_order_sheet_daily ADD COLUMN IF NOT EXISTS strategy VARCHAR DEFAULT ''",
    "ALTER TABLE swing_order_sheet_daily ADD COLUMN IF NOT EXISTS theme_stage_group VARCHAR DEFAULT 'UNMAPPED'",
    "ALTER TABLE swing_order_sheet_daily ADD COLUMN IF NOT EXISTS role_group VARCHAR DEFAULT 'UNMAPPED'",
)


def init_tables(con: duckdb.DuckDBPyConnection) -> None:
    for stmt in _SQL_CREATE.split(";"):
        stmt = stmt.strip()
        if stmt:
            con.execute(stmt)
    for stmt in _MIGRATIONS:
        con.execute(stmt)
    if has_attached_vault(con):
        init_vault_tables(con, catalog="vault")
        migrate_legacy_vault_tables(con)
    else:
        # :memory: 连接未挂载 vault 时，在 main 中初始化沉淀表以保持单测 100% 兼容
        init_vault_tables(con)


def refresh_stock_pool(con: duckdb.DuckDBPyConnection) -> int:
    """Rebuild eligible stock pool from raw_symbol_class (class='stock').

    raw_symbol_name INNER JOIN already excludes 三板/B股/完全退市.
    ST, BSE (8x) stocks are kept so RPS ranks them fairly.
    Sanxianhong applies its own ST/delisted filter at query time.
    Call after raw_symbol_name or raw_symbol_class is updated. Returns pool size.
    """
    with duckdb_transaction(con):
        con.execute("DELETE FROM stock_pool")
        con.execute("""
            INSERT INTO stock_pool (symbol, name)
            SELECT s.symbol, n.name
            FROM raw_symbol_class s
            JOIN raw_symbol_name n ON n.symbol = s.symbol
            WHERE s.class = 'stock'
        """)
    row = con.execute("SELECT COUNT(*) FROM stock_pool").fetchone()
    return row[0] if row else 0
