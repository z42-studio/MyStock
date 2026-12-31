"""Daily RPS pipeline entry point.

Cache refresh order (run once after each upstream data sync):
    --refresh-blocks   → stock_pool (after symbol/block data sync)
    --refresh-bfq      → block_daily_pct history (after full history backfill)

Normal daily run:
    python -m rps.cli.run_daily --db your.duckdb --date 2026-06-10

Full history init:
    python -m rps.cli.run_daily --db your.duckdb --init-history
"""
from __future__ import annotations

import sys
from pathlib import Path

import click
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from core.db import get_connection, init_tables, refresh_stock_pool
from core.rps_calculator import (
    calc_block_daily_pct,
    calc_block_daily_pct_history,
    calc_stock_rps,
    calc_stock_rps_history,
    calc_block_rps,
    calc_block_rps_history,
    calc_block_breadth,
    calc_block_breadth_history,
    calc_market_trin,
    calc_market_trin_history,
    calc_market_breadth,
    calc_market_breadth_history,
)
from core.sanxianhong import calc_sanxianhong, calc_sanxianhong_history
from core.active_pool import calc_active, calc_active_history
from core.pattern_strategies import calc_pattern_strategies, calc_pattern_strategies_history
from core.dragon_feed import (
    calc_theme_rps,
    calc_theme_rps_history,
    register_dragon_views,
    resolve_feed_dir,
    sync_dragon_feed,
)

_DEFAULT_CFG = Path(__file__).parent.parent / "config" / "thresholds.yaml"


def _load_cfg(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)



@click.command()
@click.option("--db", required=True, help="Path to DuckDB file")
@click.option("--date", "target_date", default=None, help="Target date YYYY-MM-DD (default: latest in DB)")
@click.option("--init-history", is_flag=True, help="Compute full history instead of single date")
@click.option("--start", "start_date", default=None, help="History start date (used with --init-history)")
@click.option("--end", "end_date", default=None, help="History end date (used with --init-history)")
@click.option("--cfg", "cfg_path", default=str(_DEFAULT_CFG), help="Path to thresholds.yaml")
@click.option("--skip-sanxianhong", is_flag=True, help="Skip 三线红 step")
@click.option("--skip-patterns", is_flag=True, help="Skip 形态选股 step")
@click.option("--sync-dragon-feed", "sync_dragon_feed_flag", is_flag=True, help="Sync dragon-engine Parquet feed before computing theme RPS")
@click.option("--gen-order-sheet", "gen_order_sheet_flag", is_flag=True, help="Generate next-day swing_order_sheet_daily on single-date runs")
@click.option("--refresh-blocks", is_flag=True, help="Refresh stock_pool then exit")
@click.option("--drop-tables", is_flag=True, help="Drop computed tables before --init-history (forces clean rebuild)")
@click.option("--only-active", is_flag=True, help="Recompute only active_pool over history, then exit")
@click.option("--only-patterns", is_flag=True, help="Recompute only strategy_signals_daily over history, then exit")
@click.option("--only-breadth", is_flag=True, help="Recompute only market_breadth_daily over history, then exit")
def main(
    db: str,
    target_date: str | None,
    init_history: bool,
    start_date: str | None,
    end_date: str | None,
    cfg_path: str,
    skip_sanxianhong: bool,
    skip_patterns: bool,
    sync_dragon_feed_flag: bool,
    gen_order_sheet_flag: bool,
    refresh_blocks: bool,
    drop_tables: bool,
    only_active: bool,
    only_patterns: bool,
    only_breadth: bool,
) -> None:
    if drop_tables and not init_history:
        raise click.UsageError("--drop-tables requires --init-history")

    cfg = _load_cfg(Path(cfg_path))
    szh_cfg = cfg["sanxianhong"]
    max_member = cfg.get("block_rps", {}).get("max_member_count", 100)
    active_fixed = cfg.get("active_pool", {}).get("fixed_amt_yi", 20.0)
    vol_surge_cfg = cfg.get("volume_surge", {})
    vol_surge_window = int(vol_surge_cfg.get("window", 20))
    vol_surge_k = float(vol_surge_cfg.get("iqr_multiplier", 1.5))
    exclude_bse = bool(cfg.get("rps", {}).get("exclude_bse", True))
    dragon_cfg = cfg.get("dragon_feed", {})
    patterns_cfg = cfg.get("patterns", {})
    radar_cfg = cfg.get("market_radar", {})

    if sync_dragon_feed_flag and dragon_cfg.get("enabled", True):
        sync_res = sync_dragon_feed(
            db,
            repo=dragon_cfg.get("repo"),
            tag=dragon_cfg.get("release_tag"),
        )
        click.echo(f"[dragon_feed] sync={sync_res.get('status')} dir={sync_res.get('feed_dir')}")

    con = get_connection(db)

    if drop_tables:
        for tbl in (
            "block_daily_pct",
            "rps_stock_daily",
            "rps_block_daily",
            "rps_theme_daily",
            "block_breadth_daily",
            "market_trin_daily",
            "market_breadth_daily",
            "sanxianhong_daily",
            "active_threshold_daily",
            "active_pool_daily",
            "strategy_signals_daily",
        ):
            con.execute(f"DROP TABLE IF EXISTS {tbl}")
            click.echo(f"[drop] {tbl}")

    init_tables(con)
    feed_dir = resolve_feed_dir(db)
    register_dragon_views(con, feed_dir)

    if refresh_blocks:
        click.echo(f"[stock_pool] {refresh_stock_pool(con)} symbols")
        con.close()
        return

    if only_active:
        if not end_date:
            row = con.execute("SELECT MAX(date) FROM raw_kline_daily").fetchone()
            end_date = str(row[0]) if row and row[0] else target_date
        if not start_date:
            start_date = con.execute(
                "SELECT (CAST($1 AS DATE) - INTERVAL '2 years')::VARCHAR", [end_date]
            ).fetchone()[0]
        click.echo(f"[活跃度门槛/在榜] recompute {start_date} → {end_date} (fixed={active_fixed}亿)")
        n = calc_active_history(con, start_date, end_date, fixed_amt_yi=active_fixed)
        click.echo(f"  {n} rows into active_pool_daily")
        con.close()
        return

    if only_patterns:
        if not end_date:
            row = con.execute("SELECT MAX(date) FROM raw_kline_daily").fetchone()
            end_date = str(row[0]) if row and row[0] else target_date
        if not end_date:
            click.echo("No data in raw_kline_daily", err=True)
            con.close()
            raise SystemExit(1)
        if con.execute("SELECT COUNT(*) FROM stock_pool").fetchone()[0] == 0:
            click.echo(f"[stock_pool] {refresh_stock_pool(con)} symbols")
        if not start_date:
            start_date = con.execute(
                "SELECT (CAST($1 AS DATE) - INTERVAL '2 years')::VARCHAR", [end_date]
            ).fetchone()[0]
        click.echo(f"[形态选股] recompute {start_date} → {end_date}")
        n = calc_pattern_strategies_history(con, start_date, end_date, cfg=patterns_cfg)
        click.echo(f"  {n} rows into strategy_signals_daily")
        con.close()
        return

    breadth_default_start = str(radar_cfg.get("history_start_date") or "2005-01-01")[:10]

    def _resolve_breadth_start(db_min: str | None, end_d: str) -> str:
        end_s = str(end_d)[:10]
        if not db_min:
            return end_s
        min_s = str(db_min)[:10]
        cand = max(min_s, breadth_default_start)
        return cand if cand <= end_s else min_s

    if only_breadth:
        if not end_date:
            row = con.execute("SELECT MAX(date) FROM raw_kline_daily").fetchone()
            end_date = str(row[0]) if row and row[0] else target_date
        if not end_date:
            click.echo("No data in raw_kline_daily", err=True)
            con.close()
            raise SystemExit(1)
        if con.execute("SELECT COUNT(*) FROM stock_pool").fetchone()[0] == 0:
            click.echo(f"[stock_pool] {refresh_stock_pool(con)} symbols")
        if not start_date:
            row = con.execute("SELECT MIN(date) FROM raw_kline_daily").fetchone()
            db_min = str(row[0]) if row and row[0] else None
            start_date = _resolve_breadth_start(db_min, end_date)
            # 清理早于默认起始日（如 1990~2004）的历史残留行
            con.execute("DELETE FROM market_breadth_daily WHERE trade_date < $1", [start_date])
        click.echo(f"[全市场择时宽度] recompute {start_date} → {end_date}")
        n = calc_market_breadth_history(
            con, start_date, end_date, radar_cfg=radar_cfg, pattern_cfg=patterns_cfg
        )
        click.echo(f"  {n} rows into market_breadth_daily")
        con.close()
        return

    if init_history:
        explicit_start = start_date is not None
        if not end_date:
            row = con.execute("SELECT MAX(date) FROM raw_kline_daily").fetchone()
            end_date = str(row[0]) if row and row[0] else target_date
        if not end_date:
            click.echo("No data in raw_kline_daily", err=True)
            con.close()
            raise SystemExit(1)
        if not start_date:
            # Default: 2 years back from end_date; override with --start if needed
            start_date = con.execute(
                "SELECT (CAST($1 AS DATE) - INTERVAL '2 years')::VARCHAR", [end_date]
            ).fetchone()[0]

        click.echo(f"[stock_pool] refreshing...")
        click.echo(f"  {refresh_stock_pool(con)} symbols")

        click.echo(f"[block_daily_pct] history {start_date} → {end_date}")
        n = calc_block_daily_pct_history(con, start_date, end_date)
        click.echo(f"  {n} rows")

        click.echo(f"[stock RPS] history {start_date} → {end_date} (exclude_bse={exclude_bse})")
        n = calc_stock_rps_history(
            con, start_date, end_date,
            vol_surge_window=vol_surge_window, vol_surge_k=vol_surge_k,
            exclude_bse=exclude_bse,
        )
        click.echo(f"  {n} rows into rps_stock_daily")

        click.echo(f"[block RPS] history {start_date} → {end_date} (max_member={max_member})")
        n = calc_block_rps_history(con, start_date, end_date, max_member_count=max_member)
        click.echo(f"  {n} rows into rps_block_daily")

        try:
            n_th = calc_theme_rps_history(con, start_date, end_date, feed_dir=feed_dir)
            if n_th > 0:
                click.echo(f"[theme RPS] {n_th} rows into rps_theme_daily")
        except Exception as e:
            click.echo(f"  [theme RPS] 跳过（失败）：{e}", err=True)

        click.echo(f"[block breadth] history {start_date} → {end_date}")
        n = calc_block_breadth_history(con, start_date, end_date)
        click.echo(f"  {n} rows into block_breadth_daily")

        click.echo(f"[market TRIN] history {start_date} → {end_date}")
        n = calc_market_trin_history(con, start_date, end_date)
        click.echo(f"  {n} rows into market_trin_daily")

        # market_breadth_daily 每年仅 ~240 行；未显式指定 --start 时自 history_start_date（默认 2005-01-01）起落库
        if explicit_start:
            breadth_start = start_date
        else:
            min_row = con.execute("SELECT MIN(date) FROM raw_kline_daily").fetchone()
            db_min = str(min_row[0]) if min_row and min_row[0] else None
            breadth_start = _resolve_breadth_start(db_min, end_date)
            con.execute("DELETE FROM market_breadth_daily WHERE trade_date < $1", [breadth_start])
        click.echo(f"[全市场择时宽度] history {breadth_start} → {end_date}")
        n = calc_market_breadth_history(
            con, breadth_start, end_date, radar_cfg=radar_cfg, pattern_cfg=patterns_cfg
        )
        click.echo(f"  {n} rows into market_breadth_daily")

        if not skip_sanxianhong:
            versions = list(szh_cfg.keys())
            click.echo(f"[三线红] history {start_date} → {end_date} versions={versions}")
            n = calc_sanxianhong_history(con, start_date, end_date, szh_cfg, versions=versions)
            click.echo(f"  {n} rows")

        if not skip_patterns:
            click.echo(f"[形态选股] history {start_date} → {end_date}")
            n = calc_pattern_strategies_history(con, start_date, end_date, cfg=patterns_cfg)
            click.echo(f"  {n} rows into strategy_signals_daily")

        try:
            click.echo(f"[活跃度门槛/在榜] history {start_date} → {end_date}")
            n = calc_active_history(con, start_date, end_date, fixed_amt_yi=active_fixed)
            click.echo(f"  {n} rows into active_pool_daily")
        except Exception as e:
            import traceback
            click.echo(f"  [活跃度] 跳过（失败）：{e}", err=True)
            traceback.print_exc()
    else:
        if not target_date:
            row = con.execute("SELECT MAX(date) FROM raw_kline_daily").fetchone()
            target_date = str(row[0]) if row and row[0] else None
        if not target_date:
            click.echo("No target date and no data in DB", err=True)
            raise SystemExit(1)

        click.echo(f"[stock_pool] refreshing...")
        click.echo(f"  {refresh_stock_pool(con)} symbols")

        click.echo(f"[block_daily_pct] {target_date}")
        n = calc_block_daily_pct(con, target_date)
        click.echo(f"  {n} blocks")

        click.echo(f"[stock RPS] {target_date} (exclude_bse={exclude_bse})")
        n = calc_stock_rps(
            con, target_date,
            vol_surge_window=vol_surge_window, vol_surge_k=vol_surge_k,
            exclude_bse=exclude_bse,
        )
        click.echo(f"  {n} rows")

        click.echo(f"[block RPS] {target_date} (max_member={max_member})")
        n = calc_block_rps(con, target_date, max_member_count=max_member)
        click.echo(f"  {n} rows")

        try:
            n_th = calc_theme_rps(con, target_date, feed_dir=feed_dir)
            if n_th > 0:
                click.echo(f"[theme RPS] {n_th} rows into rps_theme_daily")
        except Exception as e:
            click.echo(f"  [theme RPS] 跳过（失败）：{e}", err=True)

        click.echo(f"[block breadth] {target_date}")
        n = calc_block_breadth(con, target_date)
        click.echo(f"  {n} rows")

        click.echo(f"[market TRIN] {target_date}")
        n = calc_market_trin(con, target_date)
        click.echo(f"  {n} rows")

        click.echo(f"[全市场择时宽度] {target_date}")
        n = calc_market_breadth(
            con, target_date, radar_cfg=radar_cfg, pattern_cfg=patterns_cfg
        )
        click.echo(f"  {n} rows into market_breadth_daily")

        if not skip_sanxianhong:
            versions = list(szh_cfg.keys())
            click.echo(f"[三线红] {target_date} versions={versions}")
            n = calc_sanxianhong(con, target_date, szh_cfg, versions=versions)
            click.echo(f"  {n} rows")

        if not skip_patterns:
            click.echo(f"[形态选股] {target_date}")
            n = calc_pattern_strategies(con, target_date, cfg=patterns_cfg)
            click.echo(f"  {n} rows into strategy_signals_daily")

        try:
            click.echo(f"[活跃度门槛/在榜] {target_date}")
            n = calc_active(con, target_date, fixed_amt_yi=active_fixed)
            click.echo(f"  {n} rows into active_pool_daily")
        except Exception as e:
            import traceback
            click.echo(f"  [活跃度] 跳过（失败）：{e}", err=True)
            traceback.print_exc()

        if gen_order_sheet_flag:
            try:
                from core.swing_portfolio import generate_daily_order_sheet
                orders_df, reg = generate_daily_order_sheet(
                    con,
                    target_date,
                    live_cfg=cfg.get("swing_live"),
                    bt_cfg=cfg.get("swing_backtest"),
                    radar_cfg=radar_cfg,
                    db_path=db,
                    feed_dir=feed_dir,
                    persist=True,
                )
                click.echo(
                    f"[明日作战单] {target_date} -> {len(orders_df)} orders "
                    f"(max_exp={reg['max_total_exposure']:.0%}, 1R={reg['unit_risk_pct']:.2%})"
                )
            except Exception as e:
                click.echo(f"  [明日作战单] 跳过（失败）：{e}", err=True)

    con.close()
    click.echo("done.")


if __name__ == "__main__":
    main()
