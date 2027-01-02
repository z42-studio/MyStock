"""数据与更新管理 NiceGUI 视图（通达信增量更新、Dragon Feed 同步、user_vault.db 沉淀库保护、实时流式日志）。"""
from __future__ import annotations

import asyncio
import json
import os
import string
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from nicegui import run, ui

from ui.db_state import (
    REPO_ROOT,
    _read_local_dragon_feed_status,
    _release_db_connections,
    _run_db_write,
    clear_all_caches,
    format_feed_sync_notice,
)


def _cli_cmd(py: str, repo_root: str, *args: str) -> list[str]:
    boot = (
        "import sys; sys.path.insert(0, r'%s'); "
        "from cli.run_daily import main; main()" % repo_root
    )
    return [py, "-c", boot, *args]


def _list_drives() -> list[str]:
    if os.name == "nt":
        return [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
    return ["/"]


def render_data_mgmt(
    db_path: str,
    app_state: dict[str, Any] | None = None,
    refresh_shell: Callable | None = None,
) -> None:
    repo_root = str(REPO_ROOT)
    data_dir = os.path.join(repo_root, "data")
    os.makedirs(data_dir, exist_ok=True)
    cur_db = db_path or os.path.join(data_dir, "tdx.db")
    cfg_path = os.path.join(data_dir, "dm_config.json")
    tdx2db_bin = os.path.join(repo_root, "tdx2db.exe" if os.name == "nt" else "tdx2db")
    # tdx2db 的 --dburi 仅接受正斜杠路径
    dburi = f"duckdb://{cur_db.replace(chr(92), '/')}"

    def _load_vipdoc() -> str:
        try:
            with open(cfg_path, encoding="utf-8") as f:
                return str(json.load(f).get("vipdoc", ""))
        except Exception:
            return ""

    def _save_vipdoc(path: str) -> None:
        tmp = cfg_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"vipdoc": path}, f, ensure_ascii=False)
            os.replace(tmp, cfg_path)
        except Exception:
            pass

    state: dict[str, Any] = {
        "vipdoc": _load_vipdoc(),
        "sync_dragon": True,
        "running": False,
    }

    lock_controls: list[Any] = []
    btn_refs: dict[str, Any] = {}
    active_btn_ref: dict[str, Any] = {"btn": None}

    def _set_running(val: bool, reason: str = "", active_btn: Any = None) -> None:
        state["running"] = val
        if app_state is not None:
            app_state["dm_running"] = val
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
        seen_ids: set[int] = set()
        for ctrl in (*lock_controls, *btn_refs.values()):
            if ctrl is None or id(ctrl) in seen_ids:
                continue
            seen_ids.add(id(ctrl))
            try:
                ctrl.set_enabled(not val)
            except Exception:
                pass
        if refresh_shell:
            refresh_shell()

    if not os.path.exists(cur_db):
        with ui.column().classes(
            "w-full p-3.5 bg-blue-50 border border-blue-200 rounded-xl text-blue-900 gap-1"
        ):
            ui.label("👋 检测到数据库尚未初始化。首次使用请按顺序操作：").classes("text-xs font-bold")
            ui.label(
                "1️⃣ 在下方选择通达信 vipdoc 目录 → 点击「🆕 初始化行情（首次全量）」；"
                "  2️⃣ 完成后点击「🆕 本项目初始化历史」；"
                "  之后每天收盘只需点击「🔄 日常增量刷新」即可。"
            ).classes("text-xs")

    # ── 目录浏览弹窗（纯 Python，不依赖 tkinter）────────────────────────────
    browse_state = {"cur": state["vipdoc"] or _list_drives()[0]}
    browse_dlg = ui.dialog()
    with browse_dlg:
        with ui.card().classes("ms-card w-[540px] max-w-[92vw] p-4 gap-2"):
            ui.label("📂 选择通达信 vipdoc 目录").classes("text-sm font-bold text-slate-800")

            @ui.refreshable
            def browse_body() -> None:
                cur_dir = browse_state["cur"] if os.path.isdir(browse_state["cur"]) else _list_drives()[0]
                cur = os.path.abspath(cur_dir)
                ui.input("当前目录", value=cur).props("dense outlined readonly").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    def _up() -> None:
                        browse_state["cur"] = os.path.dirname(cur.rstrip("\\/")) or cur
                        browse_body.refresh()
                    ui.button("⬆️ 上级", on_click=_up).props("outline dense")

                    def _pick() -> None:
                        state["vipdoc"] = cur
                        _save_vipdoc(cur)
                        vip_input.set_value(cur)
                        browse_dlg.close()
                        ui.notify(f"已选定目录：{cur}", type="positive")
                    ui.button("✅ 选定此目录", on_click=_pick).props("color=primary unelevated dense")
                    ui.button("关闭", on_click=browse_dlg.close).props("flat dense")

                drives = _list_drives()
                if len(drives) > 1:
                    with ui.row().classes("gap-1 flex-wrap"):
                        for drv in drives:
                            ui.button(
                                drv,
                                on_click=lambda d=drv: (browse_state.__setitem__("cur", d), browse_body.refresh()),
                            ).props("outline dense size=sm")

                try:
                    subs = sorted(
                        [e for e in os.listdir(cur) if os.path.isdir(os.path.join(cur, e)) and not e.startswith(".")],
                        key=str.lower,
                    )[:250]
                except Exception as exc:
                    ui.label(f"无法读取目录：{exc}").classes("text-red-600 text-xs")
                    subs = []
                with ui.scroll_area().classes("h-64 w-full border rounded p-1"):
                    for nm in subs:
                        sub_p = os.path.join(cur, nm)
                        ui.button(
                            f"📁 {nm}",
                            on_click=lambda p=sub_p: (browse_state.__setitem__("cur", p), browse_body.refresh()),
                        ).props("flat dense align=left no-caps").classes("w-full text-xs")

            browse_body()

    # ── 二次确认弹窗（防误触全量删表重建）──────────────────────────────────
    confirm_tdx_dlg = ui.dialog()
    with confirm_tdx_dlg:
        with ui.card().classes("ms-card w-[480px] max-w-[92vw] p-4 gap-3"):
            ui.label("⚠️ 确认全量初始化通达信行情库？").classes("text-sm font-bold text-amber-800")
            ui.label(
                f"该操作会删除并重建行情计算库：{cur_db}。\n"
                "🛡️ 你的实盘账本、持仓、净值与历史涨跌停池已物理隔离于 user_vault.db，"
                "删除前会自动抢救迁移并生成滚动备份，不受本次重建影响。"
            ).classes("text-xs text-slate-600 whitespace-pre-line")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=confirm_tdx_dlg.close).props("outline dense")
                ui.button(
                    "✅ 确认初始化行情",
                    on_click=lambda: (confirm_tdx_dlg.close(), asyncio.create_task(_do_tdx_init())),
                ).props("color=warning unelevated dense")

    confirm_rps_dlg = ui.dialog()
    with confirm_rps_dlg:
        with ui.card().classes("ms-card w-[480px] max-w-[92vw] p-4 gap-3"):
            ui.label("⚠️ 确认全量重算本项目所有历史指标表？").classes("text-sm font-bold text-amber-800")
            ui.label(
                "初始化历史会清空并全量重算本项目所有派生计算表（RPS / 三线红 / 市场宽度 / 活跃度 / 14 策略形态选股），"
                "耗时较长（个人沉淀库 user_vault.db 不受影响）。"
            ).classes("text-xs text-slate-600")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=confirm_rps_dlg.close).props("outline dense")
                ui.button(
                    "✅ 确认初始化历史",
                    on_click=lambda: (confirm_rps_dlg.close(), asyncio.create_task(_do_refresh("init"))),
                ).props("color=warning unelevated dense")

    log_ref: dict[str, Any] = {"box": None, "exp": None}

    def _open_and_log(msg: str) -> None:
        if log_ref["exp"] is not None and not log_ref["exp"].value:
            log_ref["exp"].set_value(True)
        if log_ref["box"] is not None:
            log_ref["box"].push(msg)

    async def _run_subproc(cmd: list[str]) -> int:
        env = dict(os.environ)
        env["PYTHONPATH"] = repo_root + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        _open_and_log("$ " + " ".join(cmd))
        loop = asyncio.get_running_loop()

        def _exec_stream() -> int:
            proc = subprocess.Popen(
                cmd, cwd=repo_root, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
            assert proc.stdout is not None
            for ln in proc.stdout:
                line = ln.rstrip("\r\n")
                if line:
                    loop.call_soon_threadsafe(_open_and_log, line)
            proc.wait()
            return int(proc.returncode)

        rc = await run.io_bound(_exec_stream)
        _open_and_log(f"[exit {rc}]")
        return rc

    async def _do_tdx_init() -> None:
        if state["running"]:
            return
        vip = str(vip_input.value or "").strip()
        if not vip:
            ui.notify("请先填写或浏览选择通达信 vipdoc 目录", type="warning")
            return
        if not os.path.exists(tdx2db_bin):
            ui.notify(f"未找到 {tdx2db_bin}，请先将 tdx2db 放入项目根目录", type="negative")
            return

        from core.vault import backup_vault

        _set_running(True, "正在全量初始化 tdx2db 行情库", active_btn=btn_refs.get("tdx_init"))
        _release_db_connections(cur_db)
        try:
            def _rescue_and_remove() -> str | None:
                if os.path.exists(cur_db):
                    from core.db import get_connection
                    try:
                        mcon = get_connection(cur_db)
                        mcon.close()
                    except Exception:
                        pass
                bk = backup_vault(cur_db, keep=7)
                if os.path.exists(cur_db):
                    os.remove(cur_db)
                return str(bk) if bk else None

            bk_path = await run.io_bound(_rescue_and_remove)
            if bk_path:
                _open_and_log(f"🛡️ 已自动备份沉淀库至 {bk_path}")
            _open_and_log(f"已清理旧行情库 {cur_db}，开始导入通达信日线...")
            rc = await _run_subproc([tdx2db_bin, "init", "--dburi", dburi, "--dayfiledir", vip])
            if rc == 0:
                ui.notify("通达信行情全量导入完成！接下来请点击「🆕 本项目初始化历史」。", type="positive", timeout=6000)
            else:
                ui.notify(f"tdx2db 初始化失败 (exit {rc})", type="negative")
        except Exception as exc:
            _open_and_log(f"[error] {exc}")
            ui.notify(f"初始化异常：{exc}", type="negative")
        finally:
            clear_all_caches()
            _set_running(False)
            vault_status_view.refresh()

    async def _do_refresh(mode: str) -> None:
        if state["running"]:
            return
        py = sys.executable
        _set_running(
            True,
            f"正在执行：{'本项目初始化历史' if mode == 'init' else '日常增量刷新'}",
            active_btn=btn_refs.get("rps_init" if mode == "init" else "daily"),
        )
        _release_db_connections(cur_db)
        try:
            ok = True
            if os.path.exists(tdx2db_bin):
                _open_and_log("① tdx2db cron 增量同步通达信行情...")
                rc = await _run_subproc([tdx2db_bin, "cron", "--dburi", dburi])
                ok = (rc == 0)
            if ok:
                _open_and_log("② 重算本项目指标表...")
                if mode == "init":
                    rc2 = await _run_subproc(_cli_cmd(py, repo_root, "--db", cur_db, "--init-history", "--drop-tables"))
                else:
                    args = ["--db", cur_db]
                    if state["sync_dragon"]:
                        args.append("--sync-dragon-feed")
                    rc2 = await _run_subproc(_cli_cmd(py, repo_root, *args))
                if rc2 == 0:
                    ui.notify("数据更新完成！", type="positive")
                else:
                    ui.notify(f"数据计算失败 (exit {rc2})", type="negative")
            else:
                ui.notify("tdx2db 增量行情更新失败，已中止后续计算", type="negative")
        finally:
            clear_all_caches()
            _set_running(False)
            feed_status_view.refresh()
            vault_status_view.refresh()

    async def _do_sync_dragon() -> None:
        if state["running"]:
            return
        import yaml
        from core.dragon_feed import sync_dragon_feed

        _set_running(True, "正在同步 Dragon Feed", active_btn=btn_refs.get("sync_dragon"))
        try:
            cfg_file = Path(repo_root) / "config" / "thresholds.yaml"
            try:
                with open(cfg_file, encoding="utf-8") as f:
                    dm_cfg = (yaml.safe_load(f) or {}).get("dragon_feed") or {}
            except Exception:
                dm_cfg = {}

            res = await run.io_bound(
                lambda: sync_dragon_feed(
                    db_path=cur_db,
                    repo=dm_cfg.get("repo"),
                    tag=dm_cfg.get("release_tag"),
                )
            )
            sev, msg = format_feed_sync_notice(res)
            _open_and_log(f"[dragon_feed] {msg}")
            ui.notify(msg, type=sev, timeout=6000)
        except Exception as exc:
            _open_and_log(f"[dragon_feed] 同步异常: {exc}")
            ui.notify(f"Dragon Feed 同步异常：{exc}", type="warning")
        finally:
            clear_all_caches()
            _set_running(False)
            feed_status_view.refresh()

    # ── 1. 通达信数据源配置与全量行情导入 ─────────────────────────────────
    with ui.card().classes("ms-card w-full p-4 gap-3"):
        with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
            ui.label("1. 通达信本地行情数据（tdx2db）").classes("text-sm font-bold text-slate-800")
            ui.label(f"当前行情库：{cur_db}").classes("text-xs text-slate-400 font-mono")
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            vip_input = ui.input(
                label="vipdoc 路径（如 D:\\new_tdx\\vipdoc，首次初始化行情使用）",
                value=state["vipdoc"],
                on_change=lambda e: (state.__setitem__("vipdoc", str(e.value or "").strip()), _save_vipdoc(state["vipdoc"])),
            ).props("dense outlined").classes("flex-1 min-w-[260px]")
            browse_btn = ui.button(
                "📂 浏览选择目录",
                on_click=lambda: (browse_state.__setitem__("cur", state["vipdoc"] or _list_drives()[0]), browse_body.refresh(), browse_dlg.open()),
            ).props("outline dense")

            def _prompt_tdx_init() -> None:
                if state["running"]:
                    return
                if not str(vip_input.value or "").strip():
                    ui.notify("请先选择通达信 vipdoc 目录", type="warning")
                    return
                confirm_tdx_dlg.open()

            tdx_init_btn = ui.button("🆕 初始化行情（首次全量，删除重建）", on_click=_prompt_tdx_init).props("outline dense color=warning")
            btn_refs["tdx_init"] = tdx_init_btn
            lock_controls.extend([browse_btn, tdx_init_btn])

    # ── 2. 本项目数据刷新 & Dragon Feed 同步 ──────────────────────────────
    with ui.card().classes("ms-card w-full p-4 gap-3"):
        ui.label("2. 本项目数据（RPS / 三线红 / 市场宽度 / 14 策略形态）与 Dragon Feed").classes("text-sm font-bold text-slate-800")
        ui.label("「日常增量刷新 / 本项目初始化历史」会先调用 tdx2db cron 增量更新行情，再完整重算指标表。").classes(
            "text-xs text-slate-500"
        )
        ui.checkbox(
            "日常刷新时同时同步 Dragon Feed（--sync-dragon-feed）",
            value=True,
            on_change=lambda e: state.__setitem__("sync_dragon", bool(e.value)),
        ).props("dense")

        with ui.row().classes("w-full gap-3 flex-wrap"):
            daily_btn = ui.button("🔄 日常增量刷新", on_click=lambda: _do_refresh("daily")).props("color=primary unelevated")
            rps_init_btn = ui.button("🆕 本项目初始化历史", on_click=lambda: None if state["running"] else confirm_rps_dlg.open()).props("outline color=warning")
            sync_dragon_btn = ui.button("🐉 同步 Dragon Feed", on_click=_do_sync_dragon).props("outline color=primary")
            btn_refs["daily"] = daily_btn
            btn_refs["rps_init"] = rps_init_btn
            btn_refs["sync_dragon"] = sync_dragon_btn
            lock_controls.extend([daily_btn, rps_init_btn, sync_dragon_btn])

        @ui.refreshable
        def feed_status_view() -> None:
            st_info = _read_local_dragon_feed_status(cur_db)
            if st_info["exists"]:
                ui.label(
                    f"🐉 本地 Dragon Feed 最新日期：{st_info['as_of_date'] or '未知'} ｜ 目录：{st_info['feed_dir']}"
                ).classes("text-xs text-emerald-700")
            else:
                ui.label(
                    f"🐉 本地 Dragon Feed：尚未同步（目录：{st_info['feed_dir'] or '未配置'}；未同步时纯量价模式仍可离线正常运行）"
                ).classes("text-xs text-slate-500")

        feed_status_view()

    # ── 3. 沉淀库保护（user_vault.db）────────────────────────────────────
    with ui.card().classes("ms-card w-full p-4 gap-3"):
        ui.label("3. 个人沉淀数据保护（独立 user_vault.db，与行情库物理隔离）").classes("text-sm font-bold text-slate-800")

        @ui.refreshable
        def vault_status_view() -> None:
            from core.vault import get_vault_stats

            v_stats = get_vault_stats(cur_db)
            if v_stats["exists"]:
                if v_stats.get("locked"):
                    ui.label(
                        f"🛡️ 沉淀库：{v_stats['vault_path']}（{v_stats['size_mb']:.2f} MB）"
                        f" ｜ 后台写入中 ｜ 已存备份 {v_stats['backup_count']} 份"
                    ).classes("text-xs text-slate-600")
                else:
                    tbls = v_stats["tables"]
                    zt_tot = tbls.get("zt_pool_daily", 0) + tbls.get("dt_pool_daily", 0) + tbls.get("zbgc_pool_daily", 0)
                    ui.label(
                        f"🛡️ 沉淀库：{v_stats['vault_path']}（{v_stats['size_mb']:.2f} MB）"
                        f" ｜ 交割账本 {tbls.get('trades_ledger', 0)} 笔"
                        f" ｜ 持仓 {tbls.get('portfolio_positions', 0)} 只"
                        f" ｜ 净值 {tbls.get('account_nav_daily', 0)} 天"
                        f" ｜ 指令单 {tbls.get('swing_order_sheet_daily', 0)} 条"
                        f" ｜ 涨跌停池 {zt_tot} 条"
                        f" ｜ 已存备份 {v_stats['backup_count']} 份"
                    ).classes("text-xs text-slate-600")
            else:
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    ui.label(
                        f"🛡️ 沉淀库：{v_stats['vault_path'] or '未配置'}（尚未拆分，首次刷新、记账或点击右侧按钮时自动无损迁移旧库数据）"
                    ).classes("text-xs text-slate-500")
                    if os.path.exists(cur_db):
                        async def _do_split_vault() -> None:
                            if state["running"]:
                                return
                            from core.db import init_tables
                            _set_running(True, "正在拆分迁移旧库沉淀数据", active_btn=btn_refs.get("split_vault"))
                            try:
                                await run.io_bound(lambda: _run_db_write(cur_db, lambda wcon: init_tables(wcon)))
                                ui.notify("已完成旧库沉淀数据拆分迁移至 user_vault.db", type="positive")
                            except Exception as exc:
                                ui.notify(f"拆分迁移失败：{exc}", type="negative")
                            finally:
                                _set_running(False)
                                vault_status_view.refresh()

                        split_btn = ui.button("🔄 立即拆分迁移旧库沉淀数据", on_click=_do_split_vault).props("outline dense size=sm color=primary")
                        btn_refs["split_vault"] = split_btn
                        split_btn.set_enabled(not state["running"])

        vault_status_view()

        async def _do_backup() -> None:
            if state["running"]:
                return
            from core.vault import backup_vault
            _set_running(True, "正在备份沉淀库", active_btn=btn_refs.get("backup"))
            try:
                _release_db_connections(cur_db)
                bak = await run.io_bound(lambda: backup_vault(cur_db, keep=7))
                if bak:
                    ui.notify(f"沉淀库已备份至：{bak}（自动保留最近 7 份）", type="positive")
                    _open_and_log(f"[vault] backup -> {bak}")
                else:
                    ui.notify("沉淀库尚未创建，无需备份", type="info")
            except Exception as exc:
                ui.notify(f"备份失败：{exc}", type="negative")
            finally:
                _set_running(False)
                vault_status_view.refresh()

        async def _do_export(fmt: str) -> None:
            if state["running"]:
                return
            from core.vault import export_vault_archive
            _set_running(True, f"正在导出 {fmt.upper()} 归档", active_btn=btn_refs.get(f"export_{fmt}"))
            try:
                _release_db_connections(cur_db)
                res = await run.io_bound(lambda: export_vault_archive(cur_db, fmt=fmt))
                ui.notify(f"已导出标准 {fmt.upper()} 归档至：{res.get('out_dir')}", type="positive")
                _open_and_log(f"[vault] export ({fmt}) -> {res.get('out_dir')}")
            except Exception as exc:
                ui.notify(f"导出 {fmt.upper()} 失败：{exc}", type="negative")
            finally:
                _set_running(False)

        with ui.row().classes("gap-3 flex-wrap"):
            backup_btn = ui.button("💾 立即备份沉淀库", on_click=_do_backup).props("outline dense color=primary")
            export_csv_btn = ui.button("📦 导出标准 CSV 归档", on_click=lambda: _do_export("csv")).props("outline dense")
            export_pq_btn = ui.button("📦 导出标准 Parquet 归档", on_click=lambda: _do_export("parquet")).props("outline dense")
            btn_refs["backup"] = backup_btn
            btn_refs["export_csv"] = export_csv_btn
            btn_refs["export_parquet"] = export_pq_btn
            lock_controls.extend([backup_btn, export_csv_btn, export_pq_btn])

    log_exp = ui.expansion("📜 任务执行日志终端（执行任务时自动展开）", value=False).classes("ms-card w-full")
    log_ref["exp"] = log_exp
    with log_exp:
        log_ref["box"] = ui.log(max_lines=500).classes(
            "w-full h-56 bg-slate-900 text-slate-100 rounded-lg p-2.5 font-mono text-xs"
        )
