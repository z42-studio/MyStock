"""Streamlit 全页面冒烟测试：校验模块化拆分后 11 个页面均能正常加载与无异常渲染。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from core.db import get_connection, init_tables

ALL_UI_MODULES = (
    "sanxianhong",
    "sanxianhong_short",
    "screen",
    "breadth",
    "turnover",
    "volume_surge",
    "patterns",
    "swing_workbench",
    "sql_console",
    "sentiment",
    "data_mgmt",
)


@pytest.fixture(scope="module")
def empty_smoke_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("ui_smoke") / "tdx.db"
    con = get_connection(db)
    init_tables(con)
    con.execute(
        "CREATE TABLE raw_kline_daily ("
        "date DATE, symbol VARCHAR, open DOUBLE, high DOUBLE, "
        "low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE)"
    )
    con.close()
    return db


@pytest.mark.parametrize("module_name", ALL_UI_MODULES)
def test_ui_page_renders_without_exception(empty_smoke_db: Path, module_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["streamlit_app.py", "--db", str(empty_smoke_db)])
    app_path = str(Path(__file__).parent.parent / "ui" / "streamlit_app.py")
    at = AppTest.from_file(app_path, default_timeout=15)
    at.session_state["module"] = module_name
    at.run()
    assert not at.exception, f"Page {module_name} raised: {[str(e.value) for e in at.exception]}"
