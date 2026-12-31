"""东财行业分类同步（东方财富 Push2 直连，零 akshare 依赖）。

拉取东财行业板块列表并逐一获取成分股，写入 industry_member 表（symbol → 东财行业名称）。

用法：
    from core.db import get_connection, init_tables
    from core.sw_sync import sync_industry
    con = get_connection("your.duckdb"); init_tables(con)
    sync_industry(con)
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request

import duckdb
import pandas as pd

_EM_CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
_EM_CLIST_UT = "bd1d9ddb04089700cf9c27f6f7426281"
_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}


def _to_prefixed(code: str) -> str:
    """6 位代码 → 交易所前缀格式，与 raw_* 表一致。"""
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
    return "sh" + code


def _fetch_clist(
    fs: str,
    fields: str,
    *,
    page_size: int = 100,
    timeout: float = 15.0,
    max_pages: int = 50,
) -> list[dict]:
    """分页拉取东财 clist/get 列表，避免服务端单页上限（常为 100 条）截断大行业成分股。"""
    results: list[dict] = []
    for pn in range(1, max_pages + 1):
        params = urllib.parse.urlencode({
            "pn": str(pn),
            "pz": str(page_size),
            "po": "1",
            "np": "1",
            "ut": _EM_CLIST_UT,
            "fltt": "2",
            "invt": "2",
            "fid": "f3",
            "fs": fs,
            "fields": fields,
        })
        req = urllib.request.Request(f"{_EM_CLIST_URL}?{params}", headers=_EM_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        data = payload.get("data") if isinstance(payload, dict) else None
        diff = data.get("diff") if isinstance(data, dict) else None
        if not isinstance(diff, list) or not diff:
            break
        results.extend(diff)
        total = data.get("total") if isinstance(data, dict) else None
        if isinstance(total, int) and total > 0:
            if len(results) >= total:
                break
        elif len(diff) < page_size:
            break
    return results


def fetch_industry_boards(timeout: float = 15.0) -> list[tuple[str, str]]:
    """返回 [(board_code, board_name), ...]，如 [('BK0475', '银行'), ...]。"""
    diff = _fetch_clist("m:90+t:2+f:!50", "f12,f14", page_size=100, timeout=timeout)
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in diff:
        code = str(item.get("f12") or "").strip()
        name = str(item.get("f14") or "").strip()
        if code and name and code not in seen:
            seen.add(code)
            out.append((code, name))
    return out


def fetch_board_constituents(board_code: str, timeout: float = 15.0) -> list[str]:
    """返回指定行业板块成分股 6 位代码列表。"""
    diff = _fetch_clist(f"b:{board_code}+f:!50", "f12", page_size=100, timeout=timeout)
    out: list[str] = []
    seen: set[str] = set()
    for item in diff:
        code = str(item.get("f12") or "").strip()
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def sync_industry(
    con: duckdb.DuckDBPyConnection,
    sleep: float = 0.3,
    min_success_ratio: float = 0.8,
) -> int:
    """同步东财行业分类，返回写入个股数。局部接口大面积失败时保留旧数据不清空。"""
    from core.db import duckdb_transaction

    boards = fetch_industry_boards()
    if not boards:
        return 0
    rows: list[dict] = []
    failed = 0
    for board_code, name in boards:
        try:
            codes = fetch_board_constituents(board_code)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[industry] {name}({board_code}) 失败: {exc}")
            time.sleep(sleep)
            continue

        for code in codes:
            rows.append({"symbol": _to_prefixed(code), "industry_name": name})
        time.sleep(sleep)

    success_ratio = (len(boards) - failed) / len(boards)
    if not rows or success_ratio < min_success_ratio:
        print(
            f"[industry] 成功率过低 ({len(boards) - failed}/{len(boards)} = {success_ratio:.1%} < {min_success_ratio:.0%})，"
            "已中止写入以保留现有 industry_member 映射。"
        )
        return 0

    out = pd.DataFrame(rows).drop_duplicates("symbol")
    with duckdb_transaction(con):
        con.execute("DELETE FROM industry_member")
        con.register("_ind_mem", out)
        try:
            con.execute("INSERT INTO industry_member SELECT symbol, industry_name FROM _ind_mem")
        finally:
            con.unregister("_ind_mem")
    return len(out)
