"""轮询监控目标地址的新成交。"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import replace
from typing import Callable, Iterable

from .data_api import DataApiClient, DataApiError, normalize_address
from .models import Trade, prices_match

logger = logging.getLogger(__name__)

OnTrade = Callable[[Trade], None]
# 补全实时流缺失的市场元数据（conditionId/title）；返回 None 表示反查失败
Resolve = Callable[[Trade], "Trade | None"]

# 每个地址在内存里保留多少条已见成交键用于去重
_SEEN_CAP = 5000
_DEFAULT_PAGE = 100


class _SeenTrades:
    """单个地址的已见成交集合（容量上限内按先进先出淘汰）。

    除精确键外再按成交身份键（``Trade.fill_key``）+ 价格容差识别同一笔成交：
    实时流与 v2 轮询对同一笔给出的时间戳差 1 秒、价格精度不同。
    """

    def __init__(self, cap: int = _SEEN_CAP) -> None:
        self._cap = cap
        self._keys: set[tuple] = set()
        self._fills: dict[str, list[float]] = {}
        self._order: deque[tuple[tuple, str, float]] = deque()

    def __contains__(self, trade: Trade) -> bool:
        if trade.key in self._keys:
            return True
        fill_key = trade.fill_key
        return bool(fill_key) and any(
            prices_match(p, trade.price) for p in self._fills.get(fill_key, ())
        )

    def add(self, trade: Trade) -> None:
        fill_key = trade.fill_key
        self._keys.add(trade.key)
        if fill_key:
            self._fills.setdefault(fill_key, []).append(trade.price)
        self._order.append((trade.key, fill_key, trade.price))
        while len(self._order) > self._cap:
            key, old_fill, price = self._order.popleft()
            self._keys.discard(key)
            prices = self._fills.get(old_fill)
            if prices:
                prices.remove(price)
                if not prices:
                    del self._fills[old_fill]


class TradeWatcher:
    """盯住若干地址，发现新成交时回调 ``on_trade``（跟单逻辑之后挂这里）。

    实现：定期拉取每个地址最近一页成交（Data API 按时间从新到旧返回），
    用「已见成交键」做增量去重。首次轮询只建立基线，不把历史刷成新成交；
    传 ``backfill=N`` 可以在启动时先回放最近 N 条历史。
    """

    def __init__(
        self,
        client: DataApiClient,
        addresses: Iterable[str],
        *,
        on_trade: OnTrade | None = None,
        poll_interval: float = 10.0,
        backfill: int = 0,
        page_size: int = _DEFAULT_PAGE,
        resolve: Resolve | None = None,
    ) -> None:
        unique: dict[str, None] = {}
        for address in addresses:
            unique.setdefault(normalize_address(address), None)
        self._addresses = list(unique)
        if not self._addresses:
            raise ValueError("至少需要一个监控地址")
        self._client = client
        self._on_trade = on_trade
        self.poll_interval = float(poll_interval)
        self.backfill = max(0, int(backfill))
        self.page_size = page_size
        self._resolve = resolve
        self._seen: dict[str, _SeenTrades] = {a: _SeenTrades() for a in self._addresses}
        self._baselined: set[str] = set()
        # 实时推送线程（TradeStream）会并发调 ingest()，去重集合需要加锁
        self._lock = threading.Lock()
        self._wake = threading.Event()

    @property
    def addresses(self) -> list[str]:
        return list(self._addresses)

    def add_address(self, address: str) -> bool:
        """运行中动态加一个监控地址（候选招募用），线程安全。

        新地址走与启动相同的基线机制：下一轮轮询先建基线，不把历史刷成
        新成交。已在监控的返回 False。
        """
        address = normalize_address(address)
        with self._lock:
            if address in self._seen:
                return False
            self._seen[address] = _SeenTrades()
            self._addresses.append(address)
        logger.info("动态加入监控地址: %s（下一轮先建基线）", address)
        self.request_poll()  # 立即轮询建基线，尽快开始跟
        return True

    def poll_once(self) -> list[Trade]:
        """轮询一轮所有地址，按时间升序返回（并回调）新增成交。

        某个地址请求失败只影响本轮该地址，下一轮继续。
        """
        new: list[Trade] = []
        for address in self._addresses:
            try:
                trades = self._client.get_trades(address, limit=self.page_size)
            except DataApiError as exc:
                logger.warning("拉取 %s 的成交失败，本轮跳过: %s", address, exc)
                continue
            new.extend(self._diff(address, trades))
        new.sort(key=lambda t: t.timestamp)
        if self._on_trade:
            for trade in new:
                self._on_trade(trade)
        return new

    def run_forever(self) -> None:
        logger.info(
            "开始监控 %d 个地址，每 %.1f 秒轮询一次: %s",
            len(self._addresses), self.poll_interval, ", ".join(self._addresses),
        )
        while True:
            started = time.monotonic()
            self.poll_once()
            elapsed = time.monotonic() - started
            # 用事件等待代替 sleep，request_poll() 可随时打断提前进入下一轮
            self._wake.wait(max(0.0, self.poll_interval - elapsed))
            self._wake.clear()

    def request_poll(self) -> None:
        """让 run_forever 跳过剩余等待、立即开始下一轮轮询（线程安全）。

        实时推送断线重连后用它触发对账，补上断线期间可能漏掉的成交。
        """
        self._wake.set()

    def ingest(self, trade: Trade) -> bool:
        """从旁路（如实时推送）灌入一笔成交，返回它是否是没见过的新成交。

        新成交会同步触发 ``on_trade`` 回调并计入去重集合，之后轮询再看到
        同一笔不会重复上报；不在监控名单里的地址直接忽略。可跨线程调用。

        实时流的成交有时缺 conditionId/title：配了 ``resolve`` 时先按 token 反查
        补全；反查失败就不记入已见、不上报，并催一次轮询——让轮询那份（带完整
        元数据）照常上报，而不是被去重吞掉。
        """
        address = trade.proxy_wallet
        if address not in self._seen:
            return False
        with self._lock:
            if trade in self._seen[address]:
                return False
        if not trade.condition_id and self._resolve is not None:
            resolved = self._resolve(trade)
            if resolved is None:
                logger.warning(
                    "实时成交缺 conditionId 且按 token 反查失败，交给轮询补: %s", trade.key
                )
                self.request_poll()
                return False
            trade = resolved
        with self._lock:
            seen = self._seen[address]
            if trade in seen:  # 反查期间轮询可能已经上报了同一笔
                return False
            seen.add(trade)
        if self._on_trade:
            # 打上通道标（去重键不含 source，轮询稍后看到同笔不会重复上报）
            self._on_trade(replace(trade, source="stream"))
        return True

    def _diff(self, address: str, trades: list[Trade]) -> list[Trade]:
        """把一页成交（新→旧）与已见集合比对，返回本轮要上报的部分。"""
        first_poll = address not in self._baselined
        with self._lock:
            seen = self._seen[address]
            fresh: list[Trade] = []
            for trade in trades:
                if trade in seen:
                    continue
                seen.add(trade)
                fresh.append(trade)

        if first_poll:
            self._baselined.add(address)
            logger.info("%s 基线建立完成，已缓存最近 %d 条成交", address, len(fresh))
            # 页内新→旧，取最前面的 backfill 条即最近的 N 条
            if not self.backfill:
                return []
            return [replace(t, source="backfill") for t in fresh[: self.backfill]]

        if fresh and len(fresh) == len(trades):
            logger.warning(
                "%s 本轮 %d 条全部是新成交，可能超出了单页窗口有遗漏，"
                "建议缩短轮询间隔或调大 page_size",
                address, len(fresh),
            )
        return [replace(t, source="poll") for t in fresh]
