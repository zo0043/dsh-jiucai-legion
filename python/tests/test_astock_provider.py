"""astock 真实数据集层单测（零网络）。

覆盖：
- provider.snapshot_parts 的 PIT 语义：两融 T+1（只用前一日）、单位换算（亿元→元）、
  历史锚定日情绪/新闻不注入；
- builder 的日记录组装：两融净流 = Δ融资余额 − Δ融券余额，字段缺失时写 null 并记 error。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from astock import builder, provider


def _write(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), "utf8")


@pytest.fixture()
def dataset(tmp_path: Path) -> Path:
    root = tmp_path / "astock"
    bars = [
        {"date": "2026-12-03", "open": 1, "high": 1, "low": 1, "close": 3600.0, "volume": 100},
        {"date": "2026-12-04", "open": 1, "high": 1, "low": 1, "close": 3618.69, "volume": 110},
        {"date": "2026-12-07", "open": 1, "high": 1, "low": 1, "close": 3600.62, "volume": 90},
    ]
    _write(root / "bars" / "SH000001.json", {"schemaVersion": 1, "index": "SH000001", "bars": bars})
    _write(root / "calendar.json", {"openDays": ["2026-12-03", "2026-12-04", "2026-12-07"]})
    for day, margin, short_ in (("2026-12-04", 21678.0, 110.0), ("2026-12-07", 21631.0, 111.0)):
        _write(
            root / "daily" / f"{day}.json",
            {
                "schemaVersion": 1,
                "tradeDate": day,
                "breadth": {"limitUp": 50, "limitDown": 3, "failedBoard": 10, "maxStreak": 4},
                "funds": {"marginBalanceYi": margin, "shortBalanceYi": short_, "netFlowYi": -47.0, "asOf": day},
                "etf": {"total": 941, "byType": {"单市": {"count": 1, "shares10k": 10.0}}, "asOf": day},
                "lhb": {"count": 80, "netBuyWan": 60000.0, "asOf": day},
                "errors": {},
            },
        )
    _write(root / "manifest.json", {"schemaVersion": 1})
    return root


def test_snapshot_uses_prev_day_margin_t_plus_1(dataset: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJIUCAI_ASTOCK_DIR", str(dataset))
    parts = provider.snapshot_parts("SH000001", "2026-12-07")
    assert parts is not None
    # 单位：亿元 → 元；且必须是前一日（T+1 披露）
    assert parts["funds"]["marginBalance"] == int(21678.0 * 1e8)
    assert parts["funds"]["marginAsOf"] == "2026-12-04"
    # 历史锚定日：情绪/新闻不注入（PIT 不可得）
    assert parts["sentiment"]["heatIndex"] is None
    assert parts["news"]["items"] == []
    # 机构层：只有 M1 有净流，且取前一日
    margin_path = next(p for p in parts["inst"]["paths"] if p["pathId"] == "margin")
    assert margin_path["netFlowYi"] == -47.0
    assert margin_path["asOf"] == "2026-12-04"


def test_snapshot_missing_date_returns_none(dataset: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJIUCAI_ASTOCK_DIR", str(dataset))
    assert provider.snapshot_parts("SH000001", "2026-12-08") is None


def test_builder_computes_margin_net_flow_and_keeps_null_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        builder.sources,
        "get_daily_bars",
        lambda *a, **k: [
            {"date": "2026-12-03", "open": 1, "high": 1, "low": 1, "close": 3600.0, "volume": 1},
            {"date": "2026-12-04", "open": 1, "high": 1, "low": 1, "close": 3610.0, "volume": 1},
        ],
    )
    monkeypatch.setattr(builder.sources, "get_trading_calendar", lambda months: (["2026-12-03", "2026-12-04"], []))
    monkeypatch.setattr(
        builder.sources,
        "get_limit_pools",
        lambda day: {"limitUp": 40, "limitDown": 2, "failedBoard": 5, "prevLimitUp": 30, "maxStreak": 3},
    )
    margins = {
        "2026-12-03": {"marginBalanceYi": 1000.0, "shortBalanceYi": 100.0, "marginBuyYi": 50.0},
        "2026-12-04": {"marginBalanceYi": 1010.0, "shortBalanceYi": 103.0, "marginBuyYi": 60.0},
    }
    monkeypatch.setattr(
        builder.sources,
        "get_margin_snapshot",
        lambda day: {**margins[day], "tradeDate": day, "sh": {}, "sz": {}, "source": "fake"},
    )
    monkeypatch.setattr(builder.sources, "get_etf_shares_sse", lambda day: {"total": 9, "byType": {}})
    monkeypatch.setattr(builder.sources, "get_lhb", lambda day: {"count": 1, "netBuyWan": 1.0, "asOf": day})
    monkeypatch.setattr(
        builder.sources,
        "get_tdx_breadth",
        lambda day: {"limitUp": 40, "limitDown": 2, "advancers": 100, "decliners": 90},
    )

    manifest = builder.build(tmp_path / "out", index="SH000001", bars_start="2026-12-01", breadth_days=10)
    records = [json.loads(p.read_text("utf8")) for p in sorted((tmp_path / "out" / "daily").glob("*.json"))]
    assert len(records) == 2
    # 首日无前值 → netFlow null（不编造）；次日 = Δ融资 − Δ融券 = 10 − 3
    assert records[0]["funds"]["netFlowYi"] is None
    assert records[1]["funds"]["netFlowYi"] == pytest.approx(7.0)
    assert manifest["fieldOk"]["funds"] == 2
    assert manifest["errors"] == []
