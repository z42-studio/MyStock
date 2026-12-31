"""EOD Systematic Swing 明日交易指令单、活跃持仓记账与样本外回测工作台页面。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.db_state import (
    REPO_ROOT,
    _load_latest_trade_date,
    _load_market_radar_cfg,
    _load_recent_trade_dates,
    _read_local_dragon_feed_status,
    _run_db_write,
    get_con,
)
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import render_page_header, set_page_leave_guard

@st.cache_data(ttl=300)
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


@st.cache_data(ttl=300)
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


@st.cache_data(ttl=300)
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


@st.cache_data(ttl=300)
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


def render_swing_workbench(con_id: int, db_path: str) -> None:
    """EOD Systematic Swing 明日作战单、活跃持仓半自动记账、滑点归因与样本外成绩单工作台。"""
    import datetime
    import time
    import yaml
    from core.db import open_cursor
    from core.swing_backtest import run_walk_forward_backtest, select_whitelist_strategies
    from core.swing_ledger import (
        compute_ledger_attribution,
        compute_ledger_attribution_3d,
        record_buy_fill,
        record_sell_fill,
        snapshot_daily_nav,
        update_position_stop,
    )
    from core.swing_portfolio import DEFAULT_LIVE_CFG, generate_daily_order_sheet

    cfg_path = REPO_ROOT / "config" / "thresholds.yaml"
    try:
        with open(cfg_path, encoding="utf-8") as f:
            full_cfg = yaml.safe_load(f) or {}
    except Exception:
        full_cfg = {}
    live_cfg = {**DEFAULT_LIVE_CFG, **(full_cfg.get("swing_live") or {})}
    bt_cfg = full_cfg.get("swing_backtest") or {}
    radar_cfg = _load_market_radar_cfg()

    latest_dt = _load_latest_trade_date(con_id, db_path) or datetime.date.today().isoformat()
    try:
        default_dt = datetime.date.fromisoformat(latest_dt[:10])
    except ValueError:
        default_dt = datetime.date.today()
    trade_dates = _load_recent_trade_dates(con_id, db_path, limit=250)

    feed_st = _read_local_dragon_feed_status(db_path)
    if feed_st.get("as_of_date"):
        st.caption(
            f"🐉 本地 Dragon Feed 最新日期：**{feed_st['as_of_date']}** ｜ 目录：`{feed_st['feed_dir']}`"
        )
    else:
        st.caption(
            f"🐉 本地 Dragon Feed：**尚未同步**（目录：`{feed_st['feed_dir'] or '未配置'}`；"
            "可前往「⚙️ 数据管理」同步，或保持纯量价模式离线使用）"
        )

    sw_running = bool(st.session_state.get("sw_running"))
    sw_task = st.session_state.get("sw_task")
    if sw_running and isinstance(sw_task, dict):
        sw_kind = str(sw_task.get("kind") or "")
        sw_label = "T+1 样本外回测" if sw_kind == "backtest" else "生成 / 刷新明日指令单"
        st.warning(f"🔒 正在执行：**{sw_label}**。执行期间已锁定页面切换，请勿关闭或刷新浏览器…")
        st.session_state["sw_guard_armed"] = True
        set_page_leave_guard(True)
        # 先插一次渲染让侧边栏与按钮全部置灰锁定，再执行阻塞计算
        if not st.session_state.get("sw_started"):
            st.session_state["sw_started"] = True
            st.rerun()
        try:
            if sw_kind == "gen_orders":
                with st.spinner("正在生成 / 刷新明日交易指令单，请稍候..."):
                    _, reg = _run_db_write(
                        db_path,
                        lambda wcon: generate_daily_order_sheet(
                            wcon,
                            str(sw_task["as_of"]),
                            account_equity=float(sw_task["equity"]),
                            live_cfg=live_cfg,
                            bt_cfg=bt_cfg,
                            radar_cfg=radar_cfg,
                            db_path=db_path,
                            persist=True,
                        ),
                    )
                st.session_state["sw_last_regime"] = reg
            elif sw_kind == "backtest":
                t0 = time.perf_counter()
                use_gate = bool(sw_task.get("use_regime_gate", False))
                raw_mode = str(sw_task["mode"])
                eff_mode = f"{raw_mode}_gated" if use_gate else raw_mode
                prog_bar = st.progress(0.0, text="正在准备 T+1 样本外回测...")
                summary_df, trades = _run_db_write(
                    db_path,
                    lambda wcon: run_walk_forward_backtest(
                        wcon,
                        split_date=str(sw_task["split_date"]),
                        start_date=sw_task.get("start_date"),
                        mode=raw_mode,
                        cfg=bt_cfg,
                        db_path=db_path,
                        save_summary=True,
                        use_regime_gate=use_gate,
                        radar_cfg=radar_cfg,
                        progress_cb=lambda frac, msg: prog_bar.progress(frac, text=msg),
                    ),
                )
                elapsed = time.perf_counter() - t0
                n_strats = int(summary_df["strategy"].nunique()) if not summary_df.empty else 0
                wl = (
                    select_whitelist_strategies(summary_df, min_oos_r=0.20, min_trades=10, max_per_family=2)
                    if not summary_df.empty
                    else []
                )
                st.session_state["sw_last_bt_result"] = {
                    "mode": eff_mode,
                    "split_date": str(sw_task["split_date"]),
                    "start_date": sw_task.get("start_date"),
                    "elapsed": elapsed,
                    "n_strats": n_strats,
                    "n_signals": len(trades),
                    "whitelist": wl,
                }
        except Exception as e:
            st.session_state["sw_last_error"] = f"{sw_label}失败：{e}"
        finally:
            st.session_state["sw_running"] = False
            st.session_state.pop("sw_task", None)
            st.session_state.pop("sw_started", None)
            st.session_state.pop("sw_guard_armed", None)
            set_page_leave_guard(False)
        st.rerun()
    elif st.session_state.pop("sw_guard_armed", False):
        set_page_leave_guard(False)

    last_sw_err = st.session_state.pop("sw_last_error", None)
    if last_sw_err:
        st.error(last_sw_err)

    sw_clicked = None
    sw_clicked_list: list[tuple[str, str]] = []
    sw_clicked_dt = latest_dt

    tab_orders, tab_pos, tab_attr = st.tabs([
        "📋 明日交易指令单",
        "💼 活跃持仓与半自动记账",
        "📊 实盘归因与回测成绩单",
    ])

    # ── Tab 1：明日交易指令单 ────────────────────────────────────────────
    with tab_orders:
        tc1, tc2, tc3 = st.columns([1.4, 1.4, 1.2])
        if trade_dates:
            as_of_in = str(tc1.selectbox("依据收盘日", options=trade_dates, index=0, key="sw_as_of_sel", disabled=sw_running))
        else:
            as_of_in = tc1.date_input("依据收盘日", value=default_dt, key="sw_as_of_cal", disabled=sw_running).isoformat()
        equity_in = tc2.number_input(
            "账户总权益（元）",
            min_value=50_000.0,
            max_value=500_000_000.0,
            value=float(live_cfg.get("account_equity_yuan", 500_000.0)),
            step=50_000.0,
            key="sw_equity",
            disabled=sw_running,
        )
        tc3.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
        if tc3.button("⚡ 生成 / 刷新明日指令单", type="primary", use_container_width=True, key="sw_gen_btn", disabled=sw_running):
            st.session_state["sw_running"] = True
            st.session_state["sw_started"] = False
            st.session_state["sw_task"] = {
                "kind": "gen_orders",
                "as_of": as_of_in.strip(),
                "equity": float(equity_in),
            }
            st.rerun()

        last_reg = st.session_state.get("sw_last_regime")
        if isinstance(last_reg, dict):
            dd_txt = " ｜ ⚠️ 触发 -8% 回撤风险减半器" if last_reg.get("drawdown_halved") else ""
            st.info(
                f"**{last_reg.get('radar_badge', '')}** — {last_reg.get('note', '')}"
                f" ｜ 最大总仓位 **{last_reg.get('max_total_exposure', 0.0):.0%}**"
                f" ｜ 单笔 1R **{last_reg.get('unit_risk_pct', 0.0):.2%}**{dd_txt}"
            )

        orders_df = _load_swing_orders_cached(con_id, db_path, as_of_in.strip())

        order_meta_by_sym: dict[str, dict[str, str]] = {}
        if not orders_df.empty:
            for _, _or in orders_df[orders_df["指令"] == "BUY"].iterrows():
                _sym_s = str(_or["代码"] or "").strip()
                _meta = {
                    "strategy": str(_or.get("_strategy") or ""),
                    "primary_theme": str(_or.get("主线题材") or ""),
                    "theme_stage_group": str(_or.get("_theme_stage_group") or "UNMAPPED"),
                    "role_group": str(_or.get("_role_group") or "UNMAPPED"),
                }
                if _sym_s:
                    order_meta_by_sym[_sym_s.lower()] = _meta
                    if len(_sym_s) >= 6:
                        order_meta_by_sym.setdefault(_sym_s[-6:], _meta)

        if orders_df.empty:
            st.info(f"{as_of_in} 暂无已落库的指令单。点击上方「⚡ 生成 / 刷新明日指令单」即可按当日行情与持仓生成。")
        else:
            ord_disp = orders_df.drop(
                columns=["_strategy", "_theme_stage_group", "_role_group"], errors="ignore"
            ).reset_index(drop=True)
            c_ord = render_stock_table(ord_disp, key="sw_orders_tbl", height=420, searchable=False)
            if c_ord and not sw_clicked:
                sw_clicked, sw_clicked_list, sw_clicked_dt = c_ord, _extract_stock_list(ord_disp), as_of_in.strip()
            st.caption(
                "次日 09:25 集合竞价对照「开盘下界 ~ 开盘上界」挂单（超出上界不追高、跌破下界不接破位）；"
                "单票市值 ≤ 25%，同主线/二级行业 ≤ 35%，总持仓 ≤ 5 只。"
            )

            buy_rows = orders_df[orders_df["指令"] == "BUY"].reset_index(drop=True)
            if not buy_rows.empty:
                with st.expander("📥 一键按指令单记入买入成交（自动透传三维归因标签）", expanded=False):
                    q_opts = [
                        f"{r['代码']} {r['名称'] or ''} "
                        f"({int(r['建议股数']) if pd.notna(r['建议股数']) else 0}股 @ "
                        f"{float(r['T日收盘']) if pd.notna(r['T日收盘']) else 0.0:.2f})"
                        for _, r in buy_rows.iterrows()
                    ]
                    q_idx = st.selectbox("选择指令单 BUY 标的", range(len(q_opts)), format_func=lambda i: q_opts[i], key="sw_qbuy_sel")
                    q_row = buy_rows.iloc[int(q_idx)]
                    def_px = float(q_row["T日收盘"]) if pd.notna(q_row["T日收盘"]) and float(q_row["T日收盘"]) > 0 else 10.0
                    def_sh = max(100, int(q_row["建议股数"])) if pd.notna(q_row["建议股数"]) and int(q_row["建议股数"]) >= 100 else 100
                    def_stop = float(q_row["止损保护价"]) if pd.notna(q_row["止损保护价"]) and float(q_row["止损保护价"]) > 0 else None
                    qc1, qc2, qc3, qc4 = st.columns([1.2, 1.0, 1.0, 1.2])
                    q_date = qc1.date_input("实际成交日", value=default_dt, key="sw_qbuy_date")
                    q_px = qc2.number_input("实际成交价", min_value=0.01, value=def_px, step=0.05, format="%.2f", key="sw_qbuy_px")
                    q_sh = qc3.number_input("实际股数", min_value=100, value=def_sh, step=100, key="sw_qbuy_sh")
                    qc4.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
                    if qc4.button("✅ 一键记入买入", use_container_width=True, key="sw_qbuy_btn", disabled=sw_running):
                        q_sym = str(q_row["代码"]).strip()
                        q_tid = f"OS-{q_date.isoformat().replace('-', '')}-{q_sym}"
                        try:
                            res = _run_db_write(
                                db_path,
                                lambda wcon: record_buy_fill(
                                    wcon,
                                    trade_date=q_date.isoformat(),
                                    symbol=q_sym,
                                    name=str(q_row["名称"] or ""),
                                    shares=int(q_sh),
                                    actual_fill_price=float(q_px),
                                    planned_price=def_px,
                                    init_stop_bfq=def_stop,
                                    primary_theme=str(q_row["主线题材"] or ""),
                                    entry_strategy=str(q_row["_strategy"] or ""),
                                    trade_id=q_tid,
                                    theme_stage_group=str(q_row["_theme_stage_group"] or "UNMAPPED"),
                                    role_group=str(q_row["_role_group"] or "UNMAPPED"),
                                ),
                            )
                            if res.get("skipped_duplicate"):
                                st.warning(f"该指令单买入已记录（`{q_tid}`），已自动跳过重复记账。")
                            else:
                                st.success(
                                    f"已记入买入 {q_sym} {int(q_sh)} 股 @ {q_px:.2f}"
                                    f"（阶段=`{q_row['_theme_stage_group']}` / 角色=`{q_row['_role_group']}`）"
                                )
                                st.rerun()
                        except Exception as e:
                            st.error(f"一键记账失败：{e}")

    # ── Tab 2：活跃持仓与半自动记账 ──────────────────────────────────────
    with tab_pos:
        pos_df = _load_swing_positions_cached(con_id, db_path)

        st.markdown("##### 💼 当前活跃持仓（实盘状态表）")
        if pos_df.empty:
            st.info("当前空仓（portfolio_positions 无记录）。")
        else:
            pos_tbl = pos_df.reset_index(drop=True)
            c_pos = render_stock_table(pos_tbl, key="sw_pos_tbl", height=320, searchable=False)
            if c_pos and not sw_clicked:
                sw_clicked, sw_clicked_list, sw_clicked_dt = c_pos, _extract_stock_list(pos_tbl), latest_dt

        st.divider()
        f1, f2 = st.columns(2)
        with f1:
            st.markdown("##### 🟢 录入买入成交")
            with st.form("sw_buy_form"):
                b_sym = st.text_input("代码（如 sh603169）", key="sw_b_sym")
                b_name = st.text_input("名称", key="sw_b_name")
                bc1, bc2 = st.columns(2)
                b_date = bc1.date_input("成交日期", value=default_dt, key="sw_b_date")
                b_shares = bc2.number_input("股数（100整数倍）", min_value=100, step=100, value=1000, key="sw_b_sh")
                bc3, bc4 = st.columns(2)
                b_px = bc3.number_input("实际成交价", min_value=0.01, step=0.1, value=10.0, format="%.2f", key="sw_b_px")
                b_stop = bc4.number_input("初始止损价", min_value=0.01, step=0.1, value=9.3, format="%.2f", key="sw_b_stop")
                b_theme = st.text_input("主线题材（可选）", key="sw_b_th")
                if st.form_submit_button("确认记入买入", use_container_width=True):
                    if not b_sym.strip():
                        st.warning("请填写股票代码")
                    else:
                        sym_clean = b_sym.strip()
                        matched_meta = (
                            order_meta_by_sym.get(sym_clean.lower())
                            or (order_meta_by_sym.get(sym_clean[-6:]) if len(sym_clean) >= 6 else None)
                            or {}
                        )
                        eff_theme = b_theme.strip() or matched_meta.get("primary_theme", "")
                        eff_strat = matched_meta.get("strategy", "")
                        eff_stg = matched_meta.get("theme_stage_group", "UNMAPPED")
                        eff_role = matched_meta.get("role_group", "UNMAPPED")
                        b_tid = f"UI-B-{b_date.isoformat().replace('-', '')}-{sym_clean}-{int(b_shares)}-{float(b_px):.4f}"
                        try:
                            res = _run_db_write(
                                db_path,
                                lambda wcon: record_buy_fill(
                                    wcon,
                                    trade_date=b_date.isoformat(),
                                    symbol=sym_clean,
                                    name=b_name.strip(),
                                    shares=int(b_shares),
                                    actual_fill_price=float(b_px),
                                    init_stop_bfq=float(b_stop),
                                    primary_theme=eff_theme,
                                    entry_strategy=eff_strat,
                                    trade_id=b_tid,
                                    theme_stage_group=eff_stg,
                                    role_group=eff_role,
                                ),
                            )
                            if res.get("skipped_duplicate"):
                                st.warning(f"相同买入成交已记录（`{b_tid}`），已自动跳过重复记账。")
                            else:
                                st.success(f"已记入买入 {sym_clean} {int(b_shares)} 股 @ {b_px:.2f}")
                                st.rerun()
                        except Exception as e:
                            st.error(f"记账失败：{e}")

        with f2:
            st.markdown("##### 🔴 录入卖出成交 / 更新止损")
            with st.form("sw_sell_form"):
                s_sym = st.text_input("代码（须在当前持仓中）", key="sw_s_sym")
                sc1, sc2 = st.columns(2)
                s_date = sc1.date_input("成交日期", value=default_dt, key="sw_s_date")
                s_shares = sc2.number_input("卖出股数", min_value=100, step=100, value=1000, key="sw_s_sh")
                sc3, sc4 = st.columns(2)
                s_px = sc3.number_input("实际卖出价", min_value=0.01, step=0.1, value=10.5, format="%.2f", key="sw_s_px")
                s_reason = sc4.selectbox(
                    "出场原因",
                    ["TRAILING_MA10", "STOP_LOSS", "BREAKEVEN_STOP", "TIME_STOP", "CYCLE_EBB_EXIT", "MANUAL"],
                    key="sw_s_reason",
                )
                if st.form_submit_button("确认记入卖出", use_container_width=True):
                    if not s_sym.strip():
                        st.warning("请填写股票代码")
                    else:
                        s_sym_clean = s_sym.strip()
                        s_tid = f"UI-S-{s_date.isoformat().replace('-', '')}-{s_sym_clean}-{int(s_shares)}-{float(s_px):.4f}"
                        try:
                            res = _run_db_write(
                                db_path,
                                lambda wcon: record_sell_fill(
                                    wcon,
                                    trade_date=s_date.isoformat(),
                                    symbol=s_sym_clean,
                                    shares=int(s_shares),
                                    actual_fill_price=float(s_px),
                                    exit_reason=s_reason,
                                    trade_id=s_tid,
                                ),
                            )
                            if res.get("skipped_duplicate"):
                                st.warning(f"相同卖出成交已记录（`{s_tid}`），已自动跳过重复记账。")
                            else:
                                st.success(
                                    f"已记入卖出 {s_sym_clean}，净盈亏 {res['realized_pnl_yuan']:+.2f} 元"
                                    f"（实现 R = {res['realized_r']}）"
                                )
                                st.rerun()
                        except Exception as e:
                            st.error(f"记账失败：{e}")

            with st.form("sw_stop_form"):
                uc1, uc2, uc3 = st.columns([1.4, 1.0, 1.0])
                u_sym = uc1.text_input("移损代码", key="sw_u_sym")
                u_stop = uc2.number_input("新止损价", min_value=0.01, step=0.1, value=10.0, format="%.2f", key="sw_u_stop")
                u_leader = uc3.checkbox("领头羊锁仓", value=False, key="sw_u_lead")
                if st.form_submit_button("✏️ 更新持仓止损 / 锁仓模式", use_container_width=True):
                    if not u_sym.strip():
                        st.warning("请填写持仓代码")
                    else:
                        try:
                            _run_db_write(
                                db_path,
                                lambda wcon: update_position_stop(
                                    wcon,
                                    u_sym.strip(),
                                    float(u_stop),
                                    is_leader_mode=bool(u_leader),
                                    updated_date=latest_dt,
                                ),
                            )
                            st.success(f"已更新 {u_sym.strip()} 止损位至 {u_stop:.2f}")
                            st.rerun()
                        except Exception as e:
                            st.error(f"移损失败：{e}")

            with st.form("sw_nav_form"):
                nc1, nc2 = st.columns(2)
                nav_date = nc1.date_input("净值快照日", value=default_dt, key="sw_nav_d")
                nav_cash = nc2.number_input("可用现金（元）", min_value=0.0, step=10_000.0, value=float(live_cfg.get("account_equity_yuan", 500_000.0)), key="sw_nav_c")
                if st.form_submit_button("📸 记录今日账户净值快照", use_container_width=True):
                    try:
                        snap = _run_db_write(
                            db_path,
                            lambda wcon: snapshot_daily_nav(wcon, nav_date.isoformat(), cash_yuan=float(nav_cash)),
                        )
                        st.success(f"净值已记录：总权益 {snap['equity_yuan']:,.2f} 元，回撤 {snap['drawdown_pct']*100:.2f}%")
                        st.rerun()
                    except Exception as e:
                        st.error(f"记录净值失败：{e}")

    # ── Tab 3：实盘归因、滑点监控与回测成绩单 ────────────────────────────
    with tab_attr:
        attr, ledger_df, eval_df = _load_swing_attr_bundle_cached(
            con_id,
            db_path,
            latest_dt,
            float(live_cfg.get("account_equity_yuan", 500_000.0)),
            float(live_cfg.get("drawdown_halve_pct", 0.08)),
        )

        a1, a2, a3, a4, a5 = st.columns(5)
        a1.metric("已平仓笔数", f"{attr['closed_trades']}")
        a2.metric("实盘胜率", "—" if attr["win_rate_pct"] is None else f"{attr['win_rate_pct']:.1f}%")
        a3.metric("实盘平均 R", "—" if attr["avg_realized_r"] is None else f"{attr['avg_realized_r']:+.2f}R")
        a4.metric("平均滑点", "—" if attr["avg_slippage_bps"] is None else f"{attr['avg_slippage_bps']:+.1f} bps")
        a5.metric(
            "当前回撤",
            f"{attr['current_drawdown_pct']:.2f}%",
            "风险已减半" if attr["drawdown_halved"] else "正常预算",
        )

        st.markdown("##### 🧾 交割账本明细（最近 100 笔）")
        if ledger_df.empty:
            st.info("暂无交割记录。")
        else:
            led_tbl = ledger_df.reset_index(drop=True)
            c_led = render_stock_table(led_tbl, key="sw_ledger_tbl", height=360, searchable=False)
            if c_led and not sw_clicked:
                sw_clicked, sw_clicked_list, sw_clicked_dt = c_led, _extract_stock_list(led_tbl), latest_dt

        st.divider()
        st.markdown("##### 🧪 T+1 真实摩擦样本外回测成绩单（`strategy_eval_summary`）")
        bc1, bc2, bc3, bc4 = st.columns([1.2, 1.2, 1.1, 1.25])
        bt_start_in = bc1.date_input(
            "起始日期（留空=全量历史）",
            value=None,
            key="sw_bt_start_d",
            disabled=sw_running,
        )
        bt_split_in = bc2.date_input(
            "样本内外切分日 (split_date)",
            value=datetime.date(2026, 1, 1),
            key="sw_bt_split_d",
            disabled=sw_running,
        )
        bt_mode_in = bc3.selectbox(
            "回测模式",
            options=["price_only", "dragon_ab"],
            index=0,
            key="sw_bt_mode",
            disabled=sw_running,
        )
        bt_regime_gate = st.checkbox(
            "启用中线牛熊开关（`classify_radar_regime`，独立落库至 `*_gated`，不覆盖基准成绩单）",
            value=False,
            key="sw_bt_regime_gate",
            disabled=sw_running,
        )
        bc4.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
        if bc4.button("🧪 运行样本外回测", type="primary", use_container_width=True, key="sw_bt_run_btn", disabled=sw_running):
            if bt_split_in is None:
                st.error("请选择样本内外切分日。")
            else:
                st.session_state["sw_running"] = True
                st.session_state["sw_started"] = False
                st.session_state["sw_task"] = {
                    "kind": "backtest",
                    "start_date": bt_start_in.isoformat() if bt_start_in is not None else None,
                    "split_date": bt_split_in.isoformat(),
                    "mode": bt_mode_in,
                    "use_regime_gate": bool(bt_regime_gate),
                }
                st.rerun()

        last_bt = st.session_state.pop("sw_last_bt_result", None)
        if isinstance(last_bt, dict):
            if last_bt["n_strats"] > 0:
                wl_txt = f" ｜ OOS 推荐白名单：`{', '.join(last_bt['whitelist'])}`" if last_bt.get("whitelist") else ""
                st.success(
                    f"样本外回测完成（模式=`{last_bt['mode']}`，切分日=`{last_bt['split_date']}`）："
                    f"耗时 **{last_bt['elapsed']:.1f}s**，命中 **{last_bt['n_strats']}** 个策略，"
                    f"共评估 **{last_bt['n_signals']}** 条信号{wl_txt}"
                )
            else:
                st.warning(
                    f"回测已完成（耗时 **{last_bt['elapsed']:.1f}s**），"
                    f"但在模式 `{last_bt['mode']}` 下暂无满足条件的信号或行情数据。"
                )

        if eval_df.empty:
            st.caption("尚未运行离线回测；点击上方「🧪 运行样本外回测」即可一键计算并落库。")
        else:
            st.dataframe(eval_df, use_container_width=True, hide_index=True)

        st.divider()
        st.markdown("##### 🧭 三维场景归因（形态 × 题材阶段 × 角色）")
        from core.pattern_strategies import STRATEGY_META as _SW_STRAT_META

        d1, d2, d3, d4 = st.columns([1.3, 0.9, 1.1, 1.2])
        attr_src = d1.selectbox(
            "数据源",
            ["回测 dragon_ab", "回测 dragon_ab_gated", "实盘交割账本"],
            index=0,
            key="sw_3d_src",
        )
        split_filter = d2.selectbox(
            "区间",
            ["ALL", "OOS", "IS"],
            index=0,
            key="sw_3d_split",
            disabled=(attr_src == "实盘交割账本"),
        )
        role_filter = d3.selectbox(
            "角色筛选",
            ["全部", "CORE", "PIONEER", "FOLLOW", "UNMAPPED"],
            index=0,
            key="sw_3d_role",
        )
        min_n = d4.slider("最小样本数 N ≥", min_value=1, max_value=30, value=5, key="sw_3d_min_n")

        raw_3d = _load_swing_attr3d_cached(con_id, db_path, attr_src, split_filter)

        if raw_3d.empty:
            if attr_src == "实盘交割账本":
                st.info("实盘交割账本暂无已平仓归因记录（录入买入并卖出平仓后自动生成）。")
            else:
                st.info(f"暂无 `{attr_src}` 的三维归因数据；请在上方选择 `dragon_ab` 并运行回测即可自动落库。")
        else:
            df_3d = raw_3d.copy()
            if role_filter != "全部":
                df_3d = df_3d[df_3d["role_group"] == role_filter].copy()

            # 构造「策略中文名 × 题材阶段」透视表（当角色=全部时按笔数加权合并各角色）
            stage_order = ["STARTUP_FERMENT", "REPAIR", "DIVERGENCE", "CLIMAX_CATCHUP", "EBB", "UNMAPPED"]
            stage_cn_map = {
                "STARTUP_FERMENT": "启动/发酵",
                "REPAIR": "修复",
                "DIVERGENCE": "分歧/蓄势",
                "CLIMAX_CATCHUP": "高潮/补涨",
                "EBB": "退潮",
                "UNMAPPED": "无归属",
            }
            df_3d["策略名"] = df_3d["strategy"].map(
                lambda k: _SW_STRAT_META.get(str(k), {}).get("label", str(k) or "未标注")
            )

            piv_rows: list[dict[str, str]] = []
            for strat_label, s_grp in df_3d.groupby("策略名", sort=True):
                row_dict: dict[str, str] = {"策略": str(strat_label)}
                has_any = False
                for stg_k in stage_order:
                    sub = s_grp[s_grp["theme_stage_group"] == stg_k]
                    tot_n = int(sub["filled_trades"].sum()) if not sub.empty else 0
                    if tot_n >= int(min_n):
                        w_r = float((sub["expectancy_r"].fillna(0.0) * sub["filled_trades"]).sum() / tot_n)
                        w_win = float((sub["win_rate_pct"].fillna(0.0) * sub["filled_trades"]).sum() / tot_n)
                        row_dict[stage_cn_map[stg_k]] = f"{w_r:+.2f}R ({w_win:.0f}%, N={tot_n})"
                        has_any = True
                    else:
                        row_dict[stage_cn_map[stg_k]] = "—"
                if has_any:
                    piv_rows.append(row_dict)

            if piv_rows:
                st.dataframe(pd.DataFrame(piv_rows), use_container_width=True, hide_index=True)
            else:
                st.info(f"当前筛选条件下无满足 N ≥ {int(min_n)} 的三维场景（可调低最小样本数滑块）。")

            # 黄金场景 Top 5 / 避坑场景 Bottom 5
            scene_df = df_3d[df_3d["filled_trades"] >= int(min_n)].copy()
            if not scene_df.empty:
                scene_df["题材阶段"] = scene_df["theme_stage_group"].map(lambda k: stage_cn_map.get(str(k), str(k)))
                disp_cols = ["策略名", "题材阶段", "role_group", "filled_trades", "win_rate_pct", "expectancy_r"]
                rename_map = {
                    "role_group": "角色",
                    "filled_trades": "笔数",
                    "win_rate_pct": "胜率%",
                    "expectancy_r": "期望R",
                }
                g_col, b_col = st.columns(2)
                with g_col:
                    st.markdown("###### 🏆 黄金场景 Top 5")
                    top5 = (
                        scene_df.sort_values(
                            ["expectancy_r", "filled_trades", "strategy", "theme_stage_group", "role_group"],
                            ascending=[False, False, True, True, True],
                        )
                        .head(5)[disp_cols]
                        .rename(columns=rename_map)
                    )
                    st.dataframe(top5, use_container_width=True, hide_index=True)
                with b_col:
                    st.markdown("###### ⚠️ 避坑场景 Bottom 5")
                    bot5 = (
                        scene_df.sort_values(
                            ["expectancy_r", "filled_trades", "strategy", "theme_stage_group", "role_group"],
                            ascending=[True, False, True, True, True],
                        )
                        .head(5)[disp_cols]
                        .rename(columns=rename_map)
                    )
                    st.dataframe(bot5, use_container_width=True, hide_index=True)

    if sw_clicked:
        _kline_dialog(
            con_id, db_path, sw_clicked[0], sw_clicked[1], sw_clicked_dt, stock_list=sw_clicked_list
        )

