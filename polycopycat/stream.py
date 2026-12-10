"""Polymarket 实时成交推送（WebSocket），把发现新下单的时延压到秒内。

数据源是 Polymarket 的实时数据服务（官网活动流同款）：

    wss://ws-live-data.polymarket.com

订阅 ``activity/trades`` 主题后，全站每笔成交都会实时推过来，本模块在客户端
按监控地址过滤。字段是 Data API v1 的 camelCase（2026-12-04 实测：v1 REST 已
下线，但这条推送仍在、字段没变）；解析同时认 v2 的 snake_case，以防日后切换。协议入口若有
变动，可用参数或环境变量 ``POLYCOPYCAT_WS_URL`` 覆盖。

警告：不要给订阅带 ``filters`` 字段做服务端过滤。2026-07 实测（camelCase/
snake_case、JSON 字符串/对象四种形态）：一旦携带 filters，服务端会静默
不推任何消息——实时通道整个失效且无报错。全站流 + 客户端过滤是唯一
可靠契约。

推送链路可能断线丢事件，所以设计上永远搭配轮询兜底使用（见 CLI 的
``watch --stream`` 混合模式）：断线重连成功后回调 ``on_gap``，由外部
立即触发一次对账轮询补漏。

静默看门狗（``stream_stale_s``）：实测连接会静默卡死——没断开、协议层 ping
照常有回应，但不再推任何成交，直到服务端每 2 小时一次的例行断线才恢复，期间
只能靠轮询补（延迟中位 170 多秒）。正常时全站流每 10 秒有几十上百条成交，
所以超过 ``stream_stale_s`` 秒没有任何成交消息（含非目标地址的；pong/心跳
文本不算）即判定静默，强制断开走重连 + on_gap 对账。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Callable, Iterable

import websocket

from .data_api import normalize_address
from .models import Trade

logger = logging.getLogger(__name__)

DEFAULT_WS_URL = "wss://ws-live-data.polymarket.com"
ENV_WS_URL = "POLYCOPYCAT_WS_URL"

_INITIAL_BACKOFF = 1.0
# 看门狗检查周期上限（秒）；实际取 min(此值, stale_s/5)
_STALE_CHECK_INTERVAL = 1.0


class TradeStream:
    """订阅实时成交流，命中监控地址时回调 ``on_trade``（在后台线程执行）。"""

    def __init__(
        self,
        addresses: Iterable[str],
        *,
        on_trade: Callable[[Trade], None],
        on_gap: Callable[[], None] | None = None,
        on_all_trade: Callable[[Trade], None] | None = None,
        ws_url: str | None = None,
        topic: str = "activity",
        msg_type: str = "trades",
        filters: str | None = None,
        ping_interval: float = 5.0,
        max_backoff: float = 30.0,
        proto_ping_interval: float = 10.0,
        proto_ping_timeout: float = 5.0,
        stream_stale_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._addresses = {normalize_address(a) for a in addresses}
        if not self._addresses:
            raise ValueError("至少需要一个监控地址")
        self._on_trade = on_trade
        self._on_gap = on_gap
        # 票池累积器挂点：在按监控地址过滤之前，把全站每一笔成交都喂给它（零 API 成本
        # 地被动累积活跃地址）。None 时行为与过去完全一致（只回调命中地址的 on_trade）。
        self._on_all_trade = on_all_trade
        self.ws_url = ws_url or os.environ.get(ENV_WS_URL) or DEFAULT_WS_URL
        self.topic = topic
        self.msg_type = msg_type
        self.filters = filters
        self.ping_interval = float(ping_interval)
        self.max_backoff = float(max_backoff)
        # 协议层 ping：探测死链（静默挂死而非干净断开）的上限 ≈ interval + timeout。
        # 收紧到 10+5s，死链最多 15s 被发现并进入重连（原 20+10=30s）。
        self.proto_ping_interval = float(proto_ping_interval)
        self.proto_ping_timeout = float(proto_ping_timeout)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._app: websocket.WebSocketApp | None = None
        self._backoff = _INITIAL_BACKOFF
        self._connected_once = False
        # 静默看门狗：None/0 关闭。计时从连上时刻起算，每收到一条成交消息刷新
        if stream_stale_s is not None and float(stream_stale_s) < 0:
            raise ValueError(f"stream_stale_s 不能为负数，实际是 {stream_stale_s!r}")
        self.stream_stale_s = float(stream_stale_s) if stream_stale_s else None
        self._clock = clock
        self._last_data_at = clock()
        self._stale_check_interval = (
            min(_STALE_CHECK_INTERVAL, self.stream_stale_s / 5)
            if self.stream_stale_s else _STALE_CHECK_INTERVAL
        )
        # 因静默被强制断开后置位：重连成功不立即归位退避，等真收到数据才归位，
        # 避免"连上即静默"时每秒重连一次
        self._stale_pending = False

    def add_address(self, address: str) -> bool:
        """运行中动态加一个过滤地址（订阅本就是全站流 + 客户端过滤，无需重连）。"""
        normalized = normalize_address(address)
        if normalized in self._addresses:
            return False
        self._addresses.add(normalized)
        logger.info("实时流动态加入过滤地址: %s", normalized)
        return True

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("stream 已经启动过")
        self._thread = threading.Thread(
            target=self._run, name="polycopycat-stream", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        app = self._app
        if app is not None:
            try:
                app.close()
            except Exception:  # noqa: BLE001 —— 关闭失败不影响退出
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ---- 连接与重连 ----

    def _run(self) -> None:
        while not self._stop.is_set():
            app = websocket.WebSocketApp(
                self.ws_url,
                on_open=self._handle_open,
                on_message=self._handle_message,
                on_error=lambda _app, exc: logger.debug("实时连接报错: %s", exc),
            )
            self._app = app
            try:
                # 协议层 ping 探测死链；应用层 "ping" 在 _ping_loop 里按服务端要求发
                app.run_forever(
                    ping_interval=self.proto_ping_interval,
                    ping_timeout=self.proto_ping_timeout,
                )
            except Exception as exc:  # noqa: BLE001 —— 任何异常都走重连
                logger.debug("实时连接异常退出: %s", exc)
            if self._stop.is_set():
                break
            delay = self._next_backoff()
            logger.warning("实时连接断开，%.1f 秒后重连", delay)
            if self._stop.wait(delay):
                break

    def _next_backoff(self) -> float:
        delay = self._backoff
        self._backoff = min(self._backoff * 2, self.max_backoff)
        return delay

    def _handle_open(self, app: websocket.WebSocketApp) -> None:
        # 先重置计时再起看门狗：新连接从连上时刻起算，不继承上一条连接的静默时长
        self._last_data_at = self._clock()
        subscription: dict = {"topic": self.topic, "type": self.msg_type}
        if self.filters:
            subscription["filters"] = self.filters
        app.send(json.dumps({"action": "subscribe", "subscriptions": [subscription]}))
        self._spawn_helpers(app)
        if not self._stale_pending:
            self._backoff = _INITIAL_BACKOFF
        if self._connected_once:
            logger.info("实时连接已恢复，触发一次对账轮询补漏")
            if self._on_gap is not None:
                self._on_gap()
        else:
            self._connected_once = True
            logger.info("实时成交流已连接: %s", self.ws_url)

    def _spawn_helpers(self, app: websocket.WebSocketApp) -> None:
        threading.Thread(
            target=self._ping_loop, args=(app,),
            name="polycopycat-stream-ping", daemon=True,
        ).start()
        if self.stream_stale_s:
            threading.Thread(
                target=self._watchdog_loop, args=(app,),
                name="polycopycat-stream-watchdog", daemon=True,
            ).start()

    def _watchdog_loop(self, app: websocket.WebSocketApp) -> None:
        while not self._stop.is_set() and app.keep_running:
            if self._check_stale(app):
                return
            if self._stop.wait(self._stale_check_interval):
                return

    def _check_stale(self, app: websocket.WebSocketApp) -> bool:
        """静默超时则强制断开 ``app`` 并返回 True（随后由 _run 走重连 + on_gap）。"""
        if not self.stream_stale_s:
            return False
        # 只管当前连接：旧连接的看门狗线程可能还没退出，不能误杀新连接
        if app is not self._app or not app.keep_running:
            return False
        idle = self._clock() - self._last_data_at
        if idle < self.stream_stale_s:
            return False
        logger.warning(
            "实时流已静默 %.0f 秒（连接未断但无任何成交推送，阈值 %.0f 秒），强制断开重连",
            idle, self.stream_stale_s,
        )
        self._stale_pending = True
        self._force_close(app)
        return True

    @staticmethod
    def _force_close(app: websocket.WebSocketApp) -> None:
        # 不用 app.close()：它会发关闭帧并在本线程里等对端回帧（默认 3s），与接收线程
        # 抢读同一个 socket。这里先置 keep_running=False，再 shutdown 底层 socket
        # 让接收线程的 select 立刻醒来 → read() 看到 keep_running=False → teardown，
        # run_forever 随即返回，_run 进入既有的退避重连。
        app.keep_running = False
        sock = app.sock
        if sock is not None:
            try:
                sock.abort()
            except Exception:  # noqa: BLE001 —— socket 已关也无妨，keep_running 已置位
                pass

    def _mark_data(self) -> None:
        self._last_data_at = self._clock()
        if self._stale_pending:
            self._stale_pending = False
            self._backoff = _INITIAL_BACKOFF

    def _ping_loop(self, app: websocket.WebSocketApp) -> None:
        # 服务端要求客户端周期性发应用层 ping，长时间不发会被断开
        while not self._stop.is_set() and app.keep_running:
            try:
                app.send("ping")
            except Exception:  # noqa: BLE001 —— 连接已死，交给重连逻辑
                return
            if self._stop.wait(self.ping_interval):
                return

    # ---- 消息解析 ----

    def _handle_message(self, _app: websocket.WebSocketApp, raw) -> None:
        for trade in self._extract_trades(raw):
            try:
                self._on_trade(trade)
            except Exception:  # noqa: BLE001 —— 回调炸了不能拖垮接收循环
                logger.exception("处理实时成交回调失败: %s", trade)

    def _extract_trades(self, raw) -> list[Trade]:
        """把一条 WS 消息解析成命中监控地址的成交列表，其余消息忽略。"""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        text = (raw or "").strip()
        if not text or text.lower() in ("ping", "pong"):
            return []
        try:
            message = json.loads(text)
        except ValueError:
            logger.debug("忽略无法解析的实时消息: %.120s", text)
            return []
        items = message if isinstance(message, list) else [message]
        trades: list[Trade] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            topic = item.get("topic")
            msg_type = item.get("type")
            if topic is not None and topic != self.topic:
                continue
            if msg_type is not None and msg_type != self.msg_type:
                continue
            # 标准消息带 payload 包壳；也兼容直接推裸成交对象的形态
            payload = item.get("payload", item)
            for entry in payload if isinstance(payload, list) else [payload]:
                if not isinstance(entry, dict) or not (
                    "proxyWallet" in entry or "proxy_wallet" in entry
                ):
                    continue
                # 任何成交（含非目标地址）都证明流是活的，刷新静默计时
                self._mark_data()
                trade = Trade.from_api(entry)
                # 地址过滤之前：全站成交先喂票池累积器（非目标成交不进 on_trade）
                if self._on_all_trade is not None:
                    try:
                        self._on_all_trade(trade)
                    except Exception:  # noqa: BLE001 —— 累积回调炸了不能拖垮接收循环
                        logger.exception("全站成交累积回调失败: %s", trade)
                if trade.proxy_wallet in self._addresses:
                    trades.append(trade)
        return trades
