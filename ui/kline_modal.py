"""NiceGUI 个股日 K 线弹窗组件（复用离线 KLineChart v10，支持按钮与键盘上下/左右键快速切股）。"""
from __future__ import annotations

import urllib.parse
from typing import Any

import pandas as pd
from fastapi.responses import HTMLResponse
from nicegui import app, ui

from ui.db_state import _table_columns, get_con, ttl_cache

_ACTIVE_DB_PATH: str = ""
_ROUTE_REGISTERED: bool = False


def set_kline_db_path(db_path: str) -> None:
    global _ACTIVE_DB_PATH
    _ACTIVE_DB_PATH = str(db_path)


@ttl_cache(ttl=300)
def load_kline(
    _con_id: int,
    db_path: str,
    symbol: str,
    end_date: str,
    days: int = 500,
) -> pd.DataFrame:
    """前复权日K + 量额 + RPS + 20日IQR放量上界（截止 end_date 往前 days 个交易日）。"""
    con = get_con(db_path)
    rps_cols = _table_columns(con, "rps_stock_daily")
    if "amt_iqr_upper_tukey" in rps_cols and "amt_iqr_upper" in rps_cols:
        iqr_expr = "COALESCE(r.amt_iqr_upper_tukey, r.amt_iqr_upper)"
    elif "amt_iqr_upper" in rps_cols:
        iqr_expr = "r.amt_iqr_upper"
    else:
        iqr_expr = "NULL::DOUBLE"
    cur = con.cursor()
    try:
        return cur.execute(f"""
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
    finally:
        cur.close()


@ttl_cache(ttl=300)
def _load_kline_provenance(_con_id: int, db_path: str, symbol: str, end_date: str) -> dict:
    from core.dragon_feed import load_stock_theme_provenance

    return load_stock_theme_provenance(get_con(db_path), symbol, end_date, db_path=db_path)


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


def ensure_kline_route() -> None:
    """注册 /api/kline 路由，直接输出离线 KLineChart HTML，供弹窗 iframe 毫秒级切换。"""
    global _ROUTE_REGISTERED
    if _ROUTE_REGISTERED:
        return
    _ROUTE_REGISTERED = True

    @app.get("/api/kline")
    def _api_kline(
        symbol: str = "",
        name: str = "",
        end_date: str = "",
        sub: str = "RPS_LONG",
    ) -> HTMLResponse:
        from ui.kline_widget import build_kline_html

        if not _ACTIVE_DB_PATH or not symbol:
            return HTMLResponse("<p style='padding:24px;color:#64748b'>无 K 线数据</p>")
        con = get_con(_ACTIVE_DB_PATH)
        daily = load_kline(id(con), _ACTIVE_DB_PATH, symbol, end_date, days=500)
        if daily.empty:
            return HTMLResponse(
                f"<p style='padding:24px;color:#64748b;font-family:sans-serif'>{symbol} {name} 无 K 线数据</p>"
            )
        html_str = build_kline_html(daily, symbol, name, height=510, default_sub=sub)
        return HTMLResponse(html_str)


class KlineModal:
    """客户端级 K 线弹窗控制器，支持点击表格秒开与键盘/按钮快速上下只切换。"""

    def __init__(self, db_path: str) -> None:
        set_kline_db_path(db_path)
        ensure_kline_route()
        self.db_path = db_path
        self.items: list[tuple[str, str]] = []
        self.idx: int = 0
        self.end_date: str = ""
        self.default_sub: str = "RPS_LONG"

        self.dialog = ui.dialog().classes("ms-kline-dialog").props("maximized=false")
        with self.dialog:
            with ui.card().classes("ms-card ms-kline-card"):
                with ui.element("div").classes("ms-kline-header"):
                    with ui.element("div").classes("ms-kline-title-row"):
                        self.title_lbl = ui.label("K 线（前复权 · KLineChart）").classes(
                            "text-sm font-bold text-slate-800 truncate min-w-0"
                        )
                        ui.button(icon="close", on_click=self.dialog.close).props(
                            "flat round dense size=sm"
                        ).classes("ms-kline-close-mobile shrink-0")
                    with ui.element("div").classes("ms-kline-nav-row"):
                        self.prev_btn = ui.button(
                            on_click=lambda: self.step(-1)
                        ).props("outline dense size=sm no-caps").classes("shrink-0 px-2")
                        with self.prev_btn:
                            ui.icon("chevron_left", size="18px")
                            ui.label("上一只").classes("ms-kline-step-txt text-xs ml-0.5")
                        self.sel = ui.select(
                            options={},
                            value=None,
                            on_change=lambda e: self._jump(e.value),
                        ).props("dense outlined options-dense").classes("ms-kline-sel")
                        self.next_btn = ui.button(
                            on_click=lambda: self.step(1)
                        ).props("outline dense size=sm no-caps").classes("shrink-0 px-2")
                        with self.next_btn:
                            ui.label("下一只").classes("ms-kline-step-txt text-xs mr-0.5")
                            ui.icon("chevron_right", size="18px")
                        ui.button(icon="close", on_click=self.dialog.close).props(
                            "flat round dense size=sm"
                        ).classes("ms-kline-close-desktop shrink-0")

                self.prov_lbl = ui.label("").classes(
                    "w-full shrink-0 text-[11.5px] text-slate-600 bg-slate-50 border border-slate-200 "
                    "rounded-md px-2.5 py-1 overflow-x-auto whitespace-nowrap leading-snug"
                )
                self.prov_lbl.set_visibility(False)

                self.iframe_container = ui.element("div").classes("ms-kline-iframe-wrap")

        ui.keyboard(on_key=self._on_key)

    def _on_key(self, e: Any) -> None:
        if not self.dialog.value:
            return
        if e.action.keydown:
            if e.key.arrow_up or e.key.arrow_left:
                self.step(-1)
            elif e.key.arrow_down or e.key.arrow_right:
                self.step(1)

    def open(
        self,
        symbol: str,
        name: str,
        end_date: str,
        *,
        default_sub: str = "RPS_LONG",
        stock_list: list[tuple[str, str]] | None = None,
    ) -> None:
        set_kline_db_path(self.db_path)
        items: list[tuple[str, str]] = []
        seen: set[str] = set()
        for s, n in (stock_list or []):
            s_str = str(s).strip()
            if s_str and s_str not in seen:
                seen.add(s_str)
                items.append((s_str, str(n or "").strip()))
        if symbol not in seen:
            items.insert(0, (symbol, name))

        self.items = items
        self.idx = next((i for i, (s, _) in enumerate(items) if s == symbol), 0)
        self.end_date = str(end_date)[:10]
        self.default_sub = default_sub

        total = len(items)
        opts = {i: f"{i + 1}/{total} · {s} {n}".strip() for i, (s, n) in enumerate(items)}
        self.sel.set_options(opts, value=self.idx)
        self._render_current()
        self.dialog.open()

    def _jump(self, new_idx: Any) -> None:
        if new_idx is None:
            return
        try:
            i = int(new_idx)
        except (TypeError, ValueError):
            return
        if 0 <= i < len(self.items) and i != self.idx:
            self.idx = i
            self._render_current()

    def step(self, delta: int) -> None:
        if not self.items:
            return
        new_i = max(0, min(len(self.items) - 1, self.idx + delta))
        if new_i != self.idx:
            self.idx = new_i
            self.sel.set_value(self.idx)
            self._render_current()

    def _render_current(self) -> None:
        if not self.items:
            return
        sym, nm = self.items[self.idx]
        total = len(self.items)
        self.title_lbl.set_text(f"📈 {sym} {nm}（{self.idx + 1}/{total} · 截止 {self.end_date}）")
        self.prev_btn.set_enabled(self.idx > 0)
        self.next_btn.set_enabled(self.idx < total - 1)

        prov_txt = ""
        try:
            con = get_con(self.db_path)
            prov = _load_kline_provenance(id(con), self.db_path, sym, self.end_date)
            prov_txt = str(prov.get("summary_text") or "").strip()
        except Exception:
            prov_txt = ""
        if prov_txt:
            self.prov_lbl.set_text(f"🏷️ {prov_txt}")
            self.prov_lbl.set_visibility(True)
        else:
            self.prov_lbl.set_visibility(False)

        qs = urllib.parse.urlencode({
            "symbol": sym,
            "name": nm,
            "end_date": self.end_date,
            "sub": self.default_sub,
        })
        self.iframe_container.clear()
        with self.iframe_container:
            ui.html(
                f'<iframe src="/api/kline?{qs}" class="ms-kline-iframe"></iframe>',
                sanitize=False,
            ).classes("w-full h-full")
