"""可选 Windows 本地 miniQMT (xtquant) 自动执行桥接脚本（与核心库完全解耦，默认 --dry-run 安全演练）。

用法：
  # 09:25:05 集合竞价校验限价带并演练/报单（不加 --live 绝不发真实委托）
  python -m cli.run_qmt_bridge --db your.duckdb --mode open-orders [--live --qmt-path "D:\\QMT\\userdata_mini" --account "12345678"]

  # 15:05 拉取当日真实成交回报自动回写 trades_ledger 与 portfolio_positions
  python -m cli.run_qmt_bridge --db your.duckdb --mode sync-fills --live --qmt-path "D:\\QMT\\userdata_mini" --account "12345678"
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.db import get_connection, init_tables
from core.pit_patch import normalize_code6
from core.swing_ledger import record_buy_fill, record_sell_fill


def to_xt_code(symbol: str) -> str:
    """将 sh603169 / 603169 转换为 xtquant 标准后缀格式 603169.SH / 000001.SZ。"""
    c6 = normalize_code6(symbol)
    if not c6:
        return ""
    if c6.startswith("6"):
        return f"{c6}.SH"
    if c6.startswith(("4", "8", "9")):
        return f"{c6}.BJ"
    return f"{c6}.SZ"


def evaluate_auction_orders(
    orders_df: pd.DataFrame,
    auction_prices: dict[str, float],
) -> list[dict[str, Any]]:
    """纯函数：根据 09:25 实时集合竞价开盘价过滤并生成待报委托决策清单。

    - SELL 单：按跌停保护限价直接放行（limit_low_bfq 或开盘价 * 0.90）；
    - BUY 单：严格校验开盘价落在 [limit_low_bfq, limit_high_bfq] 内，跳空超界自动弃单（SKIP_OUT_OF_BAND）；
    - UPDATE_STOP 单：仅记录移损提醒，不报实盘委托。
    """
    decisions: list[dict[str, Any]] = []
    if orders_df.empty:
        return decisions

    for _, row in orders_df.iterrows():
        side = str(row["order_side"]).upper()
        sym = str(row["symbol"])
        xt_sym = to_xt_code(sym)
        shares = int(row["shares"] or 0)
        if side == "UPDATE_STOP" or shares <= 0:
            decisions.append({
                "symbol": sym, "xt_code": xt_sym, "order_side": side,
                "decision": "NOTE_ONLY", "reason": str(row.get("action_reason") or ""),
            })
            continue

        open_px = auction_prices.get(xt_sym) or auction_prices.get(sym)
        if open_px is None or open_px <= 0:
            decisions.append({
                "symbol": sym, "xt_code": xt_sym, "order_side": side,
                "decision": "SKIP_NO_TICK", "reason": "未获取到 09:25 有效开盘价",
            })
            continue

        if side == "SELL":
            protect_px = round(float(row["limit_low_bfq"]) if pd.notna(row.get("limit_low_bfq")) else open_px * 0.90, 2)
            decisions.append({
                "symbol": sym, "xt_code": xt_sym, "order_side": "SELL",
                "shares": shares, "auction_open": round(open_px, 2),
                "order_price": protect_px, "decision": "SUBMIT",
                "reason": str(row.get("action_reason") or "SELL"),
            })
        elif side == "BUY":
            lo = float(row["limit_low_bfq"]) if pd.notna(row.get("limit_low_bfq")) else 0.0
            hi = float(row["limit_high_bfq"]) if pd.notna(row.get("limit_high_bfq")) else float("inf")
            if lo <= open_px <= hi:
                decisions.append({
                    "symbol": sym, "xt_code": xt_sym, "order_side": "BUY",
                    "shares": shares, "auction_open": round(open_px, 2),
                    "order_price": round(min(hi, open_px * 1.005), 2),
                    "decision": "SUBMIT",
                    "reason": str(row.get("action_reason") or "BUY"),
                })
            else:
                decisions.append({
                    "symbol": sym, "xt_code": xt_sym, "order_side": "BUY",
                    "shares": shares, "auction_open": round(open_px, 2),
                    "decision": "SKIP_OUT_OF_BAND",
                    "reason": f"竞价开盘 {open_px:.2f} 超出允许区间 [{lo:.2f}, {hi:.2f}]，按纪律弃单",
                })
    return decisions


@click.command()
@click.option("--db", required=True, help="Path to DuckDB file")
@click.option("--as-of", "as_of_date", default=None, help="Order sheet as_of_date YYYY-MM-DD (default: latest)")
@click.option("--mode", type=click.Choice(["open-orders", "sync-fills"]), default="open-orders")
@click.option("--live", is_flag=True, help="Enable real xtquant broker submission (default: dry-run)")
@click.option("--qmt-path", default="", help="Windows miniQMT userdata_mini directory")
@click.option("--account", default="", help="Broker stock account ID")
def main(
    db: str,
    as_of_date: str | None,
    mode: str,
    live: bool,
    qmt_path: str,
    account: str,
) -> None:
    con = get_connection(db)
    try:
        init_tables(con)
        if not as_of_date:
            row = con.execute("SELECT CAST(MAX(as_of_date) AS VARCHAR) FROM swing_order_sheet_daily").fetchone()
            as_of_date = str(row[0])[:10] if row and row[0] else None
        if not as_of_date:
            click.echo("swing_order_sheet_daily 暂无指令单记录。")
            return

        orders_df = con.execute(
            "SELECT * FROM swing_order_sheet_daily WHERE as_of_date = CAST($1 AS DATE) ORDER BY order_side, priority_rank",
            [as_of_date],
        ).df()

        if mode == "open-orders":
            auction_prices: dict[str, float] = {}
            if live:
                try:
                    from xtquant import xtconstant, xtdata
                    from xtquant.xttrader import XtQuantTrader
                    from xtquant.xttype import StockAccount
                except ImportError as exc:
                    raise click.ClickException(f"未安装券商版 miniQMT xtquant，仅支持 Windows 本地运行: {exc}")

                xt_codes = [to_xt_code(s) for s in orders_df["symbol"].tolist() if to_xt_code(s)]
                ticks = xtdata.get_full_tick(xt_codes) or {}
                for xc, tinfo in ticks.items():
                    px = float(tinfo.get("open") or tinfo.get("lastPrice") or 0.0)
                    if px > 0:
                        auction_prices[xc] = px
                decisions = evaluate_auction_orders(orders_df, auction_prices)

                trader = XtQuantTrader(qmt_path, int(pd.Timestamp.now().timestamp()) % 100000)
                trader.start()
                if trader.connect() != 0:
                    raise click.ClickException("连接 miniQMT 交易客户端失败")
                acc = StockAccount(account)
                # 报单前查询当日已提交的 MyStockSwing 委托，防止重复执行造成双倍下单
                existing_orders = trader.query_stock_orders(acc) or []
                submitted_keys = {
                    (str(getattr(o, "stock_code", "")), getattr(o, "order_type", None))
                    for o in existing_orders
                    if str(getattr(o, "strategy_name", "")) == "MyStockSwing"
                }
                for d in decisions:
                    if d["decision"] != "SUBMIT":
                        continue
                    xt_side = xtconstant.STOCK_BUY if d["order_side"] == "BUY" else xtconstant.STOCK_SELL
                    if (d["xt_code"], xt_side) in submitted_keys:
                        d["decision"] = "SKIP_ALREADY_SUBMITTED"
                        d["reason"] = "当日已存在同标的同方向 MyStockSwing 委托，防重复下单跳过"
                        continue
                    oid = trader.order_stock(
                        acc, d["xt_code"], xt_side, int(d["shares"]),
                        xtconstant.FIX_PRICE, float(d["order_price"]),
                        "MyStockSwing", d["reason"][:32],
                    )
                    d["broker_order_id"] = oid
                    submitted_keys.add((d["xt_code"], xt_side))
                trader.stop()
            else:
                # Dry-run：使用指令单参考收盘价模拟开盘价演练
                for _, r in orders_df.iterrows():
                    if pd.notna(r.get("ref_close_bfq")):
                        auction_prices[to_xt_code(str(r["symbol"]))] = float(r["ref_close_bfq"])
                decisions = evaluate_auction_orders(orders_df, auction_prices)

            click.echo(json.dumps({"mode": mode, "live": live, "as_of_date": as_of_date, "decisions": decisions}, ensure_ascii=False, indent=2))
            return

        # sync-fills mode
        if not live:
            click.echo("sync-fills 模式需要 --live --qmt-path --account 连接本地 miniQMT。")
            return
        try:
            from xtquant import xtconstant
            from xtquant.xttrader import XtQuantTrader
            from xtquant.xttype import StockAccount
        except ImportError as exc:
            raise click.ClickException(f"未安装 xtquant: {exc}")

        trader = XtQuantTrader(qmt_path, int(pd.Timestamp.now().timestamp()) % 100000)
        trader.start()
        if trader.connect() != 0:
            raise click.ClickException("连接 miniQMT 交易客户端失败")
        acc = StockAccount(account)
        trades = trader.query_stock_trades(acc) or []
        trader.stop()

        plan_map = {(str(r["order_side"]).upper(), to_xt_code(str(r["symbol"]))): r for _, r in orders_df.iterrows()}
        held_rows = con.execute("SELECT symbol FROM portfolio_positions").fetchall()
        held_xt_map = {to_xt_code(str(r[0])): str(r[0]) for r in held_rows if to_xt_code(str(r[0]))}
        synced = 0
        skipped = 0
        import hashlib

        today_s = pd.Timestamp.now().strftime("%Y-%m-%d")
        for tr in trades:
            xc = str(getattr(tr, "stock_code", ""))
            side = "BUY" if getattr(tr, "order_type", None) == xtconstant.STOCK_BUY else "SELL"
            qty = int(getattr(tr, "traded_volume", 0))
            px = float(getattr(tr, "traded_price", 0.0))
            if qty <= 0 or px <= 0:
                continue
            plan_r = plan_map.get((side, xc))
            is_swing_tag = str(getattr(tr, "strategy_name", "")) == "MyStockSwing"
            # 仅同步命中指令单、本策略标签或已有策略持仓的成交，避免误把账户内无关手工单写入账本
            if plan_r is None and not is_swing_tag and xc not in held_xt_map:
                skipped += 1
                continue
            sym = str(plan_r["symbol"]) if plan_r is not None else held_xt_map.get(xc, xc)
            raw_tdate = str(getattr(tr, "trade_date", "") or "").strip()
            raw_ttime = getattr(tr, "traded_time", "")
            if len(raw_tdate) == 8 and raw_tdate.isdigit():
                fill_date_s = f"{raw_tdate[:4]}-{raw_tdate[4:6]}-{raw_tdate[6:8]}"
            elif len(raw_tdate) >= 10 and raw_tdate[4] == "-":
                fill_date_s = raw_tdate[:10]
            elif isinstance(raw_ttime, (int, float)) and raw_ttime > 1_000_000_000:
                fill_date_s = pd.Timestamp(raw_ttime, unit="s", tz="Asia/Shanghai").strftime("%Y-%m-%d")
            else:
                fill_date_s = today_s
            traded_id = str(getattr(tr, "traded_id", "") or "").strip()
            if traded_id:
                broker_tid = traded_id
            else:
                order_id = str(getattr(tr, "order_id", "") or "").strip()
                fp_raw = f"{fill_date_s}|{side}|{xc}|{order_id}|{qty}|{px:.4f}|{raw_ttime}"
                broker_tid = "FP" + hashlib.sha1(fp_raw.encode("utf-8")).hexdigest()[:12]
            det_tid = f"QMT-{fill_date_s.replace('-', '')}-{side[0]}-{xc}-{broker_tid}"
            if side == "BUY":
                res = record_buy_fill(
                    con, trade_date=fill_date_s, symbol=sym,
                    name=str(plan_r["name"]) if plan_r is not None else "",
                    shares=qty, actual_fill_price=px,
                    planned_price=float(plan_r["ref_close_bfq"]) if plan_r is not None else px,
                    init_stop_bfq=float(plan_r["stop_price_bfq"]) if plan_r is not None else None,
                    primary_theme=str(plan_r["primary_theme"] or "") if plan_r is not None else "",
                    trade_id=det_tid,
                )
            else:
                if xc not in held_xt_map and plan_r is None:
                    skipped += 1
                    continue
                res = record_sell_fill(
                    con, trade_date=fill_date_s, symbol=sym, shares=qty, actual_fill_price=px,
                    planned_price=float(plan_r["ref_close_bfq"]) if plan_r is not None else px,
                    exit_reason=str(plan_r["action_reason"] or "QMT_SYNC") if plan_r is not None else "QMT_SYNC",
                    trade_id=det_tid,
                )
            if res.get("skipped_duplicate"):
                skipped += 1
            else:
                synced += 1
        click.echo(f"[qmt_bridge] synced {synced} fills into trades_ledger (skipped={skipped}).")
    finally:
        con.close()


if __name__ == "__main__":
    main()
