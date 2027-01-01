"""NiceGUI 通用金融级 UI 组件库：导航元数据、KPI 卡片、日期导航、AG Grid 个股表、ECharts 封装、Dragon 主线过滤条。"""
from __future__ import annotations

import datetime
import math
from typing import Any, Callable

import numpy as np
import pandas as pd
from nicegui import ui

from ui.db_state import _DRAGON_FILTER_OPTIONS

# ── 4 组复盘→选股→交易闭环侧边栏导航定义（隐藏旧版 sentiment 路由）──────────
NAV_GROUPS: list[dict[str, Any]] = [
    {
        "label": "大盘择时",
        "modules": [
            {"key": "breadth",   "icon": "radar",    "emoji": "📡", "label": "择时雷达与宽度"},
            {"key": "turnover",  "icon": "payments", "emoji": "💰", "label": "成交额与主力资金"},
        ],
    },
    {
        "label": "动量与异动选股",
        "modules": [
            {"key": "sanxianhong",       "icon": "trending_up",   "emoji": "📈", "label": "三线红榜单"},
            {"key": "sanxianhong_short", "icon": "bolt",          "emoji": "⚡", "label": "短周期三线红"},
            {"key": "patterns",          "icon": "track_changes", "emoji": "🎯", "label": "形态与西湖买点"},
            {"key": "volume_surge",      "icon": "bar_chart",     "emoji": "📊", "label": "放量异动"},
            {"key": "screen",            "icon": "filter_alt",    "emoji": "🔍", "label": "自定义 RPS 筛选"},
        ],
    },
    {
        "label": "交易与归因",
        "modules": [
            {"key": "swing_workbench", "icon": "military_tech", "emoji": "⚔️", "label": "明日作战单与账本"},
        ],
    },
    {
        "label": "系统管理",
        "modules": [
            {"key": "data_mgmt",   "icon": "settings", "emoji": "⚙️", "label": "数据与更新管理"},
            {"key": "sql_console", "icon": "terminal", "emoji": "🗄️", "label": "SQL 查询"},
        ],
    },
]

MODULE_META: dict[str, dict[str, str]] = {
    "breadth": {
        "group": "大盘择时",
        "title": "📡 择时雷达与市场宽度",
        "subtitle": "全市场双极值择时雷达全景图、MA50 五档历史赔率、次日低开缓冲推演与概念主线趋势宽度",
    },
    "turnover": {
        "group": "大盘择时",
        "title": "💰 成交额分布与资金主力区",
        "subtitle": "全市场成交额对数分布、自适应门槛与资金主力区跨日进退榜",
    },
    "sanxianhong": {
        "group": "动量与异动选股",
        "title": "📈 三线红榜单（长周期 RPS 50/120/250）",
        "subtitle": "RPS50 / RPS120 / RPS250 长周期三线红在榜趋势池、连榜天数及每日进退追踪",
    },
    "sanxianhong_short": {
        "group": "动量与异动选股",
        "title": "⚡ 短周期三线红（RPS 5/10/20）",
        "subtitle": "RPS5 / RPS10 / RPS20 > 90 短期动量启动池（支持叠加 60/150/250 日近高比过滤）",
    },
    "patterns": {
        "group": "动量与异动选股",
        "title": "🎯 形态与西湖买点（14 策略共振）",
        "subtitle": "西湖趋势买点（7 策略）+ Sequoia-X K 线形态（7 策略），支持跨组多策略共振与主线题材筛选",
    },
    "volume_surge": {
        "group": "动量与异动选股",
        "title": "📊 放量异动（IQR 统计极值）",
        "subtitle": "近 20 根有成交日线 IQR 统计放量检测（Tukey 二分法 / R-7 线性插值对照）与概念题材聚集",
    },
    "screen": {
        "group": "动量与异动选股",
        "title": "🔍 自定义 RPS 筛选",
        "subtitle": "按自定义 RPS50/120/250 与近高比阈值自由检索全市场个股，并与三线红榜单交叉比对",
    },
    "swing_workbench": {
        "group": "交易与归因",
        "title": "⚔️ 明日作战单与账本",
        "subtitle": "宏观/短线情绪双刹车、ATR 等风险明日交易指令单、活跃持仓半自动记账、样本外回测与三维场景归因",
    },
    "data_mgmt": {
        "group": "系统管理",
        "title": "⚙️ 数据与更新管理",
        "subtitle": "tdx2db 行情同步、Dragon Feed 同步、各派生数据表增量重算与 user_vault.db 沉淀库保护",
    },
    "sql_console": {
        "group": "系统管理",
        "title": "🗄️ SQL 查询",
        "subtitle": "本地 DuckDB 只读 SQL 诊断工作台（表结构速查、常用模板、流式行数保护、CSV 导出与个股 K 线联动）",
    },
    # 兼容隐藏的旧情绪周期模块路由
    "sentiment": {
        "group": "大盘择时",
        "title": "🔥 情绪周期（旧版隐藏）",
        "subtitle": "全市场涨跌停/炸板情绪周期与连板高度跟踪",
    },
}

_GLOBAL_CSS = """
<style>
:root {
  --ms-bg: #F8FAFC;
  --ms-surface: #FFFFFF;
  --ms-surface-sub: #F1F5F9;
  --ms-border: #E2E8F0;
  --ms-border-strong: #CBD5E1;
  --ms-text: #0F172A;
  --ms-text-sub: #475569;
  --ms-muted: #64748B;
  --ms-primary: #2563EB;
  --ms-primary-hover: #1D4ED8;
  --ms-primary-soft: #EFF6FF;
  --ms-up: #DC2626;
  --ms-down: #16A34A;
  --ms-font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  --ms-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

/* NiceGUI 在 <head> 声明了 @layer theme, ..., quasar_importants；
   CSS Cascade Level 5 中，越靠前的 @layer 内的 !important 优先级越高，
   因此将需覆盖 Quasar quasar.important.css 的规则放入 @layer theme。 */
@layer theme {
  body {
    background: var(--ms-bg) !important;
    color: var(--ms-text) !important;
    font-family: var(--ms-font) !important;
    -webkit-font-smoothing: antialiased;
  }

  /* 按钮：去除 Material 大写与厚重阴影 */
  .q-btn {
    text-transform: none !important;
    font-weight: 500 !important;
    border-radius: 7px !important;
    letter-spacing: 0 !important;
    font-size: 13px !important;
  }
  .q-btn--outline {
    background: var(--ms-surface) !important;
    color: var(--ms-text) !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04) !important;
  }
  .q-btn--outline:before {
    border-color: var(--ms-border-strong) !important;
  }
  .q-btn--outline:hover {
    background: var(--ms-surface-sub) !important;
  }
  .q-btn--outline.text-primary {
    color: var(--ms-primary) !important;
  }
  .q-btn--outline.text-warning {
    color: #B45309 !important;
  }
  .q-btn--outline.text-negative {
    color: #DC2626 !important;
  }

  /* 卡片容器 */
  .q-card.ms-card, .ms-card {
    background: var(--ms-surface) !important;
    border: 1px solid var(--ms-border) !important;
    border-radius: 10px !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.035) !important;
  }

  /* 输入框 / 下拉框：扁平精致 */
  .q-field--outlined .q-field__control {
    background: var(--ms-surface) !important;
    border-radius: 7px !important;
    min-height: 34px !important;
  }
  .q-field--outlined .q-field__control:before {
    border-color: var(--ms-border-strong) !important;
  }
  .q-field--outlined:hover .q-field__control:before {
    border-color: #94A3B8 !important;
  }
  .q-field--outlined.q-field--focused .q-field__control:after {
    border-width: 1.5px !important;
    border-color: var(--ms-primary) !important;
  }
  .q-field--dense .q-field__control {
    min-height: 34px !important;
    height: auto !important;
  }
  .q-field--dense .q-field__marginal {
    height: 34px !important;
  }
  .q-field--dense.q-field--labeled .q-field__control {
    min-height: 38px !important;
    height: auto !important;
  }
  .q-select--multiple.q-field--labeled .q-field__native {
    padding-top: 18px !important;
    padding-bottom: 6px !important;
    row-gap: 4px !important;
  }
  .q-select .q-chip {
    background: #EFF6FF !important;
    color: #1E40AF !important;
    border: 1px solid #BFDBFE !important;
    font-size: 12px !important;
    font-weight: 500 !important;
    height: 24px !important;
    margin: 2px 4px 2px 0 !important;
  }
  .q-select .q-chip__icon--remove {
    color: #60A5FA !important;
    opacity: 0.9 !important;
  }
  .q-field__native, .q-field__input {
    font-size: 13px !important;
    color: var(--ms-text) !important;
  }

  /* 兼容遗留 q-btn-toggle：白底胶囊激活态 */
  .q-btn-toggle {
    background: var(--ms-surface-sub) !important;
    padding: 3px !important;
    border-radius: 8px !important;
    border: 1px solid var(--ms-border) !important;
    box-shadow: none !important;
    gap: 2px;
  }
  .q-btn-toggle .q-btn {
    border-radius: 6px !important;
    font-size: 12.5px !important;
    padding: 3px 12px !important;
    min-height: 28px !important;
    color: var(--ms-text-sub) !important;
    background: transparent !important;
    box-shadow: none !important;
  }
  .q-btn-toggle .q-btn.bg-primary,
  .q-btn-toggle .q-btn.text-white,
  .q-btn-toggle .q-btn[aria-pressed="true"] {
    background: #FFFFFF !important;
    color: var(--ms-primary-hover) !important;
    font-weight: 600 !important;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08) !important;
  }

  /* 侧边栏导航项（覆盖 Quasar flat 按钮默认的蓝色文字） */
  .q-btn.ms-nav-btn {
    width: 100% !important;
    justify-content: flex-start !important;
    font-size: 13px !important;
    padding: 4px 10px !important;
    min-height: 34px !important;
    border-radius: 8px !important;
    color: #475569 !important;
    background: transparent !important;
    border: 1px solid transparent !important;
    font-weight: 500 !important;
    transition: background-color 0.14s ease, color 0.14s ease !important;
  }
  .q-btn.ms-nav-btn:hover {
    background: #F1F5F9 !important;
    color: #0F172A !important;
  }
  .q-btn.ms-nav-btn.ms-nav-btn-active {
    background: #EFF6FF !important;
    border: 1px solid #DBEAFE !important;
    border-left: 3px solid #2563EB !important;
    color: #1D4ED8 !important;
    font-weight: 600 !important;
  }
}

/* 纤细滚动条 */
::-webkit-scrollbar { width: 5px; height: 5px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: #CBD5E1; border-radius: 999px; }
::-webkit-scrollbar-thumb:hover { background: #94A3B8; }

.q-expansion-item.ms-card {
  overflow: hidden;
}

.ms-nav-group {
  font-size: 10.5px;
  font-weight: 600;
  color: #94A3B8;
  letter-spacing: 0.07em;
  padding: 9px 10px 2px 10px;
  user-select: none;
}

/* ── 一级视图导航 Tabs（现代投研下划线式，层次清爽不臃肿）─────────── */
.ms-tabs-bar {
  display: flex;
  align-items: center;
  gap: 4px;
  width: 100%;
  border-bottom: 1px solid var(--ms-border);
  padding: 0 2px;
  flex-wrap: wrap;
}
.ms-tab-btn {
  appearance: none;
  border: none;
  background: transparent;
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 15px 9px 15px;
  margin-bottom: -1px;
  font-family: var(--ms-font);
  font-size: 13.5px;
  font-weight: 500;
  color: var(--ms-muted);
  border-bottom: 2px solid transparent;
  border-radius: 7px 7px 0 0;
  cursor: pointer;
  transition: color 0.14s ease, background-color 0.14s ease, border-color 0.14s ease;
  user-select: none;
}
.ms-tab-btn:hover {
  color: var(--ms-text);
  background: rgba(241, 245, 249, 0.7);
}
.ms-tab-btn.is-active {
  color: var(--ms-primary-hover);
  font-weight: 600;
  border-bottom-color: var(--ms-primary);
  background: linear-gradient(180deg, rgba(239, 246, 255, 0.65) 0%, rgba(239, 246, 255, 0.08) 100%);
}

/* ── 二级筛选分段胶囊（白底微浮雕 Pill Segmented Control）─────────── */
.ms-seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  background: #F1F5F9;
  border: 1px solid #E2E8F0;
  border-radius: 8px;
  flex-wrap: wrap;
}
.ms-seg-btn {
  appearance: none;
  border: none;
  background: transparent;
  padding: 4px 12px;
  border-radius: 6px;
  font-family: var(--ms-font);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.35;
  color: #475569;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, box-shadow 0.14s ease;
  user-select: none;
}
.ms-seg-btn:hover {
  color: #0F172A;
}
.ms-seg-btn.is-active {
  background: #FFFFFF;
  color: #1D4ED8;
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08), 0 0 0 1px rgba(15, 23, 42, 0.04);
}

/* KPI 指标卡（同行等高 + 顶边细微强调 + 涨跌色） */
.ms-kpi {
  background: var(--ms-surface);
  border: 1px solid var(--ms-border);
  border-radius: 10px;
  padding: 12px 16px;
  min-width: 130px;
  min-height: 84px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.ms-kpi:hover {
  border-color: var(--ms-border-strong);
  box-shadow: 0 2px 6px rgba(15, 23, 42, 0.045);
}
.ms-kpi-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--ms-muted);
  margin-bottom: 4px;
}
.ms-kpi-val {
  font-size: 21px;
  font-weight: 700;
  color: var(--ms-text);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  line-height: 1.2;
}
.ms-kpi-sub {
  font-size: 11.5px;
  color: var(--ms-muted);
  margin-top: 4px;
  font-variant-numeric: tabular-nums;
}
.ms-kpi-sub-up { color: var(--ms-up) !important; font-weight: 500; }
.ms-kpi-sub-down { color: var(--ms-down) !important; font-weight: 500; }

/* 形态选股紧凑策略概览网格 */
.ms-strat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(128px, 1fr));
  gap: 7px;
  width: 100%;
}
.ms-strat-chip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 7px 10px;
  border-radius: 8px;
  background: var(--ms-bg);
  border: 1px solid var(--ms-border);
  cursor: pointer;
  transition: border-color 0.14s ease, background-color 0.14s ease;
}
.ms-strat-chip:hover {
  border-color: var(--ms-border-strong);
  background: #F1F5F9;
}
.ms-strat-chip.has-hit {
  background: var(--ms-primary-soft);
  border-color: #BFDBFE;
}
.ms-strat-chip.is-active {
  background: #DBEAFE;
  border-color: var(--ms-primary);
}
.ms-strat-name {
  font-size: 12px;
  font-weight: 500;
  color: var(--ms-text-sub);
  white-space: nowrap;
}
.ms-strat-chip.has-hit .ms-strat-name {
  color: #1E3A8A;
  font-weight: 600;
}
.ms-strat-cnt {
  font-size: 14px;
  font-weight: 700;
  font-family: var(--ms-mono);
  font-variant-numeric: tabular-nums;
  color: var(--ms-muted);
}
.ms-strat-chip.has-hit .ms-strat-cnt {
  color: var(--ms-primary);
}

/* AG Grid 金融表格精修 */
.ms-cell-up { color: #DC2626 !important; font-weight: 600; }
.ms-cell-down { color: #16A34A !important; font-weight: 600; }
.ms-cell-link { color: #2563EB !important; font-weight: 600; cursor: pointer; }
.ms-cell-theme { color: #1E40AF !important; font-weight: 600; }
.ms-cell-offense { color: #B91C1C !important; font-weight: 600; }
.ms-cell-veto { color: #94A3B8 !important; }
.ms-cell-warn { color: #B45309 !important; font-weight: 600; }
.ag-theme-quartz {
  --ag-font-family: var(--ms-font);
  --ag-font-size: 12.5px;
  --ag-row-height: 35px;
  --ag-header-height: 37px;
  --ag-header-background-color: #F8FAFC;
  --ag-header-foreground-color: #334155;
  --ag-odd-row-background-color: #FCFDFE;
  --ag-border-color: #E2E8F0;
  --ag-row-border-color: #F1F5F9;
  --ag-row-hover-color: #F0F7FF;
  --ag-selected-row-background-color: #EFF6FF;
  --ag-wrapper-border-radius: 8px;
}
.ag-theme-quartz .ag-header-cell-label {
  font-weight: 600;
  font-size: 12px;
}
.ag-theme-quartz .ag-cell {
  font-variant-numeric: tabular-nums;
}

/* K 线弹窗响应式（桌面居中浮层，移动端全屏沉浸式面板） */
.ms-kline-card {
  width: 92vw;
  max-width: 1160px;
  padding: 14px;
  gap: 10px;
  display: flex;
  flex-direction: column;
}
.ms-kline-header {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.ms-kline-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
  flex: 1 1 auto;
}
.ms-kline-nav-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.ms-kline-sel {
  width: 240px;
}
.ms-kline-close-mobile {
  display: none;
}
.ms-kline-iframe-wrap {
  width: 100%;
  height: 540px;
  min-height: 0;
}
.ms-kline-iframe-wrap > div,
.ms-kline-iframe {
  width: 100%;
  height: 100%;
  display: block;
  border: none;
  border-radius: 8px;
  background: #ffffff;
}

@layer theme {
  @media (max-width: 640px) {
    .ms-kline-dialog .q-dialog__inner {
      padding: 0 !important;
      align-items: stretch !important;
    }
    .ms-kline-card {
      width: 100vw !important;
      max-width: 100vw !important;
      height: 100dvh !important;
      max-height: 100dvh !important;
      border-radius: 0 !important;
      border: none !important;
      padding: 8px 10px calc(8px + env(safe-area-inset-bottom, 0px)) !important;
      gap: 6px !important;
      box-shadow: none !important;
    }
    .ms-kline-header {
      flex-direction: column !important;
      align-items: stretch !important;
      gap: 6px !important;
    }
    .ms-kline-title-row {
      width: 100% !important;
    }
    .ms-kline-close-desktop {
      display: none !important;
    }
    .ms-kline-close-mobile {
      display: inline-flex !important;
    }
    .ms-kline-nav-row {
      width: 100% !important;
      gap: 6px !important;
    }
    .ms-kline-sel {
      width: auto !important;
      flex: 1 1 auto !important;
      min-width: 0 !important;
    }
    .ms-kline-step-txt {
      display: none !important;
    }
    .ms-kline-iframe-wrap {
      flex: 1 1 auto !important;
      height: auto !important;
      min-height: 0 !important;
    }
    .ms-kline-iframe {
      border-radius: 6px !important;
    }
  }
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
    """渲染一行等宽等高 KPI 指标卡片：[(label, value, subtext_or_None), ...]。"""
    with ui.row().classes("w-full gap-3 flex-wrap items-stretch"):
        for label, value, sub in items:
            with ui.column().classes("ms-kpi flex-1 gap-0 justify-between"):
                ui.label(label).classes("ms-kpi-label")
                ui.label(str(value)).classes("ms-kpi-val")
                if sub:
                    s_txt = str(sub)
                    sub_cls = "ms-kpi-sub"
                    if " +" in s_txt or s_txt.startswith("+"):
                        sub_cls += " ms-kpi-sub-up"
                    elif " -" in s_txt or s_txt.startswith("-"):
                        sub_cls += " ms-kpi-sub-down"
                    ui.label(s_txt).classes(sub_cls)


def render_strategy_chips(
    title: str,
    items: list[tuple[str, str, int]],
    *,
    active_key: str | None = None,
    active_keys: set[str] | None = None,
    on_select: Callable[[str], Any] | None = None,
    hint: str = "",
) -> None:
    """渲染紧凑自适应策略命中概览卡片网格：items = [(key, label, count), ...]。"""
    total_hits = sum(int(c or 0) for _, _, c in items)
    act_set = set(active_keys) if active_keys is not None else ({active_key} if active_key else set())
    with ui.card().classes("ms-card w-full p-3 gap-2"):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label(title).classes("text-xs font-semibold text-slate-600")
            right_txt = f"{hint}  ·  合计 {total_hits} 条信号" if hint else f"合计 {total_hits} 条信号"
            ui.label(right_txt).classes("text-xs text-slate-400 font-mono")
        with ui.element("div").classes("ms-strat-grid"):
            for key, lbl, cnt in items:
                c = int(cnt or 0)
                cls = "ms-strat-chip"
                if c > 0:
                    cls += " has-hit"
                if key in act_set:
                    cls += " is-active"
                chip = ui.element("div").classes(cls)
                if on_select is not None:
                    chip.on("click", lambda _e, k=key: on_select(k))
                with chip:
                    ui.label(lbl).classes("ms-strat-name")
                    ui.label(str(c)).classes("ms-strat-cnt")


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

    with ui.row().classes("items-center gap-1.5"):
        if label:
            ui.label(label).classes("text-xs font-medium text-slate-500 mr-0.5")
        ui.button(icon="chevron_left", on_click=lambda: _step(-1)).props(
            "outline dense size=sm"
        ).classes("px-1.5").set_enabled(idx < len(dates) - 1)
        ui.select(
            options=dates,
            value=current,
            on_change=lambda e: on_change(str(e.value)) if e.value else None,
        ).props("dense outlined options-dense").classes("w-36")
        ui.button(icon="chevron_right", on_click=lambda: _step(1)).props(
            "outline dense size=sm"
        ).classes("px-1.5").set_enabled(idx > 0)


def _normalize_opts(options: dict[str, str] | list[str]) -> list[tuple[str, str]]:
    if isinstance(options, dict):
        return [(str(k), str(v)) for k, v in options.items()]
    return [(str(x), str(x)) for x in options]


def render_view_tabs(
    options: dict[str, str] | list[str],
    value: str,
    on_change: Callable[[str], Any],
) -> None:
    """渲染清爽下划线式一级视图导航 Tabs（区别于胶囊筛选器，建立清晰视觉层级）。"""
    pairs = _normalize_opts(options)
    cur = {"val": str(value)}
    btns: dict[str, Any] = {}

    def _pick(key: str) -> None:
        if cur["val"] == key:
            return
        cur["val"] = key
        for k, b in btns.items():
            if k == key:
                b.classes(add="is-active")
            else:
                b.classes(remove="is-active")
        on_change(key)

    with ui.element("div").classes("ms-tabs-bar"):
        for key, label in pairs:
            cls = "ms-tab-btn is-active" if key == cur["val"] else "ms-tab-btn"
            btn = ui.element("button").props('type="button"').classes(cls)
            btn.on("click", lambda _e, k=key: _pick(k))
            with btn:
                ui.label(label).classes("pointer-events-none")
            btns[key] = btn


def render_pill_toggle(
    options: dict[str, str] | list[str],
    value: str,
    on_change: Callable[[str], Any],
) -> None:
    """渲染白底微浮雕二级分段胶囊控制器（彻底摆脱 Quasar 蓝色块状 q-btn-toggle）。"""
    pairs = _normalize_opts(options)
    cur = {"val": str(value)}
    btns: dict[str, Any] = {}

    def _pick(key: str) -> None:
        if cur["val"] == key:
            return
        cur["val"] = key
        for k, b in btns.items():
            if k == key:
                b.classes(add="is-active")
            else:
                b.classes(remove="is-active")
        on_change(key)

    with ui.element("div").classes("ms-seg"):
        for key, label in pairs:
            cls = "ms-seg-btn is-active" if key == cur["val"] else "ms-seg-btn"
            btn = ui.element("button").props('type="button"').classes(cls)
            btn.on("click", lambda _e, k=key: _pick(k))
            with btn:
                ui.label(label).classes("pointer-events-none")
            btns[key] = btn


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
        render_pill_toggle(
            list(_DRAGON_FILTER_OPTIONS),
            value=bucket_mode,
            on_change=_set_bucket,
        )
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
    "涨跌幅", "涨跌幅%", "实现盈亏(元)", "实现R", "期望R", "expectancy_r",
    "NH-NL%", "当日涨跌幅%", "预估250日NH-NL%", "昨涨停今收益",
    "后5日%", "后20日%", "后60日%",
})
_CODE_COLS = frozenset({"代码", "symbol"})
_NAME_COLS = frozenset({"名称", "name"})
_LEAD_ID_COLS: tuple[str, ...] = ("指令", "代码", "symbol", "名称", "name")
_THEME_PRIORITY_COLS: tuple[str, ...] = ("主线题材", "题材阶段", "题材角色", "动作桶", "排雷标记")


def _order_stock_columns(columns: list[str]) -> list[str]:
    """对含个股代码与题材列的表格，自动将题材相关列前置到代码/名称之后。"""
    col_strs = [str(c) for c in columns]
    has_sym = any(c in _CODE_COLS for c in col_strs)
    has_theme = any(c in _THEME_PRIORITY_COLS for c in col_strs)
    if not (has_sym and has_theme):
        return col_strs

    lead = [c for c in _LEAD_ID_COLS if c in col_strs]
    theme_cols = [c for c in _THEME_PRIORITY_COLS if c in col_strs]
    front_set = set(lead) | set(theme_cols)
    rest = [c for c in col_strs if c not in front_set]
    return lead + theme_cols + rest


def _build_col_defs(
    df: pd.DataFrame,
    clickable: bool = True,
    link_cols: set[str] | None = None,
) -> list[dict[str, Any]]:
    col_defs: list[dict[str, Any]] = []
    extra_links = link_cols or set()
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
            cd["width"] = 102
            cd["cellClass"] = "ms-cell-link"
        elif c_str in extra_links:
            cd["pinned"] = "left"
            cd["minWidth"] = 136
            cd["cellClass"] = "ms-cell-link"
        elif c_str in _SIGNED_COLS:
            cd["width"] = 98
            cd["cellClassRules"] = {
                "ms-cell-up": "x != null && x > 0",
                "ms-cell-down": "x != null && x < 0",
            }
        elif c_str == "主线题材":
            cd["minWidth"] = 120
            cd["cellClassRules"] = {"ms-cell-theme": "x != null && x !== ''"}
        elif c_str == "题材阶段":
            cd["minWidth"] = 126
            cd["cellClassRules"] = {
                "ms-cell-offense": "typeof x === 'string' && x.includes('OFFENSE')",
                "ms-cell-veto": "typeof x === 'string' && x.includes('VETO')",
            }
        elif c_str == "排雷标记":
            cd["minWidth"] = 100
            cd["cellClassRules"] = {"ms-cell-warn": "x != null && x !== ''"}
        elif c_str in ("所属行业", "二级行业", "行业", "形态摘要", "触发依据", "概念题材"):
            cd["minWidth"] = 130
        col_defs.append(cd)
    return col_defs


def render_stock_aggrid(
    df: pd.DataFrame,
    *,
    on_stock_click: Callable[[str, str, list[tuple[str, str]]], Any] | None = None,
    on_cell_click: Callable[[dict[str, Any]], Any] | None = None,
    click_cols: set[str] | None = None,
    click_hint: str | None = None,
    height: int = 520,
    searchable: bool = True,
    csv_filename: str | None = None,
) -> ui.aggrid | None:
    """渲染高性能 AG Grid 个股/数据表（支持浏览器本地秒搜、点击代码/名称弹 K 线、自定义列点击与下载 CSV）。"""
    if df is None or df.empty:
        ui.label("暂无数据").classes("text-slate-400 text-sm py-4")
        return None

    ordered_cols = _order_stock_columns(list(df.columns))
    if ordered_cols != [str(c) for c in df.columns]:
        df = df.loc[:, ordered_cols]

    sym_col = next((c for c in ("代码", "symbol") if c in df.columns), None)
    name_col = next((c for c in ("名称", "name") if c in df.columns), None)
    clickable = bool(on_stock_click and sym_col)
    trigger_cols = {c for c in (sym_col, name_col) if c}
    custom_link_cols = set(click_cols) if (on_cell_click and click_cols) else set()

    records = _df_to_records(df)
    col_defs = _build_col_defs(df, clickable=clickable, link_cols=custom_link_cols)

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

    if searchable or csv_filename or click_hint:
        with ui.row().classes("w-full items-center justify-between gap-2 mb-1 flex-wrap"):
            if searchable:
                ui.input(
                    placeholder="🔍 即时过滤代码 / 名称 / 题材 / 行业...",
                    on_change=lambda e: (
                        grid_ref["grid"].run_grid_method("setGridOption", "quickFilterText", str(e.value or ""))
                        if grid_ref["grid"] is not None
                        else None
                    ),
                ).props("dense outlined clearable").classes("w-full sm:w-80")
            else:
                ui.label(f"共 {len(records)} 条").classes("text-xs text-slate-500")
            with ui.row().classes("items-center gap-2"):
                if click_hint:
                    ui.label(click_hint).classes("text-xs text-blue-600 font-medium")
                elif clickable:
                    ui.label("💡 点击代码或名称弹出 K 线").classes("text-xs text-slate-400")
                ui.label(f"{len(records)} 行").classes("text-xs text-slate-500")
                if csv_filename:
                    _csv_df = df.copy()
                    ui.button(
                        "下载 CSV",
                        icon="download",
                        on_click=lambda d=_csv_df, fn=csv_filename: ui.download(
                            d.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig"),
                            filename=fn,
                        ),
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
        import json as _json

        sym_key_js = _json.dumps(sym_col, ensure_ascii=False)
        name_expr_js = f"node.data[{_json.dumps(name_col, ensure_ascii=False)}]" if name_col else '""'

        async def _on_click(e) -> None:
            args = e.args or {}
            col_id = str(args.get("colId") or (args.get("colDef") or {}).get("field") or "")
            if col_id not in trigger_cols:
                return
            row = args.get("data") or {}
            sym = str(row.get(sym_col) or "").strip()
            nm = str(row.get(name_col) or "").strip() if name_col else ""
            if not sym:
                return

            active_list = stock_list
            try:
                js_rows = await ui.run_javascript(
                    f"""(() => {{
                        const el = getElement({grid.id});
                        const api = el && (el.api || (el.gridOptions && el.gridOptions.api));
                        if (!api || !api.forEachNodeAfterFilterAndSort) return null;
                        const out = [];
                        api.forEachNodeAfterFilterAndSort((node) => {{
                            if (node && node.data) {{
                                out.push([node.data[{sym_key_js}], {name_expr_js}]);
                            }}
                        }});
                        return out;
                    }})()""",
                    timeout=1.5,
                )
                if isinstance(js_rows, list) and js_rows:
                    seen_cur: set[str] = set()
                    cur_list: list[tuple[str, str]] = []
                    for item in js_rows:
                        if not isinstance(item, (list, tuple)) or not item:
                            continue
                        s_i = str(item[0] or "").strip()
                        if s_i and s_i not in seen_cur:
                            seen_cur.add(s_i)
                            n_i = str(item[1] or "").strip() if len(item) > 1 else ""
                            cur_list.append((s_i, n_i))
                    if cur_list:
                        active_list = cur_list
            except Exception:
                pass
            on_stock_click(sym, nm, active_list)

        grid.on("cellClicked", _on_click)
    elif on_cell_click:
        def _on_custom_click(e) -> None:
            args = e.args or {}
            col_id = str(args.get("colId") or (args.get("colDef") or {}).get("field") or "")
            if custom_link_cols and col_id not in custom_link_cols:
                return
            row = args.get("data") or {}
            if row:
                on_cell_click(row)

        grid.on("cellClicked", _on_custom_click)

    return grid


def render_echart(option: dict[str, Any], height: int = 360) -> ui.echart:
    """统一封装 ECharts 图表，自带响应式宽度、深色金融悬浮窗与清晰字体。"""
    merged = dict(option)
    tip = merged.get("tooltip")
    if isinstance(tip, dict):
        merged["tooltip"] = {
            "backgroundColor": "rgba(15, 23, 42, 0.94)",
            "borderColor": "#1E293B",
            "borderWidth": 1,
            "textStyle": {"color": "#F8FAFC", "fontSize": 12},
            **tip,
        }
    base_opt = {
        "backgroundColor": "transparent",
        "animation": False,
        "textStyle": {
            "fontFamily": '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif',
            "color": "#334155",
        },
        **merged,
    }
    return ui.echart(base_opt).classes("w-full").style(f"height: {int(height)}px;")
