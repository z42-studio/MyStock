"""A 股 T+1 真实摩擦样本外（Walk-Forward）回测 CLI 入口。

用法：
  # 长周期纯量价模式（IS < 2026-01-01 / OOS >= 2026-01-01）并落库 strategy_eval_summary
  python -m cli.run_backtest --db your.duckdb --split-date 2026-01-01 --save-summary

  # 叙事周期增量 A/B 模式（严格限定在 dragon-engine Feed 覆盖区间）
  python -m cli.run_backtest --db your.duckdb --mode dragon_ab --split-date 2026-12-01 --save-summary
"""

from __future__ import annotations

import sys
from pathlib import Path

import click
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.db import get_connection, init_tables
from core.swing_backtest import run_walk_forward_backtest, select_whitelist_strategies

_DEFAULT_CFG = Path(__file__).parent.parent / "config" / "thresholds.yaml"


@click.command()
@click.option("--db", required=True, help="Path to DuckDB file")
@click.option("--split-date", default="2026-01-01", help="IS / OOS split date YYYY-MM-DD")
@click.option("--start", "start_date", default=None, help="Optional start date YYYY-MM-DD")
@click.option("--end", "end_date", default=None, help="Optional end date YYYY-MM-DD")
@click.option("--mode", type=click.Choice(["price_only", "dragon_ab"]), default="price_only")
@click.option("--cfg", "cfg_path", default=str(_DEFAULT_CFG), help="Path to thresholds.yaml")
@click.option("--save-summary", is_flag=True, help="Persist summary rows to strategy_eval_summary")
def main(
    db: str,
    split_date: str,
    start_date: str | None,
    end_date: str | None,
    mode: str,
    cfg_path: str,
    save_summary: bool,
) -> None:
    with open(cfg_path, encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f) or {}
    bt_cfg = full_cfg.get("swing_backtest") or {}

    con = get_connection(db)
    try:
        init_tables(con)
        summary_df, trades = run_walk_forward_backtest(
            con,
            split_date=split_date,
            start_date=start_date,
            end_date=end_date,
            mode=mode,
            cfg=bt_cfg,
            db_path=db,
            save_summary=save_summary,
        )
    finally:
        con.close()

    if summary_df.empty:
        click.echo("无满足条件的信号或行情数据可供回测。")
        return

    click.echo(f"\n=== EOD Swing Walk-Forward Summary (mode={mode}, split={split_date}, total_signals={len(trades)}) ===")
    cols = [
        "split_tag", "pattern_family", "strategy", "bucket_filter",
        "signals_cnt", "filled_trades", "unfillable_rate_pct",
        "win_rate_pct", "payoff_ratio", "expectancy_r", "max_consec_losses",
    ]
    click.echo(summary_df[cols].to_string(index=False))

    wl = select_whitelist_strategies(summary_df, min_oos_r=0.20, min_trades=10, max_per_family=2)
    click.echo(f"\n[Whitelist (OOS Expectancy R >= +0.20R, Top 2/family)]: {wl}")


if __name__ == "__main__":
    main()
