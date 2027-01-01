"""MyStock · A股动量与择时工作台 — NiceGUI 主入口。

运行方式（仓库根目录）：
    python -m ui.app --db data/tdx.db --port 8501
或：
    python ui/app.py --db data/tdx.db
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

# 确保仓库根目录在 sys.path（兼容 Windows 嵌入式 Python ._pth 隔离模式）
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from nicegui import ui

from ui.components import MODULE_META, NAV_GROUPS, inject_global_css
from ui.db_state import REPO_ROOT, _load_latest_trade_date, _release_db_connections, get_con
from ui.kline_modal import KlineModal, ensure_kline_route, set_kline_db_path

_DEFAULT_DB_PATH: str = str(REPO_ROOT / "data" / "tdx.db")


def _resolve_db_path(cli_db: str | None = None) -> str:
    if cli_db and str(cli_db).strip():
        return os.path.abspath(str(cli_db).strip())
    env_db = os.environ.get("MYSTOCK_DB", "").strip()
    if env_db:
        return os.path.abspath(env_db)
    os.makedirs(REPO_ROOT / "data", exist_ok=True)
    return _DEFAULT_DB_PATH


def build_app(db_path: str) -> None:
    """构建 MyStock NiceGUI 主页面路由（可在单测中直接复用）。"""
    resolved_db = _resolve_db_path(db_path)
    set_kline_db_path(resolved_db)
    ensure_kline_route()

    @ui.page("/")
    def index_page() -> None:
        inject_global_css()
        db_exists = os.path.exists(resolved_db)

        app_state: dict[str, Any] = {
            "module": "sanxianhong" if db_exists else "data_mgmt",
            "dm_running": False,
            "sw_running": False,
            "lock_reason": "",
        }

        kline_modal = KlineModal(resolved_db)

        def open_kline(
            symbol: str,
            name: str,
            end_date: str,
            *,
            default_sub: str = "RPS_LONG",
            stock_list: list[tuple[str, str]] | None = None,
        ) -> None:
            kline_modal.open(symbol, name, end_date, default_sub=default_sub, stock_list=stock_list)

        def _get_con_info() -> tuple[int | None, str | None, str | None]:
            if app_state["dm_running"]:
                return None, None, None
            try:
                con = get_con(resolved_db)
                cid = id(con)
                ld = _load_latest_trade_date(cid, resolved_db) if os.path.exists(resolved_db) else None
                return cid, None, ld
            except Exception as exc:
                return None, str(exc), None

        def _switch_module(mod_key: str) -> None:
            if app_state["dm_running"] or app_state["sw_running"]:
                ui.notify(app_state["lock_reason"] or "任务执行中，暂不可切换页面", type="warning")
                return
            if app_state["module"] != mod_key:
                app_state["module"] = mod_key
                sidebar_nav.refresh()
                main_content.refresh()

        def _refresh_shell() -> None:
            sidebar_nav.refresh()

        # ── 左侧导航抽屉 ──────────────────────────────────────────────────
        with ui.left_drawer(value=True, fixed=True).classes(
            "bg-white border-r border-slate-200 px-2.5 py-2.5"
        ).props("width=228"):
            with ui.row().classes("items-center gap-2 pb-2.5 mb-1 border-b border-slate-100"):
                ui.label("MS").classes(
                    "bg-slate-900 text-white font-bold text-xs px-2 py-1 rounded-lg tracking-tight"
                )
                with ui.column().classes("gap-0"):
                    ui.label("MyStock").classes("text-sm font-bold text-slate-900 leading-tight")
                    ui.label("A股动量与择时工作台").classes("text-[10.5px] text-slate-400 leading-tight")

            @ui.refreshable
            def sidebar_nav() -> None:
                locked = bool(app_state["dm_running"] or app_state["sw_running"])
                with ui.column().classes("w-full gap-0.5"):
                    if locked:
                        ui.label(f"🔒 {app_state['lock_reason'] or '任务执行中'}").classes(
                            "text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-lg p-2 w-full mb-1"
                        )
                    cur_mod = app_state["module"]
                    for grp in NAV_GROUPS:
                        ui.label(grp["label"]).classes("ms-nav-group")
                        for mod in grp["modules"]:
                            mkey = mod["key"]
                            active = (cur_mod == mkey)
                            cls = "ms-nav-btn ms-nav-btn-active" if active else "ms-nav-btn"
                            ui.button(
                                f"{mod['emoji']}  {mod['label']}",
                                on_click=lambda k=mkey: _switch_module(k),
                            ).props("flat align=left no-caps dense").classes(cls).set_enabled(not locked)

                    # 底部数据库状态卡
                    _, _, ld = _get_con_info()
                    exists_now = os.path.exists(resolved_db)
                    with ui.column().classes("w-full mt-3 p-2.5 bg-slate-50 border border-slate-200 rounded-lg gap-1"):
                        with ui.row().classes("items-center gap-1.5"):
                            dot_cls = "bg-emerald-600" if exists_now else "bg-amber-500"
                            ui.element("span").classes(f"w-2 h-2 rounded-full inline-block {dot_cls}")
                            ui.label("数据库已连接" if exists_now else "数据库未初始化").classes(
                                "text-xs font-semibold text-slate-800"
                            )
                        if ld:
                            ui.label(f"最新行情：{ld}").classes("text-[11px] text-slate-500 font-mono leading-tight")
                        ui.label(f"文件：{Path(resolved_db).name}").classes("text-[11px] text-slate-400 font-mono truncate w-full leading-tight")

            sidebar_nav()

        # ── 主内容区 ──────────────────────────────────────────────────────
        with ui.column().classes("w-full max-w-[1560px] mx-auto px-6 py-4 gap-3"):
            @ui.refreshable
            def main_content() -> None:
                mod = app_state["module"]
                con_id, con_err, latest_dt = _get_con_info()
                meta = MODULE_META.get(mod, {"group": "MyStock", "title": mod, "subtitle": ""})

                with ui.row().classes("w-full items-end justify-between pb-2.5 border-b border-slate-200"):
                    with ui.column().classes("gap-0.5"):
                        ui.label(meta["group"]).classes("text-[11.5px] font-semibold text-blue-600 tracking-wide")
                        ui.label(meta["title"]).classes("text-[22px] font-bold text-slate-900 tracking-tight leading-tight")
                        if meta["subtitle"]:
                            ui.label(meta["subtitle"]).classes("text-xs text-slate-500")
                    if latest_dt:
                        ui.label(f"最新数据 · {latest_dt}").classes(
                            "text-xs font-mono text-slate-600 bg-white border border-slate-200 rounded-full px-3 py-1 shadow-2xs"
                        )

                if mod == "data_mgmt":
                    from ui.views.data_mgmt import render_data_mgmt
                    render_data_mgmt(resolved_db, app_state=app_state, refresh_shell=_refresh_shell)
                    return

                if con_id is None:
                    ui.label(f"无法连接数据库：{con_err or '数据库尚未初始化'}").classes(
                        "text-red-700 bg-red-50 border border-red-200 rounded-lg p-4 w-full"
                    )
                    ui.label("如果是首次使用，请先前往左侧「⚙️ 数据与更新管理」初始化数据。").classes("text-sm text-slate-500")
                    return

                if mod == "sanxianhong":
                    from ui.views.sanxianhong import render_sanxianhong
                    render_sanxianhong(con_id, resolved_db, open_kline)
                elif mod == "sanxianhong_short":
                    from ui.views.sanxianhong import render_sanxianhong_short
                    render_sanxianhong_short(con_id, resolved_db, open_kline)
                elif mod == "screen":
                    from ui.views.screen import render_screen
                    render_screen(con_id, resolved_db, open_kline)
                elif mod == "breadth":
                    from ui.views.breadth import render_breadth
                    render_breadth(con_id, resolved_db, open_kline)
                elif mod == "turnover":
                    from ui.views.turnover import render_turnover
                    render_turnover(con_id, resolved_db, open_kline)
                elif mod == "volume_surge":
                    from ui.views.volume_surge import render_volume_surge
                    render_volume_surge(con_id, resolved_db, open_kline)
                elif mod == "patterns":
                    from ui.views.patterns import render_patterns
                    render_patterns(con_id, resolved_db, open_kline)
                elif mod == "swing_workbench":
                    from ui.views.swing import render_swing_workbench
                    render_swing_workbench(con_id, resolved_db, open_kline, app_state=app_state, refresh_shell=_refresh_shell)
                elif mod == "sql_console":
                    from ui.views.sql_console import render_sql_console
                    render_sql_console(con_id, resolved_db, open_kline)
                elif mod == "sentiment":
                    from ui.views.sentiment import render_sentiment
                    render_sentiment(con_id, resolved_db, open_kline)

            main_content()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MyStock NiceGUI Web 看板")
    p.add_argument("--db", default="", help="DuckDB 数据库路径（默认 data/tdx.db）")
    p.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p.add_argument("--port", type=int, default=8501, help="监听端口（默认 8501）")
    p.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    return p.parse_args(argv)


def main() -> None:
    args = parse_args()
    build_app(args.db)
    try:
        ui.run(
            host=args.host,
            port=args.port,
            title="MyStock · A股动量与择时工作台",
            favicon="📈",
            show=not args.no_browser,
            reload=False,
        )
    except KeyboardInterrupt:
        print("\n[MyStock] 服务已停止。")
    finally:
        _release_db_connections()


if __name__ in {"__main__", "__mp_main__"}:
    main()
