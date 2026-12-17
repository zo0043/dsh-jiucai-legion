"""Serve MarketSnapshot fields from the real PIT dataset built by
``astock.builder``. No synthetic fallback: missing data stays null.

Dataset layout (data/astock/):
    manifest.json
    calendar.json
    bars/<INDEX>.json
    daily/<YYYY-MM-DD>.json

PIT rules enforced here:
- bars/breadth/ETF/LHB are same-day close-time information (availableAt <= 15:30/17:00).
- margin is T+1 disclosed: a snapshot anchored on day D may only use the margin
  record of D-1 (or earlier). ``snapshot_parts`` therefore reads margin from the
  previous trading day by default.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

DATASET_ENV = "DJIUCAI_ASTOCK_DIR"
DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "data" / "astock"


def dataset_dir() -> Path:
    return Path(os.environ.get(DATASET_ENV) or DEFAULT_DATASET)


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        return None


def load_manifest(root: Optional[Path] = None) -> Optional[dict[str, Any]]:
    return _load(Path(root or dataset_dir()) / "manifest.json")


def load_bars(index: str, root: Optional[Path] = None) -> list[dict[str, Any]]:
    payload = _load(Path(root or dataset_dir()) / "bars" / f"{index}.json")
    if not isinstance(payload, dict):
        return []
    bars = payload.get("bars")
    return bars if isinstance(bars, list) else []


def load_daily(trade_date: str, root: Optional[Path] = None) -> Optional[dict[str, Any]]:
    payload = _load(Path(root or dataset_dir()) / "daily" / f"{trade_date}.json")
    return payload if isinstance(payload, dict) else None


def load_calendar(root: Optional[Path] = None) -> list[str]:
    payload = _load(Path(root or dataset_dir()) / "calendar.json")
    if not isinstance(payload, dict):
        return []
    days = payload.get("openDays")
    return [d for d in days if isinstance(d, str)] if isinstance(days, list) else []


def available_dates(root: Optional[Path] = None) -> list[str]:
    daily_dir = Path(root or dataset_dir()) / "daily"
    if not daily_dir.is_dir():
        return []
    return sorted(p.stem for p in daily_dir.glob("*.json"))


def previous_trading_day(date: str, root: Optional[Path] = None) -> Optional[str]:
    days = load_calendar(root)
    before = [d for d in days if d < date]
    return before[-1] if before else None


def _inst_payload(
    same_day: Optional[dict[str, Any]],
    prev_day: Optional[dict[str, Any]],
    trade_date: str,
) -> dict[str, Any]:
    """Construct the v1.4 InstitutionFlow payload from real records.

    Only M1 (margin) has a real daily net-flow; M2 ETF shares and M3 LHB are
    signals because the dataset lacks NAV and institution-seat breakdown. M4/M5
    stay null (not observable / not built), which the engine already renders as
    "不可观测/未披露".
    """
    paths: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []

    margin_flow = None
    margin_asof = None
    if prev_day and isinstance(prev_day.get("funds"), dict):
        margin_flow = prev_day["funds"].get("netFlowYi")
        margin_asof = prev_day["funds"].get("asOf")
    paths.append(
        {
            "pathId": "margin",
            "label": "两融杠杆（M1）",
            "netFlowYi": margin_flow,
            "signals": {"disclosure": "T+1", "note": "官方沪深两融汇总差分：Δ融资余额−Δ融券余额"},
            "asOf": margin_asof,
            "note": None if margin_flow is not None else "两融 T+1 未披露或前值缺失",
        }
    )
    if margin_flow is None:
        degraded.append({"source": "inst.margin", "asOf": trade_date, "degraded": True, "note": "两融净流不可得（T+1/前值缺失）"})

    etf = (same_day or {}).get("etf")
    paths.append(
        {
            "pathId": "etfSse",
            "label": "被动 ETF（M2，仅沪市份额）",
            "netFlowYi": None,
            "signals": etf or {},
            "asOf": (etf or {}).get("asOf"),
            "note": "只有份额（万份）、无单位净值，按 signals 展示，不计入净流口径",
        }
    )

    lhb = (same_day or {}).get("lhb")
    paths.append(
        {
            "pathId": "eventSeat",
            "label": "事件席位（M3，全市场龙虎榜代理）",
            "netFlowYi": None,
            "signals": lhb or {},
            "asOf": (lhb or {}).get("asOf"),
            "note": "全市场龙虎榜汇总，非机构专用席位口径；不计入净流口径",
        }
    )

    paths.append(
        {
            "pathId": "quarterlyStructure",
            "label": "季频结构（M4）",
            "netFlowYi": None,
            "signals": {},
            "asOf": None,
            "note": "本期数据集未构建季频结构路径",
        }
    )
    paths.append(
        {
            "pathId": "northbound",
            "label": "北向（M5）",
            "netFlowYi": None,
            "signals": {},
            "asOf": None,
            "note": "2024-08 起上游停披露每日净买，不可观测，不伪造",
        }
    )

    return {
        "asOf": trade_date,
        "netFlowYi": margin_flow,
        "paths": paths,
        "degraded": degraded,
    }


def snapshot_parts(index: str, trade_date: str, root: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Return snapshot fields for a covered date, or None if the dataset has no record."""
    root = Path(root or dataset_dir())
    record = load_daily(trade_date, root)
    if record is None:
        return None
    bars = [b for b in load_bars(index, root) if str(b.get("date")) <= trade_date]
    if not bars:
        return None
    prev = previous_trading_day(trade_date, root)
    prev_record = load_daily(prev, root) if prev else None

    degraded: list[dict[str, Any]] = [
        {
            "source": "sentiment",
            "asOf": trade_date,
            "degraded": True,
            "note": "情绪热榜为点态接口、无历史归档；历史锚定日不注入，避免前视泄漏",
        },
        {
            "source": "news",
            "asOf": trade_date,
            "degraded": True,
            "note": "新闻为实时接口、无历史归档；历史锚定日不注入，避免前视泄漏",
        },
        {
            "source": "northbound",
            "asOf": trade_date,
            "degraded": True,
            "note": "北向每日净买 2024-08 起停披露，不可观测",
        },
    ]
    for key, err in (record.get("errors") or {}).items():
        degraded.append({"source": f"astock.{key}", "asOf": trade_date, "degraded": True, "note": str(err)})

    breadth = record.get("breadth") or {}
    # 两融 T+1：锚定日 D 收盘时只能看到 D-1（或更早）已披露的两融，不能拿 D 日当日值
    margin_record = (prev_record or {}).get("funds") or {}
    margin_yuan = None
    if isinstance(margin_record.get("marginBalanceYi"), (int, float)):
        margin_yuan = int(round(float(margin_record["marginBalanceYi"]) * 1e8))

    return {
        "index": index,
        "tradeDate": trade_date,
        "bars": bars,
        "breadth": {
            "limitUp": breadth.get("limitUp"),
            "limitDown": breadth.get("limitDown"),
            "failedBoard": breadth.get("failedBoard"),
            "maxStreak": breadth.get("maxStreak"),
            "advancers": breadth.get("advancers"),
            "decliners": breadth.get("decliners"),
        },
        "sentiment": {"source": "eastmoney", "heatIndex": None, "asOf": trade_date},
        "news": {"items": [], "asOf": trade_date},
        "funds": {
            "marginBalance": margin_yuan,
            "northboundNet": None,
            "asOf": margin_record.get("asOf") or prev or trade_date,
            "marginAsOf": margin_record.get("asOf") or prev,
            "northAsOf": None,
            "southboundNetYi": None,
            "southboundAsOf": None,
        },
        "inst": _inst_payload(record, prev_record, trade_date),
        "degraded": degraded,
        "astock": {
            "dataset": str(root),
            "record": record,
            "pit": "bars/breadth/etf/lhb 同日可得；margin 取前一日（T+1 披露）",
        },
    }
