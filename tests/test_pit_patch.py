"""PR-2 Tests: PIT ST interval resolution (no static *ST look-ahead bias) & graceful empty fallback."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from core.pit_patch import (
    import_st_intervals_from_csv,
    is_symbol_pit_st,
    parse_used_names_to_st_intervals,
    register_pit_views,
    write_pit_st_parquet,
)


def test_pit_st_interval_prevents_2026_st_leak_into_2024_backtest(tmp_path: Path):
    """2024 年正常、2026 年变 *ST 的样本股：2024 年不被误剔除，2026 年被精确剔除。"""
    pit_dir = tmp_path / "pit_patch"
    intervals = parse_used_names_to_st_intervals(
        "000888",
        [
            ("2020-01-01", "正常科技"),
            ("2026-04-28", "*ST正常"),
        ],
    )
    assert len(intervals) == 1
    assert intervals[0]["st_start"] == date(2026, 4, 28)
    assert intervals[0]["st_end"] is None

    write_pit_st_parquet(pd.DataFrame(intervals), pit_dir)

    db_file = tmp_path / "pit_test.duckdb"
    c = duckdb.connect(str(db_file))
    c.execute("CREATE TABLE raw_symbol_name (symbol VARCHAR, name VARCHAR)")
    c.execute("INSERT INTO raw_symbol_name VALUES ('sz000888', '*ST正常')")
    c.close()

    # Open read_only=True and verify PIT query
    ro = duckdb.connect(str(db_file), read_only=True)
    try:
        loaded = register_pit_views(ro, pit_dir)
        assert loaded["v_pit_st_intervals"] is True
        assert loaded["v_pit_delisted_kline"] is False

        # In 2024: NOT ST despite current static name being '*ST正常'
        assert is_symbol_pit_st(ro, "sz000888", "2024-06-10", fallback_name="*ST正常") is False
        assert is_symbol_pit_st(ro, "000888", "2026-04-27", fallback_name="*ST正常") is False
        # On/after 2026-04-28: accurately flagged as ST
        assert is_symbol_pit_st(ro, "SZ000888", "2026-04-28", fallback_name="*ST正常") is True
        assert is_symbol_pit_st(ro, "sh000888", "2026-06-10", fallback_name="*ST正常") is True
    finally:
        ro.close()


def test_multi_cycle_st_parsing_csv_import_and_empty_fallback(tmp_path: Path):
    ivs = parse_used_names_to_st_intervals(
        "sh600999",
        [
            ("2021-05-01", "ST重工"),
            ("2022-06-01", "重工股份"),
            ("2024-05-01", "*ST重工"),
            ("2025-07-01", "重工股份"),
        ],
    )
    assert len(ivs) == 2
    assert ivs[0]["st_start"] == date(2021, 5, 1) and ivs[0]["st_end"] == date(2022, 5, 31)
    assert ivs[1]["st_start"] == date(2024, 5, 1) and ivs[1]["st_end"] == date(2025, 6, 30)

    csv_file = tmp_path / "st.csv"
    pd.DataFrame(
        [{"symbol": "sh600999", "st_start": "2021-05-01", "st_end": "2022-05-31"}]
    ).to_csv(csv_file, index=False)
    pq = import_st_intervals_from_csv(csv_file, tmp_path / "pit_patch")
    assert pq.is_file()

    con = duckdb.connect(":memory:")
    # Empty fallback when pit_dir missing -> uses fallback_name
    loaded = register_pit_views(con, tmp_path / "missing_dir")
    assert loaded["v_pit_st_intervals"] is False
    assert is_symbol_pit_st(con, "sh600999", "2024-01-01", fallback_name="*ST测试") is True
    assert is_symbol_pit_st(con, "sh600999", "2024-01-01", fallback_name="正常股") is False
