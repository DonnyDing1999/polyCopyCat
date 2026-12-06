"""Polymarket CLOB 只读客户端：市场元数据与订单簿（公开接口，无需鉴权）。

    GET https://clob.polymarket.com/markets/{condition_id}
    GET https://clob.polymarket.com/markets-by-token/{token_id}  （token → condition_id）
    GET https://clob.polymarket.com/book?token_id=...

下单前必须过一遍市场元数据（tick、最小量、negRisk、是否接单），
纸面模式还要用订单簿模拟成交。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import requests

from .._http import HttpError, get_json

logger = logging.getLogger(__name__)

DEFAULT_CLOB_URL = "https://clob.polymarket.com"
ENV_CLOB_URL = "POLYCOPYCAT_CLOB_URL"

_MARKET_CACHE_TTL = 600.0


class ClobError(HttpError):
    """CLOB 请求失败或返回不可用数据。"""


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class MarketInfo:
    """下单需要的市场约束（以及结算后的 winner，用于纸面自动结算）。"""

    condition_id: str
    tick_size: float          # 价格步长（0.01 或 0.001）
    min_size: float           # 最小下单份额
    neg_risk: bool            # 多结果事件走 NegRisk 合约，下单要带标志
    accepting_orders: bool
    closed: bool
    slug: str = ""
    question: str = ""
    winner_token_ids: tuple[str, ...] = ()  # 已结算市场的获胜 token（未结算为空）
    end_ts: float = 0.0  # 市场结束时间（epoch 秒；0 = 接口没给，按短线保守处理）
    # Polymarket 自己的品类标签（如 Sports / Games / Esports）；原样保留大小写，
    # 比对方自己转小写。接口没给或数据脏就是空元组，见 filters.blocked_tags。
    tags: tuple[str, ...] = ()
    outcomes: tuple[tuple[str, str], ...] = ()  # (token_id, outcome)，如 ("123", "Yes")

    def outcome_for(self, token_id: str) -> str:
        for tid, outcome in self.outcomes:
            if tid == token_id:
                return outcome
        return ""

    @property
    def resolved(self) -> bool:
        """已关闭且知道谁赢了，纸面持仓可以按结算价入账。"""
        return self.closed and bool(self.winner_token_ids)

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "MarketInfo":
        winners = tuple(
            str(t.get("token_id", ""))
            for t in raw.get("tokens") or []
            if isinstance(t, dict) and t.get("winner") and t.get("token_id")
        )
        end_ts = 0.0
        raw_end = raw.get("end_date_iso") or raw.get("endDateIso") or ""
        if raw_end:
            try:
                end_ts = datetime.fromisoformat(
                    str(raw_end).replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                end_ts = 0.0
        # tags 宽容解析：不是数组就整体当没有，数组里的非字符串/空串逐个丢弃
        raw_tags = raw.get("tags")
        tags = (
            tuple(t.strip() for t in raw_tags if isinstance(t, str) and t.strip())
            if isinstance(raw_tags, list)
            else ()
        )
        outcomes = tuple(
            (str(t["token_id"]), str(t.get("outcome") or ""))
            for t in raw.get("tokens") or []
            if isinstance(t, dict) and t.get("token_id")
        )
        return cls(
            condition_id=str(raw.get("condition_id") or raw.get("conditionId") or ""),
            tick_size=_as_float(raw.get("minimum_tick_size"), 0.01),
            min_size=_as_float(raw.get("minimum_order_size"), 5.0),
            neg_risk=bool(raw.get("neg_risk", False)),
            accepting_orders=bool(raw.get("accepting_orders", True)),
            closed=bool(raw.get("closed", False)),
            slug=str(raw.get("market_slug", "")),
            question=str(raw.get("question", "")),
            winner_token_ids=winners,
            end_ts=end_ts,
            tags=tags,
            outcomes=outcomes,
        )


@dataclass(frozen=True)
class BookLevel:
    price: float
    size: float


@dataclass(frozen=True)
class OrderBook:
    """订单簿快照；bids 按价格从高到低，asks 从低到高（最优在前）。"""

    bids: tuple[BookLevel, ...] = field(default_factory=tuple)
    asks: tuple[BookLevel, ...] = field(default_factory=tuple)

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "OrderBook":
        def levels(key: str, reverse: bool) -> tuple[BookLevel, ...]:
            out = []
            for item in raw.get(key) or []:
                if not isinstance(item, dict):
                    continue
                price = _as_float(item.get("price"), 0.0)
                size = _as_float(item.get("size"), 0.0)
                if price > 0 and size > 0:
                    out.append(BookLevel(price=price, size=size))
            out.sort(key=lambda lv: lv.price, reverse=reverse)
            return tuple(out)

        return cls(bids=levels("bids", reverse=True), asks=levels("asks", reverse=False))


class ClobReadClient:
    """带缓存的 CLOB 只读客户端；市场元数据缓存 10 分钟，订单簿实时拉。"""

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
            base_url or os.environ.get(ENV_CLOB_URL) or DEFAULT_CLOB_URL
        ).rstrip("/")
        if session is None:
            session = requests.Session()
            session.headers.update({
                "Accept": "application/json",
                # 与 data_api 一致的诚实 UA：requests 默认 UA 最容易被 WAF 误伤
                # （2026-07-27 实测 CLOB 间歇 403）
                "User-Agent": "polyCopyCat (+https://github.com/DonnyDing1999/polyCopyCat)",
            })
        self._session = session
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self._market_cache: dict[str, tuple[float, MarketInfo]] = {}
        self._token_cid: dict[str, str] = {}  # token → condition_id 不会变，永久缓存

    def ping(self) -> tuple[bool, str]:
        """启动自检：探测 CLOB 是否可达，区分「正常可达」与「被拦截」。

        引擎离不开 CLOB（市场元数据 + 订单簿），而它常被公司网关/地区
        策略单独封掉（返回 403 + HTML 拦截页）。返回 (是否可达, 说明)。
        """
        try:
            r = self._session.get(f"{self.base_url}/ok", timeout=min(self.timeout, 8))
        except requests.RequestException as exc:
            return False, f"连接失败（{exc.__class__.__name__}）"
        headers = getattr(r, "headers", {}) or {}
        ctype = str(headers.get("content-type", "")).lower()
        if r.status_code in (401, 403, 407, 451) and "html" in ctype:
            server = headers.get("Server") or headers.get("server") or ""
            hint = f"（网关 {server}）" if server else ""
            return False, (
                f"被拦截 HTTP {r.status_code}{hint}——疑似网络/公司网关/地区策略封了 clob 域"
            )
        if r.status_code >= 500:
            return False, f"服务端错误 HTTP {r.status_code}"
        return True, f"可达（HTTP {r.status_code}）"

    def get_market(self, condition_id: str, *, fresh: bool = False) -> MarketInfo:
        """fresh=True 跳过缓存直查（结算检查用：缓存里的市场可能刚刚关闭）。

        空 condition_id 直接报错：``/markets/`` 会返回分页列表包壳，而不是某个市场。
        """
        if not condition_id:
            raise ClobError("condition_id 为空，无法查询市场元数据")
        cached = self._market_cache.get(condition_id)
        if not fresh and cached and time.monotonic() - cached[0] < _MARKET_CACHE_TTL:
            return cached[1]
        data = self._get(f"/markets/{condition_id}")
        if not isinstance(data, dict):
            raise ClobError(f"预期 /markets 返回对象，实际是: {data!r:.200}")
        market = MarketInfo.from_api(data)
        self._market_cache[condition_id] = (time.monotonic(), market)
        return market

    def get_market_by_token(self, token_id: str) -> MarketInfo:
        """按 outcome token 反查所属市场（实时流成交有时缺 conditionId）。"""
        if not token_id:
            raise ClobError("token_id 为空，无法反查市场")
        condition_id = self._token_cid.get(token_id)
        if not condition_id:
            data = self._get(f"/markets-by-token/{token_id}")
            condition_id = str(data.get("condition_id") or "") if isinstance(data, dict) else ""
            if not condition_id:
                raise ClobError(f"按 token 反查市场没拿到 condition_id: {data!r:.200}")
            self._token_cid[token_id] = condition_id
        return self.get_market(condition_id)

    def get_book(self, token_id: str) -> OrderBook:
        data = self._get("/book", params={"token_id": token_id})
        if not isinstance(data, dict):
            raise ClobError(f"预期 /book 返回对象，实际是: {data!r:.200}")
        return OrderBook.from_api(data)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            return get_json(
                self._session,
                f"{self.base_url}{path}",
                params=params,
                timeout=self.timeout,
                max_retries=self.max_retries,
                backoff=self.backoff,
            )
        except ClobError:
            raise
        except HttpError as exc:
            raise ClobError(str(exc)) from exc
