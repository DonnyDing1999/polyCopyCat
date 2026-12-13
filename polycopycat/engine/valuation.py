"""持仓估值：按 CLOB 当前盘口给持仓算 bid / mid 两个口径的价值与浮动盈亏。

供 ``scripts/mark_to_market.py``（逐仓估值）和 ``report --by-target --mark``
（按目标分摊浮动盈亏）共用。只读：不碰账本写路径。

每个持仓给出两种口径：
  - bid：按最优买价立刻卖出能拿到的（保守）
  - mid：买一卖一中点（盘口单边缺失时退回有的那边）
  - 已结算（closed 且有 winner）的市场按 1.00 / 0.00 计，两种口径相同
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from .clob import ClobError

# 取数失败的说明前缀：marks_from_valued 据此把这类持仓改按成本计并计数
NOTE_MARKET_FAILED = "市场查询失败"
NOTE_BOOK_FAILED = "盘口查询失败"


@dataclass
class Valued:
    token_id: str
    condition_id: str
    title: str
    outcome: str
    size: float
    avg_cost: float
    cost: float
    status: str          # open / expired_unresolved / resolved_win / resolved_loss / error
    end: str             # 市场结束时间（UTC，空 = 接口没给）
    days_to_end: float | None
    bid: float | None
    ask: float | None
    value_bid: float
    value_mid: float
    upnl_bid: float
    upnl_mid: float
    note: str = ""

    @property
    def fetch_failed(self) -> bool:
        """市场或盘口没取到（网络/接口错误），估值不可信。"""
        return self.status == "error" or self.note.startswith(NOTE_BOOK_FAILED)


def read_positions(path: str) -> list[sqlite3.Row]:
    """SQLite ``mode=ro`` 只读打开账本取未平持仓（不经 Ledger 类，不建表不迁移）。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM positions WHERE size > 0 ORDER BY size * avg_cost DESC"
        ).fetchall()
    finally:
        conn.close()


def value_position(row: Any, clob: Any, now: float) -> Valued:
    """给一个持仓估值。row 支持 ``row["token_id"]`` 下标取值（sqlite3.Row / dict）。"""
    size, avg = float(row["size"]), float(row["avg_cost"])
    cost = size * avg
    base = dict(
        token_id=row["token_id"], condition_id=row["condition_id"] or "",
        title=row["title"] or "", outcome=row["outcome"] or "",
        size=size, avg_cost=avg, cost=cost,
    )
    try:
        market = (
            clob.get_market(row["condition_id"], fresh=True)
            if row["condition_id"]
            else clob.get_market_by_token(row["token_id"])
        )
    except ClobError as exc:
        return Valued(**base, status="error", end="", days_to_end=None, bid=None, ask=None,
                      value_bid=cost, value_mid=cost, upnl_bid=0.0, upnl_mid=0.0,
                      note=f"{NOTE_MARKET_FAILED}，按成本计: {exc}")
    end = (
        datetime.fromtimestamp(market.end_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        if market.end_ts else ""
    )
    days = (market.end_ts - now) / 86400 if market.end_ts else None
    if market.resolved:
        price = 1.0 if row["token_id"] in market.winner_token_ids else 0.0
        value = size * price
        return Valued(**base, status="resolved_win" if price else "resolved_loss",
                      end=end, days_to_end=days, bid=price, ask=price,
                      value_bid=value, value_mid=value,
                      upnl_bid=value - cost, upnl_mid=value - cost)
    try:
        book = clob.get_book(row["token_id"])
    except ClobError as exc:
        book = None
        note = f"{NOTE_BOOK_FAILED}: {exc}"
    else:
        note = ""
    bid = book.bids[0].price if book and book.bids else None
    ask = book.asks[0].price if book and book.asks else None
    if bid is not None and ask is not None:
        mid = (bid + ask) / 2
    else:
        mid = bid if bid is not None else ask
    if mid is None:
        mid = avg
        note = note or "盘口两边都空，按成本计"
    status = "open"
    if days is not None and days < 0:
        status = "expired_unresolved"
        if market.closed:
            note = (note + "；" if note else "") + "已 closed 但还没有 winner"
    value_bid = size * (bid or 0.0)
    value_mid = size * mid
    return Valued(**base, status=status, end=end, days_to_end=days, bid=bid, ask=ask,
                  value_bid=value_bid, value_mid=value_mid,
                  upnl_bid=value_bid - cost, upnl_mid=value_mid - cost, note=note)


def marks_from_valued(
    valued: Iterable[Valued],
) -> tuple[dict[str, tuple[float, float]], int]:
    """把逐仓估值转成 Ledger.report_by_target 的估值输入。

    返回 ({token_id: (按买一价的价值, 按中间价的价值)}, 取数失败的持仓数)。
    取数失败（市场或盘口查询报错）的持仓两个口径都按成本计，浮动记 0，不虚增盈亏。
    """
    marks: dict[str, tuple[float, float]] = {}
    failed = 0
    for v in valued:
        if v.fetch_failed:
            failed += 1
            marks[v.token_id] = (v.cost, v.cost)
        else:
            marks[v.token_id] = (v.value_bid, v.value_mid)
    return marks, failed
