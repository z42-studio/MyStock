"""数据管理页面（日常增量刷新、全量初始化、Dragon Feed 同步、沉淀库保护）。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import streamlit as st

from ui.db_state import (
    REPO_ROOT,
    _read_local_dragon_feed_status,
    _release_db_connections,
    _render_feed_sync_notice,
    _run_db_write,
)
from ui.theme import render_page_header, set_page_leave_guard

def _cli_cmd(py: str, repo_root: str, *args: str) -> list[str]:
    """构造运行 cli.run_daily 的命令。

    便携版嵌入式 Python 存在 ._pth 时进入隔离模式：忽略 PYTHONPATH，
    `-m` 也不把 cwd 加进 sys.path，导致 `python -m cli.run_daily` 报
    No module named 'cli'。这里改用 -c 在运行时显式插入 repo_root 到
    sys.path 再调用 CLI，与 ._pth/PYTHONPATH 无关，最稳。
    """
    boot = (
        "import sys; sys.path.insert(0, r'%s'); "
        "from cli.run_daily import main; main()" % repo_root
    )
    return [py, "-c", boot, *args]


def _run_command(cmd: list[str], cwd: str | None = None) -> bool:
    """运行命令并把输出实时打到 UI。返回是否成功。"""
    import subprocess

    # 便携版嵌入式 Python 的 ._pth 会隔离 sys.path、不含当前目录，
    # 于是 `python -m cli.run_daily` 即使 cwd=仓库根也 import 不到 cli。
    # 显式把 cwd 注入 PYTHONPATH 兜底，保证子进程能导入项目包。
    env = None
    if cwd:
        env = dict(os.environ)
        env["PYTHONPATH"] = cwd + os.pathsep + env.get("PYTHONPATH", "")

    st.code(" ".join(cmd), language="bash")
    placeholder = st.empty()
    lines: list[str] = []
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except FileNotFoundError as e:
        st.error(f"无法启动: {e}")
        return False

    for line in proc.stdout:  # type: ignore[union-attr]
        lines.append(line.rstrip("\n"))
        placeholder.code("\n".join(lines[-200:]))
    proc.wait()
    if proc.returncode == 0:
        st.success(f"完成 (exit {proc.returncode})")
        return True
    st.error(f"失败 (exit {proc.returncode})")
    return False


def _list_drives() -> list[str]:
    """Windows 列出盘符；其它平台返回根。"""
    import os
    import string
    if os.name == "nt":
        return [f"{d}:\\" for d in string.ascii_uppercase
                if os.path.exists(f"{d}:\\")]
    return ["/"]


def _dir_browser(state_key: str, on_select) -> None:
    """纯 Python 目录浏览器（不依赖 tkinter）。

    state_key: session_state 里保存"当前浏览目录"的键
    on_select: 选定目录时的回调，参数为绝对路径
    """
    import os

    cur = st.session_state.get(state_key) or (_list_drives()[0])
    cur = os.path.abspath(cur)
    st.text_input("当前目录", value=cur, key=f"{state_key}_show", disabled=True)

    # 顶部：上级 + 选定
    cols = st.columns(2)
    if cols[0].button("⬆️ 上级", use_container_width=True, key=f"{state_key}_up"):
        parent = os.path.dirname(cur.rstrip("\\/")) or cur
        st.session_state[state_key] = parent
        st.rerun()
    if cols[1].button("✅ 选定此目录", type="primary", use_container_width=True,
                      key=f"{state_key}_sel"):
        on_select(cur)
        return
    # 盘符快捷切换（Windows 多盘）
    drives = _list_drives()
    if len(drives) > 1:
        dcols = st.columns(len(drives))
        for i, d in enumerate(drives):
            if dcols[i].button(d, use_container_width=True, key=f"{state_key}_drv_{d}"):
                st.session_state[state_key] = d
                st.rerun()

    # 子目录列表
    try:
        subs = sorted(
            [e for e in os.listdir(cur)
             if os.path.isdir(os.path.join(cur, e)) and not e.startswith(".")],
            key=str.lower,
        )
    except Exception as e:
        st.error(f"无法读取目录：{e}")
        subs = []

    if not subs:
        st.caption("（无子目录）")
    for name in subs[:300]:
        if st.button(f"📁 {name}", use_container_width=True,
                     key=f"{state_key}_d_{name}"):
            st.session_state[state_key] = os.path.join(cur, name)
            st.rerun()


def render_data_mgmt(db_path: str) -> None:
    import os

    repo_root = str(REPO_ROOT)  # ui/ 的上一级即仓库根

    # DB 固定放 data 子目录，不在 UI 配置
    data_dir = os.path.join(repo_root, "data")
    os.makedirs(data_dir, exist_ok=True)
    cur_db = db_path or os.path.join(data_dir, "tdx.db")

    # vipdoc 目录记忆：持久化到 data/dm_config.json
    cfg_path = os.path.join(data_dir, "dm_config.json")

    def _load_vipdoc() -> str:
        try:
            with open(cfg_path, encoding="utf-8") as f:
                return json.load(f).get("vipdoc", "")
        except Exception:
            return ""

    def _save_vipdoc(path: str) -> None:
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"vipdoc": path}, f, ensure_ascii=False)
        except Exception:
            pass

    # 首次进入时把磁盘里记忆的值灌入 session_state
    if "dm_vipdoc" not in st.session_state:
        st.session_state["dm_vipdoc"] = _load_vipdoc()
    # 目录浏览器选定的值（widget 实例化前写入才合法）
    if "dm_vipdoc_pending" in st.session_state:
        st.session_state["dm_vipdoc"] = st.session_state.pop("dm_vipdoc_pending")
    tdx_exe = os.path.join(repo_root, "tdx2db.exe")
    # tdx2db 的 --dburi 只接受正斜杠路径
    dburi = f"duckdb://{cur_db.replace(chr(92), '/')}"

    if not os.path.exists(cur_db):
        st.info(
            "👋 检测到数据库尚未初始化。首次使用请按顺序操作：\n\n"
            "1️⃣ 选择通达信 vipdoc 目录 → 点「tdx2db 初始化」\n\n"
            "2️⃣ 完成后点「本项目初始化历史」\n\n"
            "之后日常只需依次点两个「日常更新 / 刷新」即可。"
        )

    st.caption(f"数据库：`{cur_db}`")
    st.caption("运行前会释放本应用对数据库的连接，避免与 tdx2db 写入冲突。")

    py = sys.executable
    running = bool(st.session_state.get("dm_running"))

    st.divider()
    st.markdown("#### 1. tdx2db 行情数据")

    # ── vipdoc 目录选择 ───────────────────────────────────────────────
    pc1, pc2 = st.columns([1, 3])
    if pc1.button("📂 浏览选择目录", use_container_width=True, key="dm_pick", disabled=running):
        # 初始化浏览起点为当前已填路径
        st.session_state["dm_browse"] = st.session_state.get("dm_vipdoc") or ""
        st.session_state["dm_browse_open"] = True
        st.rerun()
    vipdoc = pc2.text_input("通达信 vipdoc 目录（初始化用）",
                            placeholder=r"C:\new_tdx\vipdoc", key="dm_vipdoc",
                            disabled=running)
    # 手动编辑后也记忆
    if vipdoc and vipdoc != _load_vipdoc():
        _save_vipdoc(vipdoc)

    # 目录浏览器（纯 Python，不依赖 tkinter）
    if st.session_state.get("dm_browse_open") and not running:
        with st.container(border=True):
            st.caption("浏览并选定 vipdoc 目录")

            def _on_select(path: str) -> None:
                # 不能直接改已实例化的 widget state，用 pending 键，下个 run 再写入
                st.session_state["dm_vipdoc_pending"] = path
                _save_vipdoc(path)
                st.session_state["dm_browse_open"] = False
                st.rerun()

            _dir_browser("dm_browse", _on_select)
            if st.button("关闭浏览器", key="dm_browse_close"):
                st.session_state["dm_browse_open"] = False
                st.rerun()

    if st.button("🆕 初始化行情（首次全量，删除重建）", use_container_width=True,
                 key="dm_tdx_init", disabled=running):
        if not vipdoc:
            st.warning("请先选择 vipdoc 目录")
        else:
            st.session_state["dm_confirm_init"] = True

    # 内联二次确认
    if st.session_state.get("dm_confirm_init") and not running:
        st.warning(
            f"⚠️ 初始化会**删除并重建**行情与计算库：\n\n`{cur_db}`\n\n"
            "🛡️ 你的不可再生沉淀数据（实盘账本、持仓、净值与历史涨跌停池）已独立保存于 `user_vault.db`，"
            "删除前会自动抢救迁移并生成备份，不受本次重建影响。"
        )
        cc1, cc2 = st.columns(2)
        if cc1.button("✅ 确认初始化", type="primary", use_container_width=True, key="dm_init_ok"):
            st.session_state.pop("dm_confirm_init", None)
            st.session_state["dm_running"] = True
            st.session_state["dm_task"] = "init"
            st.rerun()
        if cc2.button("取消", use_container_width=True, key="dm_init_cancel"):
            st.session_state.pop("dm_confirm_init", None)
            st.rerun()

    st.divider()
    st.markdown("#### 2. 本项目数据（RPS / 三线红 / 市场宽度 / 形态选股）")
    st.caption("「初始化历史 / 日常刷新」会先用 tdx2db 增量更新行情，再完整重算本项目全部指标表（RPS / 三线红 / 市场宽度 / 形态选股）。")
    st.checkbox(
        "日常刷新时同时同步 Dragon Feed（--sync-dragon-feed）",
        value=True,
        key="dm_sync_dragon_feed",
        disabled=running,
    )
    d1, d2 = st.columns(2)
    if d1.button("🆕 初始化历史", use_container_width=True, key="dm_rps_init", disabled=running):
        st.session_state["dm_confirm_rps_init"] = True
    if d2.button("🔄 日常刷新", type="primary", use_container_width=True, key="dm_rps_daily", disabled=running):
        st.session_state["dm_running"] = True
        st.session_state["dm_task"] = "rps_daily"
        st.rerun()

    # 初始化历史内联二次确认
    if st.session_state.get("dm_confirm_rps_init") and not running:
        st.warning("⚠️ 初始化历史会**删除并重建**本项目所有计算表（RPS / 三线红 / 市场宽度 / 活跃度 / 形态选股），"
                   "彻底清零后全量重算，耗时较长。")
        rc1, rc2 = st.columns(2)
        if rc1.button("✅ 确认初始化历史", type="primary", use_container_width=True, key="dm_rps_init_ok"):
            st.session_state.pop("dm_confirm_rps_init", None)
            st.session_state["dm_running"] = True
            st.session_state["dm_task"] = "rps_init"
            st.rerun()
        if rc2.button("取消", use_container_width=True, key="dm_rps_init_cancel"):
            st.session_state.pop("dm_confirm_rps_init", None)
            st.rerun()

    st.divider()
    st.markdown("#### 3. Dragon Feed 题材特征总线（dragon-engine）")
    dm_feed_st = _read_local_dragon_feed_status(cur_db)
    if dm_feed_st.get("as_of_date"):
        st.caption(
            f"🐉 本地 Dragon Feed 最新日期：**{dm_feed_st['as_of_date']}** ｜ 目录：`{dm_feed_st['feed_dir']}`"
        )
    else:
        st.caption(
            f"🐉 本地 Dragon Feed：**尚未同步**（目录：`{dm_feed_st['feed_dir'] or '未配置'}`；"
            "未同步时纯量价模式仍可离线正常运行）"
        )
    if st.button("🔄 同步 Dragon Feed", use_container_width=True, key="dm_sync_feed_btn", disabled=running):
        st.session_state["dm_running"] = True
        st.session_state["dm_task"] = "sync_dragon_feed"
        st.rerun()

    dm_last_feed_sync = st.session_state.pop("dm_last_feed_sync", None)
    if isinstance(dm_last_feed_sync, dict):
        _render_feed_sync_notice(dm_last_feed_sync)

    st.divider()
    st.markdown("#### 4. 沉淀数据保护（独立 `user_vault.db`，与行情库物理隔离）")
    from core.vault import backup_vault, export_vault_archive, get_vault_stats

    v_stats = get_vault_stats(cur_db)
    if v_stats["exists"]:
        if v_stats.get("locked"):
            st.caption(
                f"🛡️ 沉淀库：`{v_stats['vault_path']}`（{v_stats['size_mb']:.2f} MB）"
                f" ｜ 后台任务写入中，完成后自动刷新表统计 ｜ 已存备份 **{v_stats['backup_count']}** 份"
            )
        else:
            tbls = v_stats["tables"]
            st.caption(
                f"🛡️ 沉淀库：`{v_stats['vault_path']}`（{v_stats['size_mb']:.2f} MB）"
                f" ｜ 交割账本 **{tbls.get('trades_ledger', 0)}** 笔"
                f" ｜ 持仓 **{tbls.get('portfolio_positions', 0)}** 只"
                f" ｜ 净值 **{tbls.get('account_nav_daily', 0)}** 天"
                f" ｜ 涨跌停池 **{tbls.get('zt_pool_daily', 0) + tbls.get('dt_pool_daily', 0) + tbls.get('zbgc_pool_daily', 0)}** 条"
                f" ｜ 已存备份 **{v_stats['backup_count']}** 份"
            )
    else:
        st.caption(
            f"🛡️ 沉淀库：`{v_stats['vault_path'] or '未配置'}`（尚未拆分，首次刷新数据、记账或点击下方按钮时自动无损迁移旧库数据）"
        )
        if os.path.exists(cur_db) and st.button(
            "🔄 立即拆分迁移旧库沉淀数据",
            use_container_width=True,
            key="dm_vault_migrate",
            disabled=running,
        ):
            try:
                from core.db import init_tables
                _run_db_write(cur_db, lambda wcon: init_tables(wcon))
                st.success("已完成旧库沉淀数据拆分迁移至 `user_vault.db`。")
                st.rerun()
            except Exception as e:
                st.error(f"拆分迁移失败：{e}")
    vc1, vc2, vc3 = st.columns(3)
    if vc1.button("💾 立即备份沉淀库", use_container_width=True, key="dm_vault_bk", disabled=running or not v_stats["exists"]):
        try:
            bk_p = backup_vault(cur_db, keep=7)
            if bk_p:
                st.success(f"沉淀库已备份至：`{bk_p}`（自动滚动保留最近 7 份）")
            else:
                st.info("沉淀库尚未创建，无需备份。")
        except Exception as e:
            st.error(f"备份失败：{e}")
    if vc2.button("📦 导出标准 CSV 归档", use_container_width=True, key="dm_vault_csv", disabled=running or not v_stats["exists"]):
        try:
            exp = export_vault_archive(cur_db, fmt="csv")
            st.success(f"已导出标准 CSV 归档至：`{exp['out_dir']}`")
        except Exception as e:
            st.error(f"导出 CSV 失败：{e}")
    if vc3.button("📦 导出标准 Parquet 归档", use_container_width=True, key="dm_vault_pq", disabled=running or not v_stats["exists"]):
        try:
            exp = export_vault_archive(cur_db, fmt="parquet")
            st.success(f"已导出标准 Parquet 归档至：`{exp['out_dir']}`")
        except Exception as e:
            st.error(f"导出 Parquet 失败：{e}")

    # ── 任务执行（侧边栏与页面按钮均已锁定状态下运行）──────────────────
    _TASK_LABELS = {
        "init": "tdx2db 全量初始化行情",
        "rps_init": "本项目初始化历史",
        "rps_daily": "日常增量刷新",
        "sync_dragon_feed": "同步 Dragon Feed",
    }
    task = st.session_state.get("dm_task")
    if running and task:
        task_label = _TASK_LABELS.get(task, task)
        st.warning(f"🔒 正在执行：**{task_label}**。执行期间已锁定页面切换，请勿关闭或刷新浏览器…")
        st.session_state["dm_guard_armed"] = True
        set_page_leave_guard(True)
        # 先插一次渲染让弹窗关闭、侧边栏和按钮全部置灰锁定，再跑阻塞命令
        if not st.session_state.get("dm_started"):
            st.session_state["dm_started"] = True
            st.rerun()
        try:
            if task == "sync_dragon_feed":
                import yaml
                from core.dragon_feed import sync_dragon_feed

                cfg_path = Path(repo_root) / "config" / "thresholds.yaml"
                try:
                    with open(cfg_path, encoding="utf-8") as f:
                        _dm_cfg = (yaml.safe_load(f) or {}).get("dragon_feed") or {}
                except Exception:
                    _dm_cfg = {}
                with st.spinner("正在同步 Dragon Feed（支持离线降级）..."):
                    try:
                        dm_sync_res = sync_dragon_feed(
                            db_path=cur_db,
                            repo=_dm_cfg.get("repo"),
                            tag=_dm_cfg.get("release_tag"),
                        )
                    except Exception as exc:
                        dm_sync_res = {
                            "status": "offline_fallback",
                            "feed_dir": dm_feed_st.get("feed_dir") or "",
                            "error": str(exc),
                        }
                _render_feed_sync_notice(dm_sync_res)
            else:
                _release_db_connections(cur_db)
                if task == "init":
                    try:
                        # 删除旧行情库前，先触发一次自动迁移抢救旧库内可能残留的沉淀表，并自动备份 user_vault.db
                        if os.path.exists(cur_db):
                            from core.db import get_connection
                            try:
                                _mcon = get_connection(cur_db)
                                _mcon.close()
                            except Exception:
                                pass
                        bk_p = backup_vault(cur_db, keep=7)
                        if bk_p:
                            st.info(f"🛡️ 已自动备份沉淀库至 `{bk_p.name}`")
                        if os.path.exists(cur_db):
                            os.remove(cur_db)
                            st.info(f"已删除旧行情库 {cur_db}（沉淀库 user_vault.db 保持完好）")
                        removed = True
                    except Exception as e:
                        st.error(f"删除旧数据库失败（可能仍被占用）：{e}")
                        removed = False
                    if removed:
                        _run_command([tdx_exe, "init", "--dburi", dburi, "--dayfiledir", vipdoc])
                elif task in ("rps_init", "rps_daily"):
                    # 先增量更新行情，成功后再重算本项目数据
                    st.markdown("**① tdx2db 增量更新行情**")
                    if _run_command([tdx_exe, "cron", "--dburi", dburi]):
                        st.markdown("**② 重算本项目数据**")
                        if task == "rps_init":
                            _run_command(_cli_cmd(py, repo_root, "--db", cur_db,
                                                  "--init-history", "--drop-tables"),
                                         cwd=repo_root)
                        else:
                            daily_args = ["--db", cur_db]
                            if st.session_state.get("dm_sync_dragon_feed", True):
                                daily_args.append("--sync-dragon-feed")
                            _run_command(_cli_cmd(py, repo_root, *daily_args), cwd=repo_root)
                    else:
                        st.error("行情更新失败，已中止本项目数据计算。")
        finally:
            st.session_state["dm_running"] = False
            st.session_state.pop("dm_task", None)
            st.session_state.pop("dm_started", None)
            st.session_state.pop("dm_guard_armed", None)
            set_page_leave_guard(False)
            st.cache_data.clear()
        # 不自动 rerun，保留命令输出；用按钮恢复界面（解锁侧边栏与操作按钮）
        st.info("任务已结束。点击下方按钮解锁侧边栏导航并刷新最新数据状态。")
        st.button("✅ 完成，解锁导航并返回", type="primary", key="dm_done")
    elif st.session_state.pop("dm_guard_armed", False):
        set_page_leave_guard(False)

