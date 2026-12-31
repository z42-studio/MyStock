"""只读 DuckDB SQL 查询诊断台页面。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.db_state import _load_latest_trade_date, get_con
from ui.kline_modal import _extract_stock_list, _kline_dialog
from ui.stock_table import render_stock_table
from ui.theme import render_page_header

@st.cache_data(ttl=120)
def _load_sql_objects(_con_id: int, db_path: str) -> pd.DataFrame:
    from core.sql_console import list_db_objects
    return list_db_objects(get_con(db_path))


@st.cache_data(ttl=120)
def _load_sql_object_schema(_con_id: int, db_path: str, obj_name: str) -> tuple[pd.DataFrame, int | None]:
    from core.sql_console import describe_object
    return describe_object(get_con(db_path), obj_name)


def _detect_stock_columns(df: pd.DataFrame) -> tuple[str | None, str | None]:
    """检测查询结果中是否包含股票代码列与名称列，用于联动可点击 K 线表。"""
    sym_col = None
    name_col = None
    for c in df.columns:
        low = str(c).strip().lower()
        if sym_col is None and (low in ("代码", "symbol", "stock_symbol", "ts_code")):
            sym_col = str(c)
        if name_col is None and (low in ("名称", "name", "stock_name")):
            name_col = str(c)
    return sym_col, name_col


def render_sql_console(con_id: int, db_path: str) -> None:
    import datetime
    from core.sql_console import SQL_PRESETS, execute_readonly_query

    # 初始化编辑区文本（支持快捷模板 / 表预览 / 历史记录安全回填）
    if "sql_editor_pending" in st.session_state:
        st.session_state["sql_editor"] = st.session_state.pop("sql_editor_pending")
    if "sql_editor" not in st.session_state:
        st.session_state["sql_editor"] = SQL_PRESETS[0]["sql"]

    # ── 1. 库表与字段结构速查（可折叠）───────────────────────────────────
    objs_df = _load_sql_objects(con_id, db_path)
    with st.expander(f"📚 库表与字段结构速查（共 {len(objs_df)} 个表 / 视图）", expanded=False):
        if objs_df.empty:
            st.info("当前数据库暂无表或视图。")
        else:
            obj_labels = [
                f"[{r['group']}] {r['name']}" + (" (VIEW)" if "VIEW" in str(r["kind"]).upper() else "")
                for _, r in objs_df.iterrows()
            ]
            label_to_name = dict(zip(obj_labels, objs_df["name"].tolist()))
            sc1, sc2 = st.columns([3.2, 1.2])
            picked_label = sc1.selectbox("选择表或视图查看字段", obj_labels, key="sql_schema_pick")
            picked_name = label_to_name[picked_label]
            if sc2.button("填入预览 SQL", use_container_width=True, key="sql_fill_preview"):
                quoted = '"' + picked_name.replace('"', '""') + '"'
                st.session_state["sql_editor_pending"] = f"SELECT *\nFROM {quoted}\nLIMIT 100"
                st.rerun()

            try:
                schema_df, row_cnt = _load_sql_object_schema(con_id, db_path, picked_name)
                if row_cnt is not None:
                    st.caption(f"表 `{picked_name}` 共 **{row_cnt:,}** 行 · {len(schema_df)} 列")
                else:
                    st.caption(f"视图 `{picked_name}` · {len(schema_df)} 列（视图不自动统计总行数）")
                st.dataframe(schema_df, use_container_width=True, hide_index=True, height=220)
            except Exception as e:
                st.error(f"读取结构失败：{e}")

    # ── 2. 快捷查询模板 ─────────────────────────────────────────────────
    preset_labels = [p["label"] for p in SQL_PRESETS]
    preset_map = {p["label"]: p["sql"] for p in SQL_PRESETS}
    p1, p2 = st.columns([3.6, 1.0])
    chosen_preset = p1.selectbox(
        "常用快捷查询模板",
        preset_labels,
        key="sql_preset_pick",
        label_visibility="collapsed",
    )
    if p2.button("📋 填入模板", use_container_width=True, key="sql_apply_preset"):
        st.session_state["sql_editor_pending"] = preset_map[chosen_preset]
        st.rerun()

    # ── 3. SQL 编辑区与执行控制条 ───────────────────────────────────────
    st.markdown(
        "<style>"
        "[data-testid='stTextArea'] textarea { "
        "font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace !important; "
        "font-size: 13px !important; line-height: 1.5 !important; }"
        "</style>",
        unsafe_allow_html=True,
    )
    sql_text = st.text_area(
        "只读 SQL 语句（支持 SELECT / WITH / DESCRIBE / SHOW / SUMMARIZE / EXPLAIN）",
        key="sql_editor",
        height=175,
        placeholder="SELECT * FROM market_breadth_daily ORDER BY trade_date DESC LIMIT 30",
    )

    c_run, c_lim, c_mode, c_clr = st.columns([1.2, 1.3, 1.7, 0.8])
    run_clicked = c_run.button("▶ 执行查询", type="primary", use_container_width=True, key="sql_run_btn")
    max_rows = c_lim.selectbox(
        "最多展示行数",
        [100, 500, 2000, 5000],
        index=1,
        format_func=lambda n: f"上限 {n} 行",
        key="sql_max_rows",
        label_visibility="collapsed",
    )
    prefer_stock_tbl = c_mode.checkbox(
        "含股票代码时启用可点击 K 线表",
        value=True,
        key="sql_use_stock_tbl",
    )
    if c_clr.button("清空", use_container_width=True, key="sql_clear_btn"):
        st.session_state["sql_editor_pending"] = ""
        st.session_state.pop("sql_last_result", None)
        st.session_state.pop("sql_last_error", None)
        st.rerun()

    # ── 4. 执行只读查询 ─────────────────────────────────────────────────
    if run_clicked:
        st.session_state.pop("sql_last_error", None)
        try:
            res = execute_readonly_query(get_con(db_path), sql_text, max_rows=int(max_rows))
            st.session_state["sql_last_result"] = res
            hist: list[dict] = st.session_state.setdefault("sql_history", [])
            hist[:] = [h for h in hist if h.get("sql") != res["sql"]]
            hist.insert(
                0,
                {
                    "time": datetime.datetime.now().strftime("%H:%M:%S"),
                    "rows": res["row_count"],
                    "truncated": res["truncated"],
                    "ms": round(res["elapsed_ms"], 1),
                    "sql": res["sql"],
                },
            )
            del hist[10:]
        except Exception as e:
            st.session_state["sql_last_error"] = str(e)
            st.session_state.pop("sql_last_result", None)

    if st.session_state.get("sql_last_error"):
        st.error(f"查询失败：{st.session_state['sql_last_error']}")

    res = st.session_state.get("sql_last_result")
    if res is not None:
        df_res: pd.DataFrame = res["df"]
        trunc_note = f"（已按上限 {res['max_rows']} 行截断，更多数据请加 WHERE / LIMIT 或调大展示上限）" if res["truncated"] else ""
        st.caption(
            f"✅ 执行成功 · 耗时 **{res['elapsed_ms']:.1f} ms** · 返回 **{res['row_count']}** 行 × **{res['col_count']}** 列{trunc_note}"
        )

        if df_res.empty:
            st.info("查询结果为空（0 行）。")
        else:
            sym_col, name_col = _detect_stock_columns(df_res)
            clicked = None
            if prefer_stock_tbl and sym_col is not None:
                clicked = render_stock_table(
                    df_res.reset_index(drop=True),
                    key="sql_res_stk_tbl",
                    height=520,
                    symbol_col=sym_col,
                    name_col=name_col or sym_col,
                )
            else:
                st.dataframe(df_res, use_container_width=True, height=520, hide_index=True)

            c_sp, c_dl = st.columns([4, 1])
            csv = df_res.to_csv(index=False, encoding="utf-8-sig")
            c_dl.download_button(
                label="下载 CSV",
                data=csv,
                file_name="sql_query_result.csv",
                mime="text/csv",
                use_container_width=True,
                key="sql_dl_csv",
            )

            if clicked:
                latest_dt = _load_latest_trade_date(con_id, db_path) or datetime.date.today().isoformat()
                sql_list = _extract_stock_list(
                    df_res, symbol_col=sym_col, name_col=name_col or sym_col
                ) if sym_col else []
                _kline_dialog(
                    con_id, db_path, clicked[0], clicked[1], latest_dt, stock_list=sql_list
                )

    # ── 5. 本次会话最近查询历史 ─────────────────────────────────────────
    hist = st.session_state.get("sql_history") or []
    if hist:
        with st.expander(f"🕘 本次会话查询历史（最近 {len(hist)} 条）", expanded=False):
            for idx_h, item in enumerate(hist):
                hc1, hc2 = st.columns([4.4, 0.8])
                one_line = " ".join(item["sql"].split())
                preview = one_line if len(one_line) <= 110 else one_line[:107] + "..."
                suffix = "+" if item["truncated"] else ""
                hc1.markdown(
                    f"`{item['time']}` · **{item['rows']}{suffix} 行** · {item['ms']} ms — `{preview}`"
                )
                if hc2.button("载入", use_container_width=True, key=f"sql_hist_load_{idx_h}"):
                    st.session_state["sql_editor_pending"] = item["sql"]
                    st.rerun()

