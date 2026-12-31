"""只读 DuckDB SQL 查询工作台后端逻辑（安全校验、表结构速查、防爆内存分页取数）。

所有查询均运行在只读 DuckDB 连接之上，并叠加语法层只读守卫与 fetchmany(max_rows + 1)
流式截断，避免误执行写语句或单条全表查询撑爆内存与浏览器。
"""
from __future__ import annotations

import re
import time
from typing import Any

import duckdb
import pandas as pd

# 允许的只读语句首关键字
_ALLOWED_FIRST_KEYWORDS: frozenset[str] = frozenset({
    "SELECT",
    "WITH",
    "DESCRIBE",
    "DESC",
    "SHOW",
    "SUMMARIZE",
    "EXPLAIN",
    "VALUES",
    "FROM",
    "TABLE",
})

# 禁止出现的写操作 / 文件 IO / 会话变更关键字（按词边界匹配，作为 read_only=True 之上的纵深防御）
# 注：不拦截 REPLACE，避免误杀合法字符串函数 SELECT REPLACE(...)；
#     INSERT OR REPLACE / CREATE OR REPLACE 仍由 INSERT / CREATE 与首关键字白名单拦截。
_FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b("
    r"INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|"
    r"COPY|ATTACH|DETACH|EXPORT|IMPORT|CALL|PRAGMA|SET|RESET|"
    r"LOAD|INSTALL|CHECKPOINT|VACUUM|GRANT|REVOKE"
    r")\b",
    re.IGNORECASE,
)

# 内置高频诊断模板
SQL_PRESETS: tuple[dict[str, str], ...] = (
    {
        "label": "原始日K起止日期与总行数（raw_kline_daily）",
        "sql": (
            "SELECT\n"
            "    MIN(date) AS 最早日期,\n"
            "    MAX(date) AS 最新日期,\n"
            "    COUNT(*) AS 总行数,\n"
            "    COUNT(DISTINCT symbol) AS 标的数\n"
            "FROM raw_kline_daily"
        ),
    },
    {
        "label": "库内所有表与视图清单",
        "sql": (
            "SELECT\n"
            "    table_type AS 类型,\n"
            "    table_name AS 名称\n"
            "FROM information_schema.tables\n"
            "WHERE table_schema = 'main'\n"
            "ORDER BY table_type, table_name"
        ),
    },
    {
        "label": "全市场择时宽度（近30交易日）",
        "sql": (
            "SELECT\n"
            "    trade_date AS 日期,\n"
            "    eligible_total AS 有效样本,\n"
            "    ROUND(pct_above_ma50, 2) AS MA50占比,\n"
            "    ROUND(nh_nl_250_pct, 2) AS NH_NL250占比,\n"
            "    ROUND(strong_250_pct, 2) AS 强势股占比,\n"
            "    ROUND(stage2_pct, 2) AS 二阶段占比,\n"
            "    is_double_break_same AS 同日双破,\n"
            "    is_double_break_3d AS 三日双破\n"
            "FROM market_breadth_daily\n"
            "ORDER BY trade_date DESC\n"
            "LIMIT 30"
        ),
    },
    {
        "label": "最新交易日多策略共振个股（命中 >= 2）",
        "sql": (
            "WITH latest AS (\n"
            "    SELECT MAX(trade_date) AS dt FROM strategy_signals_daily\n"
            ")\n"
            "SELECT\n"
            "    s.symbol AS 代码,\n"
            "    ANY_VALUE(s.name) AS 名称,\n"
            "    COUNT(DISTINCT s.strategy) AS 命中数,\n"
            "    STRING_AGG(DISTINCT s.strategy, ', ') AS 触发策略,\n"
            "    ROUND(ANY_VALUE(s.close_bfq), 2) AS 现价,\n"
            "    ROUND(ANY_VALUE(s.change_pct), 2) AS 涨跌幅,\n"
            "    ROUND(ANY_VALUE(s.rps50), 1) AS RPS50,\n"
            "    ROUND(ANY_VALUE(s.rps120), 1) AS RPS120,\n"
            "    ROUND(ANY_VALUE(s.rps250), 1) AS RPS250\n"
            "FROM strategy_signals_daily s\n"
            "JOIN latest l ON s.trade_date = l.dt\n"
            "GROUP BY s.symbol\n"
            "HAVING COUNT(DISTINCT s.strategy) >= 2\n"
            "ORDER BY 命中数 DESC, RPS120 DESC\n"
            "LIMIT 100"
        ),
    },
    {
        "label": "最新交易日 RPS50 / 120 / 250 均 >= 90 强势股",
        "sql": (
            "WITH latest AS (\n"
            "    SELECT MAX(trade_date) AS dt FROM rps_stock_daily\n"
            ")\n"
            "SELECT\n"
            "    r.symbol AS 代码,\n"
            "    r.name AS 名称,\n"
            "    ROUND(r.rps50, 2) AS RPS50,\n"
            "    ROUND(r.rps120, 2) AS RPS120,\n"
            "    ROUND(r.rps250, 2) AS RPS250,\n"
            "    ROUND(r.close_bfq, 2) AS 现价,\n"
            "    ROUND(r.change_pct, 2) AS 涨跌幅,\n"
            "    ROUND(r.amount / 1e8, 2) AS 成交额亿\n"
            "FROM rps_stock_daily r\n"
            "JOIN latest l ON r.trade_date = l.dt\n"
            "WHERE r.rps50 >= 90 AND r.rps120 >= 90 AND r.rps250 >= 90\n"
            "ORDER BY r.rps120 DESC\n"
            "LIMIT 100"
        ),
    },
    {
        "label": "单只个股近30日行情与RPS（示例 sh600519）",
        "sql": (
            "SELECT\n"
            "    r.trade_date AS 日期,\n"
            "    r.symbol AS 代码,\n"
            "    r.name AS 名称,\n"
            "    ROUND(r.close_bfq, 2) AS 收盘价,\n"
            "    ROUND(r.change_pct, 2) AS 涨跌幅,\n"
            "    ROUND(r.amount / 1e8, 2) AS 成交额亿,\n"
            "    ROUND(r.rps50, 1) AS RPS50,\n"
            "    ROUND(r.rps120, 1) AS RPS120,\n"
            "    ROUND(r.rps250, 1) AS RPS250\n"
            "FROM rps_stock_daily r\n"
            "WHERE r.symbol = 'sh600519'\n"
            "ORDER BY r.trade_date DESC\n"
            "LIMIT 30"
        ),
    },
)


def _strip_sql_comments_and_strings(sql: str) -> str:
    """移除注释与字符串字面量，供只读关键字与多语句检查使用。"""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        # 单行注释 -- ...
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        # 块注释 /* ... */
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        # 单引号字符串 '...'
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                if sql[i] == "'":
                    i += 1
                    break
                i += 1
            out.append(" '' ")
            continue
        # 双引号标识符 "..."
        if ch == '"':
            i += 1
            while i < n:
                if sql[i] == '"' and i + 1 < n and sql[i + 1] == '"':
                    i += 2
                    continue
                if sql[i] == '"':
                    i += 1
                    break
                i += 1
            out.append(" ident ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def validate_readonly_sql(sql: str) -> str:
    """校验 SQL 为单条只读查询，返回去除末尾分号后的可执行文本；违规时抛出 ValueError。"""
    if not sql or not sql.strip():
        raise ValueError("请输入要执行的 SQL 查询语句。")

    sanitized = _strip_sql_comments_and_strings(sql).strip()
    if not sanitized:
        raise ValueError("SQL 中仅包含注释或空白，未检测到可执行语句。")

    # 允许末尾有一个或多个分号，但禁止中间拼接多条语句
    sanitized_no_trail = sanitized.rstrip("; \t\r\n")
    if ";" in sanitized_no_trail:
        raise ValueError("为保证安全，每次仅支持执行单条只读 SQL 语句（请勿用分号拼接多条语句）。")

    first_match = re.match(r"^([A-Za-z_]+)", sanitized_no_trail)
    first_kw = first_match.group(1).upper() if first_match else ""
    if first_kw not in _ALLOWED_FIRST_KEYWORDS:
        raise ValueError(
            f"仅允许执行只读查询（SELECT / WITH / DESCRIBE / SHOW / SUMMARIZE / EXPLAIN），"
            f"不支持以 `{first_kw or '?'}` 开头的语句。"
        )

    bad = _FORBIDDEN_KEYWORDS_RE.search(sanitized_no_trail)
    if bad:
        raise ValueError(f"检测到非只读关键字 `{bad.group(1).upper()}`，已拦截执行。")

    return sql.strip().rstrip(";").strip()


def list_db_objects(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """列出 main schema 下全部表与视图，并区分上游行情对象与本项目派生表。"""
    df = con.execute(
        """
        SELECT
            table_name AS name,
            table_type AS kind
        FROM information_schema.tables
        WHERE table_schema = 'main'
        ORDER BY table_type, table_name
        """
    ).df()
    if df.empty:
        return pd.DataFrame(columns=["name", "kind", "group"])

    from core.vault import VAULT_TABLES

    vault_set = set(VAULT_TABLES)

    def _classify(name: str, kind: str) -> str:
        low = str(name).lower()
        if low in vault_set:
            return "沉淀数据表 (user_vault)"
        if low.startswith("raw_") or low.startswith("v_") or "VIEW" in str(kind).upper():
            return "上游行情表 / 视图"
        return "本项目派生表"

    df["group"] = [_classify(n, k) for n, k in zip(df["name"], df["kind"])]
    return df[["group", "kind", "name"]].sort_values(["group", "name"]).reset_index(drop=True)


def describe_object(
    con: duckdb.DuckDBPyConnection,
    obj_name: str,
) -> tuple[pd.DataFrame, int | None]:
    """返回指定表/视图的字段定义，以及 BASE TABLE 的行数（视图不强制全扫）。"""
    objs = list_db_objects(con)
    matched = objs[objs["name"] == obj_name]
    if matched.empty:
        raise ValueError(f"未找到表或视图：{obj_name}")

    quoted = '"' + obj_name.replace('"', '""') + '"'
    schema_df = con.execute(f"DESCRIBE {quoted}").df()
    row_cnt: int | None = None
    kind = str(matched.iloc[0]["kind"]).upper()
    if "BASE TABLE" in kind:
        try:
            row = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
            row_cnt = int(row[0]) if row else 0
        except Exception:
            row_cnt = None
    return schema_df, row_cnt


def execute_readonly_query(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    *,
    max_rows: int = 500,
) -> dict[str, Any]:
    """执行只读 SQL 并流式截断最多 max_rows 行，返回结果 DataFrame 与耗时元信息。"""
    cleaned = validate_readonly_sql(sql)
    limit = max(1, min(int(max_rows), 20000))

    t0 = time.perf_counter()
    cur = con.execute(cleaned)
    desc = cur.description or []
    col_names = [d[0] for d in desc]
    raw_rows = cur.fetchmany(limit + 1)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    truncated = len(raw_rows) > limit
    if truncated:
        raw_rows = raw_rows[:limit]

    # 处理重复列名，避免 pandas / streamlit 渲染报错
    seen: dict[str, int] = {}
    unique_cols: list[str] = []
    for c in col_names:
        cnt = seen.get(c, 0)
        seen[c] = cnt + 1
        unique_cols.append(c if cnt == 0 else f"{c}_{cnt}")

    df = pd.DataFrame(raw_rows, columns=unique_cols)
    return {
        "df": df,
        "elapsed_ms": elapsed_ms,
        "row_count": len(df),
        "col_count": len(unique_cols),
        "truncated": truncated,
        "max_rows": limit,
        "sql": cleaned,
    }
