"""实盘交割账本、滑点归因与账户净值回撤跟踪模块（Phase M5）。

职责：
1. 半自动/自动记录买入与卖出交割（trades_ledger），同步更新 portfolio_positions；
2. 精确计算不利滑点（slippage_bps）、交易税费、已实现净盈亏（realized_pnl_yuan）与实现 R 倍数（realized_r）；
3. 每日收盘按持仓市值与现金快照 account_nav_daily，跟踪滚动峰谷回撤（drawdown_pct）以驱动 -8% 风险减半熔断器；
4. 严禁清库误删：所有写入均为幂等单笔/单日操作。
"""

from __future__ import annotations

from datetime import datetime
import uuid
from typing import Any

import duckdb
import pandas as pd

from core.swing_portfolio import is_drawdown_halved


def _lookup_hfq_factor(con: duckdb.DuckDBPyConnection, symbol: str, trade_date: str) -> float:
    try:
        row = con.execute(
            """
            SELECT CAST(hfq_factor AS DOUBLE)
            FROM v_stock_qfq
            WHERE symbol = $1 AND date <= CAST($2 AS DATE)
            ORDER BY date DESC
            LIMIT 1
            """,
            [symbol, str(trade_date)[:10]],
        ).fetchone()
        if row and row[0] is not None and float(row[0]) > 0:
            return float(row[0])
    except Exception:
        pass
    return 1.0


def record_buy_fill(
    con: duckdb.DuckDBPyConnection,
    *,
    trade_date: str,
    symbol: str,
    name: str,
    shares: int,
    actual_fill_price: float,
    planned_price: float | None = None,
    init_stop_bfq: float | None = None,
    primary_theme: str = "",
    industry_name: str = "",
    entry_strategy: str = "",
    commission_rate: float = 0.00025,
    min_commission: float = 5.0,
    entry_hfq_factor: float | None = None,
    trade_id: str | None = None,
) -> dict[str, Any]:
    """记录买入成交并更新 portfolio_positions（支持新开仓与加仓摊薄成本，支持按 trade_id 幂等去重）。"""
    d_str = str(trade_date)[:10]
    qty = int(shares)
    fill_px = float(actual_fill_price)
    if qty <= 0 or fill_px <= 0:
        raise ValueError("shares and actual_fill_price must be positive")
    if trade_id:
        dup = con.execute("SELECT 1 FROM trades_ledger WHERE trade_id = $1 LIMIT 1", [trade_id]).fetchone()
        if dup is not None:
            return {"trade_id": trade_id, "side": "BUY", "symbol": symbol, "shares": qty, "skipped_duplicate": True}

    plan_px = float(planned_price) if planned_price is not None and planned_price > 0 else fill_px
    slip_bps = round((fill_px - plan_px) / plan_px * 10000.0, 2) if plan_px > 0 else 0.0
    comm = round(max(min_commission, qty * fill_px * float(commission_rate)), 2)
    stop_px = round(float(init_stop_bfq), 2) if (init_stop_bfq is not None and init_stop_bfq > 0) else round(fill_px * 0.93, 2)
    stop_dist = max(fill_px - stop_px, fill_px * 0.01)
    risk_1r = round(qty * stop_dist, 2)
    hfq_fac = float(entry_hfq_factor) if (entry_hfq_factor is not None and entry_hfq_factor > 0) else _lookup_hfq_factor(con, symbol, d_str)

    trade_id = trade_id or f"B-{d_str.replace('-', '')}-{symbol}-{uuid.uuid4().hex[:6]}"
    now_ts = datetime.now()

    con.execute(
        """
        INSERT INTO trades_ledger (
            trade_id, trade_date, symbol, name, side,
            planned_price, actual_fill_price, shares, commission_tax,
            slippage_bps, realized_pnl_yuan, realized_r, exit_reason,
            primary_theme, entry_strategy, created_at
        ) VALUES ($1, CAST($2 AS DATE), $3, $4, 'BUY', $5, $6, $7, $8, $9, NULL, NULL, '', $10, $11, $12)
        """,
        [trade_id, d_str, symbol, name, plan_px, fill_px, qty, comm, slip_bps, primary_theme, entry_strategy, now_ts],
    )

    existing = con.execute(
        "SELECT entry_price_bfq, shares, init_stop_bfq, current_stop_bfq, risk_1r_yuan, highest_close_bfq "
        "FROM portfolio_positions WHERE symbol = $1",
        [symbol],
    ).fetchone()

    if existing is None:
        con.execute(
            """
            INSERT INTO portfolio_positions (
                symbol, name, primary_theme, industry_name,
                entry_date, entry_price_bfq, entry_hfq_factor, shares,
                init_stop_bfq, current_stop_bfq, risk_1r_yuan,
                highest_close_bfq, holding_days, is_leader_mode,
                entry_strategy, updated_date
            ) VALUES (
                $1, $2, $3, $4,
                CAST($5 AS DATE), $6, $7, $8,
                $9, $9, $10,
                $6, 0, FALSE,
                $11, CAST($5 AS DATE)
            )
            """,
            [symbol, name, primary_theme, industry_name, d_str, fill_px, hfq_fac, qty, stop_px, risk_1r, entry_strategy],
        )
    else:
        old_px, old_sh, old_init, old_cur, old_r, old_hi = existing
        new_sh = int(old_sh) + qty
        avg_px = round((float(old_px) * int(old_sh) + fill_px * qty) / new_sh, 4)
        new_cur = max(float(old_cur), stop_px)
        new_r = round(float(old_r) + risk_1r, 2)
        new_hi = max(float(old_hi or old_px), fill_px)
        con.execute(
            """
            UPDATE portfolio_positions
            SET entry_price_bfq = $2, shares = $3, current_stop_bfq = $4,
                risk_1r_yuan = $5, highest_close_bfq = $6, updated_date = CAST($7 AS DATE)
            WHERE symbol = $1
            """,
            [symbol, avg_px, new_sh, new_cur, new_r, new_hi, d_str],
        )

    return {
        "trade_id": trade_id,
        "side": "BUY",
        "symbol": symbol,
        "shares": qty,
        "actual_fill_price": fill_px,
        "commission_tax": comm,
        "slippage_bps": slip_bps,
        "risk_1r_yuan": risk_1r,
    }


def record_sell_fill(
    con: duckdb.DuckDBPyConnection,
    *,
    trade_date: str,
    symbol: str,
    shares: int,
    actual_fill_price: float,
    planned_price: float | None = None,
    exit_reason: str = "MANUAL",
    commission_rate: float = 0.00025,
    stamp_tax_rate: float = 0.0005,
    min_commission: float = 5.0,
    exit_hfq_factor: float | None = None,
    trade_id: str | None = None,
) -> dict[str, Any]:
    """记录卖出成交、核算除权折算后净盈亏与实现 R 倍数，并从 portfolio_positions 扣减或清仓（支持按 trade_id 幂等去重）。"""
    d_str = str(trade_date)[:10]
    qty = int(shares)
    fill_px = float(actual_fill_price)
    if qty <= 0 or fill_px <= 0:
        raise ValueError("shares and actual_fill_price must be positive")
    if trade_id:
        dup = con.execute("SELECT 1 FROM trades_ledger WHERE trade_id = $1 LIMIT 1", [trade_id]).fetchone()
        if dup is not None:
            return {"trade_id": trade_id, "side": "SELL", "symbol": symbol, "shares": qty, "skipped_duplicate": True}

    pos = con.execute(
        "SELECT name, primary_theme, entry_price_bfq, shares, risk_1r_yuan, entry_strategy, COALESCE(entry_hfq_factor, 1.0) "
        "FROM portfolio_positions WHERE symbol = $1",
        [symbol],
    ).fetchone()
    if pos is None:
        raise ValueError(f"portfolio_positions 中未找到活跃持仓: {symbol}")

    nm, th, entry_px, held_sh, risk_1r, strat, entry_fac = pos
    held_sh = int(held_sh)
    sell_qty = min(qty, held_sh)
    plan_px = float(planned_price) if planned_price is not None and planned_price > 0 else fill_px
    # 卖出滑点：成交价低于计划价为不利（正 bps）
    slip_bps = round((plan_px - fill_px) / plan_px * 10000.0, 2) if plan_px > 0 else 0.0

    # 持仓期除权除息折算：避免分红/送转股把除权缺口误算成实盘巨亏并误触 -8% 熔断
    entry_fac_f = float(entry_fac or 1.0)
    today_fac_f = float(exit_hfq_factor) if (exit_hfq_factor is not None and exit_hfq_factor > 0) else _lookup_hfq_factor(con, symbol, d_str)
    adj_ratio = (entry_fac_f / today_fac_f) if (entry_fac_f > 0 and today_fac_f > 0) else 1.0
    eff_entry_px = float(entry_px) * adj_ratio

    gross_val = sell_qty * fill_px
    comm = max(min_commission, gross_val * float(commission_rate))
    stamp = gross_val * float(stamp_tax_rate)
    comm_tax = round(comm + stamp, 2)

    buy_comm_est = max(min_commission, sell_qty * eff_entry_px * float(commission_rate))
    realized_pnl = round((fill_px - eff_entry_px) * sell_qty - comm_tax - buy_comm_est, 2)
    prop_risk_1r = float(risk_1r) * (sell_qty / held_sh) if held_sh > 0 else float(risk_1r)
    realized_r = round(realized_pnl / prop_risk_1r, 3) if prop_risk_1r > 1e-6 else None

    trade_id = trade_id or f"S-{d_str.replace('-', '')}-{symbol}-{uuid.uuid4().hex[:6]}"
    now_ts = datetime.now()
    con.execute(
        """
        INSERT INTO trades_ledger (
            trade_id, trade_date, symbol, name, side,
            planned_price, actual_fill_price, shares, commission_tax,
            slippage_bps, realized_pnl_yuan, realized_r, exit_reason,
            primary_theme, entry_strategy, created_at
        ) VALUES ($1, CAST($2 AS DATE), $3, $4, 'SELL', $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
        """,
        [
            trade_id, d_str, symbol, str(nm or ""), plan_px, fill_px, sell_qty, comm_tax,
            slip_bps, realized_pnl, realized_r, exit_reason, str(th or ""), str(strat or ""), now_ts,
        ],
    )

    rem_sh = held_sh - sell_qty
    if rem_sh <= 0:
        con.execute("DELETE FROM portfolio_positions WHERE symbol = $1", [symbol])
    else:
        rem_risk = round(float(risk_1r) * (rem_sh / held_sh), 2)
        con.execute(
            "UPDATE portfolio_positions SET shares = $2, risk_1r_yuan = $3, updated_date = CAST($4 AS DATE) WHERE symbol = $1",
            [symbol, rem_sh, rem_risk, d_str],
        )

    return {
        "trade_id": trade_id,
        "side": "SELL",
        "symbol": symbol,
        "shares": sell_qty,
        "actual_fill_price": fill_px,
        "commission_tax": comm_tax,
        "slippage_bps": slip_bps,
        "realized_pnl_yuan": realized_pnl,
        "realized_r": realized_r,
        "exit_reason": exit_reason,
    }


def update_position_stop(
    con: duckdb.DuckDBPyConnection,
    symbol: str,
    new_stop_bfq: float,
    *,
    is_leader_mode: bool | None = None,
    updated_date: str | None = None,
) -> None:
    if is_leader_mode is None:
        con.execute(
            "UPDATE portfolio_positions SET current_stop_bfq = $2, updated_date = COALESCE(CAST($3 AS DATE), updated_date) WHERE symbol = $1",
            [symbol, round(float(new_stop_bfq), 2), updated_date],
        )
    else:
        con.execute(
            "UPDATE portfolio_positions SET current_stop_bfq = $2, is_leader_mode = $3, updated_date = COALESCE(CAST($4 AS DATE), updated_date) WHERE symbol = $1",
            [symbol, round(float(new_stop_bfq), 2), bool(is_leader_mode), updated_date],
        )


def snapshot_daily_nav(
    con: duckdb.DuckDBPyConnection,
    trade_date: str,
    *,
    cash_yuan: float,
) -> dict[str, Any]:
    """按当日收盘价盯市计算账户总权益、仓位占比与滚动回撤，幂等写入 account_nav_daily。"""
    d_str = str(trade_date)[:10]
    pos_df = con.execute("SELECT symbol, shares, entry_price_bfq FROM portfolio_positions").df()
    mv = 0.0
    if not pos_df.empty:
        syms = pos_df["symbol"].tolist()
        ph = ", ".join(["?"] * len(syms))
        px_map: dict[str, float] = {}
        try:
            px_rows = con.execute(
                f"""
                SELECT symbol, CAST(close AS DOUBLE) AS close_bfq
                FROM raw_kline_daily
                WHERE symbol IN ({ph}) AND date <= CAST(? AS DATE)
                QUALIFY ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) = 1
                """,
                [*syms, d_str],
            ).fetchall()
            px_map = {str(r[0]): float(r[1]) for r in px_rows if r[1] is not None}
        except Exception:
            px_map = {}
        for _, p in pos_df.iterrows():
            cl = px_map.get(str(p["symbol"]), float(p["entry_price_bfq"]))
            mv += int(p["shares"]) * cl

    equity = round(float(cash_yuan) + mv, 2)
    exposure = round((mv * 100.0 / equity), 2) if equity > 0 else 0.0

    prev_row = con.execute(
        "SELECT equity_yuan, peak_equity_yuan FROM account_nav_daily WHERE trade_date < CAST($1 AS DATE) ORDER BY trade_date DESC LIMIT 1",
        [d_str],
    ).fetchone()
    if prev_row:
        prev_eq = float(prev_row[0])
        peak_eq = max(float(prev_row[1] or prev_eq), equity)
        daily_ret = round((equity / prev_eq - 1.0) * 100.0, 3) if prev_eq > 0 else 0.0
    else:
        peak_eq = equity
        daily_ret = 0.0
    dd = round((equity / peak_eq - 1.0), 4) if peak_eq > 0 else 0.0

    con.execute("DELETE FROM account_nav_daily WHERE trade_date = CAST($1 AS DATE)", [d_str])
    con.execute(
        """
        INSERT INTO account_nav_daily (
            trade_date, equity_yuan, cash_yuan, market_value_yuan,
            exposure_pct, daily_return_pct, peak_equity_yuan, drawdown_pct, open_positions
        ) VALUES (CAST($1 AS DATE), $2, $3, $4, $5, $6, $7, $8, $9)
        """,
        [d_str, equity, round(float(cash_yuan), 2), round(mv, 2), exposure, daily_ret, round(peak_eq, 2), dd, int(len(pos_df))],
    )
    return {
        "trade_date": d_str,
        "equity_yuan": equity,
        "cash_yuan": round(float(cash_yuan), 2),
        "market_value_yuan": round(mv, 2),
        "exposure_pct": exposure,
        "daily_return_pct": daily_ret,
        "peak_equity_yuan": round(peak_eq, 2),
        "drawdown_pct": dd,
        "open_positions": int(len(pos_df)),
    }


def compute_ledger_attribution(
    con: duckdb.DuckDBPyConnection,
    *,
    as_of_date: str | None = None,
    account_equity: float = 500000.0,
    drawdown_threshold: float = 0.08,
) -> dict[str, Any]:
    """统计实盘账本核心归因：胜率、均值 R、总实现盈亏、平均滑点 bps 与 -8% 回撤熔断状态。"""
    sells = con.execute(
        "SELECT realized_pnl_yuan, realized_r, slippage_bps FROM trades_ledger WHERE side = 'SELL'"
    ).df()
    all_slips = con.execute(
        "SELECT slippage_bps FROM trades_ledger WHERE slippage_bps IS NOT NULL"
    ).df()
    nav = con.execute(
        "SELECT CAST(trade_date AS VARCHAR) AS td, equity_yuan, drawdown_pct FROM account_nav_daily ORDER BY trade_date DESC LIMIT 1"
    ).fetchone()

    closed = int(len(sells))
    if closed > 0:
        r_vals = sells["realized_r"].dropna()
        pnl_vals = sells["realized_pnl_yuan"].dropna()
        win_rate = round(float((pnl_vals > 0).mean() * 100.0), 1) if len(pnl_vals) else None
        avg_r = round(float(r_vals.mean()), 3) if len(r_vals) else None
        tot_pnl = round(float(pnl_vals.sum()), 2) if len(pnl_vals) else 0.0
    else:
        win_rate = None
        avg_r = None
        tot_pnl = 0.0

    avg_slip = (
        round(float(all_slips["slippage_bps"].mean()), 2)
        if not all_slips.empty
        else None
    )
    eff_date = as_of_date or (str(nav[0])[:10] if nav else datetime.now().strftime("%Y-%m-%d"))
    cur_dd = float(nav[2]) if nav and nav[2] is not None else 0.0
    cur_eq = float(nav[1]) if nav and nav[1] is not None else float(account_equity)
    dd_halved = is_drawdown_halved(
        con, eff_date, account_equity=cur_eq, threshold=drawdown_threshold
    )

    return {
        "closed_trades": closed,
        "win_rate_pct": win_rate,
        "avg_realized_r": avg_r,
        "total_realized_pnl": tot_pnl,
        "avg_slippage_bps": avg_slip,
        "current_equity_yuan": cur_eq,
        "current_drawdown_pct": round(cur_dd * 100.0, 2),
        "drawdown_halved": dd_halved,
    }
