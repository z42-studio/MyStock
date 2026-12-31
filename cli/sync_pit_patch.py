"""低频离线 PIT 历史补丁包同步脚本（历史 ST/*ST 区间 + 可选退市股日线）。

用法：
  # 方式 1（推荐，零限流）：导入本地 CSV/Parquet 历史 ST 区间表（列：code6/symbol, st_start, st_end）
  python -m cli.sync_pit_patch --db your.duckdb --import-st-csv /path/to/st_intervals.csv

  # 方式 2（可选联网，支持断点续传与限速）：通过 akshare 拉取曾用名历史还原 ST 区间
  python -m cli.sync_pit_patch --db your.duckdb --sync-akshare --sleep 0.25
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import click
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.db import get_connection
from core.pit_patch import (
    PIT_ST_FILE,
    import_st_intervals_from_csv,
    normalize_code6,
    parse_used_names_to_st_intervals,
    resolve_pit_dir,
    write_pit_st_parquet,
)


def _fetch_name_changes_akshare(code6: str) -> list[tuple[str, str]]:
    """通过 akshare 获取单只股票历史曾用名变更列表 [(date, name), ...]。"""
    import akshare as ak

    fn = getattr(ak, "stock_info_change_name", None)
    if fn is None:
        raise RuntimeError("当前 akshare 版本缺少 stock_info_change_name 接口")
    df = fn(symbol=code6)
    if df is None or df.empty:
        return []
    date_col = next((c for c in df.columns if "日期" in str(c) or "date" in str(c).lower()), None)
    name_col = next((c for c in df.columns if "简称" in str(c) or "名称" in str(c) or "name" in str(c).lower()), None)
    if date_col is None or name_col is None:
        return []
    out: list[tuple[str, str]] = []
    for _, r in df.iterrows():
        d = str(r[date_col] or "").strip()
        n = str(r[name_col] or "").strip()
        if d and n:
            out.append((d, n))
    return out


@click.command()
@click.option("--db", required=True, help="Path to DuckDB file")
@click.option("--out-dir", default=None, help="Output pit_patch directory (default: <db_dir>/pit_patch)")
@click.option("--import-st-csv", default=None, help="Import ST intervals directly from local CSV/Parquet")
@click.option("--sync-akshare", is_flag=True, help="Fetch historical name changes via akshare with checkpoint resume")
@click.option("--sleep", "sleep_sec", default=0.25, type=float, help="Rate-limit delay between akshare requests (seconds)")
@click.option("--limit", default=0, type=int, help="Optional cap on symbols to fetch (0 = all)")
def main(
    db: str,
    out_dir: str | None,
    import_st_csv: str | None,
    sync_akshare: bool,
    sleep_sec: float,
    limit: int,
) -> None:
    pit_dir = resolve_pit_dir(db_path=db, pit_dir=out_dir)
    if pit_dir is None:
        raise click.UsageError("Cannot resolve pit_patch output directory; pass --out-dir")
    pit_dir.mkdir(parents=True, exist_ok=True)

    if import_st_csv:
        target = import_st_intervals_from_csv(import_st_csv, pit_dir)
        cnt = len(pd.read_parquet(target))
        click.echo(f"[pit_patch] imported {cnt} ST intervals -> {target}")
        return

    if not sync_akshare:
        click.echo("请指定 --import-st-csv <path> 或 --sync-akshare（每季度运行一次即可）。")
        return

    con = get_connection(db)
    try:
        rows = con.execute(
            """
            SELECT DISTINCT RIGHT(symbol, 6) AS code6
            FROM raw_symbol_name
            WHERE RIGHT(symbol, 6) LIKE '6%' OR RIGHT(symbol, 6) LIKE '0%' OR RIGHT(symbol, 6) LIKE '3%'
            ORDER BY code6
            """
        ).fetchall()
    finally:
        con.close()

    codes = [normalize_code6(r[0]) for r in rows if normalize_code6(r[0])]
    if limit > 0:
        codes = codes[:limit]

    ckpt_path = pit_dir / "_st_sync_checkpoint.json"
    done_map: dict[str, list[dict]] = {}
    if ckpt_path.is_file():
        try:
            done_map = json.loads(ckpt_path.read_text(encoding="utf-8"))
        except Exception:
            done_map = {}

    todo = [c for c in codes if c not in done_map]
    click.echo(f"[pit_patch] total={len(codes)}, resumed={len(done_map)}, remaining={len(todo)}")

    for idx, c6 in enumerate(todo, 1):
        try:
            changes = _fetch_name_changes_akshare(c6)
            ivs = parse_used_names_to_st_intervals(c6, changes)
            done_map[c6] = [
                {
                    "code6": iv["code6"],
                    "st_start": iv["st_start"].isoformat(),
                    "st_end": iv["st_end"].isoformat() if iv["st_end"] else None,
                }
                for iv in ivs
            ]
        except Exception as exc:
            click.echo(f"  [warn] {c6} failed: {exc}", err=True)
            continue

        if idx % 25 == 0 or idx == len(todo):
            ckpt_path.write_text(json.dumps(done_map, ensure_ascii=False), encoding="utf-8")
            click.echo(f"  progress {idx}/{len(todo)} (saved checkpoint)")
        if sleep_sec > 0:
            time.sleep(sleep_sec)

    all_rows = [iv for ivs in done_map.values() for iv in ivs]
    target = write_pit_st_parquet(pd.DataFrame(all_rows), pit_dir)
    click.echo(f"[pit_patch] wrote {len(all_rows)} ST intervals -> {target} ({PIT_ST_FILE})")


if __name__ == "__main__":
    main()
