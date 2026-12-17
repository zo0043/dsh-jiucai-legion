"""Build a real (no mock) point-in-time dataset under data/astock/.

Usage:
    python -m astock.builder --out data/astock --bars-start 2024-01-01 \
        --breadth-days 60

The builder is deliberately fail-loud per field: if a source is unavailable, the
field is written as null together with an error string, and the manifest counts
it. It never fills a gap with synthetic values.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import sources

SCHEMA_VERSION = 1
UNAVAILABLE_FIELDS = [
    "sentiment_history",
    "news_history",
    "northbound_daily",
    "advancers_decliners",
]


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf8")
    tmp.replace(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build(
    out_dir: Path,
    index: str = "SH000001",
    bars_start: str = "2024-01-01",
    bars_end: Optional[str] = None,
    breadth_days: int = 60,
) -> dict[str, Any]:
    symbol = sources.index_symbol(index)
    out_dir = Path(out_dir)
    manifest: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": _now(),
        "source": "astock-data endpoints (tencent/szse/sse/eastmoney), real network only",
        "index": index,
        "symbol": symbol,
        "barsStart": bars_start,
        "barsEnd": bars_end,
        "breathWindowTradingDays": breadth_days,
        "rowCounts": {},
        "coverage": {},
        "errors": [],
        "unavailable": UNAVAILABLE_FIELDS,
    }

    # 1) daily bars (real, unfiltered)
    bars = sources.get_daily_bars(symbol, start=bars_start, end=bars_end)
    _write_json(out_dir / "bars" / f"{index}.json", {"schemaVersion": SCHEMA_VERSION, "index": index, "bars": bars})
    manifest["rowCounts"]["bars"] = len(bars)
    manifest["coverage"]["bars"] = {"from": bars[0]["date"], "to": bars[-1]["date"]}

    # 2) official trading calendar (cross-checked against index bars)
    months = sources.month_range(bars[0]["date"], bars[-1]["date"])
    open_days, cal_warnings = sources.get_trading_calendar(months)
    calendar_set = set(open_days)
    bars_set = {b["date"] for b in bars}
    missing_from_calendar = [b["date"] for b in bars if b["date"] not in calendar_set]
    # 只统计 bars 覆盖区间内的日历缺口；月份边界外的日期不算 mismatch
    calendar_days_without_bar = [
        d for d in open_days if bars[0]["date"] <= d <= bars[-1]["date"] and d not in bars_set
    ]
    _write_json(
        out_dir / "calendar.json",
        {
            "schemaVersion": SCHEMA_VERSION,
            "source": "szse official monthList",
            "months": months,
            "openDays": open_days,
            "warnings": cal_warnings,
        },
    )
    manifest["rowCounts"]["calendarOpenDays"] = len(open_days)
    manifest["coverage"]["calendar"] = {"from": open_days[0] if open_days else None, "to": open_days[-1] if open_days else None}
    manifest["calendarWarnings"] = cal_warnings
    manifest["calendarMismatch"] = {
        "barDaysNotInCalendar": len(missing_from_calendar),
        "calendarDaysWithoutBar": len(calendar_days_without_bar),
    }

    # 3) daily point-in-time records for breadth / margin / ETF / LHB
    trading_days = [b["date"] for b in bars]
    window = trading_days[-min(breadth_days, len(trading_days)) :]
    # margin delta needs the previous trading day too
    start_idx = max(0, len(trading_days) - len(window) - 1)
    days_with_prev = trading_days[start_idx:]

    # 历史全市场宽度（通达信盘后包）：并发下载解析，失败记 None 不回填 0
    tdx_breadth: dict[str, Optional[dict[str, Any]]] = {}
    tdx_errors: dict[str, str] = {}

    def _fetch_tdx(day: str) -> tuple[str, Optional[dict[str, Any]], Optional[str]]:
        try:
            return day, sources.get_tdx_breadth(day), None
        except Exception as exc:  # noqa: BLE001
            return day, None, str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for day, data, err in pool.map(_fetch_tdx, window):
            tdx_breadth[day] = data
            if err:
                tdx_errors[day] = err

    prev_margin: Optional[dict[str, Any]] = None
    streak_map: dict[str, int] = {}
    written = 0
    field_ok = {"breadth": 0, "funds": 0, "etf": 0, "lhb": 0}
    for day in days_with_prev:
        record: dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "tradeDate": day,
            "source": "astock-v1",
            "availableAt": {},
            "errors": {},
            "unavailable": list(UNAVAILABLE_FIELDS),
        }
        # breadth：东财四池（最近约 15 个交易日）与通达信全市场包（历史）合并口径。
        # 东财池只保留近期；更早日期用通达信全市场重算涨跌家数与涨跌停（口径一致、可解释）。
        tdx = tdx_breadth.get(day)
        pool = None
        pool_error = None
        try:
            pool = sources.get_limit_pools(day)
        except Exception as exc:  # noqa: BLE001
            pool_error = str(exc)
        pool_ok = bool(pool and (pool["limitUp"] or pool["limitDown"] or pool["failedBoard"]))
        if tdx is not None:
            up_codes = set(tdx.get("limitUpCodes") or [])
            streak_map = {c: streak_map.get(c, 0) + 1 for c in up_codes}
            computed_streak = max(streak_map.values()) if streak_map else 0
            record["breadth"] = {
                # 近期以东财交易所口径为准；更早日期用通达信全市场按涨跌幅阈值重算
                "limitUp": pool["limitUp"] if pool_ok else tdx["limitUp"],
                "limitDown": pool["limitDown"] if pool_ok else tdx["limitDown"],
                "failedBoard": pool["failedBoard"] if pool_ok else None,
                "prevLimitUp": pool["prevLimitUp"] if pool_ok else None,
                "maxStreak": pool["maxStreak"] if pool_ok else computed_streak,
                "advancers": tdx["advancers"],
                "decliners": tdx["decliners"],
                "asOf": day,
                "source": "em pools + tdx" if pool_ok else "tdx package",
                "note": (
                    "涨跌家数始终由通达信全市场包重算；涨停/跌停近期取东财交易所口径，"
                    "超出东财池覆盖（约 15 个交易日）后用通达信阈值重算，口径差异见 tdxCrossCheck"
                ),
                "tdxCrossCheck": (
                    {"limitUp": tdx["limitUp"], "limitDown": tdx["limitDown"]} if pool_ok else None
                ),
            }
            record["availableAt"]["breadth"] = f"{day}T15:30:00+08:00"
            field_ok["breadth"] += 1
        elif pool_ok:
            record["breadth"] = {
                "limitUp": pool["limitUp"],
                "limitDown": pool["limitDown"],
                "failedBoard": pool["failedBoard"],
                "prevLimitUp": pool["prevLimitUp"],
                "maxStreak": pool["maxStreak"],
                "advancers": None,
                "decliners": None,
                "asOf": day,
                "source": "em pools",
                "note": "通达信全市场包不可得，仅东财池计数；涨跌家数 null",
            }
            record["availableAt"]["breadth"] = f"{day}T15:30:00+08:00"
            field_ok["breadth"] += 1
        else:
            record["breadth"] = None
            record["errors"]["breadth"] = tdx_errors.get(day) or pool_error or "涨停池全空且通达信包不可得（无法区分 0 与缺数据）"

        # margin (official SH + SZ)
        try:
            margin = sources.get_margin_snapshot(day)
            net_flow = None
            if prev_margin is not None:
                net_flow = round(
                    (margin["marginBalanceYi"] - prev_margin["marginBalanceYi"])
                    - (margin["shortBalanceYi"] - prev_margin["shortBalanceYi"]),
                    4,
                )
            record["funds"] = {
                "marginBalanceYi": margin["marginBalanceYi"],
                "shortBalanceYi": margin["shortBalanceYi"],
                "marginBuyYi": margin["marginBuyYi"],
                "netFlowYi": net_flow,
                "asOf": day,
                "disclosedAt": f"{day}T+1",  # 两融 T+1 披露
                "source": margin["source"],
                "note": "netFlowYi = Δ融资余额 − Δ融券余额（亿元）；T+1 才可得，PIT 使用时必须按 disclosedAt 对齐",
            }
            record["availableAt"]["funds"] = f"{day}T+1（T+1 披露）"
            field_ok["funds"] += 1
            prev_margin = margin
        except Exception as exc:  # noqa: BLE001
            record["funds"] = None
            record["errors"]["funds"] = str(exc)
            prev_margin = None

        # ETF shares (SSE only; SZSE has no history)
        try:
            etf = sources.get_etf_shares_sse(day)
            record["etf"] = {
                "total": etf["total"],
                "byType": etf["byType"],
                "asOf": day,
                "exchange": "SH",
                "note": "份额单位万份；未乘净值、未做 A 股股票型口径过滤，只作 signals，不计入 NF",
            }
            record["availableAt"]["etf"] = f"{day}T+1"
            field_ok["etf"] += 1
        except Exception as exc:  # noqa: BLE001
            record["etf"] = None
            record["errors"]["etf"] = str(exc)

        # LHB whole-market aggregate
        try:
            lhb = sources.get_lhb(day)
            record["lhb"] = {
                "count": lhb["count"],
                "netBuyWan": lhb["netBuyWan"],
                "asOf": lhb["asOf"],
                "note": "全市场龙虎榜汇总，非机构专用席位口径",
            }
            record["availableAt"]["lhb"] = f"{day}T17:00:00+08:00"
            field_ok["lhb"] += 1
        except Exception as exc:  # noqa: BLE001
            record["lhb"] = None
            record["errors"]["lhb"] = str(exc)

        _write_json(out_dir / "daily" / f"{day}.json", record)
        written += 1
        if record["errors"]:
            manifest["errors"].append({"tradeDate": day, "errors": record["errors"]})

    manifest["rowCounts"]["dailyRecords"] = written
    manifest["tdxBreadthOk"] = sum(1 for d in window if tdx_breadth.get(d) is not None)
    manifest["tdxBreadthErrors"] = tdx_errors
    manifest["coverage"]["daily"] = {"from": window[0], "to": window[-1]}
    manifest["fieldOk"] = field_ok
    manifest["elapsedSec"] = None
    return manifest


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build real PIT dataset for 韭菜军团")
    parser.add_argument("--out", default="data/astock")
    parser.add_argument("--index", default="SH000001", choices=["SH000001", "CSI300"])
    parser.add_argument("--bars-start", default="2024-01-01")
    parser.add_argument("--bars-end", default=None)
    parser.add_argument("--breadth-days", type=int, default=60)
    args = parser.parse_args(argv)

    started = time.time()
    manifest = build(
        Path(args.out),
        index=args.index,
        bars_start=args.bars_start,
        bars_end=args.bars_end,
        breadth_days=args.breadth_days,
    )
    manifest["elapsedSec"] = round(time.time() - started, 2)
    _write_json(Path(args.out) / "manifest.json", manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
