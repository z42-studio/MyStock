"""Offline KLineChart v10 interactive K-line widget for Streamlit.

Renders a self-contained HTML/CSS/JS trading chart powered by KLineChart v10.1.1
(bundled locally in ui/assets/klinecharts.min.js — zero external CDN or extra
Python dependencies).

Features:
- A-share red-up / green-down styling, zh-CN locale, automatic holiday gap skip
- Instant client-side period switching: 日K / 周K / 月K (no Streamlit rerun)
- Main overlays: MA (5/10/20/60), EMA, BOLL, or none
- Volume/turnover pane: 成交额 + 20日 IQR 放量上界线 (custom AMT_IQR) or VOL
- Sub-indicator pane: RPS长 (50/120/250), RPS短 (5/10/20), MACD, KDJ, RSI
- Interactive drawing tools: 线段 / 趋势线 / 水平线 / 价格线 / 平行通道 / 黄金分割
- Light / dark theme toggle, solid / hollow bullish candles, zoom reset
"""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

import pandas as pd

_ASSET_JS = Path(__file__).parent / "assets" / "klinecharts.min.js"


@lru_cache(maxsize=1)
def _load_klinecharts_js() -> str:
    return _ASSET_JS.read_text(encoding="utf-8")


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _df_to_bars(df: pd.DataFrame) -> list[dict]:
    """Convert daily OHLCV + RPS/IQR DataFrame into JSON-serializable KLineChart bars."""
    bars: list[dict] = []
    if df is None or df.empty:
        return bars

    for row in df.itertuples(index=False):
        dt = pd.Timestamp(row.date)
        if pd.isna(dt):
            continue
        # Use UTC midnight timestamp so KLineChart renders the exact calendar date
        ts_ms = int(dt.tz_localize("UTC").timestamp() * 1000) if dt.tzinfo is None else int(dt.timestamp() * 1000)
        op = _safe_float(getattr(row, "open", None))
        hi = _safe_float(getattr(row, "high", None))
        lo = _safe_float(getattr(row, "low", None))
        cl = _safe_float(getattr(row, "close", None))
        if None in (op, hi, lo, cl):
            continue
        vol = _safe_float(getattr(row, "volume", None)) or 0.0
        amt = _safe_float(getattr(row, "amount", None)) or 0.0
        bar: dict = {
            "timestamp": ts_ms,
            "dateStr": dt.strftime("%Y-%m-%d"),
            "open": round(op, 4),
            "high": round(hi, 4),
            "low": round(lo, 4),
            "close": round(cl, 4),
            "volume": vol,
            "turnover": amt,
            "amtYi": round(amt / 1e8, 4) if amt > 0 else 0.0,
        }
        iqr_upper = _safe_float(getattr(row, "amt_iqr_upper", None))
        if iqr_upper is not None and iqr_upper > 0:
            bar["iqrUpperYi"] = round(iqr_upper / 1e8, 4)
        for col in ("rps5", "rps10", "rps20", "rps50", "rps120", "rps250"):
            v = _safe_float(getattr(row, col, None))
            if v is not None:
                bar[col] = round(v, 2)
        bars.append(bar)
    return bars


def build_kline_html(
    df: pd.DataFrame,
    symbol: str,
    name: str = "",
    *,
    height: int = 620,
    default_sub: str = "RPS_LONG",
    default_theme: str = "light",
) -> str:
    """Build complete self-contained HTML string for st.components.v1.html."""
    bars = _df_to_bars(df)
    # Escape </script> defensively when embedding JSON/JS in HTML
    bars_json = json.dumps(bars, ensure_ascii=False).replace("</", "<\\/")
    title_json = json.dumps(f"{symbol} {name}".strip(), ensure_ascii=False)
    symbol_json = json.dumps(symbol, ensure_ascii=False)
    default_sub_json = json.dumps(default_sub)
    default_theme_json = json.dumps(default_theme)
    kc_js = _load_klinecharts_js().replace("</script>", "<\\/script>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  :root {{
    --bg: #ffffff;
    --bar-bg: #f8fafc;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #64748b;
    --btn-bg: #ffffff;
    --btn-hover: #f1f5f9;
    --active-bg: #2563eb;
    --active-fg: #ffffff;
    --up: #ef4444;
    --down: #10b981;
  }}
  body.dark {{
    --bg: #0f172a;
    --bar-bg: #1e293b;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --btn-bg: #0f172a;
    --btn-hover: #334155;
    --active-bg: #3b82f6;
    --active-fg: #ffffff;
  }}
  html, body {{
    width: 100%;
    height: 100%;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 12px;
    overflow: hidden;
  }}
  .wrap {{
    display: flex;
    flex-direction: column;
    width: 100%;
    height: 100%;
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
    background: var(--bg);
  }}
  .toolbar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    padding: 6px 10px;
    background: var(--bar-bg);
    border-bottom: 1px solid var(--border);
    user-select: none;
    flex-shrink: 0;
  }}
  .grp {{
    display: inline-flex;
    align-items: center;
    gap: 2px;
    padding-right: 6px;
    border-right: 1px solid var(--border);
  }}
  .grp:last-child {{ border-right: none; padding-right: 0; }}
  .grp-label {{
    color: var(--muted);
    font-size: 11px;
    margin-right: 3px;
    white-space: nowrap;
  }}
  .btn {{
    appearance: none;
    border: 1px solid var(--border);
    background: var(--btn-bg);
    color: var(--text);
    border-radius: 4px;
    padding: 3px 7px;
    font-size: 12px;
    line-height: 1.25;
    cursor: pointer;
    transition: background 0.12s, color 0.12s, border-color 0.12s;
    white-space: nowrap;
  }}
  .btn:hover {{ background: var(--btn-hover); }}
  .btn.active {{
    background: var(--active-bg);
    color: var(--active-fg);
    border-color: var(--active-bg);
    font-weight: 600;
  }}
  .hud {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    padding: 5px 10px;
    font-size: 12px;
    border-bottom: 1px solid var(--border);
    background: var(--bg);
    min-height: 28px;
    flex-shrink: 0;
  }}
  .hud-title {{ font-weight: 700; font-size: 13px; }}
  .hud-item {{ color: var(--muted); white-space: nowrap; }}
  .hud-item b {{ color: var(--text); font-weight: 600; margin-left: 2px; }}
  .hud-up b, .hud-up {{ color: var(--up) !important; }}
  .hud-down b, .hud-down {{ color: var(--down) !important; }}
  #kline-chart {{
    width: 100%;
    flex: 1 1 auto;
    min-height: 0;
  }}
  @media (max-width: 640px) {{
    .wrap {{ border-radius: 6px; }}
    .toolbar {{
      flex-wrap: nowrap;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
      scrollbar-width: none;
      gap: 4px;
      padding: 5px 6px;
    }}
    .toolbar::-webkit-scrollbar {{ display: none; }}
    .grp {{
      flex: 0 0 auto;
      gap: 3px;
      padding-right: 5px;
    }}
    .grp-label {{ display: none; }}
    .btn {{
      padding: 4px 8px;
      font-size: 11.5px;
      border-radius: 6px;
    }}
    .hud {{
      flex-wrap: nowrap;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
      scrollbar-width: none;
      gap: 8px;
      padding: 4px 8px;
      font-size: 11px;
      min-height: 24px;
    }}
    .hud::-webkit-scrollbar {{ display: none; }}
    .hud-title {{ display: none; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="toolbar">
    <div class="grp" data-grp="period">
      <span class="grp-label">周期</span>
      <button class="btn active" data-val="day">日K</button>
      <button class="btn" data-val="week">周K</button>
      <button class="btn" data-val="month">月K</button>
    </div>
    <div class="grp" data-grp="main">
      <span class="grp-label">主图</span>
      <button class="btn active" data-val="MA">MA</button>
      <button class="btn" data-val="EMA">EMA</button>
      <button class="btn" data-val="BOLL">BOLL</button>
      <button class="btn" data-val="NONE">关</button>
    </div>
    <div class="grp" data-grp="vol">
      <span class="grp-label">量能</span>
      <button class="btn active" data-val="AMT_IQR">成交额+IQR</button>
      <button class="btn" data-val="VOL">成交量</button>
      <button class="btn" data-val="NONE">关</button>
    </div>
    <div class="grp" data-grp="sub">
      <span class="grp-label">附图</span>
      <button class="btn" data-val="RPS_LONG">RPS长</button>
      <button class="btn" data-val="RPS_SHORT">RPS短</button>
      <button class="btn" data-val="MACD">MACD</button>
      <button class="btn" data-val="KDJ">KDJ</button>
      <button class="btn" data-val="RSI">RSI</button>
      <button class="btn" data-val="NONE">关</button>
    </div>
    <div class="grp" data-grp="draw">
      <span class="grp-label">画线</span>
      <button class="btn" data-draw="segment" title="两点线段">线段</button>
      <button class="btn" data-draw="straightLine" title="趋势直线">趋势线</button>
      <button class="btn" data-draw="horizontalStraightLine" title="水平支撑/压力线">水平线</button>
      <button class="btn" data-draw="parallelStraightLine" title="平行通道">通道</button>
      <button class="btn" data-draw="fibonacciLine" title="黄金分割">斐波那契</button>
      <button class="btn" id="btn-clear-draw" title="清除全部画线">清空</button>
    </div>
    <div class="grp">
      <button class="btn" id="btn-hollow" title="切换阳线实心/空心">空心阳</button>
      <button class="btn" id="btn-theme" title="切换亮色/暗色主题">暗色</button>
      <button class="btn" id="btn-reset" title="重置缩放并回到最新">重置</button>
    </div>
  </div>

  <div class="hud" id="hud"></div>
  <div id="kline-chart"></div>
</div>

<script>{kc_js}</script>
<script>
(function() {{
  const RAW_BARS = {bars_json};
  const TITLE = {title_json};
  const SYMBOL = {symbol_json};
  const DEFAULT_SUB = {default_sub_json};
  const DEFAULT_THEME = {default_theme_json};

  const UP = '#EF4444';
  const DOWN = '#10B981';
  const FLAT = '#94A3B8';

  const state = {{
    period: 'day',
    mainInd: 'MA',
    volInd: 'AMT_IQR',
    subInd: DEFAULT_SUB,
    hollow: false,
    dark: DEFAULT_THEME === 'dark',
  }};

  // ── 自定义指标注册 ───────────────────────────────────────────────────
  // 1. 成交额（亿）+ 近20日 IQR 放量上界线
  klinecharts.registerIndicator({{
    name: 'AMT_IQR',
    shortName: '成交额(亿)',
    precision: 2,
    figures: [
      {{
        key: 'amtYi',
        title: '额(亿): ',
        type: 'bar',
        baseValue: 0,
        styles: function(params) {{
          const cur = params.data.current;
          if (!cur) return {{ color: FLAT }};
          const up = cur.close >= cur.open;
          const isSurge = cur.iqrUpperYi && cur.amtYi > cur.iqrUpperYi;
          if (isSurge) {{
            return {{ color: up ? '#DC2626' : '#059669' }};
          }}
          return {{ color: up ? 'rgba(239,68,68,0.55)' : 'rgba(16,185,129,0.55)' }};
        }}
      }},
      {{
        key: 'iqrUpperYi',
        title: 'IQR上界: ',
        type: 'line',
        styles: function() {{
          return {{ color: '#F97316', size: 1.5, style: 'dashed', dashedValue: [4, 3] }};
        }}
      }}
    ],
    calc: function(dataList) {{
      return dataList.map(function(d) {{
        return {{
          open: d.open,
          close: d.close,
          amtYi: d.amtYi != null ? d.amtYi : (d.turnover ? d.turnover / 1e8 : 0),
          iqrUpperYi: d.iqrUpperYi != null ? d.iqrUpperYi : undefined
        }};
      }});
    }}
  }});

  // 2. 长周期 RPS（50 / 120 / 250 + 90参考线）
  klinecharts.registerIndicator({{
    name: 'RPS_LONG',
    shortName: 'RPS(50/120/250)',
    precision: 1,
    minValue: 0,
    maxValue: 100,
    figures: [
      {{ key: 'rps50',  title: '50: ',  type: 'line', styles: function() {{ return {{ color: '#F59E0B', size: 1.5 }}; }} }},
      {{ key: 'rps120', title: '120: ', type: 'line', styles: function() {{ return {{ color: '#3B82F6', size: 1.5 }}; }} }},
      {{ key: 'rps250', title: '250: ', type: 'line', styles: function() {{ return {{ color: '#EC4899', size: 1.5 }}; }} }},
      {{ key: 'ref90',  title: '',      type: 'line', styles: function() {{ return {{ color: 'rgba(148,163,184,0.55)', size: 1, style: 'dashed', dashedValue: [4, 4] }}; }} }}
    ],
    calc: function(dataList) {{
      return dataList.map(function(d) {{
        return {{
          rps50:  d.rps50  != null ? d.rps50  : undefined,
          rps120: d.rps120 != null ? d.rps120 : undefined,
          rps250: d.rps250 != null ? d.rps250 : undefined,
          ref90:  90
        }};
      }});
    }}
  }});

  // 3. 短周期 RPS（5 / 10 / 20 + 90参考线）
  klinecharts.registerIndicator({{
    name: 'RPS_SHORT',
    shortName: 'RPS(5/10/20)',
    precision: 1,
    minValue: 0,
    maxValue: 100,
    figures: [
      {{ key: 'rps5',  title: '5: ',  type: 'line', styles: function() {{ return {{ color: '#EF4444', size: 1.5 }}; }} }},
      {{ key: 'rps10', title: '10: ', type: 'line', styles: function() {{ return {{ color: '#8B5CF6', size: 1.5 }}; }} }},
      {{ key: 'rps20', title: '20: ', type: 'line', styles: function() {{ return {{ color: '#06B6D4', size: 1.5 }}; }} }},
      {{ key: 'ref90', title: '',     type: 'line', styles: function() {{ return {{ color: 'rgba(148,163,184,0.55)', size: 1, style: 'dashed', dashedValue: [4, 4] }}; }} }}
    ],
    calc: function(dataList) {{
      return dataList.map(function(d) {{
        return {{
          rps5:  d.rps5  != null ? d.rps5  : undefined,
          rps10: d.rps10 != null ? d.rps10 : undefined,
          rps20: d.rps20 != null ? d.rps20 : undefined,
          ref90: 90
        }};
      }});
    }}
  }});

  // ── 前端日/周/月重采样 ──────────────────────────────────────────────
  function weekKey(dateStr) {{
    const parts = dateStr.split('-').map(Number);
    const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    const day = d.getUTCDay() || 7;
    d.setUTCDate(d.getUTCDate() + 4 - day);
    const yearStart = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
    const weekNo = Math.ceil((((d - yearStart) / 86400000) + 1) / 7);
    return d.getUTCFullYear() + '-W' + String(weekNo).padStart(2, '0');
  }}

  function resampleBars(bars, period) {{
    if (period === 'day' || !bars.length) return bars;
    const out = [];
    let curKey = null;
    let cur = null;
    for (let i = 0; i < bars.length; i++) {{
      const b = bars[i];
      const key = period === 'week' ? weekKey(b.dateStr) : b.dateStr.slice(0, 7);
      if (key !== curKey) {{
        if (cur) out.push(cur);
        curKey = key;
        cur = Object.assign({{}}, b);
        delete cur.iqrUpperYi; // 日线 IQR 上界仅用于日K
      }} else {{
        cur.timestamp = b.timestamp;
        cur.dateStr = b.dateStr;
        if (b.high > cur.high) cur.high = b.high;
        if (b.low < cur.low) cur.low = b.low;
        cur.close = b.close;
        cur.volume = (cur.volume || 0) + (b.volume || 0);
        cur.turnover = (cur.turnover || 0) + (b.turnover || 0);
        cur.amtYi = Number((cur.turnover / 1e8).toFixed(4));
        ['rps5', 'rps10', 'rps20', 'rps50', 'rps120', 'rps250'].forEach(function(k) {{
          if (b[k] != null) cur[k] = b[k];
        }});
      }}
    }}
    if (cur) out.push(cur);
    return out;
  }}

  // ── 样式构造（A股红涨绿跌）──────────────────────────────────────────
  function makeStyles(dark, hollow) {{
    const grid = dark ? 'rgba(148,163,184,0.12)' : 'rgba(148,163,184,0.22)';
    const axis = dark ? '#475569' : '#cbd5e1';
    const text = dark ? '#cbd5e1' : '#334155';
    const tipBg = dark ? 'rgba(30,41,59,0.92)' : 'rgba(255,255,255,0.94)';
    return {{
      grid: {{
        show: true,
        horizontal: {{ show: true, size: 1, color: grid, style: 'dashed', dashedValue: [2, 2] }},
        vertical: {{ show: true, size: 1, color: grid, style: 'dashed', dashedValue: [2, 2] }}
      }},
      candle: {{
        type: hollow ? 'candle_up_stroke' : 'candle_solid',
        bar: {{
          compareRule: 'current_open',
          upColor: UP, downColor: DOWN, noChangeColor: FLAT,
          upBorderColor: UP, downBorderColor: DOWN, noChangeBorderColor: FLAT,
          upWickColor: UP, downWickColor: DOWN, noChangeWickColor: FLAT
        }},
        priceMark: {{
          show: true,
          high: {{ show: true, color: text, textSize: 10 }},
          low:  {{ show: true, color: text, textSize: 10 }},
          last: {{
            show: true,
            upColor: UP, downColor: DOWN, noChangeColor: FLAT,
            line: {{ show: true, style: 'dashed', dashedValue: [4, 4], size: 1 }}
          }}
        }},
        tooltip: {{
          showRule: 'none'  // 顶部自定义 HUD 展示完整中文行情，主图更清爽不遮挡 K 线
        }}
      }},
      indicator: {{
        ohlc: {{ upColor: UP, downColor: DOWN, noChangeColor: FLAT }},
        bars: [{{
          style: 'fill',
          borderStyle: 'solid',
          borderSize: 1,
          upColor: 'rgba(239,68,68,0.75)',
          downColor: 'rgba(16,185,129,0.75)',
          noChangeColor: FLAT
        }}],
        lines: [
          {{ style: 'solid', size: 1.3, color: '#F59E0B' }},
          {{ style: 'solid', size: 1.3, color: '#3B82F6' }},
          {{ style: 'solid', size: 1.3, color: '#A855F7' }},
          {{ style: 'solid', size: 1.3, color: '#14B8A6' }},
          {{ style: 'solid', size: 1.3, color: '#EC4899' }}
        ],
        tooltip: {{
          showRule: 'always',
          text: {{ size: 11, color: text }}
        }}
      }},
      xAxis: {{
        axisLine: {{ color: axis }},
        tickLine: {{ color: axis }},
        tickText: {{ color: text, size: 11 }}
      }},
      yAxis: {{
        axisLine: {{ color: axis }},
        tickLine: {{ color: axis }},
        tickText: {{ color: text, size: 11 }}
      }},
      crosshair: {{
        show: true,
        horizontal: {{
          show: true,
          line: {{ show: true, style: 'dashed', dashedValue: [4, 2], size: 1, color: '#64748b' }},
          text: {{ show: true, color: '#ffffff', backgroundColor: '#334155', size: 11 }}
        }},
        vertical: {{
          show: true,
          line: {{ show: true, style: 'dashed', dashedValue: [4, 2], size: 1, color: '#64748b' }},
          text: {{ show: true, color: '#ffffff', backgroundColor: '#334155', size: 11 }}
        }}
      }},
      separator: {{
        size: 1,
        color: axis,
        fill: true
      }},
      overlay: {{
        line: {{ color: '#2563eb', size: 1.5 }},
        text: {{ color: '#ffffff', backgroundColor: '#2563eb', size: 11 }},
        rect: {{ color: 'rgba(37,99,235,0.12)', borderColor: '#2563eb' }}
      }}
    }};
  }}

  // ── 顶部 HUD 渲染 ────────────────────────────────────────────────────
  const hudEl = document.getElementById('hud');
  let activeBars = RAW_BARS;

  function renderHud(bar, prevBar) {{
    if (!bar) {{
      hudEl.innerHTML = '<span class="hud-title">' + TITLE + '</span><span class="hud-item">暂无数据</span>';
      return;
    }}
    const baseClose = prevBar ? prevBar.close : bar.open;
    const chgPct = baseClose > 0 ? ((bar.close - baseClose) / baseClose * 100) : 0;
    const cls = chgPct > 0 ? 'hud-up' : (chgPct < 0 ? 'hud-down' : '');
    const sign = chgPct > 0 ? '+' : '';
    const amtText = bar.amtYi != null ? (bar.amtYi >= 1 ? bar.amtYi.toFixed(2) + '亿' : (bar.amtYi * 1e4).toFixed(0) + '万') : '—';
    const iqrHtml = (bar.iqrUpperYi != null && state.period === 'day')
      ? '<span class="hud-item">IQR上界<b>' + bar.iqrUpperYi.toFixed(2) + '亿</b></span>'
      : '';
    hudEl.innerHTML =
      '<span class="hud-title">' + TITLE + '</span>' +
      '<span class="hud-item">' + bar.dateStr + '</span>' +
      '<span class="hud-item">开<b>' + bar.open.toFixed(2) + '</b></span>' +
      '<span class="hud-item">高<b>' + bar.high.toFixed(2) + '</b></span>' +
      '<span class="hud-item">低<b>' + bar.low.toFixed(2) + '</b></span>' +
      '<span class="hud-item ' + cls + '">收<b>' + bar.close.toFixed(2) + '</b></span>' +
      '<span class="hud-item ' + cls + '">涨跌<b>' + sign + chgPct.toFixed(2) + '%</b></span>' +
      '<span class="hud-item">成交额<b>' + amtText + '</b></span>' +
      iqrHtml;
  }}

  // ── 初始化 KLineChart v10 ────────────────────────────────────────────
  if (state.dark) document.body.classList.add('dark');

  const chart = klinecharts.init('kline-chart', {{
    locale: 'zh-CN',
    timezone: 'Asia/Shanghai',
    styles: makeStyles(state.dark, state.hollow),
    formatter: {{
      formatDate: function(params) {{
        const d = new Date(params.timestamp);
        const y = d.getUTCFullYear();
        const m = String(d.getUTCMonth() + 1).padStart(2, '0');
        const day = String(d.getUTCDate()).padStart(2, '0');
        if (state.period === 'month') return y + '-' + m;
        return y + '-' + m + '-' + day;
      }}
    }}
  }});

  function loadPeriodData() {{
    activeBars = resampleBars(RAW_BARS, state.period);
    chart.setSymbol({{ ticker: SYMBOL, pricePrecision: 2, volumePrecision: 0 }});
    chart.setPeriod({{ span: 1, type: state.period }});
    chart.setDataLoader({{
      getBars: function(params) {{
        params.callback(activeBars, false);
      }}
    }});
    if (activeBars.length > 0) {{
      renderHud(activeBars[activeBars.length - 1], activeBars[activeBars.length - 2]);
    }}
  }}

  function applyMainInd() {{
    ['MA', 'EMA', 'BOLL'].forEach(function(n) {{
      chart.removeIndicator({{ paneId: 'candle_pane', name: n }});
    }});
    if (state.mainInd === 'MA') {{
      chart.createIndicator({{ name: 'MA', paneId: 'candle_pane', calcParams: [5, 10, 20, 60] }}, true);
    }} else if (state.mainInd === 'EMA') {{
      chart.createIndicator({{ name: 'EMA', paneId: 'candle_pane', calcParams: [5, 10, 20, 60] }}, true);
    }} else if (state.mainInd === 'BOLL') {{
      chart.createIndicator({{ name: 'BOLL', paneId: 'candle_pane', calcParams: [20, 2] }}, true);
    }}
  }}

  function isMobile() {{
    return window.innerWidth <= 640;
  }}

  function applyVolInd() {{
    chart.removeIndicator({{ paneId: 'vol_pane' }});
    const volH = isMobile() ? 72 : 105;
    if (state.volInd === 'AMT_IQR') {{
      chart.createIndicator({{ name: 'AMT_IQR', paneId: 'vol_pane' }}, false);
      chart.setPaneOptions({{ id: 'vol_pane', height: volH }});
    }} else if (state.volInd === 'VOL') {{
      chart.createIndicator({{ name: 'VOL', paneId: 'vol_pane', calcParams: [5, 10] }}, false);
      chart.setPaneOptions({{ id: 'vol_pane', height: volH }});
    }}
  }}

  function applySubInd() {{
    chart.removeIndicator({{ paneId: 'sub_pane' }});
    const subH = isMobile() ? 80 : 110;
    if (state.subInd && state.subInd !== 'NONE') {{
      chart.createIndicator({{ name: state.subInd, paneId: 'sub_pane' }}, false);
      chart.setPaneOptions({{ id: 'sub_pane', height: subH }});
    }}
  }}

  // 若数据不含 RPS，避免默认选 RPS_LONG 显示空图：自动回退到 MACD
  const hasRpsLong = RAW_BARS.some(function(b) {{ return b.rps50 != null || b.rps120 != null; }});
  const hasRpsShort = RAW_BARS.some(function(b) {{ return b.rps5 != null || b.rps10 != null; }});
  if (state.subInd === 'RPS_LONG' && !hasRpsLong) state.subInd = 'MACD';
  if (state.subInd === 'RPS_SHORT' && !hasRpsShort) state.subInd = 'MACD';

  // 同步按钮高亮
  function syncButtons() {{
    document.querySelectorAll('.grp[data-grp="period"] .btn').forEach(function(b) {{
      b.classList.toggle('active', b.dataset.val === state.period);
    }});
    document.querySelectorAll('.grp[data-grp="main"] .btn').forEach(function(b) {{
      b.classList.toggle('active', b.dataset.val === state.mainInd);
    }});
    document.querySelectorAll('.grp[data-grp="vol"] .btn').forEach(function(b) {{
      b.classList.toggle('active', b.dataset.val === state.volInd);
    }});
    document.querySelectorAll('.grp[data-grp="sub"] .btn').forEach(function(b) {{
      b.classList.toggle('active', b.dataset.val === state.subInd);
    }});
    document.getElementById('btn-hollow').classList.toggle('active', state.hollow);
    const themeBtn = document.getElementById('btn-theme');
    themeBtn.textContent = state.dark ? '亮色' : '暗色';
    themeBtn.classList.toggle('active', state.dark);
  }}

  loadPeriodData();
  applyMainInd();
  applyVolInd();
  applySubInd();
  if (isMobile()) {{
    chart.setBarSpace(6);
  }}
  syncButtons();

  // 十字光标联动 HUD（v10 onCrosshairChange 传回坐标，经 convertFromPixel 映射到 K 线索引）
  chart.subscribeAction('onCrosshairChange', function(evt) {{
    let idx = evt && evt.dataIndex != null ? evt.dataIndex : null;
    if (idx == null && evt && evt.x != null) {{
      try {{
        const pt = chart.convertFromPixel(
          {{ x: evt.x, y: evt.y != null ? evt.y : 0 }},
          {{ paneId: evt.paneId || 'candle_pane' }}
        );
        if (pt && pt.dataIndex != null) idx = pt.dataIndex;
      }} catch (e) {{}}
    }}
    if (idx == null || !activeBars[idx]) {{
      if (activeBars.length > 0) {{
        renderHud(activeBars[activeBars.length - 1], activeBars[activeBars.length - 2]);
      }}
      return;
    }}
    renderHud(activeBars[idx], idx > 0 ? activeBars[idx - 1] : null);
  }});

  // 工具栏点击事件
  document.querySelectorAll('.grp[data-grp="period"] .btn').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      state.period = btn.dataset.val;
      loadPeriodData();
      syncButtons();
    }});
  }});
  document.querySelectorAll('.grp[data-grp="main"] .btn').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      state.mainInd = btn.dataset.val;
      applyMainInd();
      syncButtons();
    }});
  }});
  document.querySelectorAll('.grp[data-grp="vol"] .btn').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      state.volInd = btn.dataset.val;
      applyVolInd();
      syncButtons();
    }});
  }});
  document.querySelectorAll('.grp[data-grp="sub"] .btn').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      state.subInd = btn.dataset.val;
      applySubInd();
      syncButtons();
    }});
  }});
  document.querySelectorAll('.grp[data-grp="draw"] .btn[data-draw]').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      chart.createOverlay({{ name: btn.dataset.draw, groupId: 'user_draw' }});
    }});
  }});
  document.getElementById('btn-clear-draw').addEventListener('click', function() {{
    chart.removeOverlay({{ groupId: 'user_draw' }});
  }});
  document.getElementById('btn-hollow').addEventListener('click', function() {{
    state.hollow = !state.hollow;
    chart.setStyles(makeStyles(state.dark, state.hollow));
    syncButtons();
  }});
  document.getElementById('btn-theme').addEventListener('click', function() {{
    state.dark = !state.dark;
    document.body.classList.toggle('dark', state.dark);
    chart.setStyles(makeStyles(state.dark, state.hollow));
    syncButtons();
  }});
  document.getElementById('btn-reset').addEventListener('click', function() {{
    chart.setBarSpace(isMobile() ? 6 : 8);
    chart.scrollToRealTime(200);
  }});

  let _lastMobile = isMobile();
  function handleResize() {{
    const nowMobile = isMobile();
    if (nowMobile !== _lastMobile) {{
      _lastMobile = nowMobile;
      if (state.volInd !== 'NONE') {{
        chart.setPaneOptions({{ id: 'vol_pane', height: nowMobile ? 72 : 105 }});
      }}
      if (state.subInd && state.subInd !== 'NONE') {{
        chart.setPaneOptions({{ id: 'sub_pane', height: nowMobile ? 80 : 110 }});
      }}
    }}
    chart.resize();
  }}
  window.addEventListener('resize', handleResize);
  if (typeof ResizeObserver !== 'undefined') {{
    const chartEl = document.getElementById('kline-chart');
    if (chartEl) {{
      new ResizeObserver(handleResize).observe(chartEl);
    }}
  }}
}})();
</script>
</body>
</html>
"""
