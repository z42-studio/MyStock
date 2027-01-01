"""EOD Systematic Swing 明日交易指令单、活跃持仓记账与样本外回测 NiceGUI 视图。"""
from __future__ import annotations

import asyncio
import datetime
import time
from typing import Any, Callable

import pandas as pd
from nicegui import run, ui

from ui.components import render_kpi_row, render_stock_aggrid, render_view_tabs
from ui.db_state import (
    REPO_ROOT,
    _load_latest_trade_date,
    _load_market_radar_cfg,
    _load_recent_trade_dates,
    _read_local_dragon_feed_status,
    _run_db_write,
    get_con,
    ttl_cache,
)


@ttl_cache(ttl=300)
def _load_swing_orders_cached(_con_id: int, db_path: str, as_of_str: str) -> pd.DataFrame:
    from core.db import open_cursor

    cur = open_cursor(get_con(db_path))
    try:
        ord_cols = {
            str(r[0])
            for r in cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'swing_order_sheet_daily'"
            ).fetchall()
        }
        strat_expr = "COALESCE(strategy, '')" if "strategy" in ord_cols else "''"
        stg_expr = "COALESCE(theme_stage_group, 'UNMAPPED')" if "theme_stage_group" in ord_cols else "'UNMAPPED'"
        role_expr = "COALESCE(role_group, 'UNMAPPED')" if "role_group" in ord_cols else "'UNMAPPED'"
        return cur.execute(
            f"""
            SELECT
                CAST(plan_for_date AS VARCHAR) AS "执行日",
                order_side                     AS "指令",
                priority_rank                  AS "顺位",
                symbol                         AS "代码",
                name                           AS "名称",
                primary_theme                  AS "主线题材",
                shares                         AS "建议股数",
                ref_close_bfq                  AS "T日收盘",
                limit_low_bfq                  AS "开盘下界",
                limit_high_bfq                 AS "开盘上界",
                stop_price_bfq                 AS "止损保护价",
                planned_weight_pct             AS "计划仓位%",
                planned_risk_pct               AS "计划1R%",
                expected_r                     AS "期望R",
                action_reason                  AS "触发依据",
                {strat_expr}                   AS "_strategy",
                {stg_expr}                     AS "_theme_stage_group",
                {role_expr}                    AS "_role_group"
            FROM swing_order_sheet_daily
            WHERE as_of_date = CAST($1 AS DATE)
            ORDER BY
                CASE order_side WHEN 'SELL' THEN 0 WHEN 'UPDATE_STOP' THEN 1 ELSE 2 END,
                priority_rank
            """,
            [as_of_str],
        ).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def _load_swing_positions_cached(_con_id: int, db_path: str) -> pd.DataFrame:
    from core.db import open_cursor

    cur = open_cursor(get_con(db_path))
    try:
        return cur.execute(
            """
            SELECT
                symbol            AS "代码",
                name              AS "名称",
                primary_theme     AS "主线题材",
                industry_name     AS "行业",
                CAST(entry_date AS VARCHAR) AS "买入日",
                entry_price_bfq   AS "成本价",
                shares            AS "股数",
                init_stop_bfq     AS "初始止损",
                current_stop_bfq  AS "当前止损",
                risk_1r_yuan      AS "1R风险(元)",
                is_leader_mode    AS "领头羊锁仓",
                entry_strategy    AS "入场策略"
            FROM portfolio_positions
            ORDER BY entry_date DESC, symbol
            """
        ).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur.close()


@ttl_cache(ttl=300)
def _load_swing_attr_bundle_cached(
    _con_id: int, db_path: str, latest_dt: str, account_equity: float, drawdown_threshold: float
) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    from core.db import open_cursor
    from core.swing_ledger import compute_ledger_attribution

    cur = open_cursor(get_con(db_path))
    try:
        attr = compute_ledger_attribution(
            cur,
            as_of_date=latest_dt,
            account_equity=account_equity,
            drawdown_threshold=drawdown_threshold,
        )
        ledger_df = cur.execute(
            """
            SELECT
                CAST(trade_date AS VARCHAR) AS "日期",
                side                        AS "方向",
                symbol                      AS "代码",
                name                        AS "名称",
                shares                      AS "股数",
                planned_price               AS "计划价",
                actual_fill_price           AS "成交价",
                slippage_bps                AS "滑点(bps)",
                realized_pnl_yuan           AS "实现盈亏(元)",
                realized_r                  AS "实现R",
                exit_reason                 AS "原因"
            FROM trades_ledger
            ORDER BY trade_date DESC, created_at DESC
            LIMIT 100
            """
        ).df()
        eval_df = cur.execute(
            """
            SELECT
                eval_mode            AS "模式",
                split_tag            AS "区间",
                pattern_family       AS "形态族",
                strategy             AS "策略",
                bucket_filter        AS "桶过滤",
                signals_cnt          AS "信号数",
                filled_trades        AS "成交笔数",
                unfillable_rate_pct  AS "一字不可买%",
                win_rate_pct         AS "胜率%",
                payoff_ratio         AS "盈亏比",
                expectancy_r         AS "期望R",
                max_consec_losses    AS "最大连亏"
            FROM strategy_eval_summary
            ORDER BY eval_mode, split_tag, expectancy_r DESC NULLS LAST
            """
        ).df()
        return attr, ledger_df, eval_df
    except Exception:
        return (
            {
                "closed_trades": 0, "win_rate_pct": None, "avg_realized_r": None,
                "total_realized_pnl": 0.0, "avg_slippage_bps": None,
                "current_drawdown_pct": 0.0, "drawdown_halved": False,
            },
            pd.DataFrame(),
            pd.DataFrame(),
        )
    finally:
        cur.close()


@ttl_cache(ttl=300)
def _load_swing_attr3d_cached(
    _con_id: int, db_path: str, attr_src: str, split_filter: str
) -> pd.DataFrame:
    from core.db import open_cursor
    from core.swing_ledger import compute_ledger_attribution_3d

    cur3d = open_cursor(get_con(db_path))
    try:
        if attr_src == "实盘交割账本":
            return compute_ledger_attribution_3d(cur3d)
        target_mode = "dragon_ab_gated" if attr_src == "回测 dragon_ab_gated" else "dragon_ab"
        return cur3d.execute(
            """
            SELECT
                strategy, theme_stage_group, role_group,
                filled_trades, win_rate_pct, payoff_ratio, expectancy_r
            FROM strategy_eval_attribution_3d
            WHERE eval_mode = $1 AND split_tag = $2
            ORDER BY expectancy_r DESC NULLS LAST, filled_trades DESC, strategy ASC
            """,
            [target_mode, split_filter],
        ).df()
    except Exception:
        return pd.DataFrame()
    finally:
        cur3d.close()


def render_swing_workbench(
    con_id: int,
    db_path: str,
    open_kline: Callable,
    app_state: dict[str, Any] | None = None,
    refresh_shell: Callable | None = None,
) -> None:
    import yaml
    from core.pattern_strategies import STRATEGY_META as _SW_STRAT_META
    from core.swing_backtest import run_walk_forward_backtest, select_whitelist_strategies
    from core.swing_ledger import (
        record_buy_fill,
        record_sell_fill,
        snapshot_daily_nav,
        update_position_stop,
    )
    from core.swing_portfolio import DEFAULT_LIVE_CFG, generate_daily_order_sheet

    cfg_path = REPO_ROOT / "config" / "thresholds.yaml"
    try:
        with open(cfg_path, encoding="utf-8") as f:
            raw_cfg = yaml.safe_load(f) or {}
    except Exception:
        raw_cfg = {}
    live_cfg = {**DEFAULT_LIVE_CFG, **(raw_cfg.get("swing_live") or {})}
    bt_cfg = raw_cfg.get("swing_backtest") or {}
    radar_cfg = _load_market_radar_cfg()

    latest_dt = _load_latest_trade_date(con_id, db_path) or datetime.date.today().isoformat()
    recent_dts = _load_recent_trade_dates(con_id, db_path, limit=250) or [latest_dt]

    state: dict[str, Any] = {
        "tab": "orders",
        "as_of": recent_dts[0],
        "equity": float(live_cfg.get("account_equity_yuan", 500_000.0)),
        "running": False,
        "last_regime": None,
        "bt_start": "",
        "bt_split": "2026-01-01",
        "bt_mode": "price_only",
        "bt_regime_gate": False,
        "last_bt_msg": "",
        "attr_src": "回测 dragon_ab",
        "split_filter": "ALL",
        "role_filter": "全部",
        "min_n": 5,
    }

    lock_controls: list[Any] = []
    active_btn_ref: dict[str, Any] = {"btn": None}

    def _set_running(val: bool, reason: str = "", active_btn: Any = None) -> None:
        state["running"] = val
        if app_state is not None:
            app_state["sw_running"] = val
            app_state["lock_reason"] = reason
        if val:
            active_btn_ref["btn"] = active_btn
            if active_btn is not None:
                try:
                    active_btn.props("loading")
                except Exception:
                    pass
        else:
            prev_btn = active_btn_ref.get("btn")
            active_btn_ref["btn"] = None
            if prev_btn is not None:
                try:
                    prev_btn.props(remove="loading")
                except Exception:
                    pass
        for ctrl in list(lock_controls):
            try:
                ctrl.set_enabled(not val)
            except Exception:
                pass
        if refresh_shell:
            refresh_shell()

    feed_st = _read_local_dragon_feed_status(db_path)
    if feed_st["exists"]:
        ui.label(
            f"🐉 本地 Dragon Feed 最新日期：{feed_st['as_of_date'] or '未知'} ｜ 目录：{feed_st['feed_dir']}"
        ).classes("text-xs text-emerald-700")
    else:
        ui.label("🐉 本地 Dragon Feed 尚未同步（可在「⚙️ 数据与更新管理」同步；当前按纯量价口径运行）。").classes(
            "text-xs text-slate-500"
        )

    @ui.refreshable
    def tabs_bar() -> None:
        def _on_tab(v: str) -> None:
            if state["running"]:
                ui.notify("任务执行中，暂不可切换标签", type="warning")
                tabs_bar.refresh()
                return
            state["tab"] = v
            body.refresh()

        render_view_tabs(
            {
                "orders": "📋 明日交易指令单",
                "pos": "💼 活跃持仓与半自动记账",
                "attr": "📊 实盘归因与回测成绩单",
            },
            value=state["tab"],
            on_change=_on_tab,
        )

    tabs_bar()

    @ui.refreshable
    def body() -> None:
        lock_controls.clear()
        as_of = state["as_of"]
        orders_df = _load_swing_orders_cached(con_id, db_path, as_of)
        order_meta_by_sym: dict[str, dict[str, str]] = {}
        if not orders_df.empty:
            for _, r in orders_df.iterrows():
                sym_k = str(r.get("代码") or "").strip()
                if sym_k:
                    meta = {
                        "primary_theme": str(r.get("主线题材") or ""),
                        "strategy": str(r.get("_strategy") or ""),
                        "theme_stage_group": str(r.get("_theme_stage_group") or "UNMAPPED"),
                        "role_group": str(r.get("_role_group") or "UNMAPPED"),
                    }
                    order_meta_by_sym[sym_k.lower()] = meta
                    if len(sym_k) >= 6:
                        order_meta_by_sym[sym_k[-6:]] = meta

        # ── Tab 1: 明日交易指令单 ──────────────────────────────────────────
        if state["tab"] == "orders":
            gen_btn_ref: dict[str, Any] = {"btn": None}

            async def _gen_orders() -> None:
                if state["running"]:
                    return
                _set_running(True, "正在生成明日交易指令单", active_btn=gen_btn_ref["btn"])
                try:
                    t0 = time.perf_counter()
                    eq_val = float(state["equity"] or live_cfg.get("account_equity_yuan", 500_000.0))
                    odf, reg = await run.io_bound(
                        lambda: _run_db_write(
                            db_path,
                            lambda wcon: generate_daily_order_sheet(
                                wcon,
                                as_of,
                                account_equity=eq_val,
                                db_path=db_path,
                                live_cfg=live_cfg,
                                bt_cfg=bt_cfg,
                                radar_cfg=radar_cfg,
                                persist=True,
                            ),
                        )
                    )
                    state["last_regime"] = reg
                    ui.notify(
                        f"已生成 {as_of} 指令单（{len(odf)} 条，耗时 {time.perf_counter() - t0:.1f}s）",
                        type="positive",
                    )
                except Exception as exc:
                    ui.notify(f"生成指令单失败：{exc}", type="negative")
                finally:
                    _set_running(False)
                    body.refresh()

            with ui.card().classes("ms-card w-full p-3 gap-2"):
                with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                    as_of_sel = ui.select(
                        options=recent_dts,
                        value=as_of,
                        label="依据收盘日",
                        on_change=lambda e: (state.__setitem__("as_of", e.value), body.refresh()) if e.value else None,
                    ).props("dense outlined options-dense").classes("w-44")
                    eq_num = ui.number(
                        "账户总权益（元）",
                        value=state["equity"],
                        min=50_000.0,
                        max=500_000_000.0,
                        step=50_000.0,
                        format="%.0f",
                        on_change=lambda e: state.__setitem__("equity", float(e.value or 500_000.0)),
                    ).props("dense outlined").classes("w-44")
                    gen_btn = ui.button("⚡ 生成 / 刷新明日指令单", on_click=_gen_orders).props("color=primary unelevated")
                    gen_btn_ref["btn"] = gen_btn
                    for _c in (as_of_sel, eq_num, gen_btn):
                        _c.set_enabled(not state["running"])
                        lock_controls.append(_c)

                reg = state["last_regime"]
                if isinstance(reg, dict):
                    dd_txt = " ｜ ⚠️ 触发 -8% 回撤风险减半器" if reg.get("drawdown_halved") else ""
                    ui.label(
                        f"{reg.get('radar_badge', '')} — {reg.get('note', '')}"
                        f" ｜ 最大总仓位 {reg.get('max_total_exposure', 0.0):.0%}"
                        f" ｜ 单笔 1R {reg.get('unit_risk_pct', 0.0):.2%}{dd_txt}"
                    ).classes("text-xs text-blue-800 bg-blue-50 border border-blue-200 rounded p-2 w-full")

            with ui.card().classes("ms-card w-full p-3 gap-2"):
                ord_disp = orders_df.drop(columns=["_strategy", "_theme_stage_group", "_role_group"], errors="ignore")
                render_stock_aggrid(
                    ord_disp,
                    on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, as_of, stock_list=slist),
                    height=380,
                    searchable=True,
                    csv_filename=f"swing_orders_{as_of}.csv",
                )
                ui.label("次日 09:25 集合竞价对照「开盘下界 ~ 开盘上界」挂单；单票市值 ≤ 25%，同主线/行业 ≤ 35%，总持仓 ≤ 5 只。").classes(
                    "text-xs text-slate-400"
                )

            buy_rows = orders_df[orders_df["指令"] == "BUY"].reset_index(drop=True) if not orders_df.empty else pd.DataFrame()
            if not buy_rows.empty:
                with ui.expansion("📥 一键按指令单记入买入成交（自动透传三维归因标签）", value=False).classes("ms-card w-full"):
                    q_opts = {
                        i: f"{r['代码']} {r['名称'] or ''} ({int(r['建议股数']) if pd.notna(r['建议股数']) else 0}股 @ {float(r['T日收盘']) if pd.notna(r['T日收盘']) else 0.0:.2f})"
                        for i, r in buy_rows.iterrows()
                    }
                    q_sel_state = {"idx": 0}
                    first_r = buy_rows.iloc[0]
                    def_px0 = float(first_r["T日收盘"]) if pd.notna(first_r["T日收盘"]) and float(first_r["T日收盘"]) > 0 else 10.0
                    def_sh0 = max(100, int(first_r["建议股数"])) if pd.notna(first_r["建议股数"]) and int(first_r["建议股数"]) >= 100 else 100

                    with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                        q_sel = ui.select(options=q_opts, value=0, label="选择指令单 BUY 标的").props("dense outlined options-dense").classes("w-72")
                        q_dt = ui.input("实际成交日", value=latest_dt).props("dense outlined").classes("w-36")
                        q_px = ui.number("实际成交价", value=def_px0, min=0.01, step=0.05, format="%.2f").props("dense outlined").classes("w-32")
                        q_sh = ui.number("实际股数", value=def_sh0, min=100, step=100).props("dense outlined").classes("w-32")

                        def _on_qsel(e) -> None:
                            i = int(e.value or 0)
                            q_sel_state["idx"] = i
                            rr = buy_rows.iloc[i]
                            q_px.set_value(float(rr["T日收盘"]) if pd.notna(rr["T日收盘"]) and float(rr["T日收盘"]) > 0 else 10.0)
                            q_sh.set_value(max(100, int(rr["建议股数"])) if pd.notna(rr["建议股数"]) and int(rr["建议股数"]) >= 100 else 100)

                        q_sel.on_value_change(_on_qsel)
                        qbuy_btn_ref: dict[str, Any] = {"btn": None}

                        async def _do_qbuy() -> None:
                            if state["running"]:
                                return
                            rr = buy_rows.iloc[int(q_sel_state["idx"])]
                            q_sym = str(rr["代码"]).strip()
                            d_s = str(q_dt.value or latest_dt).strip()[:10]
                            q_tid = f"OS-{d_s.replace('-', '')}-{q_sym}"
                            def_stop = float(rr["止损保护价"]) if pd.notna(rr["止损保护价"]) and float(rr["止损保护价"]) > 0 else None
                            plan_px = float(rr["T日收盘"]) if pd.notna(rr["T日收盘"]) and float(rr["T日收盘"]) > 0 else float(q_px.value)
                            sh_v = int(q_sh.value)
                            px_v = float(q_px.value)
                            _set_running(True, f"正在记入买入 {q_sym}", active_btn=qbuy_btn_ref["btn"])
                            need_refresh = False
                            try:
                                res = await run.io_bound(
                                    lambda: _run_db_write(
                                        db_path,
                                        lambda wcon: record_buy_fill(
                                            wcon,
                                            trade_date=d_s,
                                            symbol=q_sym,
                                            name=str(rr["名称"] or ""),
                                            shares=sh_v,
                                            actual_fill_price=px_v,
                                            planned_price=plan_px,
                                            init_stop_bfq=def_stop,
                                            primary_theme=str(rr["主线题材"] or ""),
                                            entry_strategy=str(rr["_strategy"] or ""),
                                            trade_id=q_tid,
                                            theme_stage_group=str(rr["_theme_stage_group"] or "UNMAPPED"),
                                            role_group=str(rr["_role_group"] or "UNMAPPED"),
                                        ),
                                    )
                                )
                                if res.get("skipped_duplicate"):
                                    ui.notify(f"该指令单买入已记录（{q_tid}），已自动跳过重复记账。", type="warning")
                                else:
                                    ui.notify(f"已记入买入 {q_sym} {sh_v} 股 @ {px_v:.2f}", type="positive")
                                    need_refresh = True
                            except Exception as exc:
                                ui.notify(f"一键记账失败：{exc}", type="negative")
                            finally:
                                _set_running(False)
                                if need_refresh:
                                    body.refresh()

                        qbuy_btn = ui.button("✅ 一键记入买入", on_click=_do_qbuy).props("color=positive unelevated")
                        qbuy_btn_ref["btn"] = qbuy_btn
                        qbuy_btn.set_enabled(not state["running"])
                        lock_controls.append(qbuy_btn)

        # ── Tab 2: 活跃持仓与半自动记账 ──────────────────────────────────
        elif state["tab"] == "pos":
            pos_df = _load_swing_positions_cached(con_id, db_path)
            with ui.card().classes("ms-card w-full p-3 gap-2"):
                ui.label("💼 当前活跃持仓（实盘状态表）").classes("text-sm font-bold text-slate-700")
                render_stock_aggrid(
                    pos_df,
                    on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, latest_dt, stock_list=slist),
                    height=300,
                    searchable=False,
                )

            with ui.grid(columns=2).classes("w-full gap-3"):
                # 录入买入
                with ui.card().classes("ms-card p-4 gap-2"):
                    ui.label("🟢 录入买入成交").classes("text-sm font-bold text-emerald-700")
                    b_sym = ui.input("代码（如 sh603169）").props("dense outlined").classes("w-full")
                    b_nm = ui.input("名称").props("dense outlined").classes("w-full")
                    with ui.row().classes("w-full gap-2"):
                        b_dt = ui.input("成交日期", value=latest_dt).props("dense outlined").classes("flex-1")
                        b_sh = ui.number("股数", value=1000, min=100, step=100).props("dense outlined").classes("flex-1")
                    with ui.row().classes("w-full gap-2"):
                        b_px = ui.number("实际成交价", value=10.0, min=0.01, step=0.1, format="%.2f").props("dense outlined").classes("flex-1")
                        b_stop = ui.number("初始止损价", value=9.3, min=0.01, step=0.1, format="%.2f").props("dense outlined").classes("flex-1")
                    b_th = ui.input("主线题材（可选）").props("dense outlined").classes("w-full")

                    buy_btn_ref: dict[str, Any] = {"btn": None}

                    async def _do_buy() -> None:
                        if state["running"]:
                            return
                        sym_c = str(b_sym.value or "").strip()
                        if not sym_c:
                            ui.notify("请填写股票代码", type="warning")
                            return
                        d_s = str(b_dt.value or latest_dt).strip()[:10]
                        matched = order_meta_by_sym.get(sym_c.lower()) or (order_meta_by_sym.get(sym_c[-6:]) if len(sym_c) >= 6 else None) or {}
                        sh_v = int(b_sh.value)
                        px_v = float(b_px.value)
                        stop_v = float(b_stop.value)
                        nm_v = str(b_nm.value or "").strip()
                        th_v = str(b_th.value or "").strip() or matched.get("primary_theme", "")
                        b_tid = f"UI-B-{d_s.replace('-', '')}-{sym_c}-{sh_v}-{px_v:.4f}"
                        _set_running(True, f"正在记入买入 {sym_c}", active_btn=buy_btn_ref["btn"])
                        need_refresh = False
                        try:
                            res = await run.io_bound(
                                lambda: _run_db_write(
                                    db_path,
                                    lambda wcon: record_buy_fill(
                                        wcon,
                                        trade_date=d_s,
                                        symbol=sym_c,
                                        name=nm_v,
                                        shares=sh_v,
                                        actual_fill_price=px_v,
                                        init_stop_bfq=stop_v,
                                        primary_theme=th_v,
                                        entry_strategy=matched.get("strategy", ""),
                                        trade_id=b_tid,
                                        theme_stage_group=matched.get("theme_stage_group", "UNMAPPED"),
                                        role_group=matched.get("role_group", "UNMAPPED"),
                                    ),
                                )
                            )
                            if res.get("skipped_duplicate"):
                                ui.notify(f"相同买入成交已记录（{b_tid}），已自动跳过重复记账。", type="warning")
                            else:
                                ui.notify(f"已记入买入 {sym_c} {sh_v} 股 @ {px_v:.2f}", type="positive")
                                need_refresh = True
                        except Exception as exc:
                            ui.notify(f"记账失败：{exc}", type="negative")
                        finally:
                            _set_running(False)
                            if need_refresh:
                                body.refresh()

                    buy_btn = ui.button("确认记入买入", on_click=_do_buy).props("color=positive unelevated").classes("w-full")
                    buy_btn_ref["btn"] = buy_btn
                    buy_btn.set_enabled(not state["running"])
                    lock_controls.append(buy_btn)

                # 录入卖出 + 移损 + 净值
                with ui.column().classes("gap-3"):
                    with ui.card().classes("ms-card w-full p-4 gap-2"):
                        ui.label("🔴 录入卖出成交").classes("text-sm font-bold text-red-700")
                        s_sym = ui.input("代码（须在当前持仓中）").props("dense outlined").classes("w-full")
                        with ui.row().classes("w-full gap-2"):
                            s_dt = ui.input("成交日期", value=latest_dt).props("dense outlined").classes("flex-1")
                            s_sh = ui.number("卖出股数", value=1000, min=100, step=100).props("dense outlined").classes("flex-1")
                        with ui.row().classes("w-full gap-2"):
                            s_px = ui.number("实际卖出价", value=10.5, min=0.01, step=0.1, format="%.2f").props("dense outlined").classes("flex-1")
                            s_rsn = ui.select(
                                ["TRAILING_MA10", "STOP_LOSS", "BREAKEVEN_STOP", "TIME_STOP", "CYCLE_EBB_EXIT", "MANUAL"],
                                value="MANUAL", label="出场原因",
                            ).props("dense outlined options-dense").classes("flex-1")

                        sell_btn_ref: dict[str, Any] = {"btn": None}

                        async def _do_sell() -> None:
                            if state["running"]:
                                return
                            sym_c = str(s_sym.value or "").strip()
                            if not sym_c:
                                ui.notify("请填写股票代码", type="warning")
                                return
                            d_s = str(s_dt.value or latest_dt).strip()[:10]
                            sh_v = int(s_sh.value)
                            px_v = float(s_px.value)
                            rsn_v = str(s_rsn.value or "MANUAL")
                            s_tid = f"UI-S-{d_s.replace('-', '')}-{sym_c}-{sh_v}-{px_v:.4f}"
                            _set_running(True, f"正在记入卖出 {sym_c}", active_btn=sell_btn_ref["btn"])
                            need_refresh = False
                            try:
                                res = await run.io_bound(
                                    lambda: _run_db_write(
                                        db_path,
                                        lambda wcon: record_sell_fill(
                                            wcon,
                                            trade_date=d_s,
                                            symbol=sym_c,
                                            shares=sh_v,
                                            actual_fill_price=px_v,
                                            exit_reason=rsn_v,
                                            trade_id=s_tid,
                                        ),
                                    )
                                )
                                if res.get("skipped_duplicate"):
                                    ui.notify(f"相同卖出成交已记录（{s_tid}），已自动跳过重复记账。", type="warning")
                                else:
                                    ui.notify(
                                        f"已记入卖出 {sym_c}，净盈亏 {res['realized_pnl_yuan']:+.2f} 元（R={res['realized_r']}）",
                                        type="positive",
                                    )
                                    need_refresh = True
                            except Exception as exc:
                                ui.notify(f"记账失败：{exc}", type="negative")
                            finally:
                                _set_running(False)
                                if need_refresh:
                                    body.refresh()

                        sell_btn = ui.button("确认记入卖出", on_click=_do_sell).props("color=negative unelevated").classes("w-full")
                        sell_btn_ref["btn"] = sell_btn
                        sell_btn.set_enabled(not state["running"])
                        lock_controls.append(sell_btn)

                    with ui.card().classes("ms-card w-full p-3 gap-2"):
                        ui.label("✏️ 移损 / 领头羊锁仓 & 净值快照").classes("text-xs font-bold text-slate-600")
                        with ui.row().classes("w-full items-center gap-2"):
                            u_sym = ui.input("移损代码").props("dense outlined").classes("flex-1")
                            u_stop = ui.number("新止损价", value=10.0, min=0.01, step=0.1, format="%.2f").props("dense outlined").classes("w-28")
                            u_lead = ui.checkbox("锁仓", value=False).props("dense")

                            stop_btn_ref: dict[str, Any] = {"btn": None}

                            async def _do_stop() -> None:
                                if state["running"]:
                                    return
                                sym_u = str(u_sym.value or "").strip()
                                if not sym_u:
                                    ui.notify("请填写代码", type="warning")
                                    return
                                stop_v = float(u_stop.value)
                                lead_v = bool(u_lead.value)
                                _set_running(True, f"正在更新止损 {sym_u}", active_btn=stop_btn_ref["btn"])
                                need_refresh = False
                                try:
                                    await run.io_bound(
                                        lambda: _run_db_write(
                                            db_path,
                                            lambda wcon: update_position_stop(
                                                wcon,
                                                sym_u,
                                                stop_v,
                                                is_leader_mode=lead_v,
                                                updated_date=latest_dt,
                                            ),
                                        )
                                    )
                                    ui.notify("止损已更新", type="positive")
                                    need_refresh = True
                                except Exception as exc:
                                    ui.notify(f"更新失败：{exc}", type="negative")
                                finally:
                                    _set_running(False)
                                    if need_refresh:
                                        body.refresh()

                            stop_btn = ui.button("更新止损", on_click=_do_stop).props("outline dense color=primary")
                            stop_btn_ref["btn"] = stop_btn
                            stop_btn.set_enabled(not state["running"])
                            lock_controls.append(stop_btn)

                        with ui.row().classes("w-full items-center gap-2"):
                            n_dt = ui.input("净值快照日", value=latest_dt).props("dense outlined").classes("w-36")
                            n_cash = ui.number("收盘可用现金(元)", value=float(state["equity"]), step=10000).props("dense outlined").classes("flex-1")

                            nav_btn_ref: dict[str, Any] = {"btn": None}

                            async def _do_nav() -> None:
                                if state["running"]:
                                    return
                                d_s = str(n_dt.value or latest_dt).strip()[:10]
                                cash_v = float(n_cash.value)
                                _set_running(True, f"正在记录 {d_s} 净值", active_btn=nav_btn_ref["btn"])
                                need_refresh = False
                                try:
                                    snap = await run.io_bound(
                                        lambda: _run_db_write(
                                            db_path,
                                            lambda wcon: snapshot_daily_nav(wcon, d_s, cash_yuan=cash_v),
                                        )
                                    )
                                    ui.notify(f"净值已记录：总权益 {snap['equity_yuan']:,.2f} 元，回撤 {snap['drawdown_pct']*100:.2f}%", type="positive")
                                    need_refresh = True
                                except Exception as exc:
                                    ui.notify(f"记录净值失败：{exc}", type="negative")
                                finally:
                                    _set_running(False)
                                    if need_refresh:
                                        body.refresh()

                            nav_btn = ui.button("📸 记录净值", on_click=_do_nav).props("outline dense")
                            nav_btn_ref["btn"] = nav_btn
                            nav_btn.set_enabled(not state["running"])
                            lock_controls.append(nav_btn)

        # ── Tab 3: 实盘归因、回测运行与三维场景归因 ──────────────────────
        else:
            attr, ledger_df, eval_df = _load_swing_attr_bundle_cached(
                con_id, db_path, latest_dt,
                float(state["equity"]),
                float(live_cfg.get("drawdown_halve_pct", 0.08)),
            )
            render_kpi_row([
                ("已平仓笔数", f"{attr['closed_trades']}", None),
                ("实盘胜率", f"{attr['win_rate_pct']:.1f}%" if attr["win_rate_pct"] is not None else "—", None),
                ("平均实现 R", f"{attr['avg_realized_r']:+.2f}R" if attr["avg_realized_r"] is not None else "—", None),
                ("平均滑点", f"{attr['avg_slippage_bps']:+.1f} bps" if attr.get("avg_slippage_bps") is not None else "—", None),
                ("累计净盈亏", f"{attr['total_realized_pnl']:+,.0f} 元", None),
                ("当前回撤", f"{attr['current_drawdown_pct']:.2f}%", "风险已减半" if attr.get("drawdown_halved") else "正常预算"),
            ])

            # 样本外回测运行区
            bt_btn_ref: dict[str, Any] = {"btn": None}

            async def _run_bt() -> None:
                if state["running"]:
                    return
                _set_running(True, "正在运行 T+1 样本外回测", active_btn=bt_btn_ref["btn"])
                bt_prog.set_visibility(True)
                bt_prog.set_value(0.02)
                bt_status.set_text("⏳ 正在准备 T+1 样本外回测...")
                loop = asyncio.get_running_loop()

                def _on_prog(frac: float, msg: str) -> None:
                    loop.call_soon_threadsafe(
                        lambda f=float(frac), m=str(msg): (
                            bt_prog.set_value(max(0.02, min(1.0, f))),
                            bt_status.set_text(f"⏳ {m} ({f * 100:.0f}%)"),
                        )
                    )

                try:
                    t0 = time.perf_counter()
                    s_dt = str(state["bt_start"] or "").strip() or None
                    sp_dt = str(state["bt_split"] or "2026-01-01").strip()
                    md = str(state["bt_mode"])
                    use_gate = bool(state["bt_regime_gate"])
                    sdf, trades = await run.io_bound(
                        lambda: _run_db_write(
                            db_path,
                            lambda wcon: run_walk_forward_backtest(
                                wcon,
                                start_date=s_dt,
                                split_date=sp_dt,
                                mode=md,
                                cfg=bt_cfg,
                                db_path=db_path,
                                save_summary=True,
                                use_regime_gate=use_gate,
                                radar_cfg=radar_cfg,
                                progress_cb=_on_prog,
                            ),
                        )
                    )
                    elapsed = time.perf_counter() - t0
                    wl = select_whitelist_strategies(sdf) if not sdf.empty else []
                    done_msg = (
                        f"✅ 上次完成：{md}{'_gated' if use_gate else ''} · 评估 {len(trades)} 条信号 · "
                        f"白名单命中 {len(wl)} 个策略（{'、'.join(wl) if wl else '无'}）· {elapsed:.1f}s"
                    )
                    state["last_bt_msg"] = done_msg
                    ui.notify(
                        f"回测完成（{elapsed:.1f}s）：评估 {len(trades)} 条信号，白名单命中 {len(wl)} 个策略",
                        type="positive",
                        timeout=6000,
                    )
                except Exception as exc:
                    state["last_bt_msg"] = f"❌ 回测失败：{exc}"
                    ui.notify(f"回测失败：{exc}", type="negative")
                finally:
                    _set_running(False)
                    body.refresh()

            with ui.card().classes("ms-card w-full p-3 gap-2"):
                ui.label("🧪 样本外回测成绩单（strategy_eval_summary）").classes("text-sm font-bold text-slate-700")
                with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                    bt_start_in = ui.input("起始日期（留空=全量）", value=state["bt_start"],
                             on_change=lambda e: state.__setitem__("bt_start", e.value)).props("dense outlined").classes("w-44")
                    bt_split_in = ui.input("IS/OOS 切分日", value=state["bt_split"],
                             on_change=lambda e: state.__setitem__("bt_split", e.value)).props("dense outlined").classes("w-36")
                    bt_mode_sel = ui.select(["price_only", "dragon_ab"], value=state["bt_mode"], label="回测模式",
                              on_change=lambda e: state.__setitem__("bt_mode", e.value)).props("dense outlined options-dense").classes("w-36")
                    bt_gate_cb = ui.checkbox("启用中线牛熊开关", value=state["bt_regime_gate"],
                                on_change=lambda e: state.__setitem__("bt_regime_gate", bool(e.value))).props("dense")
                    bt_btn = ui.button("🧪 运行样本外回测", on_click=_run_bt).props("color=primary unelevated")
                    bt_btn_ref["btn"] = bt_btn
                    for _c in (bt_start_in, bt_split_in, bt_mode_sel, bt_gate_cb, bt_btn):
                        _c.set_enabled(not state["running"])
                        lock_controls.append(_c)
                bt_prog = ui.linear_progress(value=0.0, show_value=False).props("rounded color=primary").classes("w-full")
                bt_prog.set_visibility(False)
                bt_status = ui.label(state["last_bt_msg"]).classes("text-xs text-slate-600")
                render_stock_aggrid(eval_df, height=300, searchable=False, csv_filename="strategy_eval_summary.csv")

            # 三维场景归因矩阵
            with ui.card().classes("ms-card w-full p-3 gap-2"):
                ui.label("🧭 三维场景归因（形态 × 题材阶段 × 角色）").classes("text-sm font-bold text-slate-700")
                with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                    ui.select(
                        ["回测 dragon_ab", "回测 dragon_ab_gated", "实盘交割账本"],
                        value=state["attr_src"], label="数据源",
                        on_change=lambda e: (state.__setitem__("attr_src", e.value), body.refresh()),
                    ).props("dense outlined options-dense").classes("w-48")
                    ui.select(
                        ["ALL", "OOS", "IS"],
                        value=state["split_filter"], label="区间",
                        on_change=lambda e: (state.__setitem__("split_filter", e.value), body.refresh()),
                    ).props("dense outlined options-dense").classes("w-28").set_enabled(state["attr_src"] != "实盘交割账本")
                    ui.select(
                        ["全部", "CORE", "PIONEER", "FOLLOW", "UNMAPPED"],
                        value=state["role_filter"], label="角色筛选",
                        on_change=lambda e: (state.__setitem__("role_filter", e.value), body.refresh()),
                    ).props("dense outlined options-dense").classes("w-36")
                    ui.number("最小样本 N ≥", value=state["min_n"], min=1, max=30, step=1,
                              on_change=lambda e: (state.__setitem__("min_n", int(e.value or 1)), body.refresh())).props("dense outlined").classes("w-32")

                raw_3d = _load_swing_attr3d_cached(con_id, db_path, state["attr_src"], state["split_filter"])
                if raw_3d.empty:
                    ui.label("暂无三维归因数据（运行 dragon_ab 回测或完成实盘平仓后自动生成）。").classes("text-slate-400 text-sm")
                else:
                    df_3d = raw_3d.copy()
                    if state["role_filter"] != "全部":
                        df_3d = df_3d[df_3d["role_group"] == state["role_filter"]].copy()
                    stage_order = ["STARTUP_FERMENT", "REPAIR", "DIVERGENCE", "CLIMAX_CATCHUP", "EBB", "UNMAPPED"]
                    stage_cn = {
                        "STARTUP_FERMENT": "启动/发酵", "REPAIR": "修复", "DIVERGENCE": "分歧/蓄势",
                        "CLIMAX_CATCHUP": "高潮/补涨", "EBB": "退潮", "UNMAPPED": "无归属",
                    }
                    df_3d["策略名"] = df_3d["strategy"].map(lambda k: _SW_STRAT_META.get(str(k), {}).get("label", str(k) or "未标注"))
                    piv_rows = []
                    for slbl, sgrp in df_3d.groupby("策略名", sort=True):
                        rdict: dict[str, Any] = {"策略": str(slbl)}
                        for stg in stage_order:
                            sub = sgrp[sgrp["theme_stage_group"] == stg]
                            n_tot = int(sub["filled_trades"].fillna(0).sum()) if not sub.empty else 0
                            if n_tot < int(state["min_n"]):
                                rdict[stage_cn[stg]] = "—"
                            else:
                                exp_w = float((sub["expectancy_r"].fillna(0.0) * sub["filled_trades"].fillna(0)).sum()) / n_tot
                                wr_w = float((sub["win_rate_pct"].fillna(0.0) * sub["filled_trades"].fillna(0)).sum()) / n_tot
                                rdict[stage_cn[stg]] = f"{exp_w:+.2f}R ({wr_w:.0f}%, N={n_tot})"
                        piv_rows.append(rdict)
                    render_stock_aggrid(pd.DataFrame(piv_rows), height=280, searchable=False)

                    qual = df_3d[df_3d["filled_trades"].fillna(0) >= int(state["min_n"])].copy()
                    if not qual.empty:
                        qual["题材阶段"] = qual["theme_stage_group"].map(lambda s: stage_cn.get(str(s), str(s)))
                        show_c = ["策略名", "题材阶段", "role_group", "filled_trades", "win_rate_pct", "expectancy_r"]
                        top5 = qual.sort_values(["expectancy_r", "filled_trades", "strategy"], ascending=[False, False, True]).head(5)[show_c]
                        bot5 = qual.sort_values(["expectancy_r", "filled_trades", "strategy"], ascending=[True, False, True]).head(5)[show_c]
                        with ui.grid(columns=2).classes("w-full gap-3"):
                            with ui.column().classes("gap-1"):
                                ui.label("🏆 黄金场景 Top 5").classes("text-xs font-bold text-emerald-700")
                                render_stock_aggrid(top5, height=220, searchable=False)
                            with ui.column().classes("gap-1"):
                                ui.label("⚠️ 避坑场景 Bottom 5").classes("text-xs font-bold text-red-700")
                                render_stock_aggrid(bot5, height=220, searchable=False)

            with ui.expansion(f"📜 最近交割流水（{len(ledger_df)} 笔）", value=False).classes("ms-card w-full"):
                render_stock_aggrid(ledger_df, height=320, searchable=True, csv_filename="trades_ledger.csv")

    body()
