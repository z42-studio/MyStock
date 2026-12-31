"""状态机总仓位门控、ATR 等风险头寸优化与《明日交易指令单》生成引擎（Phase M4）。

核心风控不变量：
1. 宏观状态机门控：联合全市场择时雷达（classify_radar_regime）与微观断板核按钮守卫（break_count >= 5 且 break_risk_ratio > 0.70）决定当日最大总仓位与单笔 1R 风险预算；
2. 恒定风险 ATR 定仓：高波动双创票与低波动主板中军按 stop_dist = min(2×ATR14_bfq, 7%×close_bfq) 折算 100 股整数倍股数，单笔最大计划亏损严格等于 unit_risk_pct（回撤超 -8% 时自动减半）；
3. 三大组合硬约束：总持仓 <= 5 只、单票市值 <= 25%、同主线/同二级行业累计市值 <= 35%、总市值 <= max_total_exposure；
4. 持仓期除权保护：通过 entry_hfq_factor 与当日复权因子比值自动折算不复权止损位与最高价，防止分红送股触发假止损。
"""

from __future__ import annotations

from datetime import date, timedelta
import math
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from core.dragon_feed import (
    get_pattern_family,
    normalize_role_group,
    normalize_theme_stage_group,
    register_dragon_views,
    resolve_feed_dir,
)
from core.market_radar import DEFAULT_RADAR_CFG, classify_radar_regime
from core.swing_backtest import DEFAULT_BACKTEST_CFG, calc_limit_prices

DEFAULT_LIVE_CFG: dict[str, Any] = {
    "account_equity_yuan": 500000.0,
    "max_positions": 5,
    "single_stock_cap_pct": 0.25,
    "single_theme_cap_pct": 0.35,
    "drawdown_halve_pct": 0.08,
    "enabled_strategies": [
        "pocket_pivot",
        "strong_new_entry",
        "rps_pullback",
        "vcp_contraction",
        "monthly_reversal",
        "stage2_trend",
    ],
}


def compute_regime_exposure_cap(
    radar_level: str,
    *,
    break_count: int | None = None,
    break_risk_ratio: float | None = None,
    dt_count: int | None = None,
    dragon_mood_stage: str | None = None,
) -> dict[str, Any]:
    """根据择时雷达状态与微观短线情绪（dragon_market_mood）分级刹车，输出当日总仓位上限、单笔 1R 预算及允许策略族。"""
    lvl = str(radar_level or "neutral").strip().lower()
    b_cnt = int(break_count) if break_count is not None and not pd.isna(break_count) else 0
    b_ratio = float(break_risk_ratio) if break_risk_ratio is not None and not pd.isna(break_risk_ratio) else None
    dt_c = int(dt_count) if dt_count is not None and not pd.isna(dt_count) else 0
    mood = str(dragon_mood_stage or "").strip().upper()

    # 小样本噪声保护：仅当 break_count >= 5 时才采用 break_risk_ratio 判定
    nuclear_break = (b_cnt >= 5) and (b_ratio is not None) and (b_ratio > 0.70)
    elevated_break = (b_cnt >= 5) and (b_ratio is not None) and (b_ratio >= 0.60)

    # 1. 中线择时雷达 + 断板核按钮基础档位
    if lvl == "extreme_hot" or nuclear_break:
        reason = "极度过热锁仓" if lvl == "extreme_hot" else f"断板核按钮潮 (ratio={b_ratio:.0%}, n={b_cnt})"
        base = {
            "regime_level": lvl,
            "max_total_exposure": 0.0,
            "unit_risk_pct": 0.0,
            "allow_families": set(),
            "allow_buckets": set(),
            "note": f"🔒 {reason}：锁死新开仓，仅执行存量持仓止损/止盈",
        }
    elif lvl == "reversal":
        base = {
            "regime_level": lvl,
            "max_total_exposure": 0.90,
            "unit_risk_pct": 0.010,
            "allow_families": {"BREAKOUT", "PULLBACK", "TREND_REVERSAL", "EXTREME_SHAKEOUT"},
            "allow_buckets": {"OFFENSE", "PROBE", "UNMAPPED"},
            "note": "🚀 双破暴力反转确认：90% 上限 / 1.0% 风险预算，全白名单策略放行",
        }
    elif lvl == "overheat":
        base = {
            "regime_level": lvl,
            "max_total_exposure": 0.40,
            "unit_risk_pct": 0.006,
            "allow_families": {"PULLBACK"},
            "allow_buckets": {"OFFENSE", "UNMAPPED"},
            "note": "🟠 偏热警戒区：40% 上限 / 0.6% 风险，禁追 BREAKOUT，仅允许主线 PULLBACK",
        }
    elif lvl in ("low", "extreme_low"):
        base = {
            "regime_level": lvl,
            "max_total_exposure": 0.35,
            "unit_risk_pct": 0.005,
            "allow_families": {"BREAKOUT", "PULLBACK", "TREND_REVERSAL"},
            "allow_buckets": {"OFFENSE", "PROBE", "UNMAPPED"},
            "note": "🔵 左侧低位/双破区：35% 上限 / 0.5% 半仓风险试错",
        }
    elif elevated_break:
        base = {
            "regime_level": lvl,
            "max_total_exposure": 0.45,
            "unit_risk_pct": 0.006,
            "allow_families": {"PULLBACK", "TREND_REVERSAL"},
            "allow_buckets": {"OFFENSE", "UNMAPPED"},
            "note": f"🟡 常态区但断板亏钱效应偏高 (ratio={b_ratio:.0%})：降档至 45% / 0.6%",
        }
    else:
        base = {
            "regime_level": lvl,
            "max_total_exposure": 0.80,
            "unit_risk_pct": 0.010,
            "allow_families": {"BREAKOUT", "PULLBACK", "TREND_REVERSAL"},
            "allow_buckets": {"OFFENSE", "PROBE", "UNMAPPED"},
            "note": "🟢 常态健康区：80% 上限 / 1.0% 风险预算，OFFENSE 全放行 + PROBE 中军回踩",
        }

    # 2. 叠加短线情绪（dragon_market_mood）分级刹车（仓位与单笔风险均取较严者 min()）
    base["dragon_mood_stage"] = mood
    base["freeze_only_ma_vol_or_offense_core"] = False

    if mood == "EBB":
        dt_hint = f" (dt={dt_c})" if dt_c > 0 else ""
        base["max_total_exposure"] = 0.0
        base["unit_risk_pct"] = 0.0
        base["allow_families"] = set()
        base["allow_buckets"] = set()
        base["note"] = f"🔒 短线情绪退潮 EBB{dt_hint}：锁死新开仓，仅执行存量持仓止损/止盈"
    elif mood == "FREEZE" and base["max_total_exposure"] > 0:
        base["max_total_exposure"] = min(float(base["max_total_exposure"]), 0.30)
        base["unit_risk_pct"] = min(float(base["unit_risk_pct"]), 0.005)
        base["freeze_only_ma_vol_or_offense_core"] = True
        base["note"] += " ｜ ❄️ 短线冰点 FREEZE 刹车：仓位 ≤30% / 1R ≤0.5%，仅放行 ma_volume 或 OFFENSE 核心"
    elif mood == "CLIMAX" and base["max_total_exposure"] > 0:
        base["max_total_exposure"] = min(float(base["max_total_exposure"]), 0.50)
        base["allow_families"] = set(base["allow_families"]) - {"BREAKOUT"}
        base["note"] += " ｜ 🔥 短线高潮 CLIMAX 刹车：仓位 ≤50%，禁追 BREAKOUT 防次日一致转分歧"
    elif mood == "DIVERGENCE" and base["max_total_exposure"] > 0:
        base["allow_buckets"] = set(base["allow_buckets"]) & {"OFFENSE"}
        base["note"] += " ｜ ⚡ 短线分歧 DIVERGENCE 刹车：仅放行 OFFENSE 桶"

    return base


def is_drawdown_halved(
    con: duckdb.DuckDBPyConnection,
    as_of_date: str,
    *,
    account_equity: float = 500000.0,
    threshold: float = 0.08,
) -> bool:
    """检查近 30 个交易日账户净值回撤或近 20 笔已平仓交割累计亏损是否超过 -8% 熔断线。"""
    t_str = str(as_of_date)[:10]
    try:
        nav_rows = con.execute(
            """
            SELECT equity_yuan
            FROM account_nav_daily
            WHERE trade_date <= CAST($1 AS DATE)
            ORDER BY trade_date DESC
            LIMIT 30
            """,
            [t_str],
        ).fetchall()
        if nav_rows:
            equities = [float(r[0]) for r in reversed(nav_rows) if r[0] is not None and float(r[0]) > 0]
            if len(equities) >= 2:
                peak = max(equities)
                cur_eq = equities[-1]
                if peak > 0 and (cur_eq / peak - 1.0) <= -abs(float(threshold)):
                    return True
    except Exception:
        pass

    try:
        pnl_rows = con.execute(
            """
            SELECT realized_pnl_yuan
            FROM trades_ledger
            WHERE side = 'SELL'
              AND trade_date <= CAST($1 AS DATE)
              AND realized_pnl_yuan IS NOT NULL
            ORDER BY trade_date DESC, created_at DESC
            LIMIT 20
            """,
            [t_str],
        ).fetchall()
        if pnl_rows and account_equity > 0:
            cum_pnl = sum(float(r[0]) for r in pnl_rows)
            if cum_pnl / float(account_equity) <= -abs(float(threshold)):
                return True
    except Exception:
        pass

    return False


def _next_weekday(d_str: str) -> str:
    dt = date.fromisoformat(str(d_str)[:10]) + timedelta(days=1)
    while dt.weekday() >= 5:
        dt += timedelta(days=1)
    return dt.isoformat()


def size_new_candidates(
    candidates: list[dict[str, Any]],
    *,
    account_equity: float,
    max_total_exposure: float,
    unit_risk_pct: float,
    existing_positions: list[dict[str, Any]] | None = None,
    max_positions: int = 5,
    single_stock_cap_pct: float = 0.25,
    single_theme_cap_pct: float = 0.35,
    drawdown_halved: bool = False,
    max_gap_up_pct: float = 3.5,
    max_gap_down_pct: float = -3.0,
    stop_atr_mult: float = 2.0,
    max_stop_pct: float = 0.07,
) -> list[dict[str, Any]]:
    """纯函数 ATR 等风险头寸分配与三大组合硬约束裁剪（总只数 <= 5 / 单票 <= 25% / 同主线同行业 <= 35%）。"""
    if account_equity <= 0 or max_total_exposure <= 0 or unit_risk_pct <= 0 or not candidates:
        return []

    existing = list(existing_positions or [])
    held_symbols = {str(p["symbol"]) for p in existing}
    cur_pos_count = len(existing)
    cur_total_mv = sum(float(p.get("market_value", 0.0) or 0.0) for p in existing)

    theme_mv: dict[str, float] = {}
    ind_mv: dict[str, float] = {}
    for p in existing:
        mv = float(p.get("market_value", 0.0) or 0.0)
        th = str(p.get("primary_theme") or "").strip()
        ind = str(p.get("industry_name") or "").strip()
        if th:
            theme_mv[th] = theme_mv.get(th, 0.0) + mv
        if ind:
            ind_mv[ind] = ind_mv.get(ind, 0.0) + mv

    max_total_mv = account_equity * float(max_total_exposure)
    max_single_mv = account_equity * float(single_stock_cap_pct)
    max_group_mv = account_equity * float(single_theme_cap_pct)
    base_risk_pct = float(unit_risk_pct) * (0.5 if drawdown_halved else 1.0)

    # 按 expected_r * (1 + 0.2 * COALESCE(dragon_action_score, 0.0)) 降序，单只股票仅保留得分最高的一条策略；
    # 使用完整确定性元组作为排序键，并对 None/NaN 兜底，避免同分或异常浮点导致排序漂移。
    def _safe_float(val: Any, default: float) -> float:
        if val is None:
            return default
        try:
            f = float(val)
        except (TypeError, ValueError):
            return default
        return f if math.isfinite(f) else default

    def _rank_score(item: dict[str, Any]) -> float:
        exp_r = _safe_float(item.get("expected_r"), 0.25)
        d_sc = _safe_float(item.get("dragon_action_score"), 0.0)
        return exp_r * (1.0 + 0.2 * d_sc)

    def _sort_key(item: dict[str, Any]) -> tuple[float, int, float, str, str]:
        has_theme = 1 if str(item.get("primary_theme") or "").strip() else 0
        d_sc = _safe_float(item.get("dragon_action_score"), 0.0)
        return (
            -round(_rank_score(item), 8),
            -has_theme,
            -round(d_sc, 8),
            str(item.get("symbol") or ""),
            str(item.get("strategy") or ""),
        )

    sorted_cands = sorted(candidates, key=_sort_key)
    orders: list[dict[str, Any]] = []
    picked_symbols: set[str] = set(held_symbols)

    for cand in sorted_cands:
        if cur_pos_count >= int(max_positions):
            break
        sym = str(cand.get("symbol") or "").strip()
        if not sym or sym in picked_symbols:
            continue

        close_bfq = float(cand.get("close_bfq") or 0.0)
        atr14_bfq = float(cand.get("atr14_bfq") or 0.0)
        if close_bfq <= 0:
            continue
        if atr14_bfq <= 0:
            atr14_bfq = close_bfq * 0.035

        # 监管异动红线软降仓：单笔风险减半
        veto_code = str(cand.get("dragon_veto_code") or "").upper()
        eff_risk_pct = base_risk_pct * (0.5 if "REGULATORY_REDLINE" in veto_code else 1.0)

        stop_dist = min(float(stop_atr_mult) * atr14_bfq, float(max_stop_pct) * close_bfq)
        if stop_dist <= 1e-6:
            continue

        risk_budget_yuan = account_equity * eff_risk_pct
        shares_by_risk = int(math.floor((risk_budget_yuan / stop_dist) / 100.0)) * 100
        shares_by_single = int(math.floor((max_single_mv / close_bfq) / 100.0)) * 100

        rem_total_mv = max(0.0, max_total_mv - cur_total_mv)
        shares_by_total = int(math.floor((rem_total_mv / close_bfq) / 100.0)) * 100

        th = str(cand.get("primary_theme") or "").strip()
        ind = str(cand.get("industry_name") or "").strip()
        rem_group_mv = max_group_mv
        if th:
            rem_group_mv = min(rem_group_mv, max(0.0, max_group_mv - theme_mv.get(th, 0.0)))
        if ind:
            rem_group_mv = min(rem_group_mv, max(0.0, max_group_mv - ind_mv.get(ind, 0.0)))
        shares_by_group = int(math.floor((rem_group_mv / close_bfq) / 100.0)) * 100

        shares = min(shares_by_risk, shares_by_single, shares_by_total, shares_by_group)
        if shares < 100:
            continue

        planned_mv = shares * close_bfq
        stop_px = round(close_bfq - stop_dist, 2)
        planned_risk_pct = (shares * stop_dist) * 100.0 / account_equity
        planned_weight_pct = planned_mv * 100.0 / account_equity

        bucket = str(cand.get("action_bucket") or "UNMAPPED")
        strat = str(cand.get("strategy") or "")
        role = str(cand.get("dragon_role") or "")
        reason_parts = [p for p in (bucket, strat, role) if p]
        if drawdown_halved:
            reason_parts.append("DD_HALVED")
        if "REGULATORY_REDLINE" in veto_code:
            reason_parts.append("REG_HALF")

        orders.append(
            {
                "order_side": "BUY",
                "priority_rank": len(orders) + 1,
                "symbol": sym,
                "name": str(cand.get("name") or ""),
                "primary_theme": th,
                "industry_name": ind,
                "action_reason": "+".join(reason_parts),
                "shares": int(shares),
                "ref_close_bfq": round(close_bfq, 2),
                "limit_low_bfq": round(close_bfq * (1.0 + float(max_gap_down_pct) / 100.0), 2),
                "limit_high_bfq": round(close_bfq * (1.0 + float(max_gap_up_pct) / 100.0), 2),
                "stop_price_bfq": stop_px,
                "planned_weight_pct": round(planned_weight_pct, 2),
                "planned_risk_pct": round(planned_risk_pct, 3),
                "expected_r": round(float(cand.get("expected_r") or 0.25), 3),
                "strategy": strat,
                "theme_stage_group": str(cand.get("theme_stage_group") or "UNMAPPED"),
                "role_group": str(cand.get("role_group") or normalize_role_group(role)),
            }
        )

        picked_symbols.add(sym)
        cur_pos_count += 1
        cur_total_mv += planned_mv
        if th:
            theme_mv[th] = theme_mv.get(th, 0.0) + planned_mv
        if ind:
            ind_mv[ind] = ind_mv.get(ind, 0.0) + planned_mv

    return orders


def evaluate_open_positions(
    con: duckdb.DuckDBPyConnection,
    as_of_date: str,
    *,
    bt_cfg: dict | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """扫描 portfolio_positions，按除权折算后的不复权价检查 4 条机械出场与保本/领头羊止损上移。

    返回 (exit_and_stop_orders, kept_positions_for_sizing)。
    """
    c = {**DEFAULT_BACKTEST_CFG, **(bt_cfg or {})}
    t_str = str(as_of_date)[:10]
    try:
        pos_df = con.execute("SELECT * FROM portfolio_positions ORDER BY entry_date, symbol").df()
    except Exception:
        return [], []
    if pos_df.empty:
        return [], []

    syms = pos_df["symbol"].tolist()
    ph = ", ".join(["?"] * len(syms))
    px_df = con.execute(
        f"""
        WITH hist AS (
            SELECT
                q.symbol,
                CAST(q.date AS VARCHAR) AS trade_date,
                q.date                  AS raw_date,
                CAST(q.close AS DOUBLE) AS close_qfq,
                CAST(q.high  AS DOUBLE) AS high_qfq,
                CAST(k.close AS DOUBLE) AS close_bfq,
                CAST(k.low   AS DOUBLE) AS low_bfq,
                CAST(q.hfq_factor AS DOUBLE) AS hfq_factor,
                AVG(CAST(q.close AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 9   PRECEDING AND CURRENT ROW) AS ma10_qfq,
                AVG(CAST(q.close AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 19  PRECEDING AND CURRENT ROW) AS ma20_qfq,
                MAX(CAST(q.high  AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS hhv250_qfq
            FROM v_stock_qfq q
            JOIN raw_kline_daily k ON k.symbol = q.symbol AND k.date = q.date
            WHERE q.symbol IN ({ph})
              AND q.date >= CAST(? AS DATE) - INTERVAL 550 DAY
              AND q.date <= CAST(? AS DATE)
        ),
        pos_agg AS (
            SELECT
                p.symbol,
                COUNT(*) FILTER (WHERE h.raw_date > p.entry_date AND h.raw_date <= CAST(? AS DATE)) AS elapsed_bars,
                MAX(h.close_qfq) FILTER (WHERE h.raw_date >= p.entry_date AND h.raw_date <= CAST(? AS DATE)) AS peak_close_qfq
            FROM portfolio_positions p
            LEFT JOIN hist h ON h.symbol = p.symbol
            GROUP BY p.symbol
        ),
        latest AS (
            SELECT * FROM hist
            QUALIFY ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) = 1
        )
        SELECT l.*, a.elapsed_bars, a.peak_close_qfq
        FROM latest l
        LEFT JOIN pos_agg a ON a.symbol = l.symbol
        """,
        [*syms, t_str, t_str, t_str, t_str],
    ).df()
    px_map = {str(r["symbol"]): r for _, r in px_df.iterrows()}

    ebb_themes: set[str] = set()
    try:
        ebb_rows = con.execute(
            "SELECT theme FROM dragon_theme_cycle WHERE trade_date = CAST($1 AS DATE) AND stage = 'EBB'",
            [t_str],
        ).fetchall()
        ebb_themes = {str(r[0]) for r in ebb_rows}
    except Exception:
        pass

    plan_for = _next_weekday(t_str)
    orders: list[dict[str, Any]] = []
    kept_positions: list[dict[str, Any]] = []

    for _, p in pos_df.iterrows():
        sym = str(p["symbol"])
        nm = str(p.get("name") or "")
        th = str(p.get("primary_theme") or "")
        ind = str(p.get("industry_name") or "")
        shares = int(p["shares"])
        entry_px = float(p["entry_price_bfq"])
        entry_fac = float(p.get("entry_hfq_factor") or 1.0)
        cur_stop = float(p["current_stop_bfq"])
        hi_close = float(p["highest_close_bfq"]) if pd.notna(p.get("highest_close_bfq")) else entry_px
        is_leader = bool(p.get("is_leader_mode") or False)

        px = px_map.get(sym)
        if px is None:
            kept_positions.append(
                {"symbol": sym, "primary_theme": th, "industry_name": ind, "market_value": shares * entry_px}
            )
            continue

        close_bfq = float(px["close_bfq"])
        low_bfq = float(px["low_bfq"])
        close_qfq = float(px["close_qfq"])
        today_fac = float(px["hfq_factor"]) if pd.notna(px["hfq_factor"]) and float(px["hfq_factor"]) > 0 else entry_fac

        # 无状态精确计算自入场日以来的交易日数（不依赖手工递增 portfolio_positions.holding_days）
        elapsed = int(px["elapsed_bars"]) if pd.notna(px.get("elapsed_bars")) else int(p.get("holding_days") or 0)
        hold_days = max(elapsed, int(p.get("holding_days") or 0))

        # 持仓期除权除息折算：若复权因子发生变化，把入场价/止损位/历史最高收盘折算至今日不复权口径
        adj_ratio = (entry_fac / today_fac) if (entry_fac > 0 and today_fac > 0) else 1.0
        eff_entry = entry_px * adj_ratio
        eff_stop = cur_stop * adj_ratio
        qfq_to_bfq = (close_bfq / close_qfq) if close_qfq > 0 else 1.0
        peak_from_bars = float(px["peak_close_qfq"]) * qfq_to_bfq if pd.notna(px.get("peak_close_qfq")) else close_bfq
        eff_hi_close = max(hi_close * adj_ratio, peak_from_bars, close_bfq)
        ex_div_tag = " [除权折算]" if abs(adj_ratio - 1.0) > 0.005 else ""

        ma10_bfq = float(px["ma10_qfq"]) * qfq_to_bfq if pd.notna(px["ma10_qfq"]) else np.nan
        ma20_bfq = float(px["ma20_qfq"]) * qfq_to_bfq if pd.notna(px["ma20_qfq"]) else np.nan
        hhv250_bfq = float(px["hhv250_qfq"]) * qfq_to_bfq if pd.notna(px["hhv250_qfq"]) else np.nan

        # 检查是否需要清仓 (SELL)
        # 买入当日（hold_days == 0）全天 low_bfq 可能包含入场前低点，仅以收盘破止损判定，避免早盘低点误杀新仓
        stop_hit = (close_bfq <= eff_stop) if hold_days == 0 else (low_bfq <= eff_stop or close_bfq <= eff_stop)
        sell_reason = ""
        if stop_hit:
            sell_reason = ("BREAKEVEN_STOP" if eff_stop >= eff_entry else "STOP_LOSS") + ex_div_tag
        elif (
            hold_days >= int(c["time_stop_days"])
            and (eff_hi_close / eff_entry - 1.0) < float(c["time_stop_min_peak_pct"])
            and close_bfq <= eff_entry * (1.0 + float(c["time_stop_close_cap_pct"]))
        ):
            sell_reason = "TIME_STOP"
        elif th and th in ebb_themes and np.isfinite(ma10_bfq) and close_bfq < ma10_bfq:
            sell_reason = "CYCLE_EBB_EXIT"
        elif is_leader:
            if (np.isfinite(ma20_bfq) and close_bfq < ma20_bfq) or (
                np.isfinite(hhv250_bfq) and close_bfq < 0.90 * hhv250_bfq
            ):
                sell_reason = "LEADER_TRAILING_EXIT"
        else:
            if hold_days >= 2 and np.isfinite(ma10_bfq) and close_bfq < ma10_bfq:
                sell_reason = "TRAILING_MA10"
            elif hold_days >= int(c["max_hold_days"]):
                sell_reason = "MAX_HOLD"

        if sell_reason:
            _, sell_limit_dn = calc_limit_prices(sym, close_bfq, plan_for)
            sell_low = sell_limit_dn if np.isfinite(sell_limit_dn) else round(close_bfq * 0.90, 2)
            orders.append(
                {
                    "order_side": "SELL",
                    "priority_rank": len([o for o in orders if o["order_side"] == "SELL"]) + 1,
                    "symbol": sym,
                    "name": nm,
                    "primary_theme": th,
                    "action_reason": sell_reason,
                    "shares": shares,
                    "ref_close_bfq": round(close_bfq, 2),
                    "limit_low_bfq": sell_low,
                    "limit_high_bfq": round(close_bfq * 1.02, 2),
                    "stop_price_bfq": round(eff_stop, 2),
                    "planned_weight_pct": 0.0,
                    "planned_risk_pct": 0.0,
                    "expected_r": None,
                }
            )
            continue

        # 未触发清仓 -> 检查是否应上移止损至保本 / 激活领头羊模式
        new_stop = eff_stop
        stop_reason = ""
        if eff_hi_close >= eff_entry * (1.0 + float(c["breakeven_trigger_pct"])):
            be_stop = round(eff_entry * 1.005, 2)
            if be_stop > new_stop + 0.005:
                new_stop = be_stop
                stop_reason = "RAISE_TO_BREAKEVEN" + ex_div_tag
        if not is_leader and hold_days <= 15 and eff_hi_close >= eff_entry * (1.0 + float(c["leader_trigger_pct"])):
            stop_reason = (stop_reason + "+ACTIVATE_LEADER_MODE").lstrip("+")
        elif ex_div_tag and abs(eff_stop - cur_stop) > 0.01:
            stop_reason = "EX_DIV_STOP_ADJUST"

        if stop_reason:
            orders.append(
                {
                    "order_side": "UPDATE_STOP",
                    "priority_rank": len([o for o in orders if o["order_side"] == "UPDATE_STOP"]) + 1,
                    "symbol": sym,
                    "name": nm,
                    "primary_theme": th,
                    "action_reason": stop_reason,
                    "shares": shares,
                    "ref_close_bfq": round(close_bfq, 2),
                    "limit_low_bfq": None,
                    "limit_high_bfq": None,
                    "stop_price_bfq": round(new_stop, 2),
                    "planned_weight_pct": None,
                    "planned_risk_pct": None,
                    "expected_r": None,
                }
            )

        kept_positions.append(
            {"symbol": sym, "primary_theme": th, "industry_name": ind, "market_value": shares * close_bfq}
        )

    return orders, kept_positions


def generate_daily_order_sheet(
    con: duckdb.DuckDBPyConnection,
    as_of_date: str,
    *,
    account_equity: float | None = None,
    live_cfg: dict | None = None,
    bt_cfg: dict | None = None,
    radar_cfg: dict | None = None,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
    persist: bool = True,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """盘后一键生成并幂等落库《次日交易执行指令单》（SELL -> UPDATE_STOP -> BUY）。"""
    lcfg = {**DEFAULT_LIVE_CFG, **(live_cfg or {})}
    bcfg = {**DEFAULT_BACKTEST_CFG, **(bt_cfg or {})}
    rcfg = {**DEFAULT_RADAR_CFG, **(radar_cfg or {})}
    equity = float(account_equity if account_equity is not None else lcfg["account_equity_yuan"])
    t_str = str(as_of_date)[:10]
    plan_for = _next_weekday(t_str)

    register_dragon_views(con, resolve_feed_dir(db_path=db_path, feed_dir=feed_dir))

    # 1. 读取宏观择时雷达状态 + 微观断板情绪
    radar_level = "neutral"
    radar_badge = "🟢 常态多头/震荡区"
    try:
        mb = con.execute("SELECT * FROM market_breadth_daily WHERE trade_date = CAST($1 AS DATE)", [t_str]).df()
        if not mb.empty:
            radar_badge, radar_level, _ = classify_radar_regime(mb.iloc[0], rcfg)
    except Exception:
        pass

    b_cnt = None
    b_ratio = None
    dt_cnt = None
    try:
        srow = con.execute(
            "SELECT break_count, break_risk_ratio, dt_count FROM sentiment_daily WHERE trade_date = CAST($1 AS DATE)",
            [t_str],
        ).fetchone()
        if srow:
            b_cnt, b_ratio, dt_cnt = srow
    except Exception:
        pass

    # 优先直读 dragon_market_mood 当日短线情绪与跌停家数；仅当无当日记录时回退旧的全题材 VETO 倒推 EBB 逻辑
    dragon_mood_stage: str | None = None
    mood_found = False
    try:
        m_row = con.execute(
            """
            SELECT stage, dt_count
            FROM dragon_market_mood
            WHERE trade_date = CAST($1 AS DATE)
            LIMIT 1
            """,
            [t_str],
        ).fetchone()
        if m_row and str(m_row[0] or "").strip():
            dragon_mood_stage = str(m_row[0]).strip().upper()
            mood_found = True
            if m_row[1] is not None and (dt_cnt is None or int(dt_cnt) == 0):
                dt_cnt = int(m_row[1])
    except Exception:
        pass

    if not mood_found:
        try:
            cyc_stat = con.execute(
                """
                SELECT COUNT(*), COUNT(*) FILTER (WHERE action_bucket = 'VETO')
                FROM dragon_theme_cycle
                WHERE trade_date = CAST($1 AS DATE)
                """,
                [t_str],
            ).fetchone()
            if cyc_stat and int(cyc_stat[0] or 0) > 0 and int(cyc_stat[0]) == int(cyc_stat[1] or 0):
                dragon_mood_stage = "EBB"
        except Exception:
            pass

    regime = compute_regime_exposure_cap(
        radar_level,
        break_count=b_cnt,
        break_risk_ratio=b_ratio,
        dt_count=dt_cnt,
        dragon_mood_stage=dragon_mood_stage,
    )
    dd_halved = is_drawdown_halved(
        con, t_str, account_equity=equity, threshold=float(lcfg["drawdown_halve_pct"])
    )
    regime["radar_badge"] = radar_badge
    regime["drawdown_halved"] = dd_halved
    regime["account_equity"] = equity
    regime["as_of_date"] = t_str
    regime["plan_for_date"] = plan_for

    # 2. 存量持仓出场与止损上移扫描
    pos_orders, kept_positions = evaluate_open_positions(con, t_str, bt_cfg=bcfg)

    # 3. 候选新开仓扫描与 ATR 等风险定仓
    buy_orders: list[dict[str, Any]] = []
    whitelist = list(lcfg.get("enabled_strategies") or [])
    if regime["max_total_exposure"] > 0 and regime["unit_risk_pct"] > 0 and whitelist:
        ph_st = ", ".join(["?"] * len(whitelist))
        cand_df = con.execute(
            f"""
            WITH sigs AS (
                SELECT
                    e.symbol, e.name, e.strategy, e.pattern_family,
                    e.primary_theme, COALESCE(e.theme_stage, '') AS theme_stage,
                    e.action_bucket, e.dragon_role,
                    e.dragon_action_score, e.dragon_buyability,
                    e.dragon_is_vetoed, e.dragon_veto_code,
                    e.close_bfq
                FROM v_strategy_signals_enriched e
                WHERE e.trade_date = CAST(? AS DATE)
                  AND e.strategy IN ({ph_st})
                  AND COALESCE(e.dragon_is_vetoed, FALSE) = FALSE
                  AND COALESCE(e.dragon_buyability, '') != 'LIKELY_ONE_WORD'
            ),
            atr_base AS (
                SELECT
                    q.symbol,
                    q.date,
                    CAST(q.high  AS DOUBLE) AS high_qfq,
                    CAST(q.low   AS DOUBLE) AS low_qfq,
                    CAST(q.close AS DOUBLE) AS close_qfq,
                    CAST(k.close AS DOUBLE) AS close_bfq,
                    LAG(CAST(q.close AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date) AS prev_close_qfq
                FROM v_stock_qfq q
                JOIN raw_kline_daily k ON k.symbol = q.symbol AND k.date = q.date
                WHERE q.symbol IN (SELECT DISTINCT symbol FROM sigs)
                  AND q.date >= CAST(? AS DATE) - INTERVAL 45 DAY
                  AND q.date <= CAST(? AS DATE)
                  AND k.volume > 0
            ),
            atr_calc AS (
                SELECT
                    symbol,
                    close_bfq,
                    close_qfq,
                    AVG(
                        GREATEST(
                            high_qfq - low_qfq,
                            ABS(high_qfq - COALESCE(prev_close_qfq, close_qfq)),
                            ABS(low_qfq  - COALESCE(prev_close_qfq, close_qfq))
                        )
                    ) OVER (PARTITION BY symbol ORDER BY date ROWS BETWEEN 13 PRECEDING AND CURRENT ROW) AS atr14_qfq
                FROM atr_base
                QUALIFY date = CAST(? AS DATE)
            )
            SELECT
                s.*,
                COALESCE(a.close_bfq, s.close_bfq) AS eff_close_bfq,
                CASE WHEN a.close_qfq > 0 AND a.atr14_qfq > 0
                     THEN a.atr14_qfq * (a.close_bfq / a.close_qfq)
                     END AS atr14_bfq
            FROM sigs s
            LEFT JOIN atr_calc a ON a.symbol = s.symbol
            ORDER BY s.symbol ASC, s.strategy ASC
            """,
            [t_str, *whitelist, t_str, t_str, t_str],
        ).df()

        # 读取通达信二级行业 + 东财行业回退
        ind_map: dict[str, str] = {}
        try:
            ind_rows = con.execute(
                """
                SELECT bm.stock_symbol, MIN(bi.block_name)
                FROM raw_tdx_blocks_member bm
                JOIN raw_tdx_blocks_info bi ON bi.block_code = bm.block_code
                WHERE bi.block_type = 'tdx_research' AND bi.block_level = 2
                GROUP BY bm.stock_symbol
                """
            ).fetchall()
            for sym, ind_nm in ind_rows:
                ind_map[str(sym)] = str(ind_nm)
        except Exception:
            pass
        try:
            em_rows = con.execute(
                "SELECT symbol, MIN(industry_name) FROM industry_member GROUP BY symbol"
            ).fetchall()
            for sym, ind_nm in em_rows:
                if ind_nm:
                    ind_map.setdefault(str(sym), str(ind_nm))
        except Exception:
            pass

        # 读取 OOS expected_r（确定性优先 price_only 长周期 OOS，缺失时回退 dragon_ab 或默认 0.25）
        exp_r_map: dict[str, float] = {}
        try:
            er_rows = con.execute(
                """
                SELECT strategy, expectancy_r
                FROM strategy_eval_summary
                WHERE split_tag = 'OOS' AND bucket_filter = 'ALL' AND expectancy_r IS NOT NULL
                ORDER BY CASE eval_mode WHEN 'price_only' THEN 0 ELSE 1 END, updated_at DESC, eval_mode ASC, strategy ASC
                """
            ).fetchall()
            for st_name, er_val in er_rows:
                exp_r_map.setdefault(str(st_name), float(er_val))
        except Exception:
            pass

        allow_fam = regime["allow_families"]
        allow_bkt = regime["allow_buckets"]
        freeze_gate = bool(regime.get("freeze_only_ma_vol_or_offense_core", False))
        filtered_cands: list[dict[str, Any]] = []
        for _, r in cand_df.iterrows():
            fam = str(r["pattern_family"])
            bkt = str(r["action_bucket"] or "UNMAPPED")
            role = str(r["dragon_role"] or "")
            strat_k = str(r["strategy"])
            if fam not in allow_fam or bkt not in allow_bkt:
                continue
            # 短线冰点 FREEZE 刹车：仅放行 ma_volume 或 OFFENSE 桶的核心股
            if freeze_gate and not (
                strat_k == "ma_volume"
                or (bkt == "OFFENSE" and role in ("SPACE_DRAGON", "CAPACITY_CORE", "TREND_CORE"))
            ):
                continue
            # 常态区 PROBE 桶仅放行核心/中军回踩
            if (
                regime["regime_level"] == "neutral"
                and bkt == "PROBE"
                and not (fam == "PULLBACK" and role in ("SPACE_DRAGON", "CAPACITY_CORE", "TREND_CORE"))
            ):
                continue
            sym = str(r["symbol"])
            filtered_cands.append(
                {
                    "symbol": sym,
                    "name": str(r["name"] or ""),
                    "strategy": strat_k,
                    "pattern_family": fam,
                    "primary_theme": "" if pd.isna(r["primary_theme"]) else str(r["primary_theme"]),
                    "theme_stage_group": normalize_theme_stage_group(r["theme_stage"]),
                    "role_group": normalize_role_group(role),
                    "industry_name": ind_map.get(sym, ""),
                    "action_bucket": bkt,
                    "dragon_role": role,
                    "dragon_action_score": None if pd.isna(r["dragon_action_score"]) else float(r["dragon_action_score"]),
                    "dragon_veto_code": str(r["dragon_veto_code"] or ""),
                    "close_bfq": float(r["eff_close_bfq"]) if pd.notna(r["eff_close_bfq"]) else 0.0,
                    "atr14_bfq": float(r["atr14_bfq"]) if pd.notna(r["atr14_bfq"]) else 0.0,
                    "expected_r": exp_r_map.get(strat_k, 0.25),
                }
            )

        buy_orders = size_new_candidates(
            filtered_cands,
            account_equity=equity,
            max_total_exposure=float(regime["max_total_exposure"]),
            unit_risk_pct=float(regime["unit_risk_pct"]),
            existing_positions=kept_positions,
            max_positions=int(lcfg["max_positions"]),
            single_stock_cap_pct=float(lcfg["single_stock_cap_pct"]),
            single_theme_cap_pct=float(lcfg["single_theme_cap_pct"]),
            drawdown_halved=dd_halved,
            max_gap_up_pct=float(bcfg["max_gap_up_pct"]),
            max_gap_down_pct=float(bcfg["max_gap_down_pct"]),
            stop_atr_mult=float(bcfg["stop_atr_mult"]),
            max_stop_pct=float(bcfg["max_stop_pct"]),
        )

    all_orders = pos_orders + buy_orders
    cols = [
        "plan_for_date", "as_of_date", "order_side", "priority_rank",
        "symbol", "name", "primary_theme", "action_reason", "shares",
        "ref_close_bfq", "limit_low_bfq", "limit_high_bfq", "stop_price_bfq",
        "planned_weight_pct", "planned_risk_pct", "expected_r",
        "strategy", "theme_stage_group", "role_group",
    ]
    rows_out = []
    for o in all_orders:
        rows_out.append({
            "plan_for_date": plan_for,
            "as_of_date": t_str,
            "strategy": str(o.get("strategy") or ""),
            "theme_stage_group": str(o.get("theme_stage_group") or "UNMAPPED"),
            "role_group": str(o.get("role_group") or "UNMAPPED"),
            **{k: o.get(k) for k in cols if k not in ("plan_for_date", "as_of_date", "strategy", "theme_stage_group", "role_group")},
        })
    orders_df = pd.DataFrame(rows_out, columns=cols)

    if persist:
        from core.db import duckdb_transaction

        with duckdb_transaction(con):
            con.execute("DELETE FROM swing_order_sheet_daily WHERE as_of_date = CAST($1 AS DATE)", [t_str])
            if not orders_df.empty:
                con.register("_order_sheet_df", orders_df)
                try:
                    con.execute("""
                        INSERT INTO swing_order_sheet_daily (
                            plan_for_date, as_of_date, order_side, priority_rank,
                            symbol, name, primary_theme, action_reason, shares,
                            ref_close_bfq, limit_low_bfq, limit_high_bfq, stop_price_bfq,
                            planned_weight_pct, planned_risk_pct, expected_r,
                            strategy, theme_stage_group, role_group
                        )
                        SELECT
                            CAST(plan_for_date AS DATE), CAST(as_of_date AS DATE), order_side, priority_rank,
                            symbol, name, primary_theme, action_reason, shares,
                            ref_close_bfq, limit_low_bfq, limit_high_bfq, stop_price_bfq,
                            planned_weight_pct, planned_risk_pct, expected_r,
                            strategy, theme_stage_group, role_group
                        FROM _order_sheet_df
                    """)
                finally:
                    try:
                        con.unregister("_order_sheet_df")
                    except Exception:
                        pass

    return orders_df, regime
