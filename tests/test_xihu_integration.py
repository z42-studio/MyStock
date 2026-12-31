"""Acceptance tests for MyStock × 西湖量化体系 P0 integration (Section 7.1).

Covers all 5 required assertions:
1. Single-date vs history-range idempotency for market_breadth_daily (all 24 cols < 1e-9)
   and all 7 West Lake pattern strategies.
2. Full 260-trading-day (~390 calendar days with weekends + holiday gap) lookback integrity
   for stage2_trend and monthly_reversal on single-day calc_pattern_strategies.
3. BSE (bj920001 / bj830001) & ST isolation: kept in rps_stock_daily, strictly excluded from
   market_breadth_daily.eligible_total.
4. Pocket pivot all-yang prior-10-day zero-value boundary guard.
5. Double-break 3-day rolling resonance (is_double_break_3d=1, is_double_break_same=0)
   and exact next-day gap stress identity (c_next > sum49_close / 49.0 vs full MA50 rerun).
"""
from __future__ import annotations

from datetime import date, timedelta

import duckdb
import numpy as np
import pandas as pd
import pytest

from core.db import refresh_stock_pool
from core.market_radar import (
    calc_extreme_episodes,
    calc_first_dip_event_stats,
    calc_historical_rank,
    calc_ma50_bucket_odds,
    calc_next_day_gap_stress,
    classify_radar_regime,
    detect_panic_divergence,
    find_similar_history_days,
    get_historical_extremes,
    load_benchmark_series,
)
from core.pattern_strategies import (
    calc_pattern_strategies,
    calc_pattern_strategies_history,
)
from core.rps_calculator import (
    calc_market_breadth,
    calc_market_breadth_history,
    calc_stock_rps,
)
from tests.test_pattern_strategies import _make_db


def _weekday_dates(n: int, start: date = date(2024, 1, 2), holiday_at: int | None = None, holiday_days: int = 0) -> list[date]:
    out: list[date] = []
    cur = start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
            if holiday_at is not None and len(out) == holiday_at:
                cur += timedelta(days=holiday_days)
        cur += timedelta(days=1)
    return out


def _insert_bars_on_dates(
    c: duckdb.DuckDBPyConnection,
    symbol: str,
    name: str,
    trade_dates: list[date],
    bars: list[tuple[float, float, float, float, int, float]],
    rps_rows: dict[int, tuple[float | None, float | None, float | None]] | None = None,
) -> None:
    """Insert (open, high, low, close, vol, amt) aligned with explicit trade_dates."""
    c.execute("INSERT INTO raw_symbol_class VALUES (?, 'stock')", [symbol])
    c.execute("INSERT INTO raw_symbol_name  VALUES (?, ?, 'stock')", [symbol, name])
    prev_cl = bars[0][3]
    k_rows, b_rows, f_rows = [], [], []
    for i, (dt, (op, hi, lo, cl, vol, amt)) in enumerate(zip(trade_dates, bars)):
        pct = (cl / prev_cl - 1.0) * 100.0 if prev_cl else 0.0
        k_rows.append((symbol, op, hi, lo, cl, amt, vol, dt))
        b_rows.append((dt, symbol, cl, prev_cl, pct, 2.0, 3.0, 5e9, 8e9))
        f_rows.append((symbol, dt, 1.0))
        prev_cl = cl
    c.executemany("INSERT INTO raw_kline_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)", k_rows)
    c.executemany("INSERT INTO raw_basic_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", b_rows)
    c.executemany("INSERT INTO raw_adjust_factor VALUES (?, ?, ?)", f_rows)
    if rps_rows:
        for idx, (r50, r120, r250) in rps_rows.items():
            dt = trade_dates[idx]
            cl = bars[idx][3]
            amt = bars[idx][5]
            c.execute(
                "INSERT INTO rps_stock_daily "
                "(trade_date, symbol, name, rps50, rps120, rps250, close_bfq, floatmv, change_pct, turnover, amount) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 5e9, 2.0, 3.0, ?)",
                [dt, symbol, name, r50, r120, r250, cl, amt],
            )


# ---------------------------------------------------------------------------
# Assertion 1: Single-day == History idempotency (market_breadth_daily + 7 West Lake strategies)
# ---------------------------------------------------------------------------

def test_idempotency_market_breadth_and_xihu_strategies():
    c = _make_db()
    dates = _weekday_dates(300, start=date(2024, 1, 2))
    last_idx = len(dates) - 1
    d_last = dates[-1].isoformat()
    d_260 = dates[260].isoformat()

    # Stock 1: stage2_trend + rps_pullback (steady uptrend, last bar close right at MA10)
    s1_bars = []
    for i in range(300):
        cl = 10.0 * (1.003 ** i)
        if i == last_idx:
            # Pull close slightly to match MA10 (~avg of last 10 bars) while staying > MA50 > MA150 > MA200
            ma10_approx = sum(10.0 * (1.003 ** j) for j in range(last_idx - 9, last_idx)) / 9.0
            cl = ma10_approx
        s1_bars.append((cl * 0.995, cl * 1.01, cl * 0.99, cl, 150_000, cl * 150_000))
    _insert_bars_on_dates(c, "sh600101", "二阶段回踩", dates, s1_bars, rps_rows={last_idx: (94.0, 95.0, 96.0)})

    # Stock 2: midterm_adjust (RPS120/250 >= 90, RPS50 < 90, close right near MA50)
    s2_bars = []
    for i in range(300):
        cl = 10.0 + i * 0.04 if i < 250 else 20.0 + (i - 250) * 0.01
        if i == last_idx:
            cl = 20.25  # right on MA50 (~20.25)
        s2_bars.append((cl, cl * 1.01, cl * 0.99, cl, 120_000, cl * 120_000))
    _insert_bars_on_dates(c, "sz000102", "中期调整", dates, s2_bars, rps_rows={last_idx: (72.0, 92.0, 94.0)})

    # Stock 3: strong_new_entry (prev_close < 0.9 * prev_high250, today jumps >= 0.9 * high250)
    s3_bars = []
    for i in range(300):
        if i == 200:
            cl, hi, lo = 20.0, 20.0, 19.0
        elif i < last_idx:
            cl, hi, lo = 17.0, 17.2, 16.8  # 17.0 < 18.0 (0.9 * 20)
        else:
            cl, hi, lo = 18.5, 18.8, 17.5  # 18.5 >= 18.0
        s3_bars.append((cl - 0.2, hi, lo, cl, 180_000, cl * 180_000))
    _insert_bars_on_dates(c, "sz300103", "强势新增", dates, s3_bars, rps_rows={last_idx: (88.0, 88.0, 80.0)})

    # Stock 4: vcp_contraction (RPS120 >= 85, close >= 0.85 * high120, tight 10d range vs 30d, shrunk 5d vol)
    s4_bars = []
    for i in range(300):
        if i < 270:
            cl, hi, lo, vol = 15.0, 15.2, 14.8, 200_000
        elif i < 290:
            # Wide 30d swing: low 14.0, high 20.0 (amp = 42.8%)
            cl = 14.2 if i == 275 else (19.8 if i == 282 else 18.5)
            hi = 20.0 if i == 282 else cl + 0.3
            lo = 14.0 if i == 275 else cl - 0.3
            vol = 220_000
        else:
            # Tight 10d contraction: 18.2 .. 18.8 (amp = 3.3% << 42.8% * 0.55) + 5d vol shrunk to 80k (< 220k*0.65)
            cl, hi, lo = 18.5, 18.8, 18.2
            vol = 80_000 if i >= 295 else 150_000
        s4_bars.append((cl, hi, lo, cl, vol, cl * vol))
    _insert_bars_on_dates(c, "sh600104", "VCP收窄", dates, s4_bars, rps_rows={last_idx: (86.0, 91.0, 85.0)})

    refresh_stock_pool(c)

    # 1a. market_breadth_daily: single-date vs history (all 24 columns)
    calc_market_breadth(c, d_last)
    row_single = c.execute(
        "SELECT * FROM market_breadth_daily WHERE trade_date = ?", [d_last]
    ).fetchone()
    assert row_single is not None and len(row_single) == 24

    calc_market_breadth_history(c, d_260, d_last)
    row_hist = c.execute(
        "SELECT * FROM market_breadth_daily WHERE trade_date = ?", [d_last]
    ).fetchone()
    assert row_hist is not None and len(row_hist) == 24

    for col_idx, (vs, vh) in enumerate(zip(row_single, row_hist)):
        if isinstance(vs, float) or isinstance(vh, float):
            assert abs(float(vs) - float(vh)) < 1e-9, f"col {col_idx} mismatch: {vs} vs {vh}"
        else:
            assert vs == vh, f"col {col_idx} mismatch: {vs} vs {vh}"

    # 1b. Pattern strategies: single-date vs history
    calc_pattern_strategies(c, d_last)
    sig_single = c.execute(
        "SELECT strategy, symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? ORDER BY strategy, symbol",
        [d_last],
    ).fetchall()

    fired = {(s, sym) for s, sym, _ in sig_single}
    assert ("stage2_trend", "sh600101") in fired
    assert ("rps_pullback", "sh600101") in fired
    assert ("midterm_adjust", "sz000102") in fired
    assert ("strong_new_entry", "sz300103") in fired
    assert ("vcp_contraction", "sh600104") in fired

    calc_pattern_strategies_history(c, d_260, d_last)
    sig_hist = c.execute(
        "SELECT strategy, symbol, signal_note FROM strategy_signals_daily "
        "WHERE trade_date = ? ORDER BY strategy, symbol",
        [d_last],
    ).fetchall()
    assert sig_single == sig_hist


# ---------------------------------------------------------------------------
# Assertion 2: 260 weekday trading bars (~390 calendar days) lookback integrity
# ---------------------------------------------------------------------------

def test_260_trading_days_over_390_calendar_days_stage2_and_monthly_reversal():
    c = _make_db()
    # 285 weekday bars + 28-day simulated holiday -> ~425 calendar days (> 300d, < 600d)
    dates = _weekday_dates(285, start=date(2024, 1, 2), holiday_at=120, holiday_days=28)
    span_cal = (dates[-1] - dates[0]).days
    assert span_cal >= 415
    last_idx = len(dates) - 1
    d_last = dates[-1].isoformat()

    # Stage 2 positive sample: smooth exponential uptrend over 260 bars (starts at idx 25 -> 260 bars >= 251)
    st2_dates = dates[25:]
    st2_bars = []
    for i in range(len(st2_dates)):
        cl = 10.0 * (1.0032 ** i)
        st2_bars.append((cl * 0.995, cl * 1.01, cl * 0.99, cl, 150_000, cl * 150_000))
    _insert_bars_on_dates(c, "sh600201", "二阶段样本", st2_dates, st2_bars, rps_rows={len(st2_dates) - 1: (92.0, 93.0, 94.0)})

    # Monthly reversal positive sample (285 bars >= 279 -> full 30-day window has valid ma250_full):
    # Bars 0..274: drift down from 15 to 10 (below ma250_full)
    # Bars 275..284 (last 10 days): rally from 13.0 to 15.5 (> ma250_full, hits 50d high, high >= 0.9*high120)
    mr_bars = []
    for i in range(285):
        if i < 275:
            cl = 15.0 - (i / 275.0) * 5.0
        else:
            cl = 13.0 + (i - 275) * 0.28  # above ma250_full for 10 days (BETWEEN 3 AND 29)
        mr_bars.append((cl - 0.1, cl + 0.15, cl - 0.15, cl, 180_000, cl * 180_000))
    _insert_bars_on_dates(c, "sz000202", "月线反转样本", dates, mr_bars, rps_rows={last_idx: (89.0, 80.0, 70.0)})

    # Negative guard: 260-bar (<279) monotonic IPO must NOT false-trigger monthly_reversal
    ipo_dates = dates[25:]
    ipo_bars = [(10.0 + i * 0.05, 10.2 + i * 0.05, 9.9 + i * 0.05, 10.0 + i * 0.05, 150_000, 2e6)
                for i in range(len(ipo_dates))]
    _insert_bars_on_dates(c, "sz000203", "次新防误报", ipo_dates, ipo_bars, rps_rows={len(ipo_dates) - 1: (91.0, 85.0, 80.0)})

    refresh_stock_pool(c)
    calc_pattern_strategies(c, d_last)

    hits = {
        (s, sym) for s, sym in c.execute(
            "SELECT strategy, symbol FROM strategy_signals_daily WHERE trade_date = ?", [d_last]
        ).fetchall()
    }
    assert ("stage2_trend", "sh600201") in hits
    assert ("monthly_reversal", "sz000202") in hits
    assert ("monthly_reversal", "sz000203") not in hits


# ---------------------------------------------------------------------------
# Assertion 3: BSE & ST isolation
# ---------------------------------------------------------------------------

def test_bse_and_st_isolation():
    c = _make_db()
    dates = _weekday_dates(20, start=date(2025, 1, 2))
    bars = [(10.0 + i * 0.1, 10.2 + i * 0.1, 9.9 + i * 0.1, 10.0 + i * 0.1, 100_000, 1e6) for i in range(20)]

    _insert_bars_on_dates(c, "sh600001", "正常沪市股", dates, bars)
    _insert_bars_on_dates(c, "bj920001", "北交920股", dates, bars)
    _insert_bars_on_dates(c, "bj830001", "北交830股", dates, bars)
    _insert_bars_on_dates(c, "sz000002", "*ST风险股", dates, bars)
    refresh_stock_pool(c)

    d_last = dates[-1].isoformat()
    # Phase M1: rps_stock_daily defaults to exclude_bse=True (HS-only RPS parity with breadth & TDX)
    calc_stock_rps(c, d_last)
    rps_syms_hs = {
        r[0] for r in c.execute(
            "SELECT symbol FROM rps_stock_daily WHERE trade_date = ?", [d_last]
        ).fetchall()
    }
    assert "sh600001" in rps_syms_hs
    assert "bj920001" not in rps_syms_hs
    assert "bj830001" not in rps_syms_hs

    # Opt-in exclude_bse=False still supports cross-market RPS including BSE
    calc_stock_rps(c, d_last, exclude_bse=False)
    rps_syms_all = {
        r[0] for r in c.execute(
            "SELECT symbol FROM rps_stock_daily WHERE trade_date = ?", [d_last]
        ).fetchall()
    }
    assert "bj920001" in rps_syms_all
    assert "bj830001" in rps_syms_all
    assert "sh600001" in rps_syms_all

    # market_breadth_daily strictly excludes BSE and ST -> eligible_total == 1 (only sh600001)
    calc_market_breadth(c, d_last)
    elig = c.execute(
        "SELECT eligible_total FROM market_breadth_daily WHERE trade_date = ?", [d_last]
    ).fetchone()[0]
    assert elig == 1


# ---------------------------------------------------------------------------
# Assertion 4: Pocket pivot all-yang prior-10-day zero boundary guard
# ---------------------------------------------------------------------------

def test_pocket_pivot_all_yang_boundary():
    c = _make_db()
    dates = _weekday_dates(65, start=date(2025, 1, 2))
    # 50 flat bars + 12 consecutive tiny-volume up candles (0 down days in prior 10!)
    flat50 = [(10.0, 10.1, 9.9, 10.0, 100_000, 5e7) for _ in range(50)]
    up12 = [
        (10.0 + i * 0.02, 10.03 + i * 0.02, 9.99 + i * 0.02, 10.02 + i * 0.02, 60_000, 3e7)
        for i in range(12)
    ]
    # Day 62 (idx 62): inject 1 down day with vol = 150k
    # Day 63 (idx 63): up yang bar with vol = 140k (<= 150k -> miss)
    # Day 64 (idx 64): up yang bar with vol = 220k (> 150k -> HIT)
    tail3 = [
        (10.25, 10.26, 10.05, 10.10, 150_000, 8e7),
        (10.10, 10.25, 10.08, 10.20, 140_000, 7e7),
        (10.20, 10.50, 10.18, 10.45, 220_000, 1.2e8),
    ]
    rps_all = {idx: (90.0, 92.0, 88.0) for idx in range(58, 65)}
    _insert_bars_on_dates(c, "sz000301", "口袋边界测试", dates, flat50 + up12 + tail3, rps_rows=rps_all)
    refresh_stock_pool(c)

    calc_pattern_strategies_history(c, dates[59].isoformat(), dates[64].isoformat())
    hit_dates = [
        str(r[0]) for r in c.execute(
            "SELECT trade_date FROM strategy_signals_daily "
            "WHERE symbol = 'sz000301' AND strategy = 'pocket_pivot' ORDER BY trade_date"
        ).fetchall()
    ]
    # Bars 60 & 61 (11th and 12th consecutive up candles) MUST NOT fire; bar 64 MUST fire
    assert dates[60].isoformat() not in hit_dates
    assert dates[61].isoformat() not in hit_dates
    assert dates[63].isoformat() not in hit_dates
    assert hit_dates == [dates[64].isoformat()]


# ---------------------------------------------------------------------------
# Assertion 5: Double-break 3d resonance + exact next-day gap stress identity
# ---------------------------------------------------------------------------

def test_double_break_3d_and_next_day_gap_stress_identity():
    c = _make_db()
    # 255 trading days; 4 stocks so percentages move in 25% steps
    dates = _weekday_dates(255, start=date(2024, 1, 2))
    # For days 0..251: flat at 10.0 (all 4 stocks)
    # Day 252 (idx 252): crash ALL 4 stocks to 9.0 -> low < prev_llv250 (nl250=4 -> NH-NL=-100% < -50%), MA50=0% (<5%) -> same-day double break
    # Actually let's test SEPARATE days (2 days apart) so is_double_break_same=0 and is_double_break_3d=1!
    # Day 251: 4 stocks close=9.5 (below MA50 ~9.98 -> MA50=0% < 5%), low=9.5 NOT below prev_llv250 (we plant a low=8.0 on day 100!)
    # Day 252: 1 stock bounces to 11.0 (MA50=25% >= 5%), other 3 drop to 7.0 (< prev_llv250=8.0 -> nl250=3, nh250=0 -> NH-NL=-75% < -50%)
    # -> On Day 252: MA50=25% (>=5) so is_double_break_same == 0,
    #    but within 3-day window [250, 251, 252], min(MA50)=0% (<5%) AND min(NH-NL)=-75% (<-50%) -> is_double_break_3d == 1!
    for s_idx in range(4):
        sym = f"sh60040{s_idx}"
        bars = []
        for i in range(254):  # stop at idx 253 first; idx 254 will be appended to verify next-day stress identity!
            if i == 100:
                bars.append((10.0, 10.2, 8.0, 10.0, 100_000, 1e6))
            elif i < 251:
                bars.append((10.0, 10.2, 9.8, 10.0, 100_000, 1e6))
            elif i == 251:
                # Below MA50 (~9.99), but low=9.5 > 8.0 so NOT 250d new low -> MA50=0%, NH-NL=0%
                bars.append((9.8, 9.9, 9.5, 9.5, 100_000, 9.5e5))
            elif i == 252:
                if s_idx == 0:
                    # Bounces above MA50 (10.5 > ~10.0), not new high (10.5 > 10.2 -> wait, keep <= 10.2 so nh250=0!)
                    # Use high=10.15, close=10.15 (> ma50 ~ 9.99)
                    bars.append((10.0, 10.15, 9.9, 10.15, 100_000, 1.015e6))
                else:
                    # Crash below 8.0 -> 3/4 new low (NH-NL = -75% < -50%), while MA50 = 25% (>= 5%)
                    bars.append((9.0, 9.1, 7.0, 7.5, 100_000, 7.5e5))
            else:
                # Day 253 (today for gap stress test): varied prices around MA49
                cl = 9.95 + s_idx * 0.12
                bars.append((cl, cl + 0.1, cl - 0.1, cl, 100_000, cl * 100_000))
        _insert_bars_on_dates(c, sym, f"测试股{s_idx}", dates[:254], bars)

    refresh_stock_pool(c)
    calc_market_breadth_history(c, dates[250].isoformat(), dates[253].isoformat())

    row_252 = c.execute(
        "SELECT pct_above_ma50, nh_nl_250_pct, is_double_break_same, is_double_break_3d "
        "FROM market_breadth_daily WHERE trade_date = ?",
        [dates[252].isoformat()],
    ).fetchone()
    assert row_252 is not None
    ma50_252, nhnl_252, db_same_252, db_3d_252 = row_252
    assert ma50_252 == pytest.approx(25.0)
    assert nhnl_252 == pytest.approx(-75.0)
    assert db_same_252 == 0
    assert db_3d_252 == 1

    # Next-day gap stress identity test on day 253 with gap = -2.5%:
    # Predict day 254 via calc_next_day_gap_stress, then actually insert day 254 with O=H=L=C=close_253*(1-0.025)
    # and run calc_market_breadth(c, day_254): predicted MA50 & NH-NL must match 100%!
    gap = -2.5
    stress_df = calc_next_day_gap_stress(c, dates[253].isoformat(), gap_pcts=[gap])
    assert len(stress_df) == 1
    pred_above_ma50 = int(stress_df.iloc[0]["above_ma50_count"])
    pred_nh250 = int(stress_df.iloc[0]["nh250_count"])
    pred_nl250 = int(stress_df.iloc[0]["nl250_count"])

    # Materialize day 254 with uniform -2.5% move
    dt_next = dates[254]
    prev_rows = c.execute(
        "SELECT symbol, close FROM raw_kline_daily WHERE date = ?", [dates[253]]
    ).fetchall()
    for sym, cl_prev in prev_rows:
        c_next = cl_prev * (1.0 + gap / 100.0)
        c.execute(
            "INSERT INTO raw_kline_daily VALUES (?, ?, ?, ?, ?, ?, 100000, ?)",
            [sym, c_next, c_next, c_next, c_next, c_next * 100_000, dt_next],
        )
        c.execute(
            "INSERT INTO raw_basic_daily VALUES (?, ?, ?, ?, ?, 0.0, 3.0, 5e9, 8e9)",
            [dt_next, sym, c_next, cl_prev, gap],
        )
        c.execute("INSERT INTO raw_adjust_factor VALUES (?, ?, 1.0)", [sym, dt_next])

    calc_market_breadth(c, dt_next.isoformat())
    actual_next = c.execute(
        "SELECT above_ma50_count, nh250_count, nl250_count FROM market_breadth_daily WHERE trade_date = ?",
        [dt_next.isoformat()],
    ).fetchone()
    assert actual_next == (pred_above_ma50, pred_nh250, pred_nl250)

    # Also smoke-test radar helper analytics (regime classifier, benchmark fallback, odds, similar days)
    all_b = c.execute("SELECT * FROM market_breadth_daily ORDER BY trade_date").df()
    badge, level, _ = classify_radar_regime(all_b.iloc[2])  # day 252
    assert level == "extreme_low" and "双破" in badge

    bench_label, bench_df = load_benchmark_series(c)
    assert "合成基准" in bench_label and not bench_df.empty
    odds = calc_ma50_bucket_odds(all_b, bench_df)
    assert len(odds) == 5
    sim = find_similar_history_days(all_b, bench_df, dt_next.isoformat(), top_n=5, exclude_recent=15)
    assert isinstance(sim, pd.DataFrame)


# ---------------------------------------------------------------------------
# P0 Re-Audit Fixes: First-occurrence tags, split midterm RPS120/250,
# stage2 breadth/strategy parity, and configurable VCP thresholds
# ---------------------------------------------------------------------------

def test_p0_audit_fixes_alignment_and_first_tags():
    c = _make_db()
    dates = _weekday_dates(310, start=date(2024, 1, 2))
    d_305 = dates[305].isoformat()
    d_306 = dates[306].isoformat()
    d_309 = dates[309].isoformat()

    # Stock A: monthly_reversal triggers first on idx 305 (3rd day above ma250_full) and continues on idx 306
    a_bars = []
    for i in range(310):
        if i < 303:
            cl = 15.0 - (i / 303.0) * 5.0  # steadily below ma250_full
        else:
            cl = 13.5 + (i - 303) * 0.30   # crosses above ma250_full on idx 303 -> 3rd day on idx 305!
        a_bars.append((cl - 0.1, cl + 0.15, cl - 0.15, cl, 180_000, cl * 180_000))
    a_rps = {idx: (89.0, 82.0, 70.0) for idx in range(295, 310)}
    _insert_bars_on_dates(c, "sz000501", "月反首现", dates, a_bars, rps_rows=a_rps)

    # Stock B: rps_pullback triggers first on idx 305 (首踩) and again on idx 306 (再踩)
    b_closes: list[float] = []
    for i in range(310):
        if i < 295:
            cl = 10.0 * (1.002 ** i)
        elif i < 305:
            # Accelerate +2.5%/day so close stays >6% above MA10/20/30/50 every day before idx 305
            cl = b_closes[-1] * 1.025
        elif i in (305, 306):
            # Pull back squarely onto MA10 (mean of last 9 closes -> cl == ma10)
            cl = sum(b_closes[-9:]) / 9.0
        else:
            cl = b_closes[-1] * 1.01
        b_closes.append(cl)
    b_bars = [(cl * 0.995, cl * 1.01, cl * 0.99, cl, 150_000, cl * 150_000) for cl in b_closes]
    b_rps = {idx: (94.0, 95.0, 96.0) for idx in range(295, 310)}
    _insert_bars_on_dates(c, "sh600502", "首踩再踩", dates, b_bars, rps_rows=b_rps)

    # Stock C: midterm_adjust with RPS120=84 (between 80 and 90), RPS250=93, RPS50=75, close slightly above MA50
    c_bars = []
    for i in range(310):
        cl = 10.0 + i * 0.04 if i < 260 else 20.4 + (i - 260) * 0.005
        if i == 309:
            cl = 20.80  # ~ +1.3% above MA50
        c_bars.append((cl, cl * 1.01, cl * 0.99, cl, 120_000, cl * 120_000))
    _insert_bars_on_dates(c, "sz000503", "放宽中期", dates, c_bars, rps_rows={309: (75.0, 84.0, 93.0)})

    # Stock D: stage2_trend steady exponential uptrend
    d_bars = [(10.0 * (1.0035 ** i) * 0.995, 10.0 * (1.0035 ** i) * 1.01,
               10.0 * (1.0035 ** i) * 0.99, 10.0 * (1.0035 ** i), 150_000, 2e6)
              for i in range(310)]
    _insert_bars_on_dates(c, "sh600504", "二阶段对齐", dates, d_bars, rps_rows={309: (92.0, 93.0, 94.0)})

    refresh_stock_pool(c)

    # 1. Monthly reversal 首现 vs 延续 & single-date == history idempotency
    calc_pattern_strategies_history(c, d_305, d_306)
    mr_305 = c.execute(
        "SELECT signal_note FROM strategy_signals_daily WHERE trade_date=? AND symbol='sz000501' AND strategy='monthly_reversal'",
        [d_305],
    ).fetchone()
    mr_306 = c.execute(
        "SELECT signal_note FROM strategy_signals_daily WHERE trade_date=? AND symbol='sz000501' AND strategy='monthly_reversal'",
        [d_306],
    ).fetchone()
    assert mr_305 is not None and mr_305[0].startswith("首现 · ")
    assert mr_306 is not None and mr_306[0].startswith("延续 · ")

    # Re-run single date d_306 and confirm it STILL sees d_305 and tags 延续 ·
    calc_pattern_strategies(c, d_306)
    mr_306_single = c.execute(
        "SELECT signal_note FROM strategy_signals_daily WHERE trade_date=? AND symbol='sz000501' AND strategy='monthly_reversal'",
        [d_306],
    ).fetchone()
    assert mr_306_single == mr_306

    # 2. RPS pullback 首踩 vs 再踩
    calc_pattern_strategies_history(c, d_305, d_306)
    pb_305 = c.execute(
        "SELECT signal_note FROM strategy_signals_daily WHERE trade_date=? AND symbol='sh600502' AND strategy='rps_pullback'",
        [d_305],
    ).fetchone()
    pb_306 = c.execute(
        "SELECT signal_note FROM strategy_signals_daily WHERE trade_date=? AND symbol='sh600502' AND strategy='rps_pullback'",
        [d_306],
    ).fetchone()
    assert pb_305 is not None and pb_305[0].startswith("首踩 · ")
    assert pb_306 is not None and pb_306[0].startswith("再踩 · ")

    # 3. midterm_adjust independent RPS120/250 + signed MA50 deviation
    calc_pattern_strategies(c, d_309)  # default midterm_rps120_min=90 -> sz000503 (RPS120=84) excluded
    assert c.execute(
        "SELECT COUNT(*) FROM strategy_signals_daily WHERE trade_date=? AND symbol='sz000503' AND strategy='midterm_adjust'",
        [d_309],
    ).fetchone()[0] == 0

    calc_pattern_strategies(c, d_309, cfg={"midterm_rps120_min": 80.0, "midterm_rps250_min": 90.0})
    mt_note = c.execute(
        "SELECT signal_note FROM strategy_signals_daily WHERE trade_date=? AND symbol='sz000503' AND strategy='midterm_adjust'",
        [d_309],
    ).fetchone()
    assert mt_note is not None and "MA50 (+" in mt_note[0]

    # Backward compat with legacy midterm_rps_long_min
    calc_pattern_strategies(c, d_309, cfg={"midterm_rps_long_min": 80.0})
    assert c.execute(
        "SELECT COUNT(*) FROM strategy_signals_daily WHERE trade_date=? AND symbol='sz000503' AND strategy='midterm_adjust'",
        [d_309],
    ).fetchone()[0] == 1

    # 4. stage2_count in market_breadth_daily strictly matches stage2_trend count under custom pattern_cfg
    custom_pcfg = {"stage2_up_days": 30, "stage2_above_low_min": 1.40, "stage2_near_high_min": 0.85}
    calc_pattern_strategies(c, d_309, cfg=custom_pcfg)
    calc_market_breadth(c, d_309, pattern_cfg=custom_pcfg)
    strat_stage2 = c.execute(
        "SELECT COUNT(*) FROM strategy_signals_daily WHERE trade_date=? AND strategy='stage2_trend'",
        [d_309],
    ).fetchone()[0]
    breadth_stage2 = c.execute(
        "SELECT stage2_count FROM market_breadth_daily WHERE trade_date=?",
        [d_309],
    ).fetchone()[0]
    assert strat_stage2 == breadth_stage2 and strat_stage2 >= 1


def test_radar_min_eligible_250_filters_early_small_samples():
    """Verify early tiny-sample rows (e.g. 1992 with 20 stocks) are excluded when modern rows exist."""
    dates = [f"1992-01-{d:02d}" for d in range(1, 21)] + [f"2024-01-{d:02d}" for d in range(1, 25)]
    n_early = 20
    n_modern = 24
    breadth = pd.DataFrame({
        "trade_date": dates,
        "eligible_250_total": [20] * n_early + [3000] * n_modern,
        "pct_above_ma50": [50.0] * n_early + [50.0] * n_modern,
        "nh_nl_250_pct": [0.0] * n_early + [0.0] * n_modern,
    })
    bench = pd.DataFrame({
        "trade_date": dates,
        "close": [1000.0] * len(dates),
        "ret_5d": [1.0] * len(dates),
        "ret_10d": [2.0] * len(dates),
        "ret_20d": [3.0] * len(dates),
        "ret_60d": [5.0] * len(dates),
    })

    odds = calc_ma50_bucket_odds(breadth, bench, min_eligible_250=500)
    total_samples = int(odds["样本天数"].sum())
    assert total_samples == n_modern

    sim = find_similar_history_days(
        breadth, bench, dates[-1], top_n=5, exclude_recent=15, min_eligible_250=500
    )
    assert not sim.empty
    assert all(d.startswith("2024-") for d in sim["历史相似日"])

    # Boundary case: target_date is only 5 days into modern era (cutoff lands strictly in 1992 slice)
    # -> must return empty rather than leaking 1992 tiny-sample rows!
    sim_boundary = find_similar_history_days(
        breadth, bench, "2024-01-05", top_n=5, exclude_recent=15, min_eligible_250=500
    )
    assert sim_boundary.empty


def test_radar_article_analytics_suite():
    """Verify the 5 radar analytics from the 2026-11-22 article:
    1) historical rank & Top-N extremes
    2) current-bucket marker + independent first-dip (<10%) event deduplication
    3) extreme episode aggregation (gap-and-islands)
    4) panic bottom divergence (2008 1896/-82.3% vs 1664/-73.9% double-bottom pattern)
    """
    dates = [d.isoformat() for d in _weekday_dates(45, start=date(2024, 1, 2))]
    # Construct 2 distinct dip episodes below 10% (days 5..8 and days 25..28)
    # and a double-bottom panic divergence on day 40 (price new low vs day 26, but NH-NL shallower by +12pct!)
    ma50 = [40.0] * 45
    nhnl = [5.0] * 45
    db_same = [0] * 45
    db_3d = [0] * 45
    close = [2000.0] * 45

    # Episode 1: days 5..7 (3 days, MA50<5 & NH-NL<-50 -> double break)
    for i in (5, 6, 7):
        ma50[i] = 4.0 if i == 6 else 6.0
        nhnl[i] = -55.0 if i == 6 else -40.0
        db_3d[i] = 1
        if i == 6:
            db_same[i] = 1
        close[i] = 1900.0

    # Episode 2: days 25..27 (deep panic trough on day 26: close=1850, NH-NL=-82.0%)
    for i in (25, 26, 27):
        ma50[i] = 3.5 if i == 26 else 7.0
        nhnl[i] = -82.0 if i == 26 else -60.0
        db_3d[i] = 1
        if i == 26:
            db_same[i] = 1
        close[i] = 1850.0 if i == 26 else 1880.0

    # Day 40: Secondary price low (close=1800 < 1850), but NH-NL=-70.0% (shallower by +12pct -> divergence!)
    close[40] = 1800.0
    ma50[40] = 6.5
    nhnl[40] = -70.0

    breadth = pd.DataFrame({
        "trade_date": dates,
        "eligible_250_total": [3000] * 45,
        "pct_above_ma50": ma50,
        "nh_nl_250_pct": nhnl,
        "nh250_count": [10] * 45,
        "nl250_count": [500] * 45,
        "is_double_break_same": db_same,
        "is_double_break_3d": db_3d,
    })
    bench = pd.DataFrame({
        "trade_date": dates,
        "close": close,
        "ret_5d": [2.0] * 45,
        "ret_10d": [3.0] * 45,
        "ret_20d": [5.0] * 45,
        "ret_60d": [10.0 if i != 5 else -4.0 for i in range(45)],
    })

    # 1. Historical rank on day 40 (only day 26 has NH-NL < -70.0 -> nhnl_lower_days == 1)
    rank = calc_historical_rank(breadth, dates[40], min_eligible_250=500)
    assert rank["nhnl_lower_days"] == 1
    assert rank["nhnl_higher_days"] == 39
    assert rank["ma50_lower_days"] == 4  # days 5(6.0), 6(4.0), 7(6.0), 26(3.5)
    assert rank["ma50_higher_days"] == 36
    # Missing target_date must NOT silently evaluate an earlier row
    missing_rank = calc_historical_rank(breadth, "2024-01-01", min_eligible_250=500)
    assert missing_rank["ma50_lower_days"] is None

    ext = get_historical_extremes(breadth, bench, col="nh_nl_250_pct", top_n=3, min_eligible_250=500)
    assert len(ext) == 3
    assert ext.iloc[0]["日期"] == dates[26]

    # 2. Current bucket marker & independent first-dip (<10%) events (days 5, 25, 40 = 3 events, not 7 days!)
    odds = calc_ma50_bucket_odds(breadth, bench, min_eligible_250=500, current_ma50=6.5)
    assert odds.iloc[0]["MA50占比档位"].startswith("👉 ") and "（当前）" in odds.iloc[0]["MA50占比档位"]

    dip = calc_first_dip_event_stats(breadth, bench, threshold=10.0, min_eligible_250=500)
    assert dip["event_count"] == 3
    assert dip["valid_20d"] == 3 and dip["valid_60d"] == 3
    assert dip["win_rate_60d"] == pytest.approx(66.7, abs=0.1)
    assert dip["loss_years_60d"] == ["2024"]

    # Unmatured latest event (ret_60d = NaN on day 40) -> event_count=3, valid_60d=2
    bench_unmatured = bench.copy()
    bench_unmatured.loc[40, "ret_60d"] = float("nan")
    dip_un = calc_first_dip_event_stats(breadth, bench_unmatured, threshold=10.0, min_eligible_250=500)
    assert dip_un["event_count"] == 3 and dip_un["valid_60d"] == 2

    # 3. Extreme episodes: 2 distinct double_3d episodes (most recent first)
    eps = calc_extreme_episodes(breadth, bench, mode="double_3d", gap_merge_days=5, min_eligible_250=500)
    assert len(eps) == 2
    assert eps.iloc[0]["起始日"] == dates[25]
    assert eps.iloc[0]["持续天数"] == 3
    assert eps.iloc[0]["含同日双破"] == "是"
    assert eps.iloc[1]["起始日"] == dates[5]

    # 4. Panic bottom divergence detected on day 40, NOT on day 26 (first trough)
    assert detect_panic_divergence(breadth, bench, dates[26]) is None
    div = detect_panic_divergence(breadth, bench, dates[40])
    assert div is not None
    assert div["prior_date"] == dates[26]
    assert div["prior_price_low_date"] == dates[26]
    assert div["prior_price_low_close"] == pytest.approx(1850.0)
    assert div["shallow_diff"] == pytest.approx(12.0, abs=0.1)
    assert div["is_price_new_low"] is True

    # Stale benchmark (missing day 40) must NOT trigger a divergence banner on day 40
    assert detect_panic_divergence(breadth, bench.iloc[:40], dates[40]) is None
