"""Unit tests for core/sql_console.py (read-only guard, schema browser, row cap)."""
from __future__ import annotations

import duckdb
import pytest

from core.sql_console import (
    describe_object,
    execute_readonly_query,
    list_db_objects,
    validate_readonly_sql,
)


def _sample_con() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE raw_kline_daily (symbol VARCHAR, close DOUBLE, date DATE)")
    con.execute("CREATE TABLE rps_stock_daily (symbol VARCHAR, name VARCHAR, rps120 DOUBLE)")
    con.execute("CREATE VIEW v_stock_qfq AS SELECT * FROM raw_kline_daily")
    con.executemany(
        "INSERT INTO raw_kline_daily VALUES (?, ?, ?)",
        [(f"sh600{i:03d}", 10.0 + i, "2026-01-28") for i in range(15)],
    )
    con.execute("INSERT INTO rps_stock_daily VALUES ('sh600001', '测试股', 95.5)")
    return con


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "  -- leading comment\nSELECT * FROM raw_kline_daily LIMIT 5;",
        "/* block comment */ WITH t AS (SELECT 1 AS a) SELECT * FROM t;",
        "DESCRIBE raw_kline_daily",
        "SHOW TABLES",
        "SUMMARIZE rps_stock_daily",
        "SELECT REPLACE(name, '测', '新') FROM rps_stock_daily",
        "SELECT 'DELETE FROM x' AS note, \"DROP\" FROM (SELECT 1 AS \"DROP\")",
    ],
)
def test_validate_readonly_sql_allows_valid_queries(sql: str):
    cleaned = validate_readonly_sql(sql)
    assert cleaned and not cleaned.endswith(";")


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "   -- comment only",
        "DELETE FROM raw_kline_daily",
        "DROP TABLE raw_kline_daily",
        "UPDATE rps_stock_daily SET rps120 = 0",
        "INSERT INTO rps_stock_daily VALUES ('a', 'b', 1)",
        "REPLACE INTO rps_stock_daily VALUES ('a', 'b', 1)",
        "CREATE TABLE evil (x INT)",
        "COPY raw_kline_daily TO '/tmp/out.csv'",
        "ATTACH '/tmp/other.db' AS other",
        "PRAGMA version",
        "SELECT 1; DROP TABLE raw_kline_daily",
        "WITH x AS (SELECT 1) DELETE FROM raw_kline_daily",
    ],
)
def test_validate_readonly_sql_blocks_writes_and_multi_statements(bad_sql: str):
    with pytest.raises(ValueError):
        validate_readonly_sql(bad_sql)


def test_list_and_describe_objects():
    con = _sample_con()
    objs = list_db_objects(con)
    assert set(objs["name"]) == {"raw_kline_daily", "rps_stock_daily", "v_stock_qfq"}
    raw_grp = objs.loc[objs["name"] == "raw_kline_daily", "group"].iloc[0]
    rps_grp = objs.loc[objs["name"] == "rps_stock_daily", "group"].iloc[0]
    view_grp = objs.loc[objs["name"] == "v_stock_qfq", "group"].iloc[0]
    assert "上游" in raw_grp
    assert "派生" in rps_grp
    assert "上游" in view_grp

    schema_df, cnt = describe_object(con, "raw_kline_daily")
    assert cnt == 15
    assert "symbol" in set(schema_df["column_name"])

    view_schema, view_cnt = describe_object(con, "v_stock_qfq")
    assert view_cnt is None
    assert "close" in set(view_schema["column_name"])

    with pytest.raises(ValueError):
        describe_object(con, "raw_kline_daily; DROP TABLE raw_kline_daily")


def test_execute_readonly_query_truncation_and_duplicate_cols():
    con = _sample_con()
    res = execute_readonly_query(con, "SELECT symbol, close FROM raw_kline_daily ORDER BY symbol", max_rows=5)
    assert res["row_count"] == 5
    assert res["col_count"] == 2
    assert res["truncated"] is True
    assert list(res["df"].columns) == ["symbol", "close"]

    res_full = execute_readonly_query(con, "SELECT 1 AS x, 2 AS x", max_rows=10)
    assert res_full["truncated"] is False
    assert res_full["row_count"] == 1
    assert list(res_full["df"].columns) == ["x", "x_1"]
