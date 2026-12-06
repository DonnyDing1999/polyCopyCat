"""Data API 返回数据的结构化模型。"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _pick(raw: dict[str, Any], *keys: str, default: Any = "") -> Any:
    """按顺序取第一个存在且非 None 的键。

    Data API v2 用 snake_case（且 asset→token_id、size→current_size 等改了名），
    实时推送（ws-live-data）仍是 v1 的 camelCase，两种形态都要认。
    """
    for key in keys:
        value = raw.get(key)
        if value is not None:
            return value
    return default


# 跨通道同笔成交的价格容差：实测两路价格只差精度（~1e-10），真不同价位的成交差 ≥ 1e-4
FILL_PRICE_TOL = 1e-6


def fill_key_of(transaction_hash: str, asset: str, side: str, size: float) -> str:
    """成交身份键（见 ``Trade.fill_key``）；账本迁移老数据时也用它，格式须保持一致。"""
    if not transaction_hash:
        return ""
    return f"{transaction_hash}|{asset}|{str(side).upper()}|{float(size):.6f}"


def prices_match(a: float, b: float) -> bool:
    return abs(float(a) - float(b)) <= FILL_PRICE_TOL


@dataclass(frozen=True)
class Trade:
    """目标地址在 Polymarket 上的一笔成交。

    字段对应 Data API v2 ``GET /v2/trades`` 的返回（snake_case），同时兼容实时
    推送沿用的 v1 camelCase 形态。
    解析对缺失/异型字段宽容处理，上游加减字段不至于让监控进程崩掉。
    """

    proxy_wallet: str
    side: str            # BUY / SELL
    asset: str           # outcome token id
    condition_id: str    # 市场 condition id
    size: float          # 成交数量（份额）
    price: float         # 成交价格（0 ~ 1）
    timestamp: int       # unix 秒
    title: str = ""      # 市场标题
    slug: str = ""
    event_slug: str = ""
    outcome: str = ""    # 买的哪个结果，如 "Yes"
    outcome_index: int = -1
    transaction_hash: str = ""
    trader_name: str = ""
    source: str = ""     # 信号通道：stream（实时推送）/ poll（轮询）/ backfill（启动回放）；不参与去重键

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Trade":
        return cls(
            proxy_wallet=str(_pick(raw, "proxy_wallet", "proxyWallet")).lower(),
            side=str(raw.get("side", "")).upper(),
            asset=str(_pick(raw, "token_id", "asset")),
            condition_id=str(_pick(raw, "condition_id", "conditionId")),
            size=_as_float(raw.get("size")),
            price=_as_float(raw.get("price")),
            timestamp=_as_int(raw.get("timestamp")),
            title=str(raw.get("title") or ""),
            slug=str(raw.get("slug") or ""),
            event_slug=str(_pick(raw, "event_slug", "eventSlug")),
            outcome=str(raw.get("outcome") or ""),
            outcome_index=_as_int(
                _pick(raw, "outcome_index", "outcomeIndex", default=None), default=-1
            ),
            transaction_hash=str(_pick(raw, "transaction_hash", "transactionHash")),
            trader_name=str(raw.get("name") or raw.get("pseudonym") or ""),
        )

    @property
    def notional(self) -> float:
        """成交金额（USDC）= 数量 × 价格。"""
        return self.size * self.price

    @property
    def key(self) -> tuple:
        """去重键。

        同一笔链上交易（transactionHash）可能拆出多条成交记录，
        所以把资产、方向、数量、价格、时间一并纳入。
        """
        return (
            self.transaction_hash,
            self.asset,
            self.side,
            f"{self.size:.10g}",
            f"{self.price:.10g}",
            self.timestamp,
        )

    @property
    def fill_key(self) -> str:
        """成交身份键（跨通道去重用）：交易哈希 + 资产 + 方向 + 数量。

        同一笔成交经实时流与 Data API v2 轮询各到一次时，时间戳常差 1 秒、
        价格精度也不同（v2 截到 10 位有效数字），精确键 ``key`` 认不出来。
        交易哈希锁定了区块，时间戳不再携带信息，故不纳入；价格另按
        ``same_fill`` 的容差比对，以免把同笔交易里同量不同价的成交并掉。
        没有交易哈希时返回空串（退回精确键）。
        """
        return fill_key_of(self.transaction_hash, self.asset, self.side, self.size)

    def same_fill(self, other: "Trade") -> bool:
        """两条记录是否同一笔成交（精确键相同，或成交身份键相同且价格在容差内）。"""
        if self.key == other.key:
            return True
        return bool(self.fill_key) and self.fill_key == other.fill_key and prices_match(
            self.price, other.price
        )

    @property
    def time_utc(self) -> str:
        return datetime.fromtimestamp(self.timestamp, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["notional"] = round(self.notional, 6)
        data["time_utc"] = self.time_utc
        return data


@dataclass(frozen=True)
class Position:
    """某地址在一个 outcome token 上的持仓（Data API v2 ``GET /v2/positions``）。

    v2 改名：asset→token_id、size→current_size、curPrice→current_price，其余转
    snake_case；解析同时兼容 v1 的 camelCase。
    """

    proxy_wallet: str
    asset: str           # outcome token id
    condition_id: str
    size: float          # 持有份额
    avg_price: float     # 平均建仓价
    cur_price: float = 0.0
    realized_pnl: float = 0.0
    redeemable: bool = False  # 市场已结算，可赎回
    title: str = ""
    outcome: str = ""
    event_slug: str = ""

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Position":
        return cls(
            proxy_wallet=str(_pick(raw, "proxy_wallet", "proxyWallet")).lower(),
            asset=str(_pick(raw, "token_id", "asset")),
            condition_id=str(_pick(raw, "condition_id", "conditionId")),
            size=_as_float(_pick(raw, "current_size", "size", default=None)),
            avg_price=_as_float(_pick(raw, "avg_price", "avgPrice", default=None)),
            cur_price=_as_float(_pick(raw, "current_price", "curPrice", default=None)),
            realized_pnl=_as_float(_pick(raw, "realized_pnl", "realizedPnl", default=None)),
            redeemable=bool(raw.get("redeemable", False)),
            title=str(raw.get("title") or ""),
            outcome=str(raw.get("outcome") or ""),
            event_slug=str(_pick(raw, "event_slug", "eventSlug")),
        )
