"""NiceGUI 通用金融级 UI 组件库：导航元数据、KPI 卡片、日期导航、AG Grid 个股表、ECharts 封装、Dragon 主线过滤条。"""
from __future__ import annotations

import datetime
import math
from typing import Any, Callable

import numpy as np
import pandas as pd
from nicegui import ui

from ui.db_state import _DRAGON_FILTER_OPTIONS

# ── 4 组复盘动线侧边栏导航定义 ──────────────────────────────────────────
NAV_GROUPS: list[dict[str, Any]] = [
    {
        "label": "大盘择时",
        "modules": [
            {"key": "breadth",   "icon": "radar",      "emoji": "📡", "label": "择时雷达与宽度"},
            {"key": "turnover",  "icon": "payments",   "emoji": "💰", "label": "成交额与主力资金"},
        ],
    },
    {
        "label": "动量选股",
        "modules": [
            {"key": "sanxianhong",       "icon": "trending_up",  "emoji": "📈", "label": "三线红 · 长周期"},
            {"key": "sanxianhong_short", "icon": "bolt",         "emoji": "⚡", "label": "三线红 · 短周期"},
            {"key": "patterns",          "icon": "track_changes","emoji": "🎯", "label": "14 策略形态选股"},
            {"key": "volume_surge",      "icon": "bar_chart",    "emoji": "📊", "label": "成交额放量异动"},
        ],
    },
    {
        "label": "情绪与实战",
        "modules": [
            {"key": "sentiment",       "icon": "explore",        "emoji": "🧭", "label": "情绪周期与股池"},
            {"key": "screen",          "icon": "filter_alt",     "emoji": "🔍", "label": "自选 RPS 筛选"},
            {"key": "swing_workbench", "icon": "military_tech",  "emoji": "⚔️", "label": "EOD 波段作战台"},
        ],
    },
    {
        "label": "系统与诊断",
        "modules": [
            {"key": "data_mgmt",   "icon": "settings", "emoji": "⚙️", "label": "数据与更新管理"},
            {"key": "sql_console", "icon": "terminal", "emoji": "🧪", "label": "SQL 只读诊断台"},
        ],
    },
]

MODULE_META: dict[str, dict[str, str]] = {
    "breadth": {
        "group": "大盘择时",
        "title": "📡 择时雷达与市场宽度",
        "subtitle": "大盘牛熊温度计、MA50/NH-NL 全景图与概念主线趋势宽度",
    },
    "turnover": {
        "group": "大盘择时",
        "title": "💰 成交额分布与资金主力区",
        "subtitle": "分位档位成交额占比、资金抱团度与近 60 日演变趋势",
    },
    "sanxianhong": {
        "group": "动量选股",
        "title": "📈 三线红榜单（长周期 RPS 50/120/250）",
        "subtitle": "中期强势动量池，支持块过滤、主线题材挂标与单击弹窗看 K 线",
    },
    "sanxianhong_short": {
        "group": "动量选股",
        "title": "⚡ 三线红榜单（短周期 RPS 5/10/20）",
        "subtitle": "短期爆发主线池，捕捉刚刚启动的强势共振标的",
    },
    "patterns": {
        "group": "动量选股",
        "title": "🎯 14 策略形态选股（Sequoia-X）",
        "subtitle": "量价形态共振池 + Dragon 主线题材过滤 + 策略触发趋势",
    },
    "volume_surge": {
        "group": "动量选股",
        "title": "📊 成交额放量异动（IQR 统计极值）",
        "subtitle": "剔除噪声后的真放量个股、概念题材聚集排行与异动家数趋势",
    },
    "sentiment": {
        "group": "情绪与实战",
        "title": "🧭 市场情绪周期与涨跌停股池",
        "subtitle": "涨停/连板/炸板/断板风险四联图 + 涨停/跌停/炸板三池明细",
    },
    "screen": {
        "group": "情绪与实战",
        "title": "🔍 自选股 RPS 筛选对比",
        "subtitle": "导入自选代码池，对比三线红在榜交集与主线题材角色",
    },
    "swing_workbench": {
        "group": "情绪与实战",
        "title": "⚔️ EOD Systematic Swing 作战台",
        "subtitle": "明日交易指令单、活跃持仓半自动记账、样本外回测与三维场景归因",
    },
    "data_mgmt": {
        "group": "系统与诊断",
        "title": "⚙️ 数据与更新管理",
        "subtitle": "通达信增量更新、Dragon Feed 同步与 user_vault.db 沉淀库保护",
    },
    "sql_console": {
        "group": "系统与诊断",
        "title": "🧪 SQL 只读诊断台",
        "subtitle": "只读查询 DuckDB 主库与沉淀库表结构，支持快捷模板与 CSV 导出",
    },
}

_GLOBAL_CSS = """
<style>
:root {
  --ms-bg: #F6F8FB;
  --ms-surface: #FFFFFF;
  --ms-border: #E5E9F0;
  --ms-text: #0F172A;
  --ms-muted: #64748B;
  --ms-primary: #2563EB;
  --ms-primary-soft: #EFF6FF;
  --ms-up: #DC2626;
  --ms-down: #16A34A;
}
body {
  background: var(--ms-bg) !important;
  color: var(--ms-text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
}
/* 纤细滚动条 */
::-webkit-scrollbar { width: 5px; height: 5px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: #CBD5E1; border-radius: 999px; }
::-webkit-scrollbar-thumb:hover { background: #94A3B8; }

/* 覆盖 Quasar 默认 Material 大写与厚重阴影 */
.q-btn {
  text-transform: none !important;
  font-weight: 500 !important;
  border-radius: 8px !important;
  letter-spacing: 0 !important;
}
.q-card.ms-card, .ms-card {
  background: var(--ms-surface) !important;
  border: 1px solid var(--ms-border) !important;
  border-radius: 12px !important;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
}
.q-expansion-item.ms-card {
  overflow: hidden;
}
/* 现代胶囊分段切换条 */
.q-btn-toggle {
  background: #F1F5F9 !important;
  padding: 3px !important;
  border-radius: 9px !important;
  border: 1px solid #E2E8F0 !important;
  box-shadow: none !important;
}
.q-btn-toggle .q-btn {
  border-radius: 6px !important;
  font-size: 12.5px !important;
  padding: 3px 12px !important;
  min-height: 28px !important;
  color: #475569 !important;
}
.q-btn-toggle .q-btn.bg-primary {
  background: #FFFFFF !important;
  color: #1D4ED8 !important;
  font-weight: 600 !important;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08) !important;
}
/* 侧边栏导航项 */
.ms-nav-group {
  font-size: 10.5px;
  font-weight: 700;
  color: #94A3B8;
  letter-spacing: 0.08em;
  padding: 8px 10px 2px 10px;
  user-select: none;
}
.ms-nav-btn {
  width: 100%;
  justify-content: flex-start !important;
  font-size: 13px !important;
  padding: 4px 10px !important;
  min-height: 32px !important;
  border-radius: 8px !important;
  color: #334155 !important;
  transition: background 0.12s ease;
}
.ms-nav-btn:hover {
  background: #F1F5F9 !important;
}
.ms-nav-btn-active {
  background: var(--ms-primary-soft) !important;
  color: #1D4ED8 !important;
  font-weight: 600 !important;
  box-shadow: inset 3px 0 0 #2563EB;
}
/* KPI 指标卡 */
.ms-kpi {
  background: var(--ms-surface);
  border: 1px solid var(--ms-border);
  border-radius: 11px;
  padding: 11px 15px;
  min-width: 130px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.025);
}
.ms-kpi-label {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ms-muted);
  margin-bottom: 3px;
}
.ms-kpi-val {
  font-size: 20px;
  font-weight: 700;
  color: var(--ms-text);
  font-variant-numeric: tabular-nums;
  line-height: 1.25;
}
.ms-kpi-sub {
  font-size: 11px;
  color: var(--ms-muted);
  margin-top: 2px;
  font-variant-numeric: tabular-nums;
}
.ms-cell-up { color: #DC2626 !important; font-weight: 600; }
.ms-cell-down { color: #16A34A !important; font-weight: 600; }
.ms-cell-link { color: #2563EB !important; font-weight: 600; cursor: pointer; }
.ag-theme-quartz {
  --ag-font-size: 12.5px;
  --ag-row-height: 33px;
  --ag-header-height: 35px;
  --ag-header-background-color: #F8FAFC;
  --ag-border-color: #E5E9F0;
  --ag-row-hover-color: #EFF6FF;
}
</style>
"""


def inject_global_css() -> None:
    ui.colors(
        primary="#2563EB",
        secondary="#475569",
        accent="#7C3AED",
        positive="#16A34A",
        negative="#DC2626",
        warning="#D97706",
        info="#0284C7",
    )
    ui.add_head_html(_GLOBAL_CSS)


def render_kpi_row(items: list[tuple[str, str, str | None]]) -> None:
    """渲染一行等宽 KPI 指标卡片：[(label, value, subtext_or_None), ...]。"""
    with ui.row().classes("w-full gap-3 flex-wrap items-stretch"):
        for label, value, sub in items:
            with ui.column().classes("ms-kpi flex-1 gap-0"):
                ui.label(label).classes("ms-kpi-label")
                ui.label(str(value)).classes("ms-kpi-val")
                if sub:
                    ui.label(str(sub)).classes("ms-kpi-sub")


def render_date_nav(
    dates: list[str],
    current: str,
    on_change: Callable[[str], Any],
    *,
    label: str = "交易日",
) -> None:
    """通用交易日选择器（◀ 上一日 / 下拉 / ▶ 下一日），dates 为降序列表。"""
    if not dates:
        ui.label("暂无可用交易日").classes("text-slate-400 text-sm")
        return
    if current not in dates:
        current = dates[0]
    idx = dates.index(current)

    def _step(delta: int) -> None:
        # dates 降序：delta=-1 往更早一天（idx+1），delta=+1 往更新一天（idx-1）
        new_idx = max(0, min(len(dates) - 1, idx - delta))
        if new_idx != idx:
            on_change(dates[new_idx])

    with ui.row().classes("items-center gap-1"):
        ui.button(icon="chevron_left", on_click=lambda: _step(-1)).props(
            "flat dense round size=sm"
        ).set_enabled(idx < len(dates) - 1)
        ui.select(
            options=dates,
            value=current,
            label=label,
            on_change=lambda e: on_change(str(e.value)) if e.value else None,
        ).props("dense outlined options-dense").classes("w-40")
        ui.button(icon="chevron_right", on_click=lambda: _step(1)).props(
            "flat dense round size=sm"
        ).set_enabled(idx > 0)


def render_dragon_filter_bar(
    bucket_mode: str,
    hide_vetoed: bool,
    on_change: Callable[[str, bool], Any],
) -> None:
    """渲染主线题材过滤条（全部 / 仅主线 / 仅进攻 + 隐藏排雷股）。"""
    state = {"bucket": bucket_mode, "hide": bool(hide_vetoed)}

    def _set_bucket(val: str) -> None:
        state["bucket"] = str(val)
        on_change(state["bucket"], state["hide"])

    def _set_hide(val: bool) -> None:
        state["hide"] = bool(val)
        on_change(state["bucket"], state["hide"])

    with ui.row().classes("items-center gap-4 py-1 flex-wrap"):
        ui.label("主线过滤:").classes("text-xs font-semibold text-slate-500")
        ui.toggle(
            list(_DRAGON_FILTER_OPTIONS),
            value=bucket_mode,
            on_change=lambda e: _set_bucket(e.value),
        ).props("dense no-caps unelevated toggle-color=primary")
        ui.checkbox(
            "🛡️ 隐藏排雷股",
            value=hide_vetoed,
            on_change=lambda e: _set_hide(bool(e.value)),
        ).props("dense")


def _clean_cell(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, (bool, np.bool_)):
        return bool(val)
    if isinstance(val, (int, np.integer)):
        return int(val)
    if isinstance(val, (float, np.floating)):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else round(f, 4)
    if isinstance(val, (pd.Timestamp, datetime.datetime, datetime.date)):
        return str(val)[:10]
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    return str(val)


def _df_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    cols = list(df.columns)
    rows: list[dict[str, Any]] = []
    for tup in df.itertuples(index=False, name=None):
        rows.append({c: _clean_cell(v) for c, v in zip(cols, tup)})
    return rows


_SIGNED_COLS = frozenset({
    "涨跌幅", "实现盈亏(元)", "实现R", "期望R", "NH-NL%", "当日涨跌幅%",
})
_CODE_COLS = frozenset({"代码", "symbol"})
_NAME_COLS = frozenset({"名称", "name"})


def _build_col_defs(df: pd.DataFrame, clickable: bool = True) -> list[dict[str, Any]]:
    col_defs: list[dict[str, Any]] = []
    for col in df.columns:
        c_str = str(col)
        cd: dict[str, Any] = {
            "field": c_str,
            "headerName": c_str,
            "sortable": True,
            "resizable": True,
            "filter": True,
            "minWidth": 82,
        }
        if clickable and c_str in _CODE_COLS:
            cd["pinned"] = "left"
            cd["width"] = 104
            cd["cellClass"] = "ms-cell-link"
        elif clickable and c_str in _NAME_COLS:
            cd["pinned"] = "left"
            cd["width"] = 100
            cd["cellClass"] = "ms-cell-link"
        elif c_str in _SIGNED_COLS:
            cd["width"] = 96
            cd["cellClassRules"] = {
                "ms-cell-up": "x != null && x > 0",
                "ms-cell-down": "x != null && x < 0",
            }
        elif c_str in ("主线题材", "所属行业", "二级行业", "行业", "形态摘要", "触发依据", "概念题材"):
            cd["minWidth"] = 130
        col_defs.append(cd)
    return col_defs


def render_stock_aggrid(
    df: pd.DataFrame,
    *,
    on_stock_click: Callable[[str, str, list[tuple[str, str]]], Any] | None = None,
    height: int = 520,
    searchable: bool = True,
    csv_filename: str | None = None,
) -> ui.aggrid | None:
    """渲染高性能 AG Grid 个股/数据表（支持浏览器本地秒搜、点击任意行弹 K 线、一键下载 CSV）。"""
    if df is None or df.empty:
        ui.label("暂无数据").classes("text-slate-400 text-sm py-4")
        return None

    sym_col = next((c for c in ("代码", "symbol") if c in df.columns), None)
    name_col = next((c for c in ("名称", "name") if c in df.columns), None)
    clickable = bool(on_stock_click and sym_col)

    records = _df_to_records(df)
    col_defs = _build_col_defs(df, clickable=clickable)

    stock_list: list[tuple[str, str]] = []
    if clickable and sym_col:
        seen: set[str] = set()
        for r in records:
            s = str(r.get(sym_col) or "").strip()
            if s and s not in seen:
                seen.add(s)
                n = str(r.get(name_col) or "").strip() if name_col else ""
                stock_list.append((s, n))

    grid_ref: dict[str, ui.aggrid | None] = {"grid": None}

    if searchable or csv_filename:
        with ui.row().classes("w-full items-center justify-between gap-2 mb-1"):
            if searchable:
                ui.input(
                    placeholder="🔍 即时过滤代码 / 名称 / 题材 / 行业...",
                    on_change=lambda e: (
                        grid_ref["grid"].run_grid_method("setGridOption", "quickFilterText", str(e.value or ""))
                        if grid_ref["grid"] is not None
                        else None
                    ),
                ).props("dense outlined clearable").classes("w-80")
            else:
                ui.label(f"共 {len(records)} 条").classes("text-xs text-slate-500")
            with ui.row().classes("items-center gap-2"):
                if clickable:
                    ui.label("💡 点击任意行弹出 K 线").classes("text-xs text-slate-400")
                ui.label(f"{len(records)} 行").classes("text-xs text-slate-500")
                if csv_filename:
                    csv_bytes = df.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig")
                    ui.button(
                        "下载 CSV",
                        icon="download",
                        on_click=lambda b=csv_bytes, fn=csv_filename: ui.download(b, filename=fn),
                    ).props("flat dense size=sm color=primary")

    grid = ui.aggrid(
        {
            "columnDefs": col_defs,
            "rowData": records,
            "rowSelection": "single",
            "animateRows": False,
            "defaultColDef": {"sortable": True, "resizable": True},
        },
        auto_size_columns=False,
    ).classes("w-full").style(f"height: {int(height)}px;")
    grid_ref["grid"] = grid

    if clickable and on_stock_click and sym_col:
        def _on_click(e) -> None:
            row = (e.args or {}).get("data") or {}
            sym = str(row.get(sym_col) or "").strip()
            nm = str(row.get(name_col) or "").strip() if name_col else ""
            if sym:
                on_stock_click(sym, nm, stock_list)

        grid.on("cellClicked", _on_click)

    return grid


def render_echart(option: dict[str, Any], height: int = 360) -> ui.echart:
    """统一封装 ECharts 图表，自带响应式宽度与清晰字体。"""
    base_opt = {
        "backgroundColor": "transparent",
        "animation": False,
        "textStyle": {"fontFamily": "-apple-system, PingFang SC, Microsoft YaHei, sans-serif"},
        **option,
    }
    return ui.echart(base_opt).classes("w-full").style(f"height: {int(height)}px;")
