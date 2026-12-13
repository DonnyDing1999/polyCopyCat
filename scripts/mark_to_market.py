#!/usr/bin/env python3
"""只读估值：按 CLOB 当前盘口给账本里全部持仓算未实现盈亏。

账本用 SQLite ``mode=ro`` URI 打开，不经过 Ledger 类（Ledger 构造时会建表/迁移，
会写库）。建议先 ``sqlite3 live.sqlite3 ".backup copy.sqlite3"`` 拷一份再跑。

每个持仓给出三种口径：
  - bid：按最优买价立刻卖出能拿到的（保守）
  - mid：买一卖一中点（盘口单边缺失时退回有的那边）
  - 已结算（closed 且有 winner）的市场按 1.00 / 0.00 计，三种口径相同

估值逻辑在 polycopycat/engine/valuation.py（report --by-target --mark 共用）。

用法：python scripts/mark_to_market.py data/paper-week.sqlite3 [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polycopycat.engine.clob import ClobReadClient  # noqa: E402
from polycopycat.engine.valuation import (  # noqa: E402,F401  (测试经本脚本引用)
    Valued,
    read_positions,
    value_position,
)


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
