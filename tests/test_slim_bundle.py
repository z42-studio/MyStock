"""Tests for dependency slimming: pure-Python coolwarm, direct Eastmoney parsers, and bundle trimmer."""
from __future__ import annotations

from pathlib import Path
import importlib.util

from core.sentiment_sync import _parse_dt_pool, _parse_zbgc_pool, _parse_zt_pool
from core.sw_sync import _to_prefixed
import ast
import numpy as np

def _load_coolwarm_hex():
    src = (Path(__file__).parent.parent / "ui" / "views" / "breadth.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_coolwarm_hex")
    mod_ast = ast.Module(body=[fn_node], type_ignores=[])
    ns = {"np": np}
    exec(compile(mod_ast, "ui/views/breadth.py", "exec"), ns)
    return ns["_coolwarm_hex"]

_coolwarm_hex = _load_coolwarm_hex()


def test_coolwarm_hex_endpoints_and_nan():
    assert _coolwarm_hex(0.0) == "#3b4cc0"
    assert _coolwarm_hex(0.5) == "#f7f7f7"
    assert _coolwarm_hex(1.0) == "#b40426"
    assert _coolwarm_hex(0.0, reverse=True) == "#b40426"
    assert _coolwarm_hex(float("nan")) == "#f7f7f7"


def test_eastmoney_pool_parsers_without_akshare():
    zt_df = _parse_zt_pool(
        [{
            "c": "603169", "n": "兰石重装", "p": 12340, "zdp": 10.02,
            "amount": 5e8, "ltsz": 1e10, "hs": 5.2, "fund": 1.2e8,
            "fbt": 93215, "lbt": 93215, "zbc": 0, "zttj": {"days": 2, "ct": 2},
            "lbc": 2, "hybk": "核电",
        }],
        "20261230",
    )
    assert len(zt_df) == 1
    assert zt_df.iloc[0]["symbol"] == "sh603169"
    assert zt_df.iloc[0]["close"] == 12.34
    assert zt_df.iloc[0]["first_seal_time"] == "093215"
    assert zt_df.iloc[0]["zt_stat"] == "2/2"

    dt_df = _parse_dt_pool(
        [{"c": "000001", "n": "平安测试", "p": 9800, "zdp": -10.0, "amount": 1e8, "ltsz": 5e9, "hs": 2.1, "fund": 3e7, "lbt": 145500, "days": 2, "oc": 1, "hybk": "银行"}],
        "20261230",
    )
    assert dt_df.iloc[0]["symbol"] == "sz000001"
    assert int(dt_df.iloc[0]["consecutive_dt"]) == 2

    zb_df = _parse_zbgc_pool(
        [{"c": "300308", "n": "中际测试", "p": 95000, "zdp": 12.5, "amount": 2e9, "ltsz": 8e10, "hs": 6.1, "zs": 1.2, "fbt": 100500, "zbc": 2, "zttj": {"days": 3, "ct": 1}, "zf": 15.3, "hybk": "通信"}],
        "20261230",
    )
    assert zb_df.iloc[0]["symbol"] == "sz300308"
    assert _to_prefixed("603169") == "sh603169"


def test_slim_bundle_script_dry_run_and_execute(tmp_path: Path):
    spec = importlib.util.spec_from_file_location("slim_bundle", Path(__file__).parent.parent / "windows" / "slim_bundle.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sp = tmp_path / "Lib" / "site-packages"
    (sp / "duckdb").mkdir(parents=True)
    (sp / "duckdb" / "duckdb.pyd").write_bytes(b"x" * 1024)
    (sp / "duckdb" / "__pycache__").mkdir()
    (sp / "duckdb" / "__pycache__" / "a.pyc").write_bytes(b"y" * 2048)
    (sp / "duckdb" / "tests").mkdir()
    (sp / "duckdb" / "tests" / "test_x.py").write_bytes(b"z" * 2048)
    (sp / "pandas" / "testing").mkdir(parents=True)
    (sp / "pandas" / "testing" / "__init__.py").write_bytes(b"t" * 512)
    (sp / "pip").mkdir()
    (sp / "pip" / "main.py").write_bytes(b"p" * 4096)
    (sp / "numpy" / "f2py").mkdir(parents=True)
    (sp / "numpy" / "f2py" / "f2py2e.py").write_bytes(b"f" * 2048)
    (sp / "nicegui" / "elements" / "plotly" / "dist").mkdir(parents=True)
    (sp / "nicegui" / "elements" / "plotly" / "dist" / "index.js").write_bytes(b"j" * 4096)
    (sp / "nicegui" / "elements" / "echart" / "dist").mkdir(parents=True)
    (sp / "nicegui" / "elements" / "echart" / "dist" / "index.js").write_bytes(b"e" * 2048)

    dry = mod.slim_python_dir(tmp_path, strip_pip=True, dry_run=True)
    assert dry["removed_dirs"] == 5
    assert dry["removed_files"] == 0
    assert (sp / "pip" / "main.py").is_file()

    real = mod.slim_python_dir(tmp_path, strip_pip=True, dry_run=False)
    assert real["removed_dirs"] == dry["removed_dirs"]
    assert real["removed_files"] == dry["removed_files"]
    assert real["saved_mb"] == dry["saved_mb"]
    assert (sp / "duckdb" / "duckdb.pyd").is_file()
    assert (sp / "pandas" / "testing" / "__init__.py").is_file()
    assert (sp / "nicegui" / "elements" / "echart" / "dist" / "index.js").is_file()
    assert not (sp / "pip").exists()
    assert not (sp / "duckdb" / "tests").exists()
    assert not (sp / "numpy" / "f2py").exists()
    assert not (sp / "nicegui" / "elements" / "plotly" / "dist").exists()


def test_build_bundle_ps1_utf8_bom_and_launcher():
    """Windows PowerShell 5.1 需要 UTF-8 BOM 才能正确解析脚本里的中文文件名（如 windows\\启动.bat）。"""
    win_dir = Path(__file__).parent.parent / "windows"
    ps1_bytes = (win_dir / "build_bundle.ps1").read_bytes()
    assert ps1_bytes.startswith(b"\xef\xbb\xbf"), "build_bundle.ps1 must have UTF-8 BOM for PowerShell 5.1"
    assert (win_dir / "启动.bat").is_file()


def test_sw_sync_fetch_clist_paginates(monkeypatch):
    import io
    import json
    import urllib.parse
    import urllib.request
    from core.sw_sync import fetch_board_constituents

    pages = {
        "1": {"data": {"total": 3, "diff": [{"f12": "000001"}, {"f12": "000002"}]}},
        "2": {"data": {"total": 3, "diff": [{"f12": "000003"}]}},
    }

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.close()

    def _fake_urlopen(req, timeout=15.0):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        pn = qs["pn"][0]
        return _FakeResp(json.dumps(pages.get(pn, {"data": {"total": 3, "diff": []}})).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    codes = fetch_board_constituents("BK0475")
    assert codes == ["000001", "000002", "000003"]
