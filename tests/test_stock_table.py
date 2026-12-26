"""Unit tests for ui/stock_table.py payload preparation."""

import datetime
import math

import numpy as np
import pandas as pd

from ui.stock_table import prepare_table_payload


def test_prepare_table_payload_basic_and_types():
    df = pd.DataFrame(
        {
            "代码": ["600519", "300750"],
            "名称": ["贵州茅台", "宁德时代"],
            "所属行业": ["白酒", None],
            "RPS50": [96.52, np.nan],
            "近高比": [0.985, float("inf")],
            "涨跌幅": [3.45, -1.2],
            "连续天数": np.array([5, 1], dtype=np.int64),
            "本轮入榜": [pd.Timestamp("2026-12-20"), datetime.date(2026, 12, 24)],
            "三线红": np.array([True, False], dtype=np.bool_),
        }
    )

    p = prepare_table_payload(df)
    assert p["symbol_idx"] == 0
    assert p["name_idx"] == 1
    assert len(p["columns"]) == 9
    assert p["columns"][0]["clickable"] == "code"
    assert p["columns"][1]["clickable"] == "name"
    assert p["columns"][5]["signed_color"] is True
    assert p["columns"][8]["kind"] == "bool"

    row0, row1 = p["rows"]
    assert row0[0] == "600519"
    assert row0[1] == "贵州茅台"
    assert row0[6] == 5 and type(row0[6]) is int
    assert row0[7] == "2026-12-20"
    assert row0[8] is True

    # NaN / Inf / None serialize safely as None
    assert row1[2] is None
    assert row1[3] is None
    assert row1[4] is None
    assert row1[7] == "2026-12-24"
    assert row1[8] is False
    assert isinstance(p["data_sig"], str) and len(p["data_sig"]) == 32


def test_prepare_table_payload_symbol_alias_and_empty():
    df = pd.DataFrame(
        {
            "symbol": ["000001"],
            "名称": ["平安银行"],
            "rps50": [91.2],
            "自定义小数": [1.234],
            "自定义整数": [7],
        }
    )
    p = prepare_table_payload(df)
    assert p["symbol_idx"] == 0
    assert p["name_idx"] == 1
    assert p["columns"][0]["label"] == "代码"
    assert p["columns"][0]["clickable"] == "code"
    assert p["columns"][1]["clickable"] == "name"
    assert p["columns"][2]["label"] == "RPS50"
    assert p["columns"][3]["kind"] == "num" and p["columns"][3]["decimals"] == 2
    assert p["columns"][4]["kind"] == "num" and p["columns"][4]["decimals"] == 0

    empty_df = df.iloc[0:0]
    ep = prepare_table_payload(empty_df)
    assert ep["rows"] == []
    assert ep["data_sig"] != p["data_sig"]
    assert not math.isnan(0.0)


def test_prepare_table_payload_nat_and_decimal():
    from decimal import Decimal

    df = pd.DataFrame(
        {
            "代码": ["600519", "300750"],
            "名称": ["贵州茅台", "宁德时代"],
            "本轮入榜": pd.to_datetime(["2026-12-20", None]),
            "上次离场": [pd.NaT, np.datetime64("NaT")],
            "现价": [Decimal("1520.50"), Decimal("NaN")],
            "备注": [pd.NA, "ok"],
        }
    )
    p = prepare_table_payload(df)
    r0, r1 = p["rows"]
    assert r0[2] == "2026-12-20"
    assert r1[2] is None
    assert r0[3] is None
    assert r1[3] is None
    assert r0[4] == 1520.5
    assert r1[4] is None
    assert r0[5] is None
    assert r1[5] == "ok"
