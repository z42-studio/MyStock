"""A 股 T+1 真实摩擦微观撮合回测与样本外（Walk-Forward）策略淘汰引擎（Phase M3）。

核心撮合不变量（绝不妥协）：
1. T 日盘后产生信号 → T+1 开盘入场；剔除一字涨停（open>=涨停价且low>=涨停价）与 LIKELY_ONE_WORD（计入 unfillable_cnt，绝不计盈利）；
2. 剔除过度高开（gap > +3.5%）与大幅破位低开（gap < -3.0%）（计入 skipped_gap_cnt）；
3. 计提真实双边硬摩擦（单边滑点 10bps + 买佣 2.5bps + 卖佣/印花税 7.5bps，合计 ~0.28%）；
4. 严格遵守 A 股 T+1 交收：T+1 当日禁止任何卖出；所有止损/止盈扫描从 T+2 开始；
5. 核按钮一字跌停顺延计损：触发止损/出场当日若一字跌停封死（open<=跌停价且high<=跌停价），禁止虚假成交，必须顺延至后续第一个开板日按开盘价计入真实亏损；
6. 历史涨跌停精确分段：创业板 (300/301) 2020-08-24 前 10%、之后 20%；科创板 20%；ST 5%；主板 10%。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from pathlib import Path
from typing import Any, Callable, Sequence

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
from core.pit_patch import normalize_code6, register_pit_views, resolve_pit_dir

DEFAULT_BACKTEST_CFG: dict[str, float | int] = {
    "max_gap_up_pct": 3.5,
    "max_gap_down_pct": -3.0,
    "slippage_bps": 10.0,
    "buy_fee_bps": 2.5,
    "sell_fee_bps": 7.5,
    "stop_atr_mult": 2.0,
    "max_stop_pct": 0.07,
    "time_stop_days": 5,
    "time_stop_min_peak_pct": 0.05,
    "time_stop_close_cap_pct": 0.015,
    "breakeven_trigger_pct": 0.12,
    "leader_trigger_pct": 0.20,
    "max_hold_days": 40,
}

_CHINEXT_20PCT_DATE = "2020-08-24"
_LIMIT_EPS = 0.005


def get_limit_pct(symbol: str, trade_date: str, *, is_st: bool = False) -> float:
    """返回指定股票在指定日期的 A 股涨跌停幅度（含创业板 2020-08-24 10%→20% 分界）。"""
    if is_st:
        return 0.05
    c6 = normalize_code6(symbol)
    if c6.startswith(("4", "8", "92")):
        return 0.30
    if c6.startswith(("688", "689")):
        return 0.20
    if c6.startswith(("300", "301")):
        return 0.20 if str(trade_date)[:10] >= _CHINEXT_20PCT_DATE else 0.10
    return 0.10


def calc_limit_prices(
    symbol: str,
    preclose_bfq: float,
    trade_date: str,
    *,
    is_st: bool = False,
) -> tuple[float, float]:
    """按 A 股四舍五入到分规则返回 (limit_up_bfq, limit_down_bfq)。"""
    if preclose_bfq is None or not np.isfinite(preclose_bfq) or preclose_bfq <= 0:
        return np.nan, np.nan
    pct = get_limit_pct(symbol, trade_date, is_st=is_st)
    up = round(float(preclose_bfq) * (1.0 + pct) + 1e-12, 2)
    dn = round(float(preclose_bfq) * (1.0 - pct) + 1e-12, 2)
    return up, dn


def is_one_word_limit_up(open_bfq: float, low_bfq: float, limit_up_bfq: float) -> bool:
    if not (np.isfinite(open_bfq) and np.isfinite(low_bfq) and np.isfinite(limit_up_bfq)):
        return False
    return (open_bfq >= limit_up_bfq - _LIMIT_EPS) and (low_bfq >= limit_up_bfq - _LIMIT_EPS)


def is_one_word_limit_down(open_bfq: float, high_bfq: float, limit_down_bfq: float) -> bool:
    if not (np.isfinite(open_bfq) and np.isfinite(high_bfq) and np.isfinite(limit_down_bfq)):
        return False
    return (open_bfq <= limit_down_bfq + _LIMIT_EPS) and (high_bfq <= limit_down_bfq + _LIMIT_EPS)


@dataclass
class TradeResult:
    signal_date: str
    symbol: str
    strategy: str
    pattern_family: str
    action_bucket: str
    dragon_role: str
    status: str  # 'FILLED' | 'UNFILLABLE' | 'SKIPPED_GAP' | 'NO_DATA'
    entry_date: str | None = None
    exit_date: str | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    init_stop: float | None = None
    exit_reason: str = ""
    hold_days: int = 0
    pnl_pct: float | None = None
    r_multiple: float | None = None
    theme_stage: str = ""


@dataclass(slots=True)
class _BarArrays:
    """单只标的预提取的只读数组视图（避免每条信号重复做 DataFrame 列转换与字符串切片）。"""

    dates: list[str]
    o_qfq: np.ndarray
    h_qfq: np.ndarray
    l_qfq: np.ndarray
    c_qfq: np.ndarray
    o_bfq: np.ndarray
    h_bfq: np.ndarray
    l_bfq: np.ndarray
    pre_bfq: np.ndarray
    atr14: np.ndarray
    ma10: np.ndarray
    ma20: np.ndarray
    hhv250: np.ndarray


def _bars_df_to_arrays(bars: pd.DataFrame) -> _BarArrays:
    return _BarArrays(
        dates=[str(d)[:10] for d in bars["trade_date"].tolist()],
        o_qfq=bars["open_qfq"].to_numpy(dtype=float, copy=False),
        h_qfq=bars["high_qfq"].to_numpy(dtype=float, copy=False),
        l_qfq=bars["low_qfq"].to_numpy(dtype=float, copy=False),
        c_qfq=bars["close_qfq"].to_numpy(dtype=float, copy=False),
        o_bfq=bars["open_bfq"].to_numpy(dtype=float, copy=False),
        h_bfq=bars["high_bfq"].to_numpy(dtype=float, copy=False),
        l_bfq=bars["low_bfq"].to_numpy(dtype=float, copy=False),
        pre_bfq=bars["preclose_bfq"].to_numpy(dtype=float, copy=False),
        atr14=bars["atr14_qfq"].to_numpy(dtype=float, copy=False),
        ma10=bars["ma10_qfq"].to_numpy(dtype=float, copy=False),
        ma20=bars["ma20_qfq"].to_numpy(dtype=float, copy=False),
        hhv250=bars["hhv250_qfq"].to_numpy(dtype=float, copy=False),
    )


def _simulate_from_arrays(
    arr: _BarArrays,
    signal_idx: int,
    *,
    symbol: str,
    strategy: str,
    action_bucket: str = "UNMAPPED",
    dragon_role: str = "",
    dragon_buyability: str = "",
    primary_theme: str | None = None,
    ebb_dates_for_theme: set[str] | None = None,
    st_dates_for_symbol: set[str] | None = None,
    cfg: dict | None = None,
) -> TradeResult:
    """在预提取数组上执行单笔信号的严格 A 股 T+1 微观撮合与 4 条机械出场模拟。"""
    c = DEFAULT_BACKTEST_CFG if cfg is None else {**DEFAULT_BACKTEST_CFG, **cfg}
    family = get_pattern_family(strategy)
    dates = arr.dates
    n = len(dates)
    # 至少需要 T+1（入场）与 T+2（A股 T+1 最早合法卖出日），避免末尾数据伪造当日 T+1 平仓
    if signal_idx < 0 or signal_idx + 2 >= n:
        return TradeResult(
            signal_date=dates[signal_idx] if 0 <= signal_idx < n else "",
            symbol=symbol,
            strategy=strategy,
            pattern_family=family,
            action_bucket=action_bucket,
            dragon_role=dragon_role,
            status="NO_DATA",
        )

    o_qfq = arr.o_qfq
    h_qfq = arr.h_qfq
    l_qfq = arr.l_qfq
    c_qfq = arr.c_qfq
    o_bfq = arr.o_bfq
    h_bfq = arr.h_bfq
    l_bfq = arr.l_bfq
    pre_bfq = arr.pre_bfq
    atr14 = arr.atr14
    ma10 = arr.ma10
    ma20 = arr.ma20
    hhv250 = arr.hhv250

    isfinite = math.isfinite
    sig_date = dates[signal_idx]
    t1_idx = signal_idx + 1
    t1_date = dates[t1_idx]
    st_set = st_dates_for_symbol
    ebb_set = ebb_dates_for_theme

    # 1. 入场撮合（T+1 开盘）：剔除一字涨停 & LIKELY_ONE_WORD
    is_st_t1 = (t1_date in st_set) if st_set else False
    lu_t1, _ = calc_limit_prices(symbol, float(pre_bfq[t1_idx]), t1_date, is_st=is_st_t1)
    if (dragon_buyability and dragon_buyability.upper() == "LIKELY_ONE_WORD") or is_one_word_limit_up(
        float(o_bfq[t1_idx]), float(l_bfq[t1_idx]), lu_t1
    ):
        return TradeResult(
            signal_date=sig_date,
            symbol=symbol,
            strategy=strategy,
            pattern_family=family,
            action_bucket=action_bucket,
            dragon_role=dragon_role,
            status="UNFILLABLE",
            exit_reason="ONE_WORD_LIMIT_UP",
        )

    close_t = float(c_qfq[signal_idx])
    open_t1 = float(o_qfq[t1_idx])
    if not (isfinite(close_t) and close_t > 0.0 and isfinite(open_t1) and open_t1 > 0.0):
        return TradeResult(
            signal_date=sig_date,
            symbol=symbol,
            strategy=strategy,
            pattern_family=family,
            action_bucket=action_bucket,
            dragon_role=dragon_role,
            status="NO_DATA",
        )

    # 跳空超界过滤
    max_gap_up = float(c["max_gap_up_pct"])
    max_gap_dn = float(c["max_gap_down_pct"])
    gap_pct = (open_t1 / close_t - 1.0) * 100.0
    if gap_pct > max_gap_up or gap_pct < max_gap_dn:
        return TradeResult(
            signal_date=sig_date,
            symbol=symbol,
            strategy=strategy,
            pattern_family=family,
            action_bucket=action_bucket,
            dragon_role=dragon_role,
            status="SKIPPED_GAP",
            exit_reason=f"GAP_{gap_pct:+.1f}%",
        )

    # 按 T+1 开盘 + 滑点 + 买佣成交
    slip_bps = float(c["slippage_bps"])
    buy_cost_mult = 1.0 + (slip_bps + float(c["buy_fee_bps"])) / 10000.0
    sell_cost_mult = 1.0 - (slip_bps + float(c["sell_fee_bps"])) / 10000.0
    entry_px = open_t1 * buy_cost_mult

    # 严格取 T 日（信号日收盘）的 ATR14，绝不偷看 T+1 收盘
    atr_t = float(atr14[signal_idx])
    if not isfinite(atr_t) or atr_t <= 0.0:
        atr_t = open_t1 * 0.035
    init_stop = max(
        open_t1 - float(c["stop_atr_mult"]) * atr_t,
        open_t1 * (1.0 - float(c["max_stop_pct"])),
    )
    risk_1r = max(entry_px - init_stop, entry_px * 0.01)

    breakeven_lvl = open_t1 * (1.0 + float(c["breakeven_trigger_pct"]))
    breakeven_stop = open_t1 * 1.005
    leader_lvl = open_t1 * (1.0 + float(c["leader_trigger_pct"]))
    time_stop_days = int(c["time_stop_days"])
    time_stop_min_peak = float(c["time_stop_min_peak_pct"])
    time_stop_close_cap = open_t1 * (1.0 + float(c["time_stop_close_cap_pct"]))
    max_hold_days = int(c["max_hold_days"])

    current_stop = init_stop
    # T+1 当日严格锁仓不可卖出；收盘后更新最高价基准
    c_t1 = float(c_qfq[t1_idx])
    h_t1 = float(h_qfq[t1_idx])
    highest_close = c_t1 if isfinite(c_t1) else open_t1
    highest_high = h_t1 if isfinite(h_t1) else open_t1
    is_leader_mode = False
    pending_exit_reason: str | None = None

    exit_idx: int | None = None
    exit_px: float | None = None
    exit_reason = ""
    has_theme_ebb = bool(primary_theme and ebb_set)

    # 2. 从 T+2 开始逐日扫描 4 条机械出场规则
    for k in range(t1_idx + 1, n):
        dk = dates[k]
        hold_days = k - t1_idx
        is_st_k = (dk in st_set) if st_set else False
        _, ld_k = calc_limit_prices(symbol, float(pre_bfq[k]), dk, is_st=is_st_k)
        ld_sealed = is_one_word_limit_down(float(o_bfq[k]), float(h_bfq[k]), ld_k)

        # 2a. 处理前一日收盘触发（或前日跌停顺延）的次日开盘出场指令
        if pending_exit_reason is not None:
            if ld_sealed:
                # 核按钮一字跌停封死：禁止成交，继续顺延到下一个开板日
                continue
            exit_idx = k
            exit_px = float(o_qfq[k]) * sell_cost_mult
            exit_reason = pending_exit_reason
            break

        # 2b. 规则 1：空间硬止损 / 保本止损（盘中低点触及即判定）
        lk = float(l_qfq[k])
        if isfinite(lk) and lk <= current_stop:
            if ld_sealed:
                pending_exit_reason = "STOP_LOSS_DEFERRED_LD"
                continue
            ok = float(o_qfq[k])
            raw_exit = ok if ok < current_stop else current_stop
            exit_idx = k
            exit_px = raw_exit * sell_cost_mult
            exit_reason = "BREAKEVEN_STOP" if current_stop >= open_t1 else "STOP_LOSS"
            break

        # 2c. 盘后更新持仓状态（最高收盘 / 保本推进 / 领头羊宽幅模式）
        ck = float(c_qfq[k])
        ck_fin = isfinite(ck)
        if ck_fin and ck > highest_close:
            highest_close = ck
        hk = float(h_qfq[k])
        if isfinite(hk) and hk > highest_high:
            highest_high = hk

        if highest_close >= breakeven_lvl and breakeven_stop > current_stop:
            current_stop = breakeven_stop
        if not is_leader_mode and hold_days <= 15 and highest_close >= leader_lvl:
            is_leader_mode = True

        # 2d. 规则 2：时间止损（持有满 5 个交易日起收盘检查，与实盘 evaluate_open_positions 口径一致）
        if (
            hold_days >= time_stop_days
            and (highest_high / open_t1 - 1.0) < time_stop_min_peak
            and ck_fin
            and ck <= time_stop_close_cap
        ):
            pending_exit_reason = "TIME_STOP"
            continue

        # 2e. 规则 3：题材退潮抢跑（所属主线 EBB 且破 MA10）
        if has_theme_ebb and (dk in ebb_set) and ck_fin:  # type: ignore[operator]
            m10k = float(ma10[k])
            if isfinite(m10k) and ck < m10k:
                pending_exit_reason = "CYCLE_EBB_EXIT"
                continue

        # 2f. 规则 4：移动止盈（领头羊宽幅锁仓 vs 普通 MA10）
        if is_leader_mode:
            if ck_fin:
                m20k = float(ma20[k])
                hhvk = float(hhv250[k])
                if (isfinite(m20k) and ck < m20k) or (isfinite(hhvk) and ck < 0.90 * hhvk):
                    pending_exit_reason = "LEADER_TRAILING_EXIT"
                    continue
        else:
            if hold_days >= 2 and ck_fin:
                m10k = float(ma10[k])
                if isfinite(m10k) and ck < m10k:
                    pending_exit_reason = "TRAILING_MA10"
                    continue
            if hold_days >= max_hold_days:
                pending_exit_reason = "MAX_HOLD"
                continue

    # 若扫描到数据末尾仍未触发平仓，按最后一根有效收盘价盯市结算
    if exit_idx is None:
        exit_idx = n - 1
        exit_px = float(c_qfq[exit_idx]) * sell_cost_mult
        exit_reason = pending_exit_reason or "END_OF_DATA"

    pnl_pct = (exit_px / entry_px - 1.0) * 100.0
    r_mult = (exit_px - entry_px) / risk_1r
    return TradeResult(
        signal_date=sig_date,
        symbol=symbol,
        strategy=strategy,
        pattern_family=family,
        action_bucket=action_bucket,
        dragon_role=dragon_role,
        status="FILLED",
        entry_date=t1_date,
        exit_date=dates[exit_idx],
        entry_price=round(entry_px, 4),
        exit_price=round(exit_px, 4),
        init_stop=round(init_stop, 4),
        exit_reason=exit_reason,
        hold_days=int(exit_idx - t1_idx),
        pnl_pct=round(pnl_pct, 2),
        r_multiple=round(r_mult, 3),
    )


def simulate_single_trade(
    bars: pd.DataFrame,
    signal_idx: int,
    *,
    symbol: str,
    strategy: str,
    action_bucket: str = "UNMAPPED",
    dragon_role: str = "",
    dragon_buyability: str = "",
    primary_theme: str | None = None,
    ebb_dates_for_theme: set[str] | None = None,
    st_dates_for_symbol: set[str] | None = None,
    cfg: dict | None = None,
) -> TradeResult:
    """对单笔信号执行严格 A 股 T+1 微观撮合与 4 条机械出场模拟。

    bars 必须按 trade_date 升序排列，至少包含列：
    trade_date, open_qfq, high_qfq, low_qfq, close_qfq,
    open_bfq, high_bfq, low_bfq, close_bfq, preclose_bfq,
    atr14_qfq, ma10_qfq, ma20_qfq, hhv250_qfq
    """
    return _simulate_from_arrays(
        _bars_df_to_arrays(bars),
        signal_idx,
        symbol=symbol,
        strategy=strategy,
        action_bucket=action_bucket,
        dragon_role=dragon_role,
        dragon_buyability=dragon_buyability,
        primary_theme=primary_theme,
        ebb_dates_for_theme=ebb_dates_for_theme,
        st_dates_for_symbol=st_dates_for_symbol,
        cfg=cfg,
    )


def summarize_trade_results(
    trades: list[TradeResult],
    *,
    eval_mode: str = "price_only",
    split_tag: str = "ALL",
    split_date: str | None = None,
) -> pd.DataFrame:
    """按 (strategy, pattern_family, bucket_filter) 聚合回测核心指标（含 Expectancy R）。"""
    cols = [
        "eval_mode", "split_tag", "strategy", "pattern_family", "bucket_filter",
        "signals_cnt", "filled_trades", "unfillable_cnt", "unfillable_rate_pct",
        "skipped_gap_cnt", "win_rate_pct", "payoff_ratio", "expectancy_r",
        "max_consec_losses", "avg_hold_days", "split_date",
    ]
    if not trades:
        return pd.DataFrame(columns=cols)

    df = pd.DataFrame([t.__dict__ for t in trades])
    rows: list[dict[str, Any]] = []

    bucket_slices = [
        ("ALL", df),
        ("OFFENSE", df[df["action_bucket"] == "OFFENSE"]),
        (
            "OFFENSE_CORE",
            df[
                (df["action_bucket"] == "OFFENSE")
                & (df["dragon_role"].isin(["SPACE_DRAGON", "CAPACITY_CORE", "TREND_CORE"]))
            ],
        ),
        ("PROBE", df[df["action_bucket"] == "PROBE"]),
        ("VETO", df[df["action_bucket"] == "VETO"]),
    ]

    for b_label, sub_b in bucket_slices:
        if sub_b.empty:
            continue
        if eval_mode == "price_only" and b_label != "ALL":
            continue
        for (strat, fam), grp in sub_b.groupby(["strategy", "pattern_family"], sort=True):
            sig_cnt = int(len(grp))
            unfill = int((grp["status"] == "UNFILLABLE").sum())
            skip_gap = int((grp["status"] == "SKIPPED_GAP").sum())
            filled = grp[grp["status"] == "FILLED"].sort_values(["signal_date", "symbol"])
            n_fill = int(len(filled))
            if n_fill > 0:
                rs = filled["r_multiple"].dropna().to_numpy(dtype=float)
                wins = rs[rs > 0]
                losses = rs[rs <= 0]
                win_rate = float((rs > 0).mean() * 100.0) if len(rs) else None
                avg_win = float(wins.mean()) if len(wins) else 0.0
                avg_loss = abs(float(losses.mean())) if len(losses) else 0.0
                payoff = round(avg_win / avg_loss, 2) if avg_loss > 1e-9 else (round(avg_win, 2) if avg_win > 0 else 0.0)
                exp_r = round(float(rs.mean()), 3) if len(rs) else None
                # 最大连续亏损笔数
                max_cl = 0
                cur_cl = 0
                for rv in rs:
                    if rv <= 0:
                        cur_cl += 1
                        max_cl = max(max_cl, cur_cl)
                    else:
                        cur_cl = 0
                avg_hold = round(float(filled["hold_days"].mean()), 1)
            else:
                win_rate = None
                payoff = None
                exp_r = None
                max_cl = 0
                avg_hold = None

            rows.append(
                {
                    "eval_mode": eval_mode,
                    "split_tag": split_tag,
                    "strategy": str(strat),
                    "pattern_family": str(fam),
                    "bucket_filter": b_label,
                    "signals_cnt": sig_cnt,
                    "filled_trades": n_fill,
                    "unfillable_cnt": unfill,
                    "unfillable_rate_pct": round(unfill * 100.0 / sig_cnt, 1) if sig_cnt else 0.0,
                    "skipped_gap_cnt": skip_gap,
                    "win_rate_pct": round(win_rate, 1) if win_rate is not None else None,
                    "payoff_ratio": payoff,
                    "expectancy_r": exp_r,
                    "max_consec_losses": int(max_cl),
                    "avg_hold_days": avg_hold,
                    "split_date": split_date,
                }
            )
    return pd.DataFrame(rows, columns=cols)


def select_whitelist_strategies(
    eval_df: pd.DataFrame,
    *,
    min_oos_r: float = 0.20,
    min_trades: int = 10,
    max_per_family: int = 2,
    bucket_filter: str = "ALL",
) -> list[str]:
    """按硬淘汰红线（OOS Expectancy R >= +0.20R、样本充足、每形态族 Top 1~2）筛选实盘白名单策略。"""
    if eval_df.empty:
        return []
    sub = eval_df[
        (eval_df["split_tag"] == "OOS")
        & (eval_df["bucket_filter"] == bucket_filter)
        & (eval_df["filled_trades"] >= int(min_trades))
        & (eval_df["expectancy_r"].notna())
        & (eval_df["expectancy_r"] >= float(min_oos_r))
    ].copy()
    if sub.empty:
        return []
    sub = sub.sort_values(
        ["pattern_family", "expectancy_r", "filled_trades", "strategy"],
        ascending=[True, False, False, True],
    )
    picked: list[str] = []
    for _fam, grp in sub.groupby("pattern_family", sort=True):
        picked.extend(grp.head(int(max_per_family))["strategy"].tolist())
    return picked


def summarize_attribution_3d(
    trades: list[TradeResult],
    *,
    eval_mode: str,
    split_tag: str,
    split_date: str,
) -> pd.DataFrame:
    """按 (strategy, theme_stage_group, role_group) 三维场景聚合已成交样本的胜率/盈亏比/期望 R。"""
    cols = [
        "eval_mode", "split_tag", "strategy", "theme_stage_group", "role_group",
        "filled_trades", "win_rate_pct", "payoff_ratio", "expectancy_r",
        "avg_hold_days", "split_date",
    ]
    if not trades:
        return pd.DataFrame(columns=cols)

    recs = []
    for t in trades:
        if t.status != "FILLED" or t.r_multiple is None or not math.isfinite(float(t.r_multiple)):
            continue
        recs.append(
            {
                "strategy": str(t.strategy),
                "theme_stage_group": normalize_theme_stage_group(t.theme_stage),
                "role_group": normalize_role_group(t.dragon_role),
                "r_multiple": float(t.r_multiple),
                "hold_days": int(t.hold_days),
            }
        )
    if not recs:
        return pd.DataFrame(columns=cols)

    df = pd.DataFrame(recs)
    rows: list[dict[str, Any]] = []
    for (strat, stg_grp, role_grp), grp in df.groupby(
        ["strategy", "theme_stage_group", "role_group"], sort=True
    ):
        rs = grp["r_multiple"].to_numpy(dtype=float)
        n_fill = len(rs)
        wins = rs[rs > 0]
        losses = rs[rs <= 0]
        win_rate = round(float(len(wins) * 100.0 / n_fill), 1)
        avg_win = float(np.mean(wins)) if len(wins) else 0.0
        avg_loss = float(np.mean(np.abs(losses))) if len(losses) else 0.0
        payoff = round(avg_win / avg_loss, 2) if avg_loss > 1e-9 else (round(avg_win, 2) if avg_win > 0 else 0.0)
        exp_r = round(float(np.mean(rs)), 3)
        avg_hold = round(float(grp["hold_days"].mean()), 1)
        rows.append(
            {
                "eval_mode": eval_mode,
                "split_tag": split_tag,
                "strategy": str(strat),
                "theme_stage_group": str(stg_grp),
                "role_group": str(role_grp),
                "filled_trades": int(n_fill),
                "win_rate_pct": win_rate,
                "payoff_ratio": payoff,
                "expectancy_r": exp_r,
                "avg_hold_days": avg_hold,
                "split_date": split_date,
            }
        )
    return pd.DataFrame(rows, columns=cols)


def run_walk_forward_backtest(
    con: duckdb.DuckDBPyConnection,
    *,
    split_date: str = "2026-01-01",
    start_date: str | None = None,
    end_date: str | None = None,
    mode: str = "price_only",
    strategies: list[str] | None = None,
    cfg: dict | None = None,
    db_path: str | Path | None = None,
    feed_dir: str | Path | None = None,
    pit_dir: str | Path | None = None,
    dedup_holding_overlap: bool = True,
    save_summary: bool = False,
    progress_cb: Callable[[float, str], None] | None = None,
    use_regime_gate: bool = False,
    weak_market_strategies: Sequence[str] = ("ma_volume",),
    radar_cfg: dict | None = None,
) -> tuple[pd.DataFrame, list[TradeResult]]:
    """从 DuckDB 加载信号与日线，执行双模式（price_only / dragon_ab）Walk-Forward 真实摩擦回测。"""
    def _report(frac: float, msg: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(max(0.0, min(1.0, float(frac))), msg)
            except Exception:
                pass

    effective_mode = f"{mode}_gated" if use_regime_gate else mode
    weak_set = {str(s).strip() for s in (weak_market_strategies or ()) if str(s).strip()}

    _report(0.03, "正在初始化视图并加载历史策略信号...")
    register_dragon_views(con, resolve_feed_dir(db_path=db_path, feed_dir=feed_dir))
    register_pit_views(con, resolve_pit_dir(db_path=db_path, pit_dir=pit_dir))

    eff_start = start_date
    eff_end = end_date
    if mode == "dragon_ab":
        row = con.execute(
            "SELECT CAST(MIN(trade_date) AS VARCHAR), CAST(MAX(trade_date) AS VARCHAR) FROM dragon_theme_cycle"
        ).fetchone()
        if not row or not row[0]:
            _report(1.0, "未检测到 Dragon Feed 周期数据")
            return pd.DataFrame(), []
        eff_start = max(eff_start, str(row[0])[:10]) if eff_start else str(row[0])[:10]
        eff_end = min(eff_end, str(row[1])[:10]) if eff_end else str(row[1])[:10]

    clauses = ["1 = 1"]
    params: list[Any] = []
    if eff_start:
        clauses.append("trade_date >= CAST(? AS DATE)")
        params.append(eff_start)
    if eff_end:
        clauses.append("trade_date <= CAST(? AS DATE)")
        params.append(eff_end)
    if strategies:
        ph = ", ".join(["?"] * len(strategies))
        clauses.append(f"strategy IN ({ph})")
        params.extend(strategies)

    # 纯量价基线（price_only）不混入上游 dragon_is_vetoed 过滤，避免 IS/OOS 跨时间段口径污染
    if mode == "dragon_ab":
        clauses.append("COALESCE(dragon_is_vetoed, FALSE) = FALSE")

    sig_df = con.execute(
        f"""
        SELECT
            CAST(trade_date AS VARCHAR) AS trade_date,
            symbol,
            strategy,
            primary_theme,
            COALESCE(theme_stage, '')           AS theme_stage,
            COALESCE(action_bucket, 'UNMAPPED') AS action_bucket,
            COALESCE(dragon_role, '')           AS dragon_role,
            COALESCE(dragon_buyability, '')     AS dragon_buyability
        FROM v_strategy_signals_enriched
        WHERE {' AND '.join(clauses)}
        ORDER BY symbol, strategy, trade_date
        """,
        params,
    ).df()
    def _ensure_attr3d_table() -> None:
        con.execute("""
            CREATE TABLE IF NOT EXISTS strategy_eval_attribution_3d (
                eval_mode           VARCHAR NOT NULL,
                split_tag           VARCHAR NOT NULL,
                strategy            VARCHAR NOT NULL,
                theme_stage_group   VARCHAR NOT NULL,
                role_group          VARCHAR NOT NULL,
                filled_trades       INTEGER,
                win_rate_pct        DOUBLE,
                payoff_ratio        DOUBLE,
                expectancy_r        DOUBLE,
                avg_hold_days       DOUBLE,
                split_date          DATE,
                updated_at          TIMESTAMP,
                PRIMARY KEY (eval_mode, split_tag, strategy, theme_stage_group, role_group)
            )
        """)

    def _clear_eval_scope() -> None:
        if strategies:
            ph_s = ", ".join(["?"] * len(strategies))
            con.execute(
                f"DELETE FROM strategy_eval_summary WHERE eval_mode = ? AND strategy IN ({ph_s})",
                [effective_mode, *strategies],
            )
            if mode == "dragon_ab":
                con.execute(
                    f"DELETE FROM strategy_eval_attribution_3d WHERE eval_mode = ? AND strategy IN ({ph_s})",
                    [effective_mode, *strategies],
                )
        else:
            con.execute("DELETE FROM strategy_eval_summary WHERE eval_mode = ?", [effective_mode])
            if mode == "dragon_ab":
                con.execute("DELETE FROM strategy_eval_attribution_3d WHERE eval_mode = ?", [effective_mode])

    if sig_df.empty:
        if save_summary:
            from core.db import duckdb_transaction
            if mode == "dragon_ab":
                _ensure_attr3d_table()
            with duckdb_transaction(con):
                _clear_eval_scope()
        _report(1.0, "无满足条件的信号")
        return pd.DataFrame(), []

    # 可选：中线牛熊开关（classify_radar_regime）按 trade_date 过滤信号
    if use_regime_gate:
        rcfg = {**DEFAULT_RADAR_CFG, **(radar_cfg or {})}
        radar_level_by_date: dict[str, str] = {}
        try:
            mb_df = con.execute("SELECT * FROM market_breadth_daily ORDER BY trade_date").df()
            if not mb_df.empty:
                for _, mb_row in mb_df.iterrows():
                    d_key = str(mb_row["trade_date"])[:10]
                    _, r_lvl, _ = classify_radar_regime(mb_row, rcfg)
                    radar_level_by_date[d_key] = str(r_lvl)
        except Exception:
            radar_level_by_date = {}

        if not radar_level_by_date:
            _report(1.0, "market_breadth_daily 为空，无法启用中线牛熊开关")
            return pd.DataFrame(), []

        keep_mask: list[bool] = []
        for r in sig_df.itertuples(index=False):
            td_k = str(r.trade_date)[:10]
            lvl = radar_level_by_date.get(td_k, "neutral")
            if lvl == "extreme_hot":
                keep_mask.append(False)
            elif lvl == "overheat":
                keep_mask.append(get_pattern_family(str(r.strategy)) == "PULLBACK")
            elif lvl in ("low", "extreme_low"):
                keep_mask.append(str(r.strategy) in weak_set)
            else:
                keep_mask.append(True)
        sig_df = sig_df.loc[keep_mask].reset_index(drop=True)
        if sig_df.empty:
            if save_summary:
                from core.db import duckdb_transaction
                if mode == "dragon_ab":
                    _ensure_attr3d_table()
                with duckdb_transaction(con):
                    _clear_eval_scope()
            _report(1.0, "启用中线牛熊开关后无放行信号")
            return pd.DataFrame(), []

    uniq_syms = sorted(sig_df["symbol"].unique().tolist())
    n_syms = len(uniq_syms)
    n_sigs_total = len(sig_df)
    _report(0.10, f"已加载 {n_sigs_total:,} 条信号（涉及 {n_syms:,} 只标的），正在预加载日线与指标...")

    # 预加载题材 EBB 退潮日集合
    ebb_map: dict[str, set[str]] = {}
    try:
        ebb_rows = con.execute(
            "SELECT theme, CAST(trade_date AS VARCHAR) FROM dragon_theme_cycle WHERE stage = 'EBB'"
        ).fetchall()
        for th, dt_s in ebb_rows:
            ebb_map.setdefault(str(th), set()).add(str(dt_s)[:10])
    except Exception:
        pass

    # 预加载 PIT ST 区间
    pit_st_map: dict[str, list[tuple[str, str]]] = {}
    try:
        st_rows = con.execute(
            "SELECT code6, CAST(st_start AS VARCHAR), CAST(COALESCE(st_end, DATE '2099-12-31') AS VARCHAR) FROM v_pit_st_intervals"
        ).fetchall()
        for c6, s_d, e_d in st_rows:
            pit_st_map.setdefault(str(c6), []).append((str(s_d)[:10], str(e_d)[:10]))
    except Exception:
        pass

    # 仅加载涉及标的的日线 + 预计算 ATR14/MA10/MA20/HHV250（550 自然日覆盖停牌后的完整 250 交易日）
    # 用临时表 JOIN 替代数千个占位符 IN (...)，并把日期下界显式下推到 k/b 表
    min_sig_d = str(sig_df["trade_date"].min())[:10]
    con.register("_bt_syms", pd.DataFrame({"symbol": uniq_syms}))
    try:
        bars_df = con.execute(
            """
            WITH base AS (
                SELECT
                    q.symbol,
                    CAST(q.date AS VARCHAR) AS trade_date,
                    CAST(q.open  AS DOUBLE) AS open_qfq,
                    CAST(q.high  AS DOUBLE) AS high_qfq,
                    CAST(q.low   AS DOUBLE) AS low_qfq,
                    CAST(q.close AS DOUBLE) AS close_qfq,
                    CAST(k.open  AS DOUBLE) AS open_bfq,
                    CAST(k.high  AS DOUBLE) AS high_bfq,
                    CAST(k.low   AS DOUBLE) AS low_bfq,
                    CAST(k.close AS DOUBLE) AS close_bfq,
                    CAST(b.preclose AS DOUBLE) AS preclose_bfq,
                    LAG(CAST(q.close AS DOUBLE)) OVER (PARTITION BY q.symbol ORDER BY q.date) AS prev_close_qfq
                FROM v_stock_qfq q
                JOIN _bt_syms        bs ON bs.symbol = q.symbol
                JOIN raw_kline_daily k  ON k.symbol = q.symbol AND k.date = q.date
                JOIN raw_basic_daily b  ON b.symbol = q.symbol AND b.date = q.date
                WHERE q.date >= CAST(? AS DATE) - INTERVAL 550 DAY
                  AND k.date >= CAST(? AS DATE) - INTERVAL 550 DAY
                  AND b.date >= CAST(? AS DATE) - INTERVAL 550 DAY
                  AND k.volume > 0
            ),
            tr_cte AS (
                SELECT
                    *,
                    GREATEST(
                        high_qfq - low_qfq,
                        ABS(high_qfq - COALESCE(prev_close_qfq, close_qfq)),
                        ABS(low_qfq  - COALESCE(prev_close_qfq, close_qfq))
                    ) AS tr_qfq
                FROM base
            )
            SELECT
                symbol, trade_date,
                open_qfq, high_qfq, low_qfq, close_qfq,
                open_bfq, high_bfq, low_bfq, close_bfq, preclose_bfq,
                AVG(tr_qfq)    OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 13  PRECEDING AND CURRENT ROW) AS atr14_qfq,
                AVG(close_qfq) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 9   PRECEDING AND CURRENT ROW) AS ma10_qfq,
                AVG(close_qfq) OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 19  PRECEDING AND CURRENT ROW) AS ma20_qfq,
                MAX(high_qfq)  OVER (PARTITION BY symbol ORDER BY trade_date ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS hhv250_qfq
            FROM tr_cte
            ORDER BY symbol, trade_date
            """,
            [min_sig_d, min_sig_d, min_sig_d],
        ).df()
    finally:
        try:
            con.unregister("_bt_syms")
        except Exception:
            pass

    _report(0.32, f"日线加载完成（{len(bars_df):,} 根 K 线），正在按标的切片并执行 T+1 微观撮合...")

    # 一次性提取整表数组并按已排序的 symbol 边界切片，彻底消除每条信号重复做 DataFrame/字符串转换
    arrays_by_sym: dict[str, _BarArrays] = {}
    if not bars_df.empty:
        sym_col = bars_df["symbol"].to_numpy()
        dates_all = [str(d)[:10] for d in bars_df["trade_date"].tolist()]
        o_qfq_all = bars_df["open_qfq"].to_numpy(dtype=float, copy=False)
        h_qfq_all = bars_df["high_qfq"].to_numpy(dtype=float, copy=False)
        l_qfq_all = bars_df["low_qfq"].to_numpy(dtype=float, copy=False)
        c_qfq_all = bars_df["close_qfq"].to_numpy(dtype=float, copy=False)
        o_bfq_all = bars_df["open_bfq"].to_numpy(dtype=float, copy=False)
        h_bfq_all = bars_df["high_bfq"].to_numpy(dtype=float, copy=False)
        l_bfq_all = bars_df["low_bfq"].to_numpy(dtype=float, copy=False)
        pre_bfq_all = bars_df["preclose_bfq"].to_numpy(dtype=float, copy=False)
        atr14_all = bars_df["atr14_qfq"].to_numpy(dtype=float, copy=False)
        ma10_all = bars_df["ma10_qfq"].to_numpy(dtype=float, copy=False)
        ma20_all = bars_df["ma20_qfq"].to_numpy(dtype=float, copy=False)
        hhv250_all = bars_df["hhv250_qfq"].to_numpy(dtype=float, copy=False)

        n_bars_total = len(sym_col)
        change_idx = np.flatnonzero(sym_col[1:] != sym_col[:-1]) + 1
        starts = np.concatenate(([0], change_idx))
        ends = np.concatenate((change_idx, [n_bars_total]))
        for s_i, e_i in zip(starts, ends):
            sym_k = str(sym_col[s_i])
            arrays_by_sym[sym_k] = _BarArrays(
                dates=dates_all[s_i:e_i],
                o_qfq=o_qfq_all[s_i:e_i],
                h_qfq=h_qfq_all[s_i:e_i],
                l_qfq=l_qfq_all[s_i:e_i],
                c_qfq=c_qfq_all[s_i:e_i],
                o_bfq=o_bfq_all[s_i:e_i],
                h_bfq=h_bfq_all[s_i:e_i],
                l_bfq=l_bfq_all[s_i:e_i],
                pre_bfq=pre_bfq_all[s_i:e_i],
                atr14=atr14_all[s_i:e_i],
                ma10=ma10_all[s_i:e_i],
                ma20=ma20_all[s_i:e_i],
                hhv250=hhv250_all[s_i:e_i],
            )

    merged_cfg = DEFAULT_BACKTEST_CFG if cfg is None else {**DEFAULT_BACKTEST_CFG, **cfg}
    all_trades: list[TradeResult] = []
    report_step = max(1, n_syms // 25)

    for sym_idx, (sym, sig_grp) in enumerate(sig_df.groupby("symbol", sort=False), start=1):
        arr = arrays_by_sym.get(str(sym))
        if arr is None or not arr.dates:
            continue
        date_to_idx = {d: i for i, d in enumerate(arr.dates)}
        c6 = normalize_code6(sym)
        st_ivs = pit_st_map.get(c6, [])
        st_dates: set[str] = set()
        if st_ivs:
            for d_str in date_to_idx:
                if any(s_d <= d_str <= e_d for s_d, e_d in st_ivs):
                    st_dates.add(d_str)

        # 按同 (symbol, strategy) 去重持仓重叠信号，避免连续多日触发把 1 笔行情重复计成 10 笔
        busy_until: dict[str, str] = {}
        sym_str = str(sym)
        for r in sig_grp.itertuples(index=False):
            td = str(r.trade_date)[:10]
            st_key = str(r.strategy)
            if st_dates and td in st_dates:
                continue  # PIT ST 股不参与信号入场
            if dedup_holding_overlap and st_key in busy_until and td <= busy_until[st_key]:
                continue
            s_idx = date_to_idx.get(td)
            if s_idx is None:
                continue
            p_theme = None if pd.isna(r.primary_theme) else str(r.primary_theme)
            tr = _simulate_from_arrays(
                arr,
                s_idx,
                symbol=sym_str,
                strategy=st_key,
                action_bucket=str(r.action_bucket or "UNMAPPED"),
                dragon_role=str(r.dragon_role or ""),
                dragon_buyability=str(r.dragon_buyability or ""),
                primary_theme=p_theme,
                ebb_dates_for_theme=ebb_map.get(p_theme) if p_theme else None,
                st_dates_for_symbol=st_dates or None,
                cfg=merged_cfg,
            )
            tr.theme_stage = str(r.theme_stage or "")
            if dedup_holding_overlap and tr.status == "FILLED" and tr.exit_date:
                busy_until[st_key] = tr.exit_date
            all_trades.append(tr)

        if sym_idx % report_step == 0 or sym_idx == n_syms:
            frac = 0.35 + 0.57 * (sym_idx / max(1, n_syms))
            _report(frac, f"正在模拟 T+1 撮合：{sym_idx:,} / {n_syms:,} 只标的 · 已评估 {len(all_trades):,} 笔信号")

    _report(0.94, f"正在汇总 IS / OOS 样本外指标（共 {len(all_trades):,} 笔信号）...")
    split_s = str(split_date)[:10]
    is_trades = [t for t in all_trades if t.signal_date < split_s]
    oos_trades = [t for t in all_trades if t.signal_date >= split_s]

    frames = [
        summarize_trade_results(is_trades, eval_mode=effective_mode, split_tag="IS", split_date=split_date),
        summarize_trade_results(oos_trades, eval_mode=effective_mode, split_tag="OOS", split_date=split_date),
        summarize_trade_results(all_trades, eval_mode=effective_mode, split_tag="ALL", split_date=split_date),
    ]
    non_empty = [f for f in frames if not f.empty]
    summary_df = pd.concat(non_empty, ignore_index=True) if non_empty else pd.DataFrame()

    if save_summary:
        from core.db import duckdb_transaction

        _report(0.97, "正在写入 strategy_eval_summary 成绩单...")
        if mode == "dragon_ab":
            _ensure_attr3d_table()
        with duckdb_transaction(con):
            _clear_eval_scope()
            if not summary_df.empty:
                out = summary_df.copy()
                out["updated_at"] = datetime.now()
                con.register("_eval_sum_df", out)
                try:
                    con.execute("""
                        INSERT INTO strategy_eval_summary (
                            eval_mode, split_tag, strategy, pattern_family, bucket_filter,
                            signals_cnt, filled_trades, unfillable_cnt, unfillable_rate_pct,
                            skipped_gap_cnt, win_rate_pct, payoff_ratio, expectancy_r,
                            max_consec_losses, avg_hold_days, split_date, updated_at
                        )
                        SELECT
                            eval_mode, split_tag, strategy, pattern_family, bucket_filter,
                            signals_cnt, filled_trades, unfillable_cnt, unfillable_rate_pct,
                            skipped_gap_cnt, win_rate_pct, payoff_ratio, expectancy_r,
                            max_consec_losses, avg_hold_days, CAST(split_date AS DATE), updated_at
                        FROM _eval_sum_df
                    """)
                finally:
                    try:
                        con.unregister("_eval_sum_df")
                    except Exception:
                        pass

            # dragon_ab / dragon_ab_gated 额外落库三维场景归因表（先删后插，保证多次重跑零累积）
            if mode == "dragon_ab":
                attr_frames = [
                    summarize_attribution_3d(is_trades, eval_mode=effective_mode, split_tag="IS", split_date=split_date),
                    summarize_attribution_3d(oos_trades, eval_mode=effective_mode, split_tag="OOS", split_date=split_date),
                    summarize_attribution_3d(all_trades, eval_mode=effective_mode, split_tag="ALL", split_date=split_date),
                ]
                attr_non_empty = [f for f in attr_frames if not f.empty]
                if attr_non_empty:
                    attr_df = pd.concat(attr_non_empty, ignore_index=True)
                    attr_df["updated_at"] = datetime.now()
                    con.register("_eval_attr3d_df", attr_df)
                    try:
                        con.execute("""
                            INSERT INTO strategy_eval_attribution_3d (
                                eval_mode, split_tag, strategy, theme_stage_group, role_group,
                                filled_trades, win_rate_pct, payoff_ratio, expectancy_r,
                                avg_hold_days, split_date, updated_at
                            )
                            SELECT
                                eval_mode, split_tag, strategy, theme_stage_group, role_group,
                                filled_trades, win_rate_pct, payoff_ratio, expectancy_r,
                                avg_hold_days, CAST(split_date AS DATE), updated_at
                            FROM _eval_attr3d_df
                        """)
                    finally:
                        try:
                            con.unregister("_eval_attr3d_df")
                        except Exception:
                            pass

    _report(1.0, f"样本外回测完成（共评估 {len(all_trades):,} 笔信号）")
    return summary_df, all_trades
