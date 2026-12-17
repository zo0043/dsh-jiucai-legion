#!/usr/bin/env python3
"""构建 data/astock 真实 PIT 数据集（无 mock）。

用法（仓库根目录）：
    python3 scripts/build_astock_dataset.py --bars-start 2024-01-01 --breadth-days 60
    DJIUCAI_DATA_SOURCE=astock DJIUCAI_ASTOCK_DIR=data/astock npm run cli -- predict

数据源：腾讯日线 / 深交所日历 / 东财涨停池 / 沪深官方两融 / 上交所 ETF 份额 / 东财龙虎榜。
所有字段带 availableAt；不可得字段写 null 并标注，不生成任何 mock 值。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from astock.builder import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
