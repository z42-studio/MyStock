"""个股日 K 线弹窗组件（含上下只切换与下拉选择）。"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.db_state import _table_columns, get_con
from ui.theme import apply_plotly_theme

@st.cache_data(ttl=300)
def load_kline(_con_id: int, db_path: str, symbol: str, end_date: str,
               days: int = 500) -> pd.DataFrame:
    """前复权日K + 量额 + RPS + 20日IQR放量上界（截止 end_date 往前 days 个交易日）。"""
    con = get_con(db_path)
    rps_cols = _table_columns(con, "rps_stock_daily")
    if "amt_iqr_upper_tukey" in rps_cols and "amt_iqr_upper" in rps_cols:
        iqr_expr = "COALESCE(r.amt_iqr_upper_tukey, r.amt_iqr_upper)"
    elif "amt_iqr_upper" in rps_cols:
        iqr_expr = "r.amt_iqr_upper"
    else:
        iqr_expr = "NULL::DOUBLE"
    try:
        return con.execute(f"""
            SELECT
                q.date,
                q.open, q.high, q.low, q.close,
                k.volume,
                k.amount,
                r.rps5, r.rps10, r.rps20,
                r.rps50, r.rps120, r.rps250,
                {iqr_expr} AS amt_iqr_upper
            FROM v_stock_qfq q
            LEFT JOIN raw_kline_daily k
                   ON k.symbol = q.symbol AND k.date = q.date
            LEFT JOIN rps_stock_daily r
                   ON r.symbol = q.symbol AND r.trade_date = q.date
            WHERE q.symbol = $1 AND q.date <= $2
            ORDER BY q.date DESC LIMIT $3
        """, [symbol, end_date, days]).df().iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


def _extract_stock_list(
    df: pd.DataFrame,
    symbol_col: str = "代码",
    name_col: str = "名称",
) -> list[tuple[str, str]]:
    """从榜单 DataFrame 按当前展示顺序提取去重后的 [(symbol, name), ...]，供 K 线弹窗连续切换。"""
    if df is None or df.empty or symbol_col not in df.columns:
        return []
    syms = df[symbol_col].tolist()
    names = df[name_col].tolist() if name_col in df.columns else [""] * len(syms)
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for s, n in zip(syms, names):
        s_str = "" if pd.isna(s) else str(s).strip()
        if not s_str or s_str in seen:
            continue
        seen.add(s_str)
        n_str = "" if pd.isna(n) else str(n).strip()
        out.append((s_str, n_str))
    return out


@st.dialog("K 线（前复权 · KLineChart）", width="large")
def _kline_dialog(
    con_id: int,
    db_path: str,
    symbol: str,
    name: str,
    end_date: str,
    default_sub: str = "RPS_LONG",
    stock_list: list[tuple[str, str]] | None = None,
):
    import streamlit.components.v1 as components
    from ui.kline_widget import build_kline_html

    items: list[tuple[str, str]] = []
    seen_s: set[str] = set()
    for s, n in (stock_list or []):
        s_str = str(s).strip()
        if s_str and s_str not in seen_s:
            seen_s.add(s_str)
            items.append((s_str, str(n or "").strip()))
    if symbol not in seen_s:
        items.insert(0, (symbol, name))

    cur_sym, cur_name = symbol, name
    if len(items) > 1:
        total = len(items)
        open_sig = (symbol, end_date, default_sub, tuple(s for s, _ in items))
        if st.session_state.get("_kline_open_sig") != open_sig:
            init_idx = next((i for i, (s, _) in enumerate(items) if s == symbol), 0)
            st.session_state["_kline_open_sig"] = open_sig
            st.session_state["_kline_idx"] = init_idx
            st.session_state["_kline_sel_idx"] = init_idx

        cur_idx = max(0, min(total - 1, int(st.session_state.get("_kline_idx", 0))))
        st.session_state["_kline_idx"] = cur_idx
        if st.session_state.get("_kline_sel_idx") != cur_idx:
            st.session_state["_kline_sel_idx"] = cur_idx

        def _step(delta: int) -> None:
            new_i = max(0, min(total - 1, int(st.session_state.get("_kline_idx", 0)) + delta))
            st.session_state["_kline_idx"] = new_i
            st.session_state["_kline_sel_idx"] = new_i

        def _on_sel() -> None:
            st.session_state["_kline_idx"] = int(st.session_state.get("_kline_sel_idx", 0))

        nc1, nc2, nc3 = st.columns([1.0, 3.2, 1.0])
        nc1.button(
            "⬅️ 上一只",
            use_container_width=True,
            disabled=(cur_idx <= 0),
            on_click=_step,
            args=(-1,),
            key="_kline_prev_btn",
        )
        nc2.selectbox(
            "切换个股",
            options=list(range(total)),
            format_func=lambda i: f"{i + 1}/{total} · {items[i][0]} {items[i][1]}".strip(),
            label_visibility="collapsed",
            key="_kline_sel_idx",
            on_change=_on_sel,
        )
        nc3.button(
            "下一只 ➡️",
            use_container_width=True,
            disabled=(cur_idx >= total - 1),
            on_click=_step,
            args=(1,),
            key="_kline_next_btn",
        )
        cur_sym, cur_name = items[cur_idx]

    daily = load_kline(con_id, db_path, cur_sym, end_date, days=500)
    if daily.empty:
        st.info(f"{cur_sym} {cur_name} 无 K 线数据")
        return
    html = build_kline_html(
        daily, cur_sym, cur_name, height=480, default_sub=default_sub
    )
    components.html(html, height=486, scrolling=False)

