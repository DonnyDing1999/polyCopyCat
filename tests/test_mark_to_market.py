"""scripts/mark_to_market.py：只读打开账本、按盘口/结算结果估值。"""

import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest

from polycopycat.engine.clob import BookLevel, MarketInfo, OrderBook
from polycopycat.engine.ledger import Ledger

_SPEC = importlib.util.spec_from_file_location(
    "mark_to_market", Path(__file__).resolve().parent.parent / "scripts" / "mark_to_market.py")
mtm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mtm)


def market(cid, **kw):
    base = dict(condition_id=cid, tick_size=0.01, min_size=5.0, neg_risk=False,
                accepting_orders=True, closed=False)
    base.update(kw)
    return MarketInfo(**base)


class FakeClob:
    def __init__(self):
        now = time.time()
        self.markets = {
            "c_open": market("c_open", end_ts=now + 86400),
            "c_win": market("c_win", closed=True, winner_token_ids=("t_win",)),
            "c_lose": market("c_lose", closed=True, winner_token_ids=("t_other",)),
            "c_exp": market("c_exp", end_ts=now - 86400),
        }

    def get_market(self, cid, *, fresh=False):
        return self.markets[cid]

    def get_book(self, token_id):
        return OrderBook(bids=(BookLevel(0.40, 100),), asks=(BookLevel(0.50, 100),))


def make_ledger(tmp_path):
    path = tmp_path / "l.sqlite3"
    ledger = Ledger(path)
    with ledger._lock:
        for tok, cid in [("t_open", "c_open"), ("t_win", "c_win"),
                         ("t_lose", "c_lose"), ("t_exp", "c_exp")]:
            ledger._conn.execute(
                "INSERT INTO positions (token_id, condition_id, title, outcome, size,"
                " avg_cost, realized_pnl, updated_ts) VALUES (?,?,?,?,?,?,0,0)",
                (tok, cid, tok, "Yes", 10.0, 0.30),
            )
        ledger._conn.commit()
    ledger._conn.close()
    return str(path)


def test_values_each_status(tmp_path):
    path = make_ledger(tmp_path)
    rows = mtm.read_positions(path)
    clob = FakeClob()
    by_tok = {r["token_id"]: mtm.value_position(r, clob, time.time()) for r in rows}
    assert by_tok["t_open"].status == "open"
    assert by_tok["t_open"].upnl_bid == pytest.approx(10 * (0.40 - 0.30))
    assert by_tok["t_open"].upnl_mid == pytest.approx(10 * (0.45 - 0.30))
    assert by_tok["t_win"].status == "resolved_win"
    assert by_tok["t_win"].upnl_mid == pytest.approx(7.0)
    assert by_tok["t_lose"].status == "resolved_loss"
    assert by_tok["t_lose"].upnl_bid == pytest.approx(-3.0)
    assert by_tok["t_exp"].status == "expired_unresolved"


def test_ledger_opened_read_only(tmp_path):
    path = make_ledger(tmp_path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM positions")
    conn.close()
    assert len(mtm.read_positions(path)) == 4
