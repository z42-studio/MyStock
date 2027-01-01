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
from ui.db_state import (
    REPO_ROOT,
    _load_latest_trade_date,
    _release_db_connections,
    get_cache_epoch,
    get_con,
)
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

        nav_buttons: dict[str, ui.button] = {}
        mod_slots: dict[str, ui.column] = {}
        mounted_meta: dict[str, tuple[int, int | None]] = {}

        def _render_module_into_current_slot(mod: str, con_id: int | None, con_err: str | None) -> None:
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

        def _sync_header(mod_key: str, latest_dt: str | None) -> None:
            meta = MODULE_META.get(mod_key, {"group": "MyStock", "title": mod_key, "subtitle": ""})
            hdr_group.set_text(meta["group"])
            hdr_title.set_text(meta["title"])
            sub_txt = str(meta.get("subtitle") or "")
            hdr_sub.set_text(sub_txt)
            hdr_sub.set_visibility(bool(sub_txt))
            if latest_dt:
                hdr_date.set_text(f"最新数据 · {latest_dt}")
                hdr_date.set_visibility(True)
            else:
                hdr_date.set_visibility(False)

        def _activate_module(mod_key: str) -> None:
            con_id, con_err, latest_dt = _get_con_info()
            _sync_header(mod_key, latest_dt)

            for k, s in mod_slots.items():
                if k != mod_key and s.visible:
                    s.set_visibility(False)

            cur_epoch = get_cache_epoch()
            target_sig = (cur_epoch, None if mod_key == "data_mgmt" else con_id)
            slot = mod_slots.get(mod_key)
            if slot is not None and mounted_meta.get(mod_key) == target_sig:
                slot.set_visibility(True)
                try:
                    ui.run_javascript("requestAnimationFrame(() => window.dispatchEvent(new Event('resize')))")
                except Exception:
                    pass
                return

            if slot is None:
                with views_host:
                    slot = ui.column().classes("w-full gap-3")
                mod_slots[mod_key] = slot
            else:
                slot.clear()

            slot.set_visibility(True)
            with slot:
                _render_module_into_current_slot(mod_key, con_id, con_err)
            mounted_meta[mod_key] = target_sig

        def _toggle_drawer() -> None:
            left_drawer.toggle()
            try:
                ui.run_javascript("setTimeout(() => window.dispatchEvent(new Event('resize')), 260)")
            except Exception:
                pass

        def _switch_module(mod_key: str) -> None:
            if app_state["dm_running"] or app_state["sw_running"]:
                ui.notify(app_state["lock_reason"] or "任务执行中，暂不可切换页面", type="warning")
                return
            prev_mod = app_state["module"]
            if prev_mod != mod_key:
                app_state["module"] = mod_key
                prev_btn = nav_buttons.get(prev_mod)
                if prev_btn is not None:
                    prev_btn.classes(remove="ms-nav-btn-active")
                next_btn = nav_buttons.get(mod_key)
                if next_btn is not None:
                    next_btn.classes(add="ms-nav-btn-active")
                _activate_module(mod_key)
            try:
                ui.run_javascript(
                    f"if (window.innerWidth < 1024) {{ const el = getElement({left_drawer.id}); if (el && el.hide) el.hide(); }}"
                )
            except Exception:
                pass

        def _refresh_shell() -> None:
            sidebar_nav.refresh()
            _, _, latest_dt = _get_con_info()
            _sync_header(app_state["module"], latest_dt)
            # 当前活动页刚完成后台写库（如 data_mgmt / swing）时，同步其最新纪元，避免切走再切回无谓重建；
            # 其余后台非活动页保持旧纪元，下次切入时自动感知并重绘最新数据。
            cur_mod = app_state["module"]
            if cur_mod in mounted_meta and not (app_state["dm_running"] or app_state["sw_running"]):
                cid, _, _ = _get_con_info()
                mounted_meta[cur_mod] = (get_cache_epoch(), None if cur_mod == "data_mgmt" else cid)

        # ── 左侧导航抽屉（桌面默认展开、移动端默认收起，支持随时开关）────
        left_drawer = ui.left_drawer(value=None, fixed=True).classes(
            "bg-white border-r border-slate-200 px-2.5 py-2.5"
        ).props("width=228")
        with left_drawer:
            with ui.row().classes("w-full items-center justify-between gap-2 pb-2.5 mb-1 border-b border-slate-100"):
                with ui.row().classes("items-center gap-2"):
                    ui.label("MS").classes(
                        "bg-slate-900 text-white font-bold text-xs px-2 py-1 rounded-lg tracking-tight"
                    )
                    with ui.column().classes("gap-0"):
                        ui.label("MyStock").classes("text-sm font-bold text-slate-900 leading-tight")
                        ui.label("A股动量与择时工作台").classes("text-[10.5px] text-slate-400 leading-tight")
                ui.button(icon="chevron_left", on_click=_toggle_drawer).props(
                    "flat round dense size=sm color=grey-7"
                ).tooltip("收起侧边栏")

            @ui.refreshable
            def sidebar_nav() -> None:
                nav_buttons.clear()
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
                            btn = ui.button(
                                f"{mod['emoji']}  {mod['label']}",
                                on_click=lambda k=mkey: _switch_module(k),
                            ).props("flat align=left no-caps dense")
                            btn.classes(cls)
                            btn.set_enabled(not locked)
                            nav_buttons[mkey] = btn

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

        # ── 主内容区（页头原位更新 + Keep-Alive 懒加载模块插槽）──────────
        with ui.column().classes("w-full max-w-[1560px] mx-auto px-4 sm:px-6 py-3 sm:py-4 gap-3"):
            with ui.row().classes("w-full items-center justify-between gap-2 pb-2.5 border-b border-slate-200 flex-wrap"):
                with ui.row().classes("items-start gap-2.5 min-w-0"):
                    ui.button(icon="menu", on_click=_toggle_drawer).props(
                        "outline dense size=sm"
                    ).classes("mt-0.5 px-1.5 shrink-0").tooltip("展开 / 收起左侧边栏")
                    with ui.column().classes("gap-0.5 min-w-0"):
                        hdr_group = ui.label("").classes("text-[11.5px] font-semibold text-blue-600 tracking-wide")
                        hdr_title = ui.label("").classes("text-[20px] sm:text-[22px] font-bold text-slate-900 tracking-tight leading-tight")
                        hdr_sub = ui.label("").classes("text-xs text-slate-500")
                hdr_date = ui.label("").classes(
                    "text-xs font-mono text-slate-600 bg-white border border-slate-200 rounded-full px-3 py-1 shadow-2xs shrink-0"
                )

            views_host = ui.column().classes("w-full gap-3")
            _activate_module(app_state["module"])


def _detect_lan_ip() -> str | None:
    """探测本机局域网 IPv4（不发外网包），供启动时打印手机/其他设备访问地址。"""
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        return ip if ip and not ip.startswith("127.") else None
    except Exception:
        return None
    finally:
        s.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MyStock NiceGUI Web 看板")
    p.add_argument("--db", default="", help="DuckDB 数据库路径（默认 data/tdx.db）")
    p.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0，支持局域网其他设备访问；传 127.0.0.1 仅限本机）")
    p.add_argument("--port", type=int, default=8501, help="监听端口（默认 8501）")
    p.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    return p.parse_args(argv)


def main() -> None:
    args = parse_args()
    build_app(args.db)
    if args.host in ("0.0.0.0", "::"):
        lan_ip = _detect_lan_ip()
        print(f"[MyStock] 本机访问：http://localhost:{args.port}")
        if lan_ip:
            print(f"[MyStock] 局域网 / 手机访问：http://{lan_ip}:{args.port}")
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
