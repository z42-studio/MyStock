"""数据与更新管理 NiceGUI 视图（通达信增量更新、Dragon Feed 同步、user_vault.db 沉淀库保护、异步日志流）。"""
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
        "logs": "",
    }

    def _set_running(val: bool, reason: str = "") -> None:
        state["running"] = val
        if app_state is not None:
            app_state["dm_running"] = val
            app_state["lock_reason"] = reason
        if refresh_shell:
            refresh_shell()

    # ── 目录浏览弹窗（纯 Python，不依赖 tkinter）────────────────────────────
    browse_state = {"cur": state["vipdoc"] or _list_drives()[0]}
    browse_dlg = ui.dialog()
    with browse_dlg:
        with ui.card().classes("w-[540px] max-w-[92vw] p-4 gap-2"):
            ui.label("📂 选择通达信 vipdoc 目录").classes("text-sm font-bold")

            @ui.refreshable
            def browse_body() -> None:
                cur = os.path.abspath(browse_state["cur"])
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
                            ui.button(drv, on_click=lambda d=drv: (browse_state.__setitem__("cur", d), browse_body.refresh())).props("flat dense size=sm")

                try:
                    subs = sorted(
                        [e for e in os.listdir(cur) if os.path.isdir(os.path.join(cur, e)) and not e.startswith(".")],
                        key=str.lower,
                    )[:200]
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

    # ── 1. 通达信数据源配置 ───────────────────────────────────────────────
    with ui.card().classes("ms-card w-full p-4 gap-3"):
        ui.label("1. 通达信本地行情目录（vipdoc）").classes("text-sm font-bold text-slate-800")
        with ui.row().classes("w-full items-center gap-2"):
            vip_input = ui.input(
                label="vipdoc 路径（如 D:\\new_tdx\\vipdoc）",
                value=state["vipdoc"],
                on_change=lambda e: (state.__setitem__("vipdoc", str(e.value or "").strip()), _save_vipdoc(state["vipdoc"])),
            ).props("dense outlined").classes("flex-1")
            ui.button("📂 浏览...", on_click=lambda: (browse_body.refresh(), browse_dlg.open())).props("outline dense")

    # ── 2. 本项目数据刷新 & Dragon Feed 同步 ──────────────────────────────
    log_ref: dict[str, Any] = {"box": None}

    def _log(msg: str) -> None:
        if log_ref["box"] is not None:
            log_ref["box"].push(msg)

    async def _run_subproc(cmd: list[str]) -> int:
        env = dict(os.environ)
        env["PYTHONPATH"] = repo_root + os.pathsep + env.get("PYTHONPATH", "")
        _log("$ " + " ".join(cmd))

        def _exec_sync() -> tuple[int, list[str]]:
            out_lines: list[str] = []
            proc = subprocess.Popen(
                cmd, cwd=repo_root, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
            for ln in proc.stdout:  # type: ignore[union-attr]
                out_lines.append(ln.rstrip("\n"))
            proc.wait()
            return int(proc.returncode), out_lines

        rc, lines = await run.io_bound(_exec_sync)
        for ln in lines[-200:]:
            _log(ln)
        return rc

    async def _do_refresh(mode: str) -> None:
        if state["running"]:
            return
        vip = str(vip_input.value or "").strip()
        tdx2db = os.path.join(repo_root, "tdx2db.exe" if os.name == "nt" else "tdx2db")
        py = sys.executable
        _set_running(True, f"正在执行：{'初始化历史' if mode == 'init' else '日常增量刷新'}")
        _release_db_connections(cur_db)
        try:
            ok = True
            if vip and os.path.exists(tdx2db):
                if mode == "init":
                    rc = await _run_subproc([tdx2db, "init", "--vipdoc", vip, "--db", cur_db])
                else:
                    rc = await _run_subproc([tdx2db, "update", "--vipdoc", vip, "--db", cur_db])
                ok = (rc == 0)
            if ok:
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
                ui.notify("tdx2db 行情更新失败，已中止后续计算", type="negative")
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

        _set_running(True, "正在同步 Dragon Feed")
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
            _log(f"[dragon_feed] {msg}")
            ui.notify(msg, type=sev, timeout=6000)
        except Exception as exc:
            _log(f"[dragon_feed] 同步异常: {exc}")
            ui.notify(f"Dragon Feed 同步异常：{exc}", type="warning")
        finally:
            clear_all_caches()
            _set_running(False)
            feed_status_view.refresh()

    with ui.card().classes("ms-card w-full p-4 gap-3"):
        ui.label("2. 本项目数据刷新与 Dragon Feed 同步").classes("text-sm font-bold text-slate-800")
        ui.checkbox(
            "日常刷新时同时同步 Dragon Feed（--sync-dragon-feed）",
            value=True,
            on_change=lambda e: state.__setitem__("sync_dragon", bool(e.value)),
        ).props("dense")

        with ui.row().classes("w-full gap-3 flex-wrap"):
            ui.button("🔄 日常增量刷新", on_click=lambda: _do_refresh("daily")).props("color=primary unelevated")
            ui.button("🆕 初始化历史（全量重建）", on_click=lambda: _do_refresh("init")).props("outline color=warning")
            ui.button("🐉 同步 Dragon Feed", on_click=_do_sync_dragon).props("outline color=primary")

        @ui.refreshable
        def feed_status_view() -> None:
            st_info = _read_local_dragon_feed_status(cur_db)
            if st_info["exists"]:
                ui.label(f"🐉 本地 Dragon Feed 最新日期：{st_info['as_of_date'] or '未知'} ｜ 目录：{st_info['feed_dir']}").classes("text-xs text-emerald-700")
            else:
                ui.label(f"🐉 本地 Dragon Feed：尚未同步（目录：{st_info['feed_dir'] or '未配置'}）").classes("text-xs text-slate-500")

        feed_status_view()

    # ── 3. 沉淀库保护（user_vault.db）────────────────────────────────────
    with ui.card().classes("ms-card w-full p-4 gap-3"):
        ui.label("3. 个人沉淀数据保护（user_vault.db 物理隔离）").classes("text-sm font-bold text-slate-800")

        @ui.refreshable
        def vault_status_view() -> None:
            from core.vault import get_vault_stats, resolve_vault_path
            vpath = resolve_vault_path(cur_db)
            if vpath and vpath.is_file():
                try:
                    info = get_vault_stats(cur_db)
                    sz_mb = round(vpath.stat().st_size / (1024 * 1024), 2)
                    tbls = info.get("tables") or {}
                    counts = " · ".join(f"{k}:{v}" for k, v in tbls.items() if v)
                    ui.label(f"🛡️ {vpath.name} ({sz_mb} MB) ｜ {counts or '已就绪'}").classes("text-xs text-slate-600")
                except Exception:
                    ui.label(f"🛡️ {vpath}").classes("text-xs text-slate-600")
            else:
                ui.label("尚未生成 user_vault.db（首次写入账本或情绪池时自动创建）。").classes("text-xs text-slate-400")

        vault_status_view()

        async def _do_backup() -> None:
            from core.vault import backup_vault
            try:
                _release_db_connections(cur_db)
                bak = await run.io_bound(lambda: backup_vault(cur_db))
                ui.notify(f"沉淀库已备份至：{bak}", type="positive")
                _log(f"[vault] backup -> {bak}")
            except Exception as exc:
                ui.notify(f"备份失败：{exc}", type="negative")

        async def _do_export() -> None:
            from core.vault import export_vault_archive
            try:
                _release_db_connections(cur_db)
                res = await run.io_bound(lambda: export_vault_archive(cur_db))
                ui.notify(f"已导出沉淀迁移包：{res.get('out_dir')}", type="positive")
                _log(f"[vault] export -> {res.get('out_dir')}")
            except Exception as exc:
                ui.notify(f"导出失败：{exc}", type="negative")

        with ui.row().classes("gap-3 flex-wrap"):
            ui.button("💾 一键备份沉淀库", on_click=_do_backup).props("outline dense color=primary")
            ui.button("📦 导出 Parquet+JSON 迁移包", on_click=_do_export).props("outline dense")

    with ui.expansion("📜 任务执行日志终端", value=False).classes("ms-card w-full"):
        log_ref["box"] = ui.log(max_lines=400).classes(
            "w-full h-52 bg-slate-900 text-slate-100 rounded-lg p-2.5 font-mono text-xs"
        )
