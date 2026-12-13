"""report --by-target 的浮动盈亏分摊 + 每目标执行质量（数据层与 CLI）。"""

import time

import pytest

from polycopycat import cli
from polycopycat.engine import clob as clob_mod
from polycopycat.engine.clob import BookLevel, ClobError, MarketInfo, OrderBook
from polycopycat.engine.config import TargetConfig
from polycopycat.engine.ledger import Ledger
from polycopycat.engine.signals import OrderIntent, Signal
from polycopycat.engine.valuation import marks_from_valued, value_position
from polycopycat.models import Trade

A = "0x" + "a" * 40
B = "0x" + "b" * 40
C = "0x" + "c" * 40


@pytest.fixture
def ledger():
    ledger = Ledger(":memory:")
    yield ledger
    ledger.close()


def _intent(side="BUY", token="tok1", cond="0xcond", limit=0.52, size=100.0, ref=0.5):
    return OrderIntent(
        token_id=token, condition_id=cond, side=side, limit_price=limit,
        size=size, ref_price=ref, neg_risk=False, title=f"T-{token}", outcome="Yes",
    )


def _signal(ledger, tx, wallet, *, side="BUY", token="tok1", cond="0xcond",
            size=100.0, price=0.5, status="executed", age_s=0.0):
    now = time.time()
    trade = Trade(
        proxy_wallet=wallet, side=side, asset=token, condition_id=cond,
        size=size, price=price, timestamp=int(now - age_s), title="T", outcome="Yes",
        transaction_hash=tx,
    )
    sig = Signal(trade=trade, target=TargetConfig(address=wallet), received_at=now)
    sid, _ = ledger.record_signal(sig)
    ledger.update_signal(sid, status)
    return sid


def _buy(ledger, tx, wallet, token, size, price, cond="0xcond", slippage=0.0, age_s=0.0):
    sid = _signal(ledger, tx, wallet, token=token, cond=cond, size=size, price=price,
                  age_s=age_s)
    ledger.record_order(sid, _intent(token=token, cond=cond, size=size, limit=price),
                        mode="paper", status="filled", filled_size=size, avg_price=price,
                        slippage=slippage)
    return sid


def _shared_book(ledger):
    """A、B 共建 tok1（成本 40:60）；C 单建 tok2；tokX 无跟单来源；tokZ 已平仓。"""
    _buy(ledger, "0xa1", A, "tok1", 100, 0.40)          # 成本 40
    _buy(ledger, "0xb1", B, "tok1", 100, 0.60)          # 成本 60 → 仓 200 @ 0.50
    _buy(ledger, "0xc1", C, "tok2", 50, 0.20, cond="0xc2")  # 成本 10
    # 无跟单来源的仓（signal_id=0 孤立 BUY）
    ledger.record_order(0, _intent(token="tokX", cond="0xcx", size=10, limit=0.80),
                        mode="paper", status="filled", filled_size=10, avg_price=0.80)
    # A 买了 tokZ 又全卖掉（size=0），不该计入浮动
    _buy(ledger, "0xa2", A, "tokZ", 10, 0.50, cond="0xcz")
    sid = _signal(ledger, "0xa3", A, side="SELL", token="tokZ", cond="0xcz", size=10, price=0.70)
    ledger.record_order(sid, _intent(side="SELL", token="tokZ", cond="0xcz", size=10, limit=0.70),
                        mode="paper", status="filled", filled_size=10, avg_price=0.70)


# tok1: 200 份，bid 0.45 / mid 0.55；tok2: 50 份，bid 0.10 / mid 0.30；tokX: 10 份 bid 0.5 / mid 0.9
MARKS = {"tok1": (90.0, 110.0), "tok2": (5.0, 15.0), "tokX": (5.0, 9.0),
         "tokZ": (999.0, 999.0)}


def test_upnl_split_by_build_cost(ledger):
    _shared_book(ledger)
    reports, _, _ = ledger.report_by_target(marks=MARKS)
    by = {r.target: r for r in reports}
    # tok1 成本 100、浮动 @bid -10 / @mid +10，按 40:60 分给 A、B
    assert by[A].open_cost == pytest.approx(40.0)
    assert by[B].open_cost == pytest.approx(60.0)
    assert by[A].upnl_bid == pytest.approx(-4.0)
    assert by[B].upnl_bid == pytest.approx(-6.0)
    assert by[A].upnl_mid == pytest.approx(4.0)
    assert by[B].upnl_mid == pytest.approx(6.0)
    assert by[A].open_positions == 1 and by[B].open_positions == 1
    # C 单建 tok2：全额
    assert by[C].open_cost == pytest.approx(10.0)
    assert by[C].upnl_bid == pytest.approx(-5.0)
    assert by[C].upnl_mid == pytest.approx(5.0)
    # 含浮动合计 = 已实现 + 结算归因 + 浮动；A 在 tokZ 上实现了 +2
    assert by[A].total_pnl == pytest.approx(2.0)
    assert by[A].total_with_upnl_bid == pytest.approx(-2.0)
    assert by[A].total_with_upnl_mid == pytest.approx(6.0)


def test_upnl_invariants_and_unattributed(ledger):
    _shared_book(ledger)
    result = ledger.report_by_target(marks=MARKS)
    reports = result[0]
    un = result.unattributed
    positions = ledger.positions()
    assert {p.token_id for p in positions} == {"tok1", "tok2", "tokX"}  # tokZ 已平
    total_cost = sum(p.cost for p in positions)
    upnl_bid = sum(MARKS[p.token_id][0] - p.cost for p in positions)
    upnl_mid = sum(MARKS[p.token_id][1] - p.cost for p in positions)
    # 无建仓来源的 tokX 进未归属
    assert un.positions == 1
    assert un.cost == pytest.approx(8.0)
    assert un.upnl_bid == pytest.approx(-3.0)
    assert un.upnl_mid == pytest.approx(1.0)
    # 不变量（两个口径）
    assert sum(r.open_cost for r in reports) + un.cost == pytest.approx(total_cost)
    assert sum(r.upnl_bid for r in reports) + un.upnl_bid == pytest.approx(upnl_bid)
    assert sum(r.upnl_mid for r in reports) + un.upnl_mid == pytest.approx(upnl_mid)
    assert result.unmarked == 0


def test_closed_token_not_counted(ledger):
    _buy(ledger, "0xa2", A, "tokZ", 10, 0.50, cond="0xcz")
    sid = _signal(ledger, "0xa3", A, side="SELL", token="tokZ", cond="0xcz", size=10, price=0.70)
    ledger.record_order(sid, _intent(side="SELL", token="tokZ", cond="0xcz", size=10, limit=0.70),
                        mode="paper", status="filled", filled_size=10, avg_price=0.70)
    result = ledger.report_by_target(marks={"tokZ": (999.0, 999.0)})
    ra = {r.target: r for r in result[0]}[A]
    assert ra.open_cost == 0 and ra.open_positions == 0
    assert ra.upnl_bid == 0 and ra.upnl_mid == 0
    assert result.unattributed.positions == 0


def test_missing_mark_valued_at_cost(ledger):
    _buy(ledger, "0xa1", A, "tok1", 100, 0.40)
    result = ledger.report_by_target(marks={})
    ra = result[0][0]
    assert ra.open_cost == pytest.approx(40.0)
    assert ra.upnl_bid == 0 and ra.upnl_mid == 0
    assert result.unmarked == 1


def test_without_marks_matches_old_behavior(ledger):
    _shared_book(ledger)
    ledger.settle_position("tok2", 1.0, mode="paper")
    result = ledger.report_by_target()
    reports, unattr_pnl, unattr_n = result  # 仍能按三元组解包
    assert len(result) == 3
    assert unattr_pnl == 0 and unattr_n == 0
    by = {r.target: r for r in reports}
    assert by[C].settle_pnl == pytest.approx(40.0)  # 50 × (1 − 0.2)
    assert by[A].realized_pnl == pytest.approx(2.0)
    # 不传估值：持仓类字段不填
    for r in reports:
        assert r.open_cost == 0 and r.open_positions == 0
        assert r.upnl_bid == 0 and r.upnl_mid == 0
        assert r.total_with_upnl_bid == pytest.approx(r.total_pnl)
    assert result.unattributed.positions == 0
    assert result.marked is False


def test_upnl_moves_into_settle_on_resolution(ledger):
    """同一套权重：结算时浮动按相同比例转进结算归因，不跳。"""
    _buy(ledger, "0xa1", A, "tok1", 100, 0.40)
    _buy(ledger, "0xb1", B, "tok1", 100, 0.60)
    before = {r.target: r for r in ledger.report_by_target(marks={"tok1": (200.0, 200.0)})[0]}
    ledger.settle_position("tok1", 1.0, mode="paper")
    after = {r.target: r for r in ledger.report_by_target(marks={})[0]}
    for t in (A, B):
        assert after[t].settle_pnl == pytest.approx(before[t].upnl_bid)
        assert after[t].total_with_upnl_bid == pytest.approx(before[t].total_with_upnl_bid)


def test_per_target_delay_and_slippage(ledger):
    _buy(ledger, "0xa1", A, "tok1", 100, 0.40, slippage=0.01, age_s=10)   # 成交额 40
    _buy(ledger, "0xa2", A, "tok2", 100, 0.20, slippage=0.04, age_s=20, cond="0xc2")  # 20
    _buy(ledger, "0xa3", A, "tok3", 100, 0.50, slippage=-0.02, age_s=30, cond="0xc3")  # 50
    _signal(ledger, "0xa4", A, status="filtered", age_s=999)  # 未执行不计延迟
    reports, _, _ = ledger.report_by_target()
    ra = reports[0]
    assert ra.median_delay_s == pytest.approx(20.0, abs=1.5)
    # (0.01×40 + 0.04×20 − 0.02×50) / 110
    assert ra.buy_slippage == pytest.approx((0.4 + 0.8 - 1.0) / 110)


def test_no_fills_has_no_quality(ledger):
    _signal(ledger, "0xa4", A, status="filtered")
    ra = ledger.report_by_target()[0][0]
    assert ra.median_delay_s is None and ra.buy_slippage is None


# ---- 估值模块 ----

def _market(cid, **kw):
    base = dict(condition_id=cid, tick_size=0.01, min_size=5.0, neg_risk=False,
                accepting_orders=True, closed=False, end_ts=time.time() + 86400)
    base.update(kw)
    return MarketInfo(**base)


class FakeClob:
    """tok1/tok2 正常盘口；tokX 市场查询失败；tokB 盘口查询失败。"""

    def __init__(self, *a, **kw):
        self.calls = []

    def get_market(self, cid, *, fresh=False):
        self.calls.append(("market", cid))
        if cid == "0xcx":
            raise ClobError("boom")
        return _market(cid)

    def get_market_by_token(self, token_id):
        raise ClobError("no cid")

    def get_book(self, token_id):
        self.calls.append(("book", token_id))
        if token_id == "tokB":
            raise ClobError("book boom")
        books = {"tok1": (0.45, 0.65), "tok2": (0.10, 0.50)}
        bid, ask = books.get(token_id, (0.5, 0.5))
        return OrderBook(bids=(BookLevel(bid, 100),), asks=(BookLevel(ask, 100),))


def test_marks_from_valued_counts_failures_and_uses_cost():
    rows = [
        dict(token_id="tok1", condition_id="0xcond", title="", outcome="", size=200, avg_cost=0.5),
        dict(token_id="tokX", condition_id="0xcx", title="", outcome="", size=10, avg_cost=0.8),
        dict(token_id="tokB", condition_id="0xcb", title="", outcome="", size=10, avg_cost=0.3),
    ]
    clob = FakeClob()
    valued = [value_position(r, clob, time.time()) for r in rows]
    marks, failed = marks_from_valued(valued)
    assert failed == 2
    assert marks["tok1"] == (pytest.approx(90.0), pytest.approx(110.0))
    assert marks["tokX"] == (pytest.approx(8.0), pytest.approx(8.0))
    assert marks["tokB"] == (pytest.approx(3.0), pytest.approx(3.0))


# ---- CLI ----

def _file_ledger(tmp_path):
    path = tmp_path / "copy.sqlite3"
    ledger = Ledger(path)
    _shared_book(ledger)
    ledger.close()
    return str(path)


def test_cli_by_target_without_mark_does_not_hit_network(tmp_path, monkeypatch, capsys):
    path = _file_ledger(tmp_path)

    def boom(*a, **kw):
        raise AssertionError("不加 --mark 不应联网")

    monkeypatch.setattr(clob_mod, "ClobReadClient", boom)
    assert cli.main(["report", "--ledger", path, "--by-target"]) == 0
    out = capsys.readouterr().out
    assert "按目标归因" in out
    assert "浮动@买一" not in out


def test_cli_by_target_with_mark(tmp_path, monkeypatch, capsys):
    path = _file_ledger(tmp_path)
    monkeypatch.setattr(clob_mod, "ClobReadClient", FakeClob)
    assert cli.main(["report", "--ledger", path, "--by-target", "--mark"]) == 0
    out = capsys.readouterr().out
    section = out.split("按目标归因", 1)[1]
    for col in ("占用敞口", "浮动@买一", "浮动@中间", "含浮动@买一", "含浮动@中间",
                "延迟中位", "BUY滑点"):
        assert col in section
    # A 的 tok1 份额：成本 40，浮动 @bid 40%×(90−100) = −4，@mid 40%×(110−100) = +4
    a_line = next(l for l in section.splitlines() if l.strip().startswith(cli._short(A))
                  and "$" in l and "40.00" in l)
    assert "-4.00" in a_line and "+4.00" in a_line
    assert "未按目标归属" in section
    assert "1 个持仓取盘口失败" in section  # tokX 市场查询失败，按成本计
    assert "合计" in section
