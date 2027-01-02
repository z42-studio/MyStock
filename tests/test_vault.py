"""独立沉淀库（user_vault.db）物理隔离、无损迁移、重建保护、备份与导出测试。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import duckdb
import pandas as pd

from core.db import get_connection, init_tables, open_cursor, open_readonly_connection
from core.swing_ledger import record_buy_fill, record_sell_fill, snapshot_daily_nav
from core.vault import (
    VAULT_TABLES,
    backup_vault,
    export_vault_archive,
    get_vault_stats,
    has_attached_vault,
    resolve_vault_path,
)


def _table_names_in_file(db_file: Path) -> set[str]:
    con = duckdb.connect(str(db_file), read_only=True)
    try:
        rows = con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE'"
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        con.close()


def test_physical_isolation_and_rebuild_survival(tmp_path: Path) -> None:
    """沉淀表必须物理落盘到 user_vault.db；删除并重建 tdx.db 后实盘与情绪数据 100% 留存。"""
    tdx_db = tmp_path / "tdx.db"
    vault_db = resolve_vault_path(tdx_db)

    con = get_connection(tdx_db)
    assert has_attached_vault(con)
    init_tables(con)

    # 写入实盘买入、卖出、净值快照、涨停池
    record_buy_fill(
        con,
        trade_date="2026-06-01",
        symbol="sh600001",
        name="测试龙头",
        shares=2000,
        actual_fill_price=10.0,
        init_stop_bfq=9.2,
        primary_theme="AI算力",
    )
    record_sell_fill(
        con,
        trade_date="2026-06-05",
        symbol="sh600001",
        shares=1000,
        actual_fill_price=11.5,
        exit_reason="TRAILING_MA10",
    )
    snapshot_daily_nav(con, "2026-06-05", cash_yuan=488500.0)
    con.execute(
        """
        INSERT INTO zt_pool_daily (trade_date, symbol, name, close, pct_change, consecutive)
        VALUES ('2026-06-05', 'sh600001', '测试龙头', 11.5, 10.0, 2)
        """
    )
    con.execute(
        """
        INSERT INTO swing_order_sheet_daily (
            plan_for_date, as_of_date, order_side, priority_rank, symbol, name,
            primary_theme, action_reason, shares, ref_close_bfq
        )
        VALUES ('2026-06-08', '2026-06-05', 'BUY', 1, 'sh600001', '测试龙头', 'AI算力', 'RPS突破', 1000, 11.5)
        """
    )
    con.close()

    # 校验物理隔离：tdx.db 中不包含任何 8 张沉淀表，user_vault.db 中包含全部 8 张
    assert vault_db.exists()
    main_tables = _table_names_in_file(tdx_db)
    vault_tables = _table_names_in_file(vault_db)
    assert main_tables.isdisjoint(set(VAULT_TABLES))
    assert set(VAULT_TABLES).issubset(vault_tables)

    # 模拟行情库彻底删除重建（如 tdx2db init）
    os.remove(tdx_db)
    assert not tdx_db.exists()
    assert vault_db.exists()

    con2 = get_connection(tdx_db)
    init_tables(con2)
    con2.close()

    # 通过只读连接 + open_cursor 校验全部沉淀数据无损可读
    ro = open_readonly_connection(tdx_db)
    try:
        cur = open_cursor(ro)
        try:
            pos = cur.execute("SELECT symbol, shares, extra_json FROM portfolio_positions").fetchall()
            assert pos == [("sh600001", 1000, "{}")]

            ledger_cnt = cur.execute("SELECT COUNT(*) FROM trades_ledger").fetchone()[0]
            assert ledger_cnt == 2

            nav_cnt = cur.execute("SELECT COUNT(*) FROM account_nav_daily").fetchone()[0]
            assert nav_cnt == 1

            zt_cnt = cur.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0]
            assert zt_cnt == 1

            ord_rows = cur.execute(
                "SELECT symbol, order_side, extra_json FROM swing_order_sheet_daily WHERE as_of_date = DATE '2026-06-05'"
            ).fetchall()
            assert ord_rows == [("sh600001", "BUY", "{}")]
            ord_cols = {
                str(r[0])
                for r in cur.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'swing_order_sheet_daily'"
                ).fetchall()
            }
            assert {"strategy", "theme_stage_group", "role_group", "extra_json"}.issubset(ord_cols)
        finally:
            cur.close()

        # 校验只读连接打开期间，get_vault_stats 与 export_vault_archive 不触发 DuckDB 配置冲突
        stats = get_vault_stats(tdx_db)
        assert stats["exists"] is True
        assert stats["tables"]["portfolio_positions"] == 1
        assert stats["tables"]["trades_ledger"] == 2
        assert stats["tables"]["zt_pool_daily"] == 1
        assert stats["tables"]["swing_order_sheet_daily"] == 1

        csv_res = export_vault_archive(tdx_db, fmt="csv")
        csv_dir = Path(csv_res["out_dir"])
        assert (csv_dir / "manifest.json").exists()
        assert (csv_dir / "trades_ledger.csv").exists()
        assert (csv_dir / "swing_order_sheet_daily.csv").exists()
        manifest = json.loads((csv_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["format"] == "csv"
        assert manifest["tables"]["trades_ledger"] == 2
        exported_df = pd.read_csv(csv_dir / "trades_ledger.csv")
        assert len(exported_df) == 2

        pq_res = export_vault_archive(tdx_db, fmt="parquet")
        pq_dir = Path(pq_res["out_dir"])
        assert (pq_dir / "manifest.json").exists()
        assert (pq_dir / "portfolio_positions.parquet").exists()
    finally:
        ro.close()


def test_legacy_single_file_auto_migration(tmp_path: Path) -> None:
    """旧版单库 tdx.db 中已有的沉淀表（甚至缺少新增 extra_json 列）在首次打开时应自动无损迁移并清理旧表。"""
    tdx_db = tmp_path / "tdx.db"

    # 构造旧版单库：portfolio_positions 没有 extra_json 列，zt_pool_daily 已有历史数据
    old_con = duckdb.connect(str(tdx_db))
    old_con.execute(
        """
        CREATE TABLE portfolio_positions (
            symbol VARCHAR PRIMARY KEY,
            name VARCHAR,
            primary_theme VARCHAR,
            industry_name VARCHAR,
            entry_date DATE NOT NULL,
            entry_price_bfq DOUBLE NOT NULL,
            shares BIGINT NOT NULL,
            init_stop_bfq DOUBLE NOT NULL,
            current_stop_bfq DOUBLE NOT NULL,
            risk_1r_yuan DOUBLE NOT NULL,
            highest_close_since_entry DOUBLE,
            is_leader_mode BOOLEAN DEFAULT FALSE,
            entry_strategy VARCHAR,
            updated_at DATE
        )
        """
    )
    old_con.execute(
        """
        INSERT INTO portfolio_positions VALUES (
            'sz000001', '平安银行', '大金融', '银行',
            '2026-05-10', 12.0, 500, 11.2, 11.5, 400.0, 12.8, FALSE, 'PULLBACK_BUY', '2026-05-15'
        )
        """
    )
    old_con.execute(
        """
        CREATE TABLE zt_pool_daily (
            trade_date DATE NOT NULL,
            symbol VARCHAR NOT NULL,
            name VARCHAR,
            close DOUBLE,
            pct_change DOUBLE,
            PRIMARY KEY (trade_date, symbol)
        )
        """
    )
    old_con.execute(
        "INSERT INTO zt_pool_daily VALUES ('2026-05-15', 'sz000001', '平安银行', 12.8, 10.0)"
    )
    old_con.close()

    # 首次通过新版 get_connection + init_tables 打开，触发自动迁移
    con = get_connection(tdx_db)
    init_tables(con)

    row = con.execute(
        "SELECT symbol, shares, extra_json FROM portfolio_positions WHERE symbol = 'sz000001'"
    ).fetchone()
    assert row == ("sz000001", 500, "{}")

    zt_row = con.execute(
        "SELECT symbol, close FROM zt_pool_daily WHERE trade_date = '2026-05-15'"
    ).fetchone()
    assert zt_row == ("sz000001", 12.8)
    con.close()

    # 校验旧表已从 tdx.db 中移除，彻底消除遮蔽
    main_tables = _table_names_in_file(tdx_db)
    assert "portfolio_positions" not in main_tables
    assert "zt_pool_daily" not in main_tables

    # 校验 user_vault.db 中数据完整
    vault_db = resolve_vault_path(tdx_db)
    vcon = duckdb.connect(str(vault_db), read_only=True)
    try:
        assert vcon.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 1
        assert vcon.execute("SELECT COUNT(*) FROM zt_pool_daily").fetchone()[0] == 1
    finally:
        vcon.close()


def test_rolling_backup_prunes_old_copies(tmp_path: Path) -> None:
    """backup_vault 应按时间保留最新 keep 份备份并自动清理更早的副本。"""
    tdx_db = tmp_path / "tdx.db"
    con = get_connection(tdx_db)
    init_tables(con)
    con.close()

    created: list[Path] = []
    for i in range(5):
        bp = backup_vault(tdx_db, keep=3)
        assert bp is not None and bp.exists()
        # 调整 mtime 确保排序确定（避免同秒内文件时间戳重叠）
        t = time.time() - (10 - i)
        os.utime(bp, (t, t))
        created.append(bp)
        # 避免同秒同名覆盖：如若同秒生成同名文件，改名为带序号的模拟旧备份
        if i < 4:
            renamed = bp.parent / f"user_vault_20260101_00000{i}.db"
            bp.rename(renamed)
            os.utime(renamed, (t, t))

    backups = list((tmp_path / "backups").glob("user_vault_*.db"))
    assert len(backups) <= 3


def test_in_memory_db_backward_compatible() -> None:
    """:memory: 连接不挂载外部文件，且所有表（含沉淀表）均在 main 下可用。"""
    con = get_connection(":memory:")
    assert not has_attached_vault(con)
    init_tables(con)
    record_buy_fill(
        con,
        trade_date="2026-06-01",
        symbol="sh600001",
        name="内存测试",
        shares=100,
        actual_fill_price=10.0,
        init_stop_bfq=9.5,
    )
    assert con.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 1
    con.close()
