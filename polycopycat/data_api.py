"""Polymarket Data API 客户端（只读、公开数据、无需鉴权）。

Polymarket 的成交都在 Polygon 链上，官方 Data API 把任意地址的
成交/持仓做成了公开接口，读别人的下单就是查这个：

    GET https://data-api.polymarket.com/v2/trades?user=<proxy_wallet>

地址用 Polymarket 个人主页 URL 里的那个 0x 地址（proxy wallet）。
实时性要求更高时后续可换 CLOB WebSocket，这里先用轮询打底。

Data API v1（不带 /v2 前缀的老路径）已于 2026-11-02 下线，一律返回 410。v2 与 v1
的差别（2026-12-04 对照官方文档与线上实测）：

- 返回不再是裸数组，而是 ``{"data": [...], "pagination": {..., "next_cursor"}}``；
- 翻页只认 ``cursor``，带 ``offset``（哪怕是 0）直接 400；
- 按市场过滤的参数从 ``market`` 改成 ``condition``，带 ``market`` 也是 400；
- 字段改 snake_case，且 asset→token_id、持仓的 size→current_size、
  curPrice→current_price（解析见 models.py）；
- 单页 ``limit`` 上限 1000。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import requests

from ._http import HttpError, get_json
from .models import Position, Trade

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://data-api.polymarket.com"
ENV_BASE_URL = "POLYCOPYCAT_DATA_API_URL"

# v2 的路径前缀；base_url 不含它，方便代理/测试只换主机
API_PREFIX = "/v2"

# 单次调用最多返回的条数（调用方按「不足 500 条即到底」判断翻页，保持不变）
MAX_PAGE_LIMIT = 500
# v2 服务端单页 limit 上限
SERVER_PAGE_LIMIT = 1000

_ADDRESS_RE = re.compile(r"^0[xX][0-9a-fA-F]{40}$")


class DataApiError(HttpError):
    """Data API 请求失败（重试后仍失败或返回不可用数据）。"""


def normalize_address(address: str) -> str:
    """校验并归一化地址（Polymarket 的 proxy wallet），统一转小写。"""
    address = address.strip()
    if not _ADDRESS_RE.match(address):
        raise ValueError(f"不是合法的地址: {address!r}（应为 0x + 40 位十六进制）")
    return address.lower()


class DataApiClient:
    """带超时和重试的 Data API 客户端。

    base_url 可通过参数或环境变量 ``POLYCOPYCAT_DATA_API_URL`` 覆盖，
    方便走自建代理或在测试里指向本地 mock 服务。
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        session: requests.Session | None = None,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff: float = 1.0,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get(ENV_BASE_URL) or DEFAULT_BASE_URL
        ).rstrip("/")
        if session is None:
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": "polyCopyCat (+https://github.com/DonnyDing1999/polyCopyCat)",
                    "Accept": "application/json",
                }
            )
        self._session = session
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self.backoff = backoff

    def get_trades(
        self,
        user: str,
        *,
        limit: int = 100,
        offset: int = 0,
        taker_only: bool = True,
        market: str | None = None,
        side: str | None = None,
    ) -> list[Trade]:
        """读取某地址最近的成交记录，按时间从新到旧返回。

        - taker_only=True（Data API 默认）只看主动成交，避免同一笔
          交易的 maker 侧重复出现；想看全部成交传 False。
        - market 传市场的 condition id 可只看某个市场。
        """
        params: dict[str, Any] = {
            "user": normalize_address(user),
            "taker_only": "true" if taker_only else "false",
        }
        if market:
            params["condition"] = market
        if side:
            params["side"] = side.upper()
        rows = self._get_rows("/trades", params, limit=limit, offset=offset)
        return [Trade.from_api(item) for item in rows if isinstance(item, dict)]

    def get_recent_trades(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        taker_only: bool = True,
    ) -> list[Trade]:
        """全站最近成交（不指定 user），用于发现活跃地址。"""
        params: dict[str, Any] = {
            "taker_only": "true" if taker_only else "false",
        }
        rows = self._get_rows("/trades", params, limit=limit, offset=offset)
        return [Trade.from_api(item) for item in rows if isinstance(item, dict)]

    def get_positions(
        self,
        user: str,
        *,
        limit: int = MAX_PAGE_LIMIT,
        offset: int = 0,
        market: str | None = None,
    ) -> list[Position]:
        """读取某地址当前持仓（跟单里用于目标持仓镜像与实盘对账）。"""
        params: dict[str, Any] = {"user": normalize_address(user)}
        if market:
            params["condition"] = market
        rows = self._get_rows("/positions", params, limit=limit, offset=offset)
        return [Position.from_api(item) for item in rows if isinstance(item, dict)]

    def ping(self) -> tuple[bool, str]:
        """启动自检：探测 Data API 是否可达（走真实的成交查询路径）。"""
        try:
            self._get_rows("/trades", {"taker_only": "true"}, limit=1)
            return True, "可达"
        except HttpError as exc:
            return False, str(exc)

    def _get_rows(
        self,
        path: str,
        params: dict[str, Any],
        *,
        limit: int,
        offset: int = 0,
    ) -> list[Any]:
        """取 [offset, offset+limit) 这一段记录。

        v2 没有 offset，只能从头沿 cursor 走：先一次要够 offset+limit 条（不超过
        服务端单页上限），不够再带 cursor 续页。续页时过滤参数必须原样重发——
        游标里只有定位锚点，换了过滤条件服务端会静默改锚。
        """
        limit = max(1, min(int(limit), MAX_PAGE_LIMIT))
        offset = max(0, int(offset))
        want = offset + limit
        rows: list[Any] = []
        cursor: str | None = None
        while True:
            page_params = dict(params)
            if cursor is None:
                page_params["limit"] = min(want, SERVER_PAGE_LIMIT)
            else:
                page_params["cursor"] = cursor
            page, cursor = self._unwrap(path, self._get(path, page_params))
            rows.extend(page)
            # 以 next_cursor 为准判断到底：短页/空页不代表结束
            if len(rows) >= want or not cursor:
                break
        return rows[offset:want]

    @staticmethod
    def _unwrap(path: str, data: Any) -> tuple[list[Any], str | None]:
        """拆 v2 的 {data, pagination} 包壳；也认裸数组（自建代理 / 旧 mock）。"""
        if isinstance(data, list):
            return data, None
        if isinstance(data, dict) and "data" in data:
            rows = data["data"]
            if rows is None:   # 文档：查无结果是 data: null 或空数组，不是错误
                rows = []
            if isinstance(rows, list):
                pagination = data.get("pagination")
                cursor = pagination.get("next_cursor") if isinstance(pagination, dict) else None
                return rows, (str(cursor) if cursor else None)
        raise DataApiError(f"预期 {path} 返回列表，实际是: {data!r:.200}")

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        try:
            return get_json(
                self._session,
                f"{self.base_url}{API_PREFIX}{path}",
                params=params,
                timeout=self.timeout,
                max_retries=self.max_retries,
                backoff=self.backoff,
            )
        except DataApiError:
            raise
        except HttpError as exc:
            raise DataApiError(str(exc)) from exc
