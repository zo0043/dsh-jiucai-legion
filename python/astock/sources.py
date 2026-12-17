"""Real A-share data sources used by the PIT dataset builder.

Endpoints (all keyless):
- 腾讯 K 线        https://web.ifzq.gtimg.cn  (index + stock daily bars)
- 深交所交易日历   https://www.szse.cn/api/report/exchange/onepersistenthour/monthList
- 东财涨停池       https://push2ex.eastmoney.com/getTopicZTPool (also ZB/DT/Yesterday)
- 上交所两融       https://query.sse.com.cn/marketdata/tradedata/queryMargin.do
- 深交所两融       https://www.szse.cn/api/report/ShowReport (xlsx)
- 上交所 ETF 份额  https://query.sse.com.cn/commonQuery.do
- 东财龙虎榜       https://datacenter-web.eastmoney.com/api/data/v1/get

Attribution: simonlin1212/a-stock-data (Apache-2.0), SKILL.md V3.10.5.
"""

from __future__ import annotations

import calendar as _calendar
import os
from datetime import date as _date
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any, Optional

import pandas as pd

from .http import SourceError, get, get_json, req_num

# ---------------------------------------------------------------- index / bars

INDEX_SYMBOL = {"SH000001": "sh000001", "CSI300": "sh000300"}
TENCENT_HOST = "https://web.ifzq.gtimg.cn"
TENCENT_KLINE_PATH = "/appstock/app/fqkline/get"


def index_symbol(index: str) -> str:
    if index in INDEX_SYMBOL:
        return INDEX_SYMBOL[index]
    if index.startswith(("sh", "sz")):
        return index
    raise ValueError(f"不支持的指数代码: {index}")


def _parse_ymd(value: str) -> str:
    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return datetime.strptime(text, "%Y-%m-%d").date().isoformat()


def get_daily_bars(
    symbol: str, start: Optional[str] = None, end: Optional[str] = None, count: int = 640
) -> list[dict[str, Any]]:
    """腾讯日线（不复权，指数没有复权问题）。返回升序 bar 列表，字段对齐项目 Bar。"""
    if start:
        first = _date.fromisoformat(_parse_ymd(start))
        last = _date.fromisoformat(_parse_ymd(end)) if end else _date.today()
        if first > last:
            raise ValueError("start 不能晚于 end")
        windows: list[tuple[str, str, int]] = []
        cursor = first
        while cursor <= last:
            stop = min(cursor + timedelta(days=699), last)
            windows.append((cursor.isoformat(), stop.isoformat(), 640))
            cursor = stop + timedelta(days=1)
    else:
        if not 1 <= int(count) <= 640:
            raise ValueError("count 范围 1–640")
        windows = [("", "", int(count))]

    by_date: dict[str, dict[str, Any]] = {}
    for seg_start, seg_end, limit in windows:
        param = f"{symbol},day,{seg_start},{seg_end},{limit},"
        payload = get_json(
            TENCENT_HOST + TENCENT_KLINE_PATH,
            {"param": param},
            referer="https://gu.qq.com/",
        )
        if not isinstance(payload, dict):
            raise SourceError("腾讯 K 线顶层不是对象")
        if payload.get("msg") == "param error":
            raise ValueError(f"腾讯 K 线参数错误: {param}")
        node = (payload.get("data") or {}).get(symbol)
        if not isinstance(node, dict):
            raise SourceError(f"腾讯 K 线返回里没有 {symbol}")
        items = node.get("day")
        if not isinstance(items, list):
            raise SourceError(f"腾讯 K 线 {symbol} 没有 day 列表")
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) < 6:
                raise SourceError(f"腾讯 K 线行格式改变: {item!r}")
            day = str(item[0])[:10]
            if seg_start and not seg_start <= day <= seg_end:
                raise SourceError(f"腾讯 K 线请求 {seg_start}~{seg_end} 却返回 {day}")
            if day in by_date:
                raise SourceError(f"腾讯 K 线日期重复: {day}")
            row = {
                "date": day,
                "open": req_num(item[1], "open"),
                "high": req_num(item[3], "high"),
                "low": req_num(item[4], "low"),
                "close": req_num(item[2], "close"),
                "volume": req_num(item[5], "volume"),
            }
            if min(row["open"], row["high"], row["low"], row["close"]) <= 0:
                raise SourceError(f"腾讯 K 线 {day} 出现非正价格")
            by_date[day] = row
    rows = [by_date[k] for k in sorted(by_date)]
    if start:
        rows = [r for r in rows if windows[0][0] <= r["date"] <= windows[-1][1]]
    if not rows:
        raise SourceError(f"腾讯 K 线 {symbol} 区间内 0 根")
    return rows


# ---------------------------------------------------------------- calendar


def get_trading_calendar(months: list[str]) -> tuple[list[str], list[str]]:
    """深交所官方整月日历。months 形如 ['2024-01', ...]；返回 (交易日, 有问题的月份说明)。"""
    open_days: list[str] = []
    warnings: list[str] = []
    url = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
    for month in months:
        year, mon = (int(x) for x in month.split("-"))
        expected = {
            _date(year, mon, day).isoformat()
            for day in range(1, _calendar.monthrange(year, mon)[1] + 1)
        }
        try:
            payload = get_json(
                url, {"month": month}, referer="https://www.szse.cn/"
            )
            data = payload.get("data")
            if not isinstance(data, list) or not data:
                raise SourceError("未返回该月日历")
            rows: dict[str, bool] = {}
            for rec in data:
                if str(rec.get("jybz")) not in ("0", "1") or not rec.get("jyrq"):
                    raise SourceError("日历字段异常")
                rows[_parse_ymd(rec["jyrq"])] = str(rec["jybz"]) == "1"
            if set(rows) != expected:
                raise SourceError("日历日期不完整或错位")
            open_days.extend(sorted(d for d, is_open in rows.items() if is_open))
        except Exception as exc:  # noqa: BLE001 - degrade per month, report it
            warnings.append(f"{month}: {exc}")
    return sorted(open_days), warnings


def month_range(start: str, end: str) -> list[str]:
    first = datetime.strptime(_parse_ymd(start), "%Y-%m-%d").date()
    last = datetime.strptime(_parse_ymd(end), "%Y-%m-%d").date()
    months: list[str] = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return months


# ---------------------------------------------------------------- limit pools

_ZT_ENDPOINTS = {
    "limitUp": ("getTopicZTPool", "fbt:asc"),
    "failedBoard": ("getTopicZBPool", "fbt:asc"),
    "limitDown": ("getTopicDTPool", "fund:asc"),
    "prevLimitUp": ("getYesterdayZTPool", "zs:desc"),
}


def _pool(endpoint: str, sort: str, date_compact: str) -> list[dict[str, Any]]:
    ut = os.environ.get("DJIUCAI_EASTMONEY_UT")
    if not ut:
        raise SourceError("DJIUCAI_EASTMONEY_UT not configured")
    payload = get_json(
        f"https://push2ex.eastmoney.com/{endpoint}",
        {
            "ut": ut,
            "dpt": "wz.ztzt",
            "Pageindex": 0,
            "pagesize": 10000,
            "sort": sort,
            "date": date_compact,
        },
        referer="https://quote.eastmoney.com/",
        eastmoney=True,
    )
    if not isinstance(payload, dict):
        raise SourceError(f"{endpoint} 顶层不是对象")
    data = payload.get("data")
    if data is None:
        return []  # 非交易日 / 该日无数据
    pool = data.get("pool") if isinstance(data, dict) else None
    if pool is None:
        return []
    if not isinstance(pool, list):
        raise SourceError(f"{endpoint} pool 不是列表")
    return pool


def get_limit_pools(trade_date: str) -> dict[str, Any]:
    """涨停/炸板/跌停/昨涨停四个池（东财按日期）。返回计数与连板高度，不含全量名单。"""
    compact = _parse_ymd(trade_date).replace("-", "")
    raw: dict[str, list[dict[str, Any]]] = {}
    for key, (endpoint, sort) in _ZT_ENDPOINTS.items():
        raw[key] = _pool(endpoint, sort, compact)

    def _count(key: str) -> int:
        return len(raw[key])

    streaks = [
        int(req_num(p.get("lbc"), "lbc"))
        for p in raw["limitUp"]
        if p.get("lbc") is not None
    ]
    return {
        "limitUp": _count("limitUp"),
        "failedBoard": _count("failedBoard"),
        "limitDown": _count("limitDown"),
        "prevLimitUp": _count("prevLimitUp"),
        "maxStreak": max(streaks) if streaks else 0,
        "asOf": _parse_ymd(trade_date),
    }


# ---------------------------------------------------------------- margin (official)


def _sse_margin(trade_date: str) -> dict[str, float]:
    url = "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do"
    rows: list[dict[str, Any]] = []
    total: Optional[int] = None
    page_no = 1
    while total is None or len(rows) < total:
        payload = get_json(
            url,
            {
                "isPagination": "true",
                "tabType": "mxtype",
                "detailsDate": trade_date.replace("-", ""),
                "pageHelp.pageSize": 2000,
                "pageHelp.pageNo": page_no,
                "pageHelp.beginPage": page_no,
                "pageHelp.cacheSize": 1,
                "pageHelp.endPage": page_no,
            },
            referer="https://www.sse.com.cn/",
        )
        page = payload.get("pageHelp") if isinstance(payload, dict) else None
        if not isinstance(page, dict):
            raise SourceError("上交所两融返回结构改变")
        chunk = page.get("data")
        if not isinstance(chunk, list):
            raise SourceError("上交所两融返回结构改变")
        if not chunk:
            break
        if total is None:
            total = int(req_num(page.get("total"), "total"))
        rows.extend(chunk)
        page_no += 1
        if page_no > 20:
            raise SourceError("上交所两融分页异常（>20 页）")
    if not rows:
        raise SourceError("上交所该日两融未发布")
    if total is None or len(rows) != total:
        raise SourceError(f"上交所两融分页不完整: {len(rows)}/{total}")
    sums = {"marginBalance": 0.0, "marginBuy": 0.0, "shortBalance": 0.0}
    for rec in rows:
        if _parse_ymd(rec.get("opDate")) != trade_date:
            raise SourceError("上交所两融日期不符")
        sums["marginBalance"] += req_num(rec.get("rzye"), "rzye")
        sums["marginBuy"] += req_num(rec.get("rzmre"), "rzmre")
        if rec.get("rqylje") not in (None, "", "-", "--"):
            sums["shortBalance"] += req_num(rec.get("rqylje"), "rqylje")
    return sums


def _szse_margin(trade_date: str) -> dict[str, float]:
    response = get(
        "https://www.szse.cn/api/report/ShowReport",
        {
            "SHOWTYPE": "xlsx",
            "CATALOGID": "1837_xxpl",
            "TABKEY": "tab2",
            "txtDate": trade_date,
        },
        referer="https://www.szse.cn/",
    )
    try:
        frame = pd.read_excel(BytesIO(response.content), dtype=str)
    except Exception as exc:  # noqa: BLE001
        raise SourceError(f"深交所两融 xlsx 不可解析: {exc}") from exc
    frame.columns = [str(c).strip() for c in frame.columns]
    need = ["融资余额(元)", "融资买入额(元)", "融券余额(元)"]
    missing = [c for c in need if c not in frame.columns]
    if missing:
        raise SourceError(f"深交所两融列缺失: {missing}")
    sums = {"marginBalance": 0.0, "marginBuy": 0.0, "shortBalance": 0.0}
    for value in frame["融资余额(元)"]:
        sums["marginBalance"] += req_num(value, "深融资余额")
    for value in frame["融资买入额(元)"]:
        sums["marginBuy"] += req_num(value, "深融资买入")
    for value in frame["融券余额(元)"]:
        sums["shortBalance"] += req_num(value, "深融券余额")
    return sums


def get_margin_snapshot(trade_date: str) -> dict[str, Any]:
    """沪深官方两融汇总（元）。单所未发布时如实抛错，由 builder 记 degraded。"""
    sh = _sse_margin(trade_date)
    sz = _szse_margin(trade_date)
    return {
        "tradeDate": trade_date,
        "sh": sh,
        "sz": sz,
        "marginBalanceYi": round((sh["marginBalance"] + sz["marginBalance"]) / 1e8, 4),
        "shortBalanceYi": round((sh["shortBalance"] + sz["shortBalance"]) / 1e8, 4),
        "marginBuyYi": round((sh["marginBuy"] + sz["marginBuy"]) / 1e8, 4),
        "source": "sse+szse official",
    }


# ---------------------------------------------------------------- ETF shares (SSE)


def get_etf_shares_sse(trade_date: str) -> dict[str, Any]:
    payload = get_json(
        "https://query.sse.com.cn/commonQuery.do",
        {
            "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
            "STAT_DATE": trade_date.replace("-", ""),
            "isPagination": "true",
            "pageHelp.pageSize": 10000,
            "pageHelp.pageNo": 1,
            "pageHelp.beginPage": 1,
            "pageHelp.cacheSize": 1,
            "pageHelp.endPage": 1,
        },
        referer="https://www.sse.com.cn/",
    )
    result = payload.get("result") if isinstance(payload, dict) else None
    page = payload.get("pageHelp") if isinstance(payload, dict) else None
    if not isinstance(result, list) or not isinstance(page, dict):
        raise SourceError("上交所 ETF 份额返回结构改变")
    total = int(req_num(page.get("total"), "total"))
    if len(result) != total:
        raise SourceError(f"上交所 ETF 份额不完整: {len(result)}/{total}")
    if not result:
        raise SourceError("上交所该日无 ETF 份额")
    by_type: dict[str, dict[str, float]] = {}
    for rec in result:
        if _parse_ymd(rec.get("STAT_DATE")) != trade_date:
            raise SourceError("上交所 ETF 份额日期不符")
        etype = str(rec.get("ETF_TYPE") or "unknown")
        shares = req_num(rec.get("TOT_VOL"), "TOT_VOL")
        bucket = by_type.setdefault(etype, {"count": 0, "shares10k": 0.0})
        bucket["count"] += 1
        bucket["shares10k"] += shares
    return {
        "tradeDate": trade_date,
        "total": total,
        "byType": {k: {"count": int(v["count"]), "shares10k": round(v["shares10k"], 2)} for k, v in by_type.items()},
        "source": "sse official",
    }


# ---------------------------------------------------------------- LHB (eastmoney)

DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def eastmoney_datacenter(
    report_name: str,
    filter_str: str = "",
    page_size: int = 500,
    sort_columns: str = "",
    sort_types: str = "-1",
) -> list[dict[str, Any]]:
    payload = get_json(
        DATACENTER_URL,
        {
            "reportName": report_name,
            "columns": "ALL",
            "filter": filter_str,
            "pageNumber": "1",
            "pageSize": str(page_size),
            "sortColumns": sort_columns,
            "sortTypes": sort_types,
            "source": "WEB",
            "client": "WEB",
        },
        referer="https://data.eastmoney.com/",
        eastmoney=True,
    )
    result = payload.get("result") if isinstance(payload, dict) else None
    data = result.get("data") if isinstance(result, dict) else None
    return data if isinstance(data, list) else []


def get_lhb(trade_date: str) -> dict[str, Any]:
    rows = eastmoney_datacenter(
        "RPT_DAILYBILLBOARD_DETAILSNEW",
        filter_str=f"(TRADE_DATE>='{trade_date}')(TRADE_DATE<='{trade_date}')",
        page_size=500,
        sort_columns="BILLBOARD_NET_AMT",
        sort_types="-1",
    )
    net_wan = 0.0
    for row in rows:
        net_wan += req_num(row.get("BILLBOARD_NET_AMT") or 0, "BILLBOARD_NET_AMT") / 10000
    return {
        "tradeDate": trade_date,
        "count": len(rows),
        "netBuyWan": round(net_wan, 2),
        "asOf": str(rows[0].get("TRADE_DATE", ""))[:10] if rows else trade_date,
        "source": "eastmoney datacenter",
    }


# ------------------------------------------------ TDX full-market daily package
# 通达信官网每日盘后包（约 2.7MB zip）：沪深北全部证券的昨收/开高低收/量额。
# 用于历史「涨跌家数 + 涨停/跌停」重建（东财涨停池只保留最近约 15 个交易日）。

TDX_PACKAGE_URL = "https://www.tdx.com.cn/products/data/data/g4day/{ymd}.zip"
TDX_BJ_FIRST_DAY = "20220506"
TDX_MIN_PRICED = {"sh": 10000, "sz": 3000, "bj": 50}


def _tdx_stock(market: str, code: str) -> bool:
    if market == "sh":
        return code.startswith(("60", "68"))
    if market == "sz":
        return code.startswith(("00", "30"))
    if market == "bj":
        return code.startswith(("4", "8", "92"))
    return False


def _limit_pct(market: str, code: str, name: str) -> float:
    upper = name.upper()
    if "ST" in upper:
        return 5.0
    if market == "sh" and code.startswith(("688", "689")):
        return 20.0
    if market == "sz" and code.startswith(("300", "301")):
        return 20.0
    if market == "bj":
        return 30.0
    return 10.0


def get_tdx_breadth(trade_date: str) -> dict[str, Any]:
    """下载并解析通达信盘后包，返回真实涨跌家数与涨跌停计数（股票口径）。"""
    import io
    import re
    import struct
    import zipfile

    ymd = _parse_ymd(trade_date).replace("-", "")
    response = get(
        TDX_PACKAGE_URL.format(ymd=ymd), referer="https://www.tdx.com.cn/", timeout=(10, 90)
    )
    if not response.content.startswith(b"PK"):
        raise SourceError("通达信盘后包不是 zip（可能是错误页）")
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = set(archive.namelist())
    advancers = decliners = limit_up = limit_down = 0
    up_codes: list[str] = []
    for market in ("sh", "sz", "bj"):
        cod_name, md1_name = f"{market}{ymd[2:]}.cod", f"{market}{ymd[2:]}.md1"
        if market == "bj" and ymd < TDX_BJ_FIRST_DAY:
            continue
        if cod_name not in names or md1_name not in names:
            raise SourceError(f"通达信盘后包缺少 {cod_name}/{md1_name}")
        cod, md1 = archive.read(cod_name), archive.read(md1_name)
        if len(cod) % 150 or len(md1) % 512 or len(cod) // 150 != len(md1) // 512:
            raise SourceError(f"通达信 {market} 包长度不整，文件可能被截断")
        priced = 0
        for offset in range(0, len(cod), 150):
            record = cod[offset : offset + 150]
            code = record[0:6].rstrip(b"\x00 ").decode("ascii", "replace")
            if not re.fullmatch(r"[0-9]{6}", code):
                raise SourceError(f"通达信 {market} 出现非 6 位代码 {code!r}")
            seq = struct.unpack("<H", record[32:34])[0]
            block = md1[seq * 512 : (seq + 1) * 512]
            if len(block) != 512:
                raise SourceError(f"通达信 {market}{code} 行情块越界")
            prev_close, open_, high, low, close = struct.unpack("<5d", block[4:44])
            if close <= 0 or prev_close <= 0:
                continue
            priced += 1
            if not _tdx_stock(market, code):
                continue
            name = record[40:72].split(b"\x00")[0].decode("gbk", "replace")
            pct = (close / prev_close - 1) * 100
            if pct > 0:
                advancers += 1
            elif pct < 0:
                decliners += 1
            lim = _limit_pct(market, code, name)
            if pct >= lim - 0.15:
                limit_up += 1
                up_codes.append(f"{market}{code}")
            elif pct <= -lim + 0.15:
                limit_down += 1
        if priced < TDX_MIN_PRICED[market]:
            raise SourceError(f"通达信 {market} 只有 {priced} 条有价记录（下限 {TDX_MIN_PRICED[market]}）")
    return {
        "tradeDate": _parse_ymd(trade_date),
        "advancers": advancers,
        "decliners": decliners,
        "limitUp": limit_up,
        "limitDown": limit_down,
        "limitUpCodes": up_codes,
        "source": "tdx package",
    }
