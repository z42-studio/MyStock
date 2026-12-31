"""MyStock 统一前端设计系统、导航分组与公共布局组件。

风格定位：专业浅色投研工作台（Slate 灰白画布 + 纯白卡片表面 + 金融深蓝主色 #2563EB + A股红涨绿跌语义色）。
零外部字体/CDN 依赖，100% 离线兼容 Windows 绿色版与 Streamlit ≥ 1.30。
"""
from __future__ import annotations

import html
from typing import Iterable

import streamlit as st

# ---------------------------------------------------------------------------
# 侧边栏 4 大复盘分组与 8 个直达模块元数据
# ---------------------------------------------------------------------------

NAV_GROUPS: tuple[dict, ...] = (
    {
        "id": "macro",
        "label": "大盘择时",
        "modules": (
            {
                "key": "breadth",
                "icon": "📡",
                "label": "择时雷达与宽度",
                "subtitle": "全市场双极值择时雷达全景图、MA50 五档历史赔率、次日低开缓冲推演及二级行业宽度热力表",
            },
            {
                "key": "turnover",
                "icon": "💰",
                "label": "成交额与主力资金",
                "subtitle": "全市场成交额对数分布、自适应门槛与资金主力区跨日进退榜",
            },
        ),
    },
    {
        "id": "momentum",
        "label": "动量选股",
        "modules": (
            {
                "key": "sanxianhong",
                "icon": "📈",
                "label": "三线红榜单",
                "subtitle": "RPS50 / RPS120 / RPS250 长周期三线红在榜趋势池、连榜天数及每日进退追踪",
            },
            {
                "key": "sanxianhong_short",
                "icon": "⚡",
                "label": "短周期三线红",
                "subtitle": "RPS5 / RPS10 / RPS20 > 90 短期动量启动池（支持叠加 60/150/250 日近高比过滤）",
            },
            {
                "key": "patterns",
                "icon": "🎯",
                "label": "形态与西湖买点",
                "subtitle": "西湖趋势买点（7 策略）+ Sequoia-X K 线形态（7 策略），支持跨组多策略共振筛选",
            },
        ),
    },
    {
        "id": "anomaly",
        "label": "异动与执行",
        "modules": (
            {
                "key": "swing_workbench",
                "icon": "📋",
                "label": "明日作战单与账本",
                "subtitle": "宏观仓位状态机、ATR 等风险明日交易指令单、活跃持仓半自动记账、滑点归因与样本外回测成绩单",
            },
            {
                "key": "volume_surge",
                "icon": "📊",
                "label": "放量异动",
                "subtitle": "近 20 根有成交日线 IQR 统计放量检测（支持 Tukey 二分法 / R-7 线性插值对照）与行业聚集",
            },
            {
                "key": "screen",
                "icon": "🔍",
                "label": "自定义 RPS 筛选",
                "subtitle": "按自定义 RPS50/120/250 与近高比阈值自由检索全市场个股，并与三线红榜单交叉比对",
            },
        ),
    },
    {
        "id": "system",
        "label": "系统管理",
        "modules": (
            {
                "key": "data_mgmt",
                "icon": "⚙️",
                "label": "数据与更新管理",
                "subtitle": "tdx2db 行情同步、本地 DuckDB 路径配置与各派生数据表增量重算",
            },
            {
                "key": "sql_console",
                "icon": "🗄️",
                "label": "SQL 查询",
                "subtitle": "本地 DuckDB 只读 SQL 诊断工作台（表结构速查、常用模板、流式行数保护、CSV 导出与个股 K 线联动）",
            },
        ),
    },
)

MODULE_LOOKUP: dict[str, dict] = {
    m["key"]: {**m, "group_label": g["label"], "group_id": g["id"]}
    for g in NAV_GROUPS
    for m in g["modules"]
}

# 兼容隐藏的旧情绪周期模块路由
MODULE_LOOKUP.setdefault(
    "sentiment",
    {
        "key": "sentiment",
        "icon": "🔥",
        "label": "情绪周期",
        "subtitle": "全市场涨跌停/炸板情绪周期与连板高度跟踪",
        "group_label": "大盘择时",
        "group_id": "macro",
    },
)

# ---------------------------------------------------------------------------
# 全局设计系统 CSS
# ---------------------------------------------------------------------------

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
  --ms-text-muted: #64748B;
  --ms-primary: #2563EB;
  --ms-primary-hover: #1D4ED8;
  --ms-primary-soft: #EFF6FF;
  --ms-up: #DC2626;
  --ms-down: #16A34A;
  --ms-radius: 10px;
  --ms-shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.04);
  --ms-font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
  --ms-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

/* ── 全局画布与排版 ─────────────────────────────────────────────────── */
html, body, [data-testid="stAppViewContainer"] {
  background-color: var(--ms-bg);
  color: var(--ms-text);
  font-family: var(--ms-font);
}

[data-testid="stHeader"] {
  background: transparent !important;
}

.block-container {
  padding-top: 2.85rem !important;
  padding-bottom: 2.8rem !important;
  padding-left: 2rem !important;
  padding-right: 2rem !important;
  max-width: 1560px;
}

/* ── 侧边栏：纯白层次 + 幽灵分组导航 ────────────────────────────────── */
section[data-testid="stSidebar"] {
  background-color: var(--ms-surface) !important;
  border-right: 1px solid var(--ms-border);
}

section[data-testid="stSidebar"] > div:first-child {
  padding-top: 0.9rem;
  padding-left: 0.85rem;
  padding-right: 0.85rem;
}

section[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {
  gap: 0.42rem !important;
}

section[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] {
  margin-bottom: 0 !important;
}

.ms-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 2px 6px 12px 6px;
  margin-bottom: 2px;
  border-bottom: 1px solid var(--ms-border);
}

.ms-brand-mark {
  width: 32px;
  height: 32px;
  border-radius: 8px;
  background: #0F172A;
  color: #FFFFFF;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  font-size: 13.5px;
  letter-spacing: -0.03em;
  flex-shrink: 0;
}

.ms-brand-title {
  font-size: 15px;
  font-weight: 700;
  color: var(--ms-text);
  letter-spacing: -0.02em;
  line-height: 1.2;
}

.ms-brand-sub {
  font-size: 11px;
  color: var(--ms-text-muted);
  margin-top: 2px;
}

.ms-nav-group {
  display: block;
  font-size: 11px;
  font-weight: 600;
  color: var(--ms-text-muted);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  line-height: 1.4;
  padding: 8px 8px 2px 8px;
  margin: 0 !important;
  user-select: none;
}

/* 侧边栏导航按钮改造为左对齐幽灵菜单项 */
section[data-testid="stSidebar"] .stButton {
  margin: 0 !important;
}

section[data-testid="stSidebar"] .stButton > button,
section[data-testid="stSidebar"] button[data-testid^="stBaseButton"] {
  display: flex !important;
  justify-content: flex-start !important;
  align-items: center !important;
  text-align: left !important;
  padding: 0.42rem 0.72rem !important;
  min-height: 36px !important;
  border-radius: 8px !important;
  font-size: 13.5px !important;
  font-weight: 500 !important;
  box-shadow: none !important;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease !important;
}

section[data-testid="stSidebar"] button[data-testid^="stBaseButton"] > div,
section[data-testid="stSidebar"] button[data-testid^="stBaseButton"] p {
  width: 100% !important;
  display: flex !important;
  justify-content: flex-start !important;
  text-align: left !important;
  font-size: 13.5px !important;
}

section[data-testid="stSidebar"] .stButton > button[kind="secondary"],
section[data-testid="stSidebar"] .stButton > button[data-testid="stBaseButton-secondary"] {
  background: transparent !important;
  border: 1px solid transparent !important;
  color: var(--ms-text-sub) !important;
}

section[data-testid="stSidebar"] .stButton > button[kind="secondary"]:hover,
section[data-testid="stSidebar"] .stButton > button[data-testid="stBaseButton-secondary"]:hover {
  background: var(--ms-surface-sub) !important;
  color: var(--ms-text) !important;
}

section[data-testid="stSidebar"] .stButton > button[kind="primary"],
section[data-testid="stSidebar"] .stButton > button[data-testid="stBaseButton-primary"] {
  background: var(--ms-primary-soft) !important;
  border: 1px solid #DBEAFE !important;
  border-left: 3px solid var(--ms-primary) !important;
  color: var(--ms-primary-hover) !important;
  font-weight: 600 !important;
}

section[data-testid="stSidebar"] .stButton > button[kind="primary"]:hover,
section[data-testid="stSidebar"] .stButton > button[data-testid="stBaseButton-primary"]:hover {
  background: #DBEAFE !important;
}

section[data-testid="stSidebar"] .stButton > button:disabled,
section[data-testid="stSidebar"] button[data-testid^="stBaseButton"]:disabled {
  cursor: not-allowed !important;
  opacity: 0.48 !important;
  pointer-events: none !important;
}

section[data-testid="stSidebar"] .stButton > button[kind="primary"]:disabled,
section[data-testid="stSidebar"] button[data-testid="stBaseButton-primary"]:disabled {
  opacity: 0.92 !important;
}

.ms-nav-lock {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 6px 0 4px 0;
  padding: 7px 9px;
  border-radius: 8px;
  background: #FFFBEB;
  border: 1px solid #FDE68A;
  color: #92400E;
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1.35;
}

/* 侧边栏底部数据源紧凑状态卡 */
.ms-db-card {
  margin-top: 14px;
  padding: 10px 11px;
  border-radius: 8px;
  background: var(--ms-bg);
  border: 1px solid var(--ms-border);
  font-size: 12px;
}

.ms-db-head {
  display: flex;
  align-items: center;
  gap: 7px;
  font-weight: 600;
  color: var(--ms-text);
  margin-bottom: 4px;
}

.ms-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  flex-shrink: 0;
}
.ms-dot-ok { background: #16A34A; }
.ms-dot-warn { background: #D97706; }

.ms-db-meta {
  color: var(--ms-text-muted);
  font-size: 11.5px;
  font-family: var(--ms-mono);
  word-break: break-all;
  line-height: 1.45;
}

/* ── 统一页头横幅 ──────────────────────────────────────────────────── */
.ms-page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  padding-bottom: 12px;
  margin-bottom: 14px;
  border-bottom: 1px solid var(--ms-border);
}

.ms-breadcrumb {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ms-primary);
  letter-spacing: 0.04em;
  margin-bottom: 3px;
}

.ms-page-header h1.ms-page-title,
.ms-page-title {
  margin: 0 !important;
  padding: 0 !important;
  font-size: 1.5rem !important;
  font-weight: 700 !important;
  color: var(--ms-text) !important;
  letter-spacing: -0.02em !important;
  line-height: 1.25 !important;
}

.ms-page-sub {
  margin: 4px 0 0 0 !important;
  font-size: 12.8px !important;
  color: var(--ms-text-muted) !important;
  line-height: 1.45 !important;
}

.ms-date-pill {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: 999px;
  background: var(--ms-surface);
  border: 1px solid var(--ms-border);
  font-size: 12px;
  color: var(--ms-text-sub);
  font-family: var(--ms-mono);
  box-shadow: var(--ms-shadow-sm);
}

/* ── KPI 指标卡片（同行等高对齐）───────────────────────────────────── */
[data-testid="stMetric"] {
  background: var(--ms-surface);
  border: 1px solid var(--ms-border);
  border-radius: var(--ms-radius);
  padding: 12px 15px;
  min-height: 92px;
  height: 100%;
  box-shadow: var(--ms-shadow-sm);
  transition: border-color 0.15s ease;
}

[data-testid="stMetric"]:hover {
  border-color: var(--ms-border-strong);
}

[data-testid="stMetricLabel"] {
  color: var(--ms-text-muted) !important;
  font-size: 12px !important;
  font-weight: 500 !important;
}

[data-testid="stMetricValue"] {
  color: var(--ms-text) !important;
  font-size: 1.42rem !important;
  font-weight: 700 !important;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}

[data-testid="stMetricDelta"] {
  font-size: 12px !important;
  font-variant-numeric: tabular-nums;
}

/* ── Tabs 精修 ─────────────────────────────────────────────────────── */
[data-baseweb="tab-list"] {
  gap: 6px;
  border-bottom: 1px solid var(--ms-border);
  padding-bottom: 0;
  margin-bottom: 12px;
}

[data-baseweb="tab"] {
  padding: 8px 14px !important;
  font-size: 13.5px !important;
  font-weight: 500 !important;
  color: var(--ms-text-muted) !important;
  border-radius: 6px 6px 0 0 !important;
}

[data-baseweb="tab"][aria-selected="true"] {
  color: var(--ms-primary) !important;
  font-weight: 600 !important;
}

/* ── 主区按钮、Expander、输入控件 ──────────────────────────────────── */
[data-testid="stMain"] .stButton > button,
[data-testid="stMain"] .stDownloadButton > button,
[data-testid="stAppViewContainer"] .main .stButton > button,
[data-testid="stAppViewContainer"] .main .stDownloadButton > button {
  border-radius: 7px !important;
  font-size: 13px !important;
  font-weight: 500 !important;
  box-shadow: var(--ms-shadow-sm);
}

[data-testid="stMain"] .stButton > button[kind="secondary"],
[data-testid="stMain"] .stButton > button[data-testid="stBaseButton-secondary"],
[data-testid="stMain"] .stDownloadButton > button,
[data-testid="stAppViewContainer"] .main .stButton > button[kind="secondary"],
[data-testid="stAppViewContainer"] .main .stDownloadButton > button {
  background: var(--ms-surface) !important;
  border: 1px solid var(--ms-border-strong) !important;
  color: var(--ms-text) !important;
}

[data-testid="stMain"] .stButton > button[kind="secondary"]:hover,
[data-testid="stMain"] .stButton > button[data-testid="stBaseButton-secondary"]:hover,
[data-testid="stMain"] .stDownloadButton > button:hover,
[data-testid="stAppViewContainer"] .main .stButton > button[kind="secondary"]:hover,
[data-testid="stAppViewContainer"] .main .stDownloadButton > button:hover {
  background: var(--ms-surface-sub) !important;
  border-color: #94A3B8 !important;
}

[data-testid="stExpander"] {
  background: var(--ms-surface);
  border: 1px solid var(--ms-border) !important;
  border-radius: var(--ms-radius) !important;
  box-shadow: var(--ms-shadow-sm);
}

[data-testid="stPlotlyChart"] {
  background: var(--ms-surface);
  border: 1px solid var(--ms-border);
  border-radius: var(--ms-radius);
  padding: 8px 8px 4px 8px;
  box-shadow: var(--ms-shadow-sm);
}

hr {
  border-color: var(--ms-border) !important;
  margin-top: 1.0rem !important;
  margin-bottom: 1.0rem !important;
}

/* ── 形态选股紧凑策略概览网格（单行 7 列不换行、不截断中文标签）──────── */
.ms-strat-section {
  background: var(--ms-surface);
  border: 1px solid var(--ms-border);
  border-radius: var(--ms-radius);
  padding: 11px 13px;
  margin-bottom: 10px;
  box-shadow: var(--ms-shadow-sm);
}

.ms-strat-sec-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--ms-text-muted);
  margin-bottom: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.ms-strat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(122px, 1fr));
  gap: 7px;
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
}

.ms-strat-chip.has-hit {
  background: var(--ms-primary-soft);
  border-color: #BFDBFE;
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
  font-size: 14.5px;
  font-weight: 700;
  font-family: var(--ms-mono);
  font-variant-numeric: tabular-nums;
  color: var(--ms-text-muted);
}

.ms-strat-chip.has-hit .ms-strat-cnt {
  color: var(--ms-primary);
}
</style>
"""


def inject_theme_css() -> None:
    """注入全局浅色投研工作台样式。"""
    st.markdown(_GLOBAL_CSS, unsafe_allow_html=True)


def render_sidebar_brand() -> None:
    st.markdown(
        """
        <div class="ms-brand">
          <div class="ms-brand-mark">MS</div>
          <div>
            <div class="ms-brand-title">MyStock</div>
            <div class="ms-brand-sub">A股动量与择时工作台</div>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _on_nav_click(mod_key: str) -> None:
    st.session_state["module"] = mod_key


def render_sidebar_nav(
    current_module: str,
    *,
    locked: bool = False,
    lock_reason: str = "",
) -> str:
    """渲染 4 组复盘动线侧边栏导航；locked=True 时禁用全部导航按钮防止误切出。"""
    if locked:
        reason = lock_reason or "任务执行中，暂不可切换页面"
        st.markdown(
            f'<div class="ms-nav-lock">🔒 {html.escape(reason)}</div>',
            unsafe_allow_html=True,
        )

    selected = current_module
    for grp in NAV_GROUPS:
        st.markdown(
            f'<div class="ms-nav-group">{html.escape(grp["label"])}</div>',
            unsafe_allow_html=True,
        )
        for mod in grp["modules"]:
            key = mod["key"]
            active = current_module == key
            if st.button(
                f"{mod['icon']}  {mod['label']}",
                key=f"nav_{key}",
                use_container_width=True,
                type="primary" if active else "secondary",
                disabled=locked,
                on_click=None if locked else _on_nav_click,
                args=() if locked else (key,),
            ):
                if not locked:
                    selected = key
    return selected


def set_page_leave_guard(enabled: bool) -> None:
    """通过浏览器 beforeunload 事件防止执行耗时任务时误关闭或刷新页面。"""
    import streamlit.components.v1 as components

    if enabled:
        js = """
        <script>
        (function() {
          try {
            var w = window.parent || window;
            if (!w.__msBeforeUnload) {
              w.__msBeforeUnload = function(e) {
                e.preventDefault();
                e.returnValue = "数据任务正在执行中，确定要离开吗？";
                return e.returnValue;
              };
            }
            w.addEventListener("beforeunload", w.__msBeforeUnload);
          } catch (err) {}
        })();
        </script>
        """
    else:
        js = """
        <script>
        (function() {
          try {
            var w = window.parent || window;
            if (w.__msBeforeUnload) {
              w.removeEventListener("beforeunload", w.__msBeforeUnload);
              w.__msBeforeUnload = null;
            }
          } catch (err) {}
        })();
        </script>
        """
    components.html(js, height=0)


def render_sidebar_db_card(db_path: str, db_exists: bool, latest_date: str | None = None) -> None:
    """在侧边栏底部渲染紧凑数据源状态卡。"""
    import os

    fname = os.path.basename(db_path) or db_path
    dot_cls = "ms-dot-ok" if db_exists else "ms-dot-warn"
    status_txt = "数据库已连接" if db_exists else "数据库未初始化"
    date_line = f"最新行情：{html.escape(latest_date)}<br/>" if latest_date else ""
    st.markdown(
        f"""
        <div class="ms-db-card">
          <div class="ms-db-head">
            <span class="ms-dot {dot_cls}"></span>
            <span>{status_txt}</span>
          </div>
          <div class="ms-db-meta">
            {date_line}文件：{html.escape(fname)}
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_page_header(module_key: str, latest_date: str | None = None) -> None:
    """渲染统一的页面顶部标题栏（分组面包屑 + 标题 + 副标题 + 最新日期徽章）。"""
    meta = MODULE_LOOKUP.get(module_key) or {
        "group_label": "看板",
        "icon": "📈",
        "label": module_key,
        "subtitle": "",
    }
    pill_html = (
        f'<div class="ms-date-pill">最新数据 · {html.escape(latest_date)}</div>'
        if latest_date
        else ""
    )
    st.markdown(
        f"""
        <div class="ms-page-header">
          <div>
            <div class="ms-breadcrumb">{html.escape(meta["group_label"])}</div>
            <h1 class="ms-page-title">{meta["icon"]} {html.escape(meta["label"])}</h1>
            <p class="ms-page-sub">{html.escape(meta["subtitle"])}</p>
          </div>
          {pill_html}
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_date_nav(
    dates: list[str],
    state_key: str,
    *,
    key_prefix: str,
) -> str:
    """统一的交易日切换条：◀ 前一日 | 后一日 ▶ | 下拉选择 | 最新。"""
    if st.session_state.get(state_key) not in dates:
        st.session_state[state_key] = dates[0]
    idx = dates.index(st.session_state[state_key])

    c1, c2, c3, c4 = st.columns([0.9, 0.9, 2.8, 0.8])
    if c1.button(
        "◀ 前一日",
        use_container_width=True,
        key=f"{key_prefix}_prev",
        disabled=idx >= len(dates) - 1,
    ):
        st.session_state[state_key] = dates[idx + 1]
        st.rerun()
    if c2.button(
        "后一日 ▶",
        use_container_width=True,
        key=f"{key_prefix}_next",
        disabled=idx <= 0,
    ):
        st.session_state[state_key] = dates[idx - 1]
        st.rerun()
    if c4.button(
        "最新",
        use_container_width=True,
        key=f"{key_prefix}_latest",
        disabled=idx == 0,
    ):
        st.session_state[state_key] = dates[0]
        st.rerun()
    return c3.selectbox("日期", dates, key=state_key, label_visibility="collapsed")


def render_strategy_chips(
    title: str,
    items: Iterable[tuple[str, int]],
    *,
    subtitle: str = "",
) -> None:
    """渲染自适应不截断的策略命中概览卡片网格。"""
    chips = []
    total_hits = 0
    for label, cnt in items:
        c = int(cnt or 0)
        total_hits += c
        cls = "ms-strat-chip has-hit" if c > 0 else "ms-strat-chip"
        chips.append(
            f'<div class="{cls}">'
            f'<span class="ms-strat-name">{html.escape(label)}</span>'
            f'<span class="ms-strat-cnt">{c}</span>'
            f"</div>"
        )
    right_txt = subtitle or f"合计 {total_hits} 条信号"
    st.markdown(
        f"""
        <div class="ms-strat-section">
          <div class="ms-strat-sec-title">
            <span>{html.escape(title)}</span>
            <span>{html.escape(right_txt)}</span>
          </div>
          <div class="ms-strat-grid">{"".join(chips)}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def apply_plotly_theme(fig, *, height: int | None = None):
    """为 Plotly 图表应用统一的浅色金融工作台配色、网格与留白。"""
    layout_kw = dict(
        paper_bgcolor="#FFFFFF",
        plot_bgcolor="#FFFFFF",
        font=dict(
            family='-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif',
            size=12,
            color="#334155",
        ),
        hoverlabel=dict(
            bgcolor="#0F172A",
            bordercolor="#0F172A",
            font=dict(color="#F8FAFC", size=12),
        ),
    )
    if height is not None:
        layout_kw["height"] = height
    fig.update_layout(**layout_kw)
    fig.update_xaxes(showgrid=False, linecolor="#E2E8F0", tickfont=dict(color="#64748B", size=11))
    fig.update_yaxes(gridcolor="#F1F5F9", zerolinecolor="#CBD5E1", tickfont=dict(color="#64748B", size=11))
    return fig
