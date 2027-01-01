"""只读 DuckDB SQL 查询诊断台 NiceGUI 视图。"""
from __future__ import annotations

from typing import Any, Callable

import pandas as pd
from nicegui import run, ui

from ui.components import render_stock_aggrid
from ui.db_state import _load_latest_trade_date, get_con, ttl_cache


@ttl_cache(ttl=120)
def _load_sql_objects(_con_id: int, db_path: str) -> pd.DataFrame:
    from core.sql_console import list_db_objects
    return list_db_objects(get_con(db_path))


@ttl_cache(ttl=120)
def _load_sql_object_schema(_con_id: int, db_path: str, obj_name: str) -> tuple[pd.DataFrame, int | None]:
    from core.sql_console import describe_object
    return describe_object(get_con(db_path), obj_name)


def render_sql_console(con_id: int, db_path: str, open_kline: Callable) -> None:
    from core.sql_console import SQL_PRESETS, execute_readonly_query

    objs_df = _load_sql_objects(con_id, db_path)
    latest_dt = _load_latest_trade_date(con_id, db_path) or ""

    state: dict[str, Any] = {
        "sql": SQL_PRESETS[0]["sql"],
        "max_rows": 500,
        "result_df": None,
        "elapsed": 0.0,
        "error": "",
    }

    # ── 1. 库表与字段结构速查 ─────────────────────────────────────────────
    with ui.expansion(f"📚 库表与字段结构速查（共 {len(objs_df)} 个表 / 视图）", value=False).classes("ms-card w-full"):
        if objs_df.empty:
            ui.label("当前数据库暂无表或视图。").classes("text-slate-400 text-sm")
        else:
            obj_labels = [
                f"[{r['group']}] {r['name']}" + (" (VIEW)" if "VIEW" in str(r["kind"]).upper() else "")
                for _, r in objs_df.iterrows()
            ]
            label_to_name = dict(zip(obj_labels, objs_df["name"].tolist()))
            picked_state = {"label": obj_labels[0]}

            @ui.refreshable
            def schema_view() -> None:
                name = label_to_name[picked_state["label"]]
                try:
                    schema_df, row_cnt = _load_sql_object_schema(con_id, db_path, name)
                    if row_cnt is not None:
                        ui.label(f"表 {name} 共 {row_cnt:,} 行 · {len(schema_df)} 列").classes("text-xs text-slate-500")
                    else:
                        ui.label(f"视图 {name} · {len(schema_df)} 列").classes("text-xs text-slate-500")
                    render_stock_aggrid(schema_df, height=220, searchable=False)
                except Exception as e:
                    ui.label(f"读取结构失败：{e}").classes("text-red-600 text-sm")

            with ui.row().classes("w-full items-center gap-3"):
                ui.select(
                    options=obj_labels,
                    value=obj_labels[0],
                    label="选择表或视图",
                    with_input=True,
                    on_change=lambda e: (picked_state.__setitem__("label", e.value), schema_view.refresh()) if e.value else None,
                ).props("dense outlined options-dense").classes("flex-1")

                def _fill_preview() -> None:
                    nm = label_to_name[picked_state["label"]]
                    quoted = '"' + nm.replace('"', '""') + '"'
                    sql_box.set_value(f"SELECT *\nFROM {quoted}\nLIMIT 100")

                ui.button("填入预览 SQL", on_click=_fill_preview).props("outline dense color=primary")
            schema_view()

    # ── 2. 快捷模板与 SQL 编辑器 ──────────────────────────────────────────
    preset_map = {p["label"]: p["sql"] for p in SQL_PRESETS}
    preset_labels = list(preset_map.keys())
    preset_pick = {"val": preset_labels[0]}

    with ui.card().classes("ms-card w-full p-3 gap-2"):
        with ui.row().classes("w-full items-center gap-2"):
            ui.select(
                options=preset_labels,
                value=preset_labels[0],
                label="常用快捷查询模板",
                on_change=lambda e: preset_pick.__setitem__("val", e.value),
            ).props("dense outlined options-dense").classes("flex-1")
            ui.button(
                "📋 填入模板",
                on_click=lambda: sql_box.set_value(preset_map[preset_pick["val"]]),
            ).props("outline dense")

        sql_box = ui.textarea(
            label="只读 SQL 语句（支持 SELECT / WITH / DESCRIBE / SHOW / SUMMARIZE / EXPLAIN）",
            value=state["sql"],
        ).props("outlined rows=6 input-style='font-family: ui-monospace, Consolas, monospace; font-size: 13px;'").classes("w-full")

        exec_btn_ref: dict[str, Any] = {"btn": None, "running": False}

        async def _exec_sql() -> None:
            if exec_btn_ref["running"]:
                return
            q = str(sql_box.value or "").strip()
            if not q:
                ui.notify("请输入 SQL 语句", type="warning")
                return
            exec_btn_ref["running"] = True
            btn = exec_btn_ref["btn"]
            if btn is not None:
                btn.set_enabled(False)
                btn.props("loading")
            try:
                max_r = int(state["max_rows"])
                res = await run.io_bound(
                    lambda: execute_readonly_query(get_con(db_path), q, max_rows=max_r)
                )
                state["result_df"] = res["df"]
                state["elapsed"] = res.get("elapsed_ms", 0.0)
                state["error"] = ""
            except Exception as e:
                state["result_df"] = None
                state["error"] = str(e)
            finally:
                exec_btn_ref["running"] = False
                if btn is not None:
                    btn.props(remove="loading")
                    btn.set_enabled(True)
            result_panel.refresh()

        with ui.row().classes("w-full items-center gap-3"):
            exec_btn_ref["btn"] = ui.button("▶ 执行查询", on_click=_exec_sql).props("color=primary unelevated")
            ui.select(
                options={100: "上限 100 行", 500: "上限 500 行", 2000: "上限 2000 行", 5000: "上限 5000 行"},
                value=500,
                on_change=lambda e: state.__setitem__("max_rows", int(e.value or 500)),
            ).props("dense outlined options-dense").classes("w-36")
            ui.button("清空", on_click=lambda: sql_box.set_value("")).props("flat dense")

    @ui.refreshable
    def result_panel() -> None:
        if state["error"]:
            ui.label(f"执行失败：{state['error']}").classes(
                "text-red-700 bg-red-50 border border-red-200 rounded-lg p-3 w-full text-sm"
            )
            return
        df = state["result_df"]
        if df is None:
            return
        with ui.card().classes("ms-card w-full p-3 gap-2"):
            ui.label(f"返回 {len(df):,} 行 · 耗时 {state['elapsed']:.1f} ms").classes("text-xs text-slate-500")
            render_stock_aggrid(
                df,
                on_stock_click=lambda sym, nm, slist: open_kline(sym, nm, latest_dt, stock_list=slist),
                height=460,
                csv_filename="sql_query_result.csv",
            )

    result_panel()
