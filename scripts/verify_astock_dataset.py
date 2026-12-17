#!/usr/bin/env python3
"""校验 data/astock 真实数据集：覆盖、PIT 一致性、与旧缓存交叉核对。

只读，不出网。用法：python3 scripts/verify_astock_dataset.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "astock"


def load(path: Path):
    return json.loads(path.read_text("utf8"))


def main() -> int:
    manifest = load(DATA / "manifest.json")
    calendar = load(DATA / "calendar.json")["openDays"]
    bars = load(DATA / "bars" / f'{manifest["index"]}.json')["bars"]
    bar_dates = [b["date"] for b in bars]
    daily_files = sorted((DATA / "daily").glob("*.json"))
    print(f"数据集: {DATA}")
    print(f"manifest: bars={manifest['rowCounts'].get('bars')} daily={manifest['rowCounts'].get('dailyRecords')} "
          f"tdxBreadthOk={manifest.get('tdxBreadthOk')} 覆盖 {manifest.get('coverage')}")

    problems: list[str] = []
    prev_margin_date = None
    checked = 0
    for path in daily_files:
        rec = load(path)
        day = rec["tradeDate"]
        if day not in calendar:
            problems.append(f"{day}: 不是官方交易日")
        if day not in bar_dates:
            problems.append(f"{day}: 缺日线")
        # PIT：两融必须是前一个已构建交易日（T+1），不能是当日
        funds = rec.get("funds")
        if funds:
            asof = funds.get("asOf")
            idx = bar_dates.index(day)
            expect = bar_dates[idx - 1] if idx > 0 else None
            if asof is not None and expect is not None and asof != expect:
                problems.append(f"{day}: 两融 asOf={asof}，期望前一日 {expect}（T+1）")
            prev_margin_date = asof
        breadth = rec.get("breadth")
        if breadth:
            adv, dec = breadth.get("advancers"), breadth.get("decliners")
            if adv is not None and dec is not None and adv + dec < 3000:
                problems.append(f"{day}: 涨跌家数合计仅 {adv + dec}，疑似不完整")
        checked += 1

    # 与 akshare 旧缓存交叉核对收盘价（若存在）
    cache = ROOT / "data" / "cache" / "daily" / "SH000001.json"
    if cache.exists():
        old = load(cache)
        old_bars = old.get("payload", old).get("bars", [])
        old_map = {b["date"]: b["close"] for b in old_bars}
        diffs = [abs(b["close"] - old_map[b["date"]]) / b["close"] for b in bars if b["date"] in old_map]
        if diffs:
            print(f"与 akshare 缓存交叉核对: {len(diffs)} 个重叠交易日, 最大相对差 {max(diffs) * 100:.4f}%")

    print(f"逐日校验: {checked} 条, 问题 {len(problems)} 条")
    for p in problems[:20]:
        print("  !", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
