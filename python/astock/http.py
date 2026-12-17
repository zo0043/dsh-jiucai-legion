"""HTTP helpers for the a-stock-data compatible source layer.

Attribution: endpoint knowledge and field semantics are derived from
simonlin1212/a-stock-data (Apache-2.0), SKILL.md V3.10.5. The code here is a
small re-implementation built for 韭菜军团's PIT dataset builder; it keeps the
"fail loudly, never silently return partial data" contract of that project.
"""

from __future__ import annotations

import random
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter

try:  # urllib3 v2 / v1 compatibility
    from urllib3.util.retry import Retry
except Exception:  # pragma: no cover - very old urllib3
    Retry = None  # type: ignore

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept": "application/json, text/plain, */*"})
if Retry is not None:
    _adapter = HTTPAdapter(
        max_retries=Retry(
            total=3,
            connect=3,
            backoff_factor=0.6,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
    )
    SESSION.mount("https://", _adapter)
    SESSION.mount("http://", _adapter)

# Shared throttle for eastmoney family (push2ex / datacenter / push2).
EM_MIN_INTERVAL = 0.55
_em_last_call = [0.0]


class SourceError(RuntimeError):
    """A source returned something we refuse to treat as data."""


def _sleep_for_eastmoney() -> None:
    wait = EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.05, 0.15))
    _em_last_call[0] = time.time()


def get(
    url: str,
    params: Optional[dict[str, Any]] = None,
    *,
    referer: Optional[str] = None,
    timeout: tuple[float, float] = (10, 40),
    eastmoney: bool = False,
) -> requests.Response:
    headers = {"Referer": referer} if referer else None
    if eastmoney:
        _sleep_for_eastmoney()
    try:
        response = SESSION.get(url, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise SourceError(f"HTTP 失败 {url}: {exc}") from exc
    if response.status_code != 200:
        raise SourceError(f"HTTP {response.status_code} {response.url}")
    return response


def get_json(
    url: str,
    params: Optional[dict[str, Any]] = None,
    *,
    referer: Optional[str] = None,
    timeout: tuple[float, float] = (10, 40),
    eastmoney: bool = False,
) -> Any:
    response = get(
        url, params, referer=referer, timeout=timeout, eastmoney=eastmoney
    )
    try:
        return response.json()
    except ValueError as exc:
        raise SourceError(f"响应不是 JSON {response.url}: {response.text[:120]!r}") from exc


def req_num(value: Any, field: str) -> float:
    """Strict numeric conversion: bool/nan/blank are source corruption, not numbers."""
    if isinstance(value, bool) or value is None:
        raise SourceError(f"{field} 不是数值: {value!r}")
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip().replace(",", "")
        if text in ("", "-", "--"):
            raise SourceError(f"{field} 为空")
        try:
            number = float(text)
        except ValueError as exc:
            raise SourceError(f"{field} 不是数值: {value!r}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise SourceError(f"{field} 是非有限数值: {value!r}")
    return number
