#!/usr/bin/env python3
"""只读估值：按 CLOB 当前盘口给账本里全部持仓算未实现盈亏。

账本用 SQLite ``mode=ro`` URI 打开，不经过 Ledger 类（Ledger 构造时会建表/迁移，
会写库）。建议先 ``sqlite3 live.sqlite3 ".backup copy.sqlite3"`` 拷一份再跑。

每个持仓给出三种口径：
  - bid：按最优买价立刻卖出能拿到的（保守）
  - mid：买一卖一中点（盘口单边缺失时退回有的那边）
  - 已结算（closed 且有 winner）的市场按 1.00 / 0.00 计，三种口径相同

用法：python scripts/mark_to_market.py data/paper-week.sqlite3 [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polycopycat.engine.clob import ClobError, ClobReadClient  # noqa: E402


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


def read_positions(path: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM positions WHERE size > 0 ORDER BY size * avg_cost DESC"
        ).fetchall()
    finally:
        conn.close()


def value_position(row: sqlite3.Row, clob: ClobReadClient, now: float) -> Valued:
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
                      note=f"市场查询失败，按成本计: {exc}")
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
        note = f"盘口查询失败: {exc}"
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ledger", help="账本 sqlite 路径（只读打开）")
    parser.add_argument("--json", help="把逐笔结果写到这个 JSON 文件")
    args = parser.parse_args(argv)

    rows = read_positions(args.ledger)
    clob = ClobReadClient()
    now = time.time()
    valued = [value_position(r, clob, now) for r in rows]

    order = {"resolved_win": 0, "resolved_loss": 1, "expired_unresolved": 2,
             "error": 3, "open": 4}
    valued.sort(key=lambda v: (order[v.status], -v.cost))
    print(f"{'状态':<18} {'成本':>8} {'bid':>6} {'mid值':>8} {'uPnL@bid':>9} "
          f"{'uPnL@mid':>9} {'结束(UTC)':<16} 市场")
    for v in valued:
        bid = f"{v.bid:.3f}" if v.bid is not None else "-"
        print(f"{v.status:<18} {v.cost:>8.2f} {bid:>6} {v.value_mid:>8.2f} "
              f"{v.upnl_bid:>+9.2f} {v.upnl_mid:>+9.2f} {v.end:<16} "
              f"[{v.outcome}] {v.title[:70]}" + (f"  ({v.note})" if v.note else ""))
    print()
    groups: dict[str, list[Valued]] = {}
    for v in valued:
        groups.setdefault(v.status, []).append(v)
    for status, items in sorted(groups.items(), key=lambda kv: order[kv[0]]):
        print(f"{status:<18} {len(items):>3} 笔  成本 {sum(i.cost for i in items):>8.2f}  "
              f"uPnL@bid {sum(i.upnl_bid for i in items):>+8.2f}  "
              f"uPnL@mid {sum(i.upnl_mid for i in items):>+8.2f}")
    print(f"{'合计':<18} {len(valued):>3} 笔  成本 {sum(v.cost for v in valued):>8.2f}  "
          f"uPnL@bid {sum(v.upnl_bid for v in valued):>+8.2f}  "
          f"uPnL@mid {sum(v.upnl_mid for v in valued):>+8.2f}")
    if args.json:
        Path(args.json).write_text(
            json.dumps([asdict(v) for v in valued], ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
