"""A股动量与择时工作台 — Streamlit 入口路由。

模块拆分结构：
    ui/db_state.py          — 进程级 DuckDB 连接池、RLock 互斥锁与公共加载器
    ui/kline_modal.py       — 个股 K 线弹窗与上下只切换组件
    ui/views/sanxianhong.py — 📈 三线红榜单（长周期 + 短周期）
    ui/views/screen.py      — 🔍 自选筛选
    ui/views/breadth.py     — 🌡️ 市场宽度 + 择时雷达 + TRIN
    ui/views/sentiment.py   — 🧭 情绪周期（涨跌停/炸板池）
    ui/views/turnover.py    — 💰 成交额分布与资金主力区
    ui/views/volume_surge.py— 📊 放量异动
    ui/views/patterns.py    — 🎯 形态选股（Sequoia-X）
    ui/views/swing.py       — ⚔️ EOD Systematic Swing 工作台
    ui/views/data_mgmt.py   — ⚙️ 数据管理与沉淀库保护
    ui/views/sql_console.py — 🧪 只读 SQL 诊断台

Run from repo root:
    streamlit run ui/streamlit_app.py -- --db /path/to/your.duckdb
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent))  # 仓库根，供 import core.* / ui.*

st.set_page_config(
    page_title="MyStock · A股动量与择时工作台",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

from ui.db_state import (
    REPO_ROOT,
    _db_path_from_args,
    _load_latest_trade_date,
    get_con,
)
from ui.theme import (
    inject_theme_css,
    render_page_header,
    render_sidebar_brand,
    render_sidebar_db_card,
    render_sidebar_nav,
)


def main() -> None:
    inject_theme_css()

    db_path = _db_path_from_args()
    if not db_path:
        # 默认数据库：仓库 data/tdx.db，无需用户选择
        os.makedirs(REPO_ROOT / "data", exist_ok=True)
        db_path = str(REPO_ROOT / "data" / "tdx.db")

    db_exists = os.path.exists(db_path)
    dm_running = bool(st.session_state.get("dm_running"))
    sw_running = bool(st.session_state.get("sw_running"))
    nav_locked = dm_running or sw_running

    # 数据库可能尚未初始化（首次使用），连接失败时仍允许进入数据管理模块；
    # 数据管理任务运行期间不主动建立只读连接，避免与写入子进程争用 DuckDB 文件锁。
    con_id: int | None = None
    con_err: str | None = None
    latest_date: str | None = None
    if not dm_running:
        try:
            con = get_con(db_path)
            con_id = id(con)
            if db_exists:
                latest_date = _load_latest_trade_date(con_id, db_path)
        except Exception as e:
            con_err = str(e)

    if "module" not in st.session_state:
        # 首次启动若数据库尚未初始化，直接引导到数据管理
        st.session_state.module = "sanxianhong" if db_exists else "data_mgmt"

    # 执行长耗时 / 写库任务时强制停留在当前任务页，禁止切出
    if dm_running:
        st.session_state.module = "data_mgmt"
    elif sw_running:
        st.session_state.module = "swing_workbench"

    lock_reason = (
        "数据任务执行中，已锁定页面切换"
        if dm_running
        else "波段任务执行中，已锁定页面切换"
    )
    with st.sidebar:
        render_sidebar_brand()
        new_mod = render_sidebar_nav(
            st.session_state.module,
            locked=nav_locked,
            lock_reason=lock_reason,
        )
        if not nav_locked and new_mod != st.session_state.module:
            st.session_state.module = new_mod
            st.rerun()
        render_sidebar_db_card(db_path, db_exists, latest_date=latest_date)

    module = st.session_state.module
    render_page_header(module, latest_date=latest_date)

    if module == "data_mgmt":
        from ui.views.data_mgmt import render_data_mgmt
        render_data_mgmt(db_path)
        return

    if con_id is None:
        st.error(f"无法连接数据库: {con_err}")
        st.info("如果是首次使用，请先到 ⚙️ 数据与更新管理 初始化数据。")
        return

    if module == "sanxianhong":
        from ui.views.sanxianhong import render_sanxianhong
        render_sanxianhong(con_id, db_path)
    elif module == "sanxianhong_short":
        from ui.views.sanxianhong import render_sanxianhong_short
        render_sanxianhong_short(con_id, db_path)
    elif module == "screen":
        from ui.views.screen import render_screen
        render_screen(con_id, db_path)
    elif module == "breadth":
        from ui.views.breadth import render_breadth
        render_breadth(con_id, db_path)
    elif module == "turnover":
        from ui.views.turnover import render_turnover
        render_turnover(con_id, db_path)
    elif module == "volume_surge":
        from ui.views.volume_surge import render_volume_surge
        render_volume_surge(con_id, db_path)
    elif module == "patterns":
        from ui.views.patterns import render_patterns
        render_patterns(con_id, db_path)
    elif module == "swing_workbench":
        from ui.views.swing import render_swing_workbench
        render_swing_workbench(con_id, db_path)
    elif module == "sql_console":
        from ui.views.sql_console import render_sql_console
        render_sql_console(con_id, db_path)
    elif module == "sentiment":
        from ui.views.sentiment import render_sentiment
        render_sentiment(con_id, db_path)


if __name__ == "__main__":
    main()
