"""离线可点击个股表格组件（零额外依赖，兼容 Streamlit ≥ 1.30）。

基于 Streamlit 原生 `components.declare_component` + 纯 HTML/CSS/JS 前端：
- 无需左侧勾选框，单击个股「名称」或「代码」即可直接回调 Python 弹出 K 线；
- 每次点击附带唯一 `click_id`，解决关闭弹窗后无法再次点击同一只股票的问题；
- 内置表头点击排序、实时筛选框、固定左侧代码/名称列、涨跌幅红绿配色与明暗主题同步。
"""

from __future__ import annotations

import datetime
import hashlib
import math
from pathlib import Path
from typing import Any

import pandas as pd

_FRONTEND_DIR = Path(__file__).resolve().parent / "stock_table_frontend"
_COMPONENT_FUNC = None

# 常见字段的展示规范（未命中则按 dtype 自动推断）
_COLUMN_SPECS: dict[str, dict[str, Any]] = {
    "代码":           {"label": "代码",         "kind": "text", "align": "left",   "clickable": "code"},
    "symbol":         {"label": "代码",         "kind": "text", "align": "left",   "clickable": "code"},
    "名称":           {"label": "名称",         "kind": "text", "align": "left",   "clickable": "name"},
    "所属行业":       {"label": "所属行业",     "kind": "text", "align": "left",   "clip": True},
    "二级行业":       {"label": "二级行业",     "kind": "text", "align": "left",   "clip": True},
    "行业":           {"label": "行业",         "kind": "text", "align": "left",   "clip": True},
    "触发策略":       {"label": "触发策略",     "kind": "text", "align": "left",   "clip": True},
    "形态摘要":       {"label": "形态摘要",     "kind": "text", "align": "left",   "clip": "wide"},
    "RPS5":           {"label": "RPS5",         "kind": "num",  "align": "right",  "decimals": 2},
    "RPS10":          {"label": "RPS10",        "kind": "num",  "align": "right",  "decimals": 2},
    "RPS20":          {"label": "RPS20",        "kind": "num",  "align": "right",  "decimals": 2},
    "RPS50":          {"label": "RPS50",        "kind": "num",  "align": "right",  "decimals": 2},
    "RPS120":         {"label": "RPS120",       "kind": "num",  "align": "right",  "decimals": 2},
    "RPS250":         {"label": "RPS250",       "kind": "num",  "align": "right",  "decimals": 2},
    "rps50":          {"label": "RPS50",        "kind": "num",  "align": "right",  "decimals": 2},
    "rps120":         {"label": "RPS120",       "kind": "num",  "align": "right",  "decimals": 2},
    "rps250":         {"label": "RPS250",       "kind": "num",  "align": "right",  "decimals": 2},
    "近高比":         {"label": "近高比",       "kind": "num",  "align": "right",  "decimals": 3},
    "近高比60":       {"label": "近高比60",     "kind": "num",  "align": "right",  "decimals": 3},
    "近高比150":      {"label": "近高比150",    "kind": "num",  "align": "right",  "decimals": 3},
    "近高比250":      {"label": "近高比250",    "kind": "num",  "align": "right",  "decimals": 3},
    "连续天数":       {"label": "连续天数",     "kind": "num",  "align": "right",  "decimals": 0},
    "离场前连续天数": {"label": "离场前连续天数", "kind": "num", "align": "right", "decimals": 0},
    "60日在榜":       {"label": "60日在榜",     "kind": "num",  "align": "right",  "decimals": 0},
    "60日上榜次数":   {"label": "60日上榜次数", "kind": "num",  "align": "right",  "decimals": 0},
    "上榜次数":       {"label": "上榜次数",     "kind": "num",  "align": "right",  "decimals": 0},
    "命中数":         {"label": "命中数",       "kind": "num",  "align": "right",  "decimals": 0},
    "炸板次数":       {"label": "炸板次数",     "kind": "num",  "align": "right",  "decimals": 0},
    "连板数":         {"label": "连板数",       "kind": "num",  "align": "right",  "decimals": 0},
    "连跌天数":       {"label": "连跌天数",     "kind": "num",  "align": "right",  "decimals": 0},
    "本轮入榜":       {"label": "本轮入榜",     "kind": "text", "align": "center"},
    "本轮进榜":       {"label": "本轮进榜",     "kind": "text", "align": "center"},
    "上次离场":       {"label": "上次离场",     "kind": "text", "align": "center"},
    "首封时间":       {"label": "首封时间",     "kind": "text", "align": "center"},
    "最后封板":       {"label": "最后封板",     "kind": "text", "align": "center"},
    "涨停统计":       {"label": "涨停统计",     "kind": "text", "align": "center"},
    "现价":           {"label": "现价",         "kind": "num",  "align": "right",  "decimals": 2},
    "涨跌幅":         {"label": "涨跌幅",       "kind": "num",  "align": "right",  "decimals": 2, "suffix": "%", "signed_color": True},
    "换手率":         {"label": "换手率",       "kind": "num",  "align": "right",  "decimals": 2, "suffix": "%"},
    "振幅":           {"label": "振幅",         "kind": "num",  "align": "right",  "decimals": 1, "suffix": "%"},
    "流通市值亿":     {"label": "流通市值(亿)", "kind": "num",  "align": "right",  "decimals": 1},
    "成交额亿":       {"label": "成交额(亿)",   "kind": "num",  "align": "right",  "decimals": 2},
    "IQR上界亿":      {"label": "IQR上界(亿)",  "kind": "num",  "align": "right",  "decimals": 2},
    "封板资金亿":     {"label": "封板资金(亿)", "kind": "num",  "align": "right",  "decimals": 2},
    "封单额亿":       {"label": "封单额(亿)",   "kind": "num",  "align": "right",  "decimals": 2},
    "放量倍数":       {"label": "放量倍数",     "kind": "num",  "align": "right",  "decimals": 2, "suffix": "x"},
    "Tukey倍数":      {"label": "Tukey倍数",    "kind": "num",  "align": "right",  "decimals": 2, "suffix": "x"},
    "线性倍数":       {"label": "线性倍数",     "kind": "num",  "align": "right",  "decimals": 2, "suffix": "x"},
    "三线红":         {"label": "三线红",       "kind": "bool", "align": "center"},
    "主力区":         {"label": "主力区",       "kind": "bool", "align": "center"},
    "放量":           {"label": "放量",         "kind": "bool", "align": "center"},
}


def _get_component():
    global _COMPONENT_FUNC
    if _COMPONENT_FUNC is None:
        import streamlit.components.v1 as components

        _COMPONENT_FUNC = components.declare_component(
            "mystock_clickable_table",
            path=str(_FRONTEND_DIR),
        )
    return _COMPONENT_FUNC


def _infer_col_spec(col_name: str, series: pd.Series) -> dict[str, Any]:
    if col_name in _COLUMN_SPECS:
        return dict(_COLUMN_SPECS[col_name])
    if pd.api.types.is_bool_dtype(series):
        return {"label": col_name, "kind": "bool", "align": "center"}
    if pd.api.types.is_integer_dtype(series):
        return {"label": col_name, "kind": "num", "align": "right", "decimals": 0}
    if pd.api.types.is_float_dtype(series):
        return {"label": col_name, "kind": "num", "align": "right", "decimals": 2}
    return {"label": col_name, "kind": "text", "align": "left", "clip": True}


def _serialize_cell(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    # numpy.bool_
    if type(val).__name__ == "bool_":
        return bool(val)
    if isinstance(val, (int,)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, pd.Timestamp):
        if pd.isna(val):
            return None
        if val.hour == 0 and val.minute == 0 and val.second == 0:
            return val.strftime("%Y-%m-%d")
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, datetime.datetime):
        if val.hour == 0 and val.minute == 0 and val.second == 0:
            return val.strftime("%Y-%m-%d")
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, datetime.date):
        return val.isoformat()
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    # numpy numeric scalars
    if hasattr(val, "item"):
        try:
            native = val.item()
            if isinstance(native, float):
                return native if math.isfinite(native) else None
            return native
        except Exception:
            pass
    return str(val)


def prepare_table_payload(
    df: pd.DataFrame,
    *,
    symbol_col: str | None = None,
    name_col: str | None = None,
) -> dict[str, Any]:
    """将 DataFrame 转换为前端组件所需的轻量 JSON 载荷。"""
    cols_list = list(df.columns)

    # 自动探测代码列和名称列
    if symbol_col is None:
        symbol_col = "代码" if "代码" in cols_list else ("symbol" if "symbol" in cols_list else "")
    if name_col is None:
        name_col = "名称" if "名称" in cols_list else ("name" if "name" in cols_list else "")

    symbol_idx = cols_list.index(symbol_col) if symbol_col in cols_list else -1
    name_idx = cols_list.index(name_col) if name_col in cols_list else -1

    columns: list[dict[str, Any]] = []
    for idx, col_name in enumerate(cols_list):
        spec = _infer_col_spec(str(col_name), df.iloc[:, idx])
        if idx == symbol_idx:
            spec["clickable"] = "code"
        elif idx == name_idx:
            spec["clickable"] = "name"
        columns.append(spec)

    rows: list[list[Any]] = [
        [_serialize_cell(v) for v in row]
        for row in df.itertuples(index=False, name=None)
    ]

    sig_src = repr((cols_list, len(rows), rows)).encode("utf-8", errors="ignore")
    data_sig = hashlib.md5(sig_src).hexdigest()

    return {
        "columns": columns,
        "rows": rows,
        "symbol_idx": symbol_idx,
        "name_idx": name_idx,
        "data_sig": data_sig,
    }


def render_stock_table(
    df: pd.DataFrame,
    *,
    key: str,
    height: int = 560,
    symbol_col: str | None = None,
    name_col: str | None = None,
    searchable: bool = True,
    empty_text: str = "暂无数据",
) -> tuple[str, str] | None:
    """渲染可单击股票名称/代码打开 K 线的离线表格。

    Returns:
        仅在发生**新的点击事件**时返回 `(symbol, name)`，其余 rerun 返回 `None`。
        这样既支持关闭弹窗后再次点击同一只股票，也不会在切换筛选条件时误弹弹窗。
    """
    import streamlit as st

    payload = prepare_table_payload(df, symbol_col=symbol_col, name_col=name_col)
    comp = _get_component()
    result = comp(
        columns=payload["columns"],
        rows=payload["rows"],
        symbol_idx=payload["symbol_idx"],
        name_idx=payload["name_idx"],
        data_sig=payload["data_sig"],
        height=int(height),
        searchable=bool(searchable),
        empty_text=empty_text,
        key=key,
        default=None,
    )

    if isinstance(result, dict) and result.get("symbol") and result.get("click_id"):
        state_key = f"_stbl_last_click_{key}"
        click_id = str(result["click_id"])
        if st.session_state.get(state_key) != click_id:
            st.session_state[state_key] = click_id
            return str(result["symbol"]), str(result.get("name") or "")
    return None
