"""2026-12-06 账本复盘的三处修复：
A. 同一笔成交经实时流与 Data API v2 轮询各来一次（时间戳差 1 秒、价格精度不同）被记成两条信号；
B. 实时流成交缺 conditionId/title，引擎拿空 id 查市场、被误判「缺少结束时间」；
C. 赛季级体育盘确实没有 end_date，期限闸一律拦掉。
"""

import sqlite3
import time

import pytest

from polycopycat.engine.clob import ClobError, MarketInfo
from polycopycat.engine.config import TargetConfig
from polycopycat.engine.ledger import Ledger
from polycopycat.engine.signals import Signal
from polycopycat.models import Trade
from polycopycat.watcher import TradeWatcher

from test_clob import FakeResponse, MARKET_RAW, make_client
from test_engine import ADDR, FakeClob, make_trade as engine_trade, rig, submit_sync  # noqa: F401

TX = "0xef9af0ebda7c1bccad82c4ce795e0ecffaced1856cd88bd25e3771594708fdce"
TOKEN = "38602618906925822644981296303435144636534164379541928069077493702076878104256"


def stream_copy(**kw):
    """实盘账本 #311 的形态：实时流（v1 camelCase，价格全精度）。"""
    base = dict(
        proxy_wallet=ADDR, side="BUY", asset=TOKEN, condition_id="0xcond",
        size=100.95, price=0.969436354637, timestamp=1796584689,
        title="Will Otzma Yehudit be in the next government?", transaction_hash=TX,
    )
    base.update(kw)
    return Trade(**base)


def poll_copy(**kw):
    """同一笔经 v2 轮询（#316）：时间戳早 1 秒、价格 10 位有效数字。"""
    return stream_copy(timestamp=1796584688, price=0.9694363546, **kw)


# ---- A. 模型层：同笔成交识别 ----

def test_same_fill_tolerates_timestamp_and_price_rounding():
    a, b = stream_copy(), poll_copy()
    assert a.key != b.key            # 旧的精确键认不出来（这就是 bug）
    assert a.fill_key == b.fill_key  # 新的成交身份键一致
    assert a.same_fill(b) and b.same_fill(a)


def test_same_fill_still_distinguishes_real_fills():
    a = stream_copy()
    assert not a.same_fill(stream_copy(size=50.0))           # 同笔交易拆出的不同成交
    assert not a.same_fill(stream_copy(price=0.95))           # 不同价位
    assert not a.same_fill(stream_copy(side="SELL"))
    assert not a.same_fill(stream_copy(asset="other"))
    assert not a.same_fill(stream_copy(transaction_hash="0xother"))


def test_empty_tx_hash_has_no_fill_key():
    a = stream_copy(transaction_hash="")
    assert a.fill_key == ""
    assert not a.same_fill(poll_copy(transaction_hash=""))   # 退回精确键


# ---- A. watcher 内存去重 ----

class OnePageClient:
    def __init__(self, page):
        self.page = page

    def get_trades(self, user, *, limit=100, **kwargs):
        return list(self.page)


def test_watcher_poll_copy_after_stream_is_deduped():
    client = OnePageClient([])
    seen = []
    watcher = TradeWatcher(client, [ADDR], on_trade=seen.append)
    watcher.poll_once()  # 基线（空）
    assert watcher.ingest(stream_copy()) is True
    client.page = [poll_copy()]
    assert watcher.poll_once() == []
    assert [t.source for t in seen] == ["stream"]


def test_watcher_stream_copy_after_poll_is_deduped():
    client = OnePageClient([])
    seen = []
    watcher = TradeWatcher(client, [ADDR], on_trade=seen.append)
    watcher.poll_once()
    client.page = [poll_copy()]
    assert len(watcher.poll_once()) == 1
    assert watcher.ingest(stream_copy()) is False
    assert [t.source for t in seen] == ["poll"]


def test_watcher_baseline_covers_drifted_stream_copy():
    """重启后基线轮询里已有的历史成交，实时流再推一次（时间戳漂移）也不重放。"""
    client = OnePageClient([poll_copy()])
    seen = []
    watcher = TradeWatcher(client, [ADDR], on_trade=seen.append)
    watcher.poll_once()
    assert watcher.ingest(stream_copy()) is False
    assert seen == []


# ---- A. 账本去重（含老账本迁移后的重启幂等）----

def _signal(trade):
    return Signal(trade=trade, target=TargetConfig(address=ADDR), received_at=time.time())


def test_ledger_dedups_drifted_copy():
    ledger = Ledger(":memory:")
    try:
        sid, fresh = ledger.record_signal(_signal(stream_copy(source="stream")))
        assert fresh
        sid2, fresh2 = ledger.record_signal(_signal(poll_copy(source="poll")))
        assert (sid2, fresh2) == (sid, False)
        # 同一笔交易里真正不同的成交照常落库
        _, fresh3 = ledger.record_signal(_signal(stream_copy(size=12.5)))
        assert fresh3
    finally:
        ledger.close()


def test_ledger_migration_backfills_fill_key_for_old_rows(tmp_path):
    """老账本（旧 trade_key 格式、无 fill_key 列）升级后：精确重放与漂移副本都认得出。"""
    db = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, trade_key TEXT UNIQUE NOT NULL,
            created_ts REAL NOT NULL, trade_ts INTEGER NOT NULL, target TEXT NOT NULL,
            condition_id TEXT NOT NULL, token_id TEXT NOT NULL, title TEXT, outcome TEXT,
            side TEXT NOT NULL, ref_price REAL NOT NULL, ref_size REAL NOT NULL,
            ref_notional REAL NOT NULL, status TEXT NOT NULL, detail TEXT DEFAULT '',
            source TEXT DEFAULT '');
    """)
    old = poll_copy()
    conn.execute(
        """INSERT INTO signals (trade_key, created_ts, trade_ts, target, condition_id,
           token_id, side, ref_price, ref_size, ref_notional, status, source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (repr(old.key), 1.0, old.timestamp, ADDR, "0xcond", TOKEN, "BUY",
         old.price, old.size, old.notional, "executed", "poll"),
    )
    conn.execute(
        """INSERT INTO signals (trade_key, created_ts, trade_ts, target, condition_id,
           token_id, side, ref_price, ref_size, ref_notional, status)
           VALUES ('garbage', 1, 1, ?, '', 'tok', 'BUY', 0.5, 1, 0.5, 'filtered')""",
        (ADDR,),
    )
    conn.commit()
    conn.close()

    ledger = Ledger(db)
    try:
        assert ledger.record_signal(_signal(old)) == (1, False)            # 精确重放
        assert ledger.record_signal(_signal(stream_copy())) == (1, False)  # 漂移副本
        assert ledger.record_signal(_signal(stream_copy(size=1.0)))[1] is True
    finally:
        ledger.close()
    # 二次打开不重复迁移、不报错
    Ledger(db).close()


def test_engine_executes_drifted_pair_once(rig):  # noqa: F811
    engine, ledger, _, _ = rig
    now = int(time.time())
    a = engine_trade(tx="0xdup", price=0.5, ts=now)
    b = Trade(**{**a.__dict__, "timestamp": now - 1, "price": 0.5000000001, "source": "poll"})
    target = engine._targets[ADDR]
    engine._process_batch([
        Signal(trade=a, target=target, received_at=time.time()),
        Signal(trade=b, target=target, received_at=time.time()),
    ])
    assert ledger.signal_counts() == {"executed": 1}
    assert len(ledger.recent_orders()) == 1


# ---- B. 实时流缺 conditionId ----

def test_clob_get_market_rejects_empty_condition_id():
    client, session = make_client([])
    with pytest.raises(ClobError):
        client.get_market("")
    assert session.requests == []


def test_clob_get_market_by_token():
    raw = {**MARKET_RAW, "tokens": [
        {"token_id": "tokY", "outcome": "Yes"}, {"token_id": "tokN", "outcome": "No"},
    ]}
    client, session = make_client([
        FakeResponse(payload={"condition_id": "0xcond", "primary_token_id": "tokY",
                              "secondary_token_id": "tokN"}),
        FakeResponse(payload=raw),
    ])
    market = client.get_market_by_token("tokN")
    assert market.condition_id == "0xcond" and market.question == "Will X happen?"
    assert market.outcome_for("tokN") == "No"
    assert session.requests[0][0] == "https://clob.test/markets-by-token/tokN"
    assert client.get_market_by_token("tokN") is market  # 走缓存
    assert len(session.requests) == 2


def test_clob_get_market_by_token_not_found():
    client, _ = make_client([FakeResponse(status_code=404, payload={"error": "market not found"})])
    with pytest.raises(ClobError):
        client.get_market_by_token("123")
    client2, s2 = make_client([])
    with pytest.raises(ClobError):
        client2.get_market_by_token("")
    assert s2.requests == []


class ResolvingClob(FakeClob):
    def __init__(self, fail=False):
        super().__init__()
        self.fail = fail
        self.market = MarketInfo(
            condition_id="0xcond", tick_size=0.01, min_size=5.0, neg_risk=False,
            accepting_orders=True, closed=False, question="Resolved Q?",
            outcomes=(("tok1", "Yes"),),
        )
        self.asked_cids = []

    def get_market(self, condition_id):
        self.asked_cids.append(condition_id)
        if not condition_id:
            raise AssertionError("不该用空 condition_id 查市场")
        return self.market

    def get_market_by_token(self, token_id):
        if self.fail:
            raise ClobError("market not found")
        return self.market


def test_engine_resolve_trade_fills_metadata(rig):  # noqa: F811
    engine, _, _, _ = rig
    engine._clob = ResolvingClob()
    bare = Trade(**{**engine_trade().__dict__, "condition_id": "", "title": "", "outcome": ""})
    resolved = engine.resolve_trade(bare)
    assert resolved.condition_id == "0xcond"
    assert resolved.title == "Resolved Q?" and resolved.outcome == "Yes"
    full = engine_trade()
    assert engine.resolve_trade(full) is full       # 元数据齐全不查网
    engine._clob = ResolvingClob(fail=True)
    assert engine.resolve_trade(bare) is None


def test_engine_empty_condition_id_resolved_by_token(rig):  # noqa: F811
    engine, ledger, _, _ = rig
    clob = ResolvingClob()
    engine._clob = clob
    bare = Trade(**{**engine_trade(tx="0xe1").__dict__, "condition_id": "", "title": ""})
    submit_sync(engine, bare)
    assert ledger.signal_counts() == {"executed": 1}
    assert "" not in clob.asked_cids


def test_engine_empty_condition_id_unresolvable_marked_distinctly(rig):  # noqa: F811
    engine, ledger, _, _ = rig
    clob = ResolvingClob(fail=True)
    engine._clob = clob
    bare = Trade(**{**engine_trade(tx="0xe2").__dict__, "condition_id": "", "title": ""})
    submit_sync(engine, bare)
    assert ledger.signal_counts() == {"error": 1}
    detail = ledger._conn.execute("SELECT detail FROM signals").fetchone()["detail"]
    assert "conditionId" in detail and "缺少结束时间" not in detail
    assert clob.asked_cids == []


def test_watcher_resolves_empty_condition_id_before_emitting():
    seen = []
    resolved_with = []

    def resolve(trade):
        resolved_with.append(trade)
        return Trade(**{**trade.__dict__, "condition_id": "0xcond", "title": "Q?"})

    watcher = TradeWatcher(OnePageClient([]), [ADDR], on_trade=seen.append, resolve=resolve)
    watcher.poll_once()
    assert watcher.ingest(stream_copy(condition_id="", title="")) is True
    assert seen[0].condition_id == "0xcond" and seen[0].source == "stream"
    # 有 conditionId 的成交不走反查
    watcher.ingest(stream_copy(transaction_hash="0xfull"))
    assert len(resolved_with) == 1


def test_watcher_defers_unresolvable_stream_trade_to_poll():
    """反查失败：实时流那份不记入已见、不上报，并催一次轮询；轮询那份照常上报。"""
    client = OnePageClient([])
    seen = []
    watcher = TradeWatcher(client, [ADDR], on_trade=seen.append, resolve=lambda t: None)
    watcher.poll_once()
    watcher._wake.clear()
    assert watcher.ingest(stream_copy(condition_id="", title="")) is False
    assert seen == []
    assert watcher._wake.is_set()  # 已催轮询
    client.page = [poll_copy()]
    emitted = watcher.poll_once()
    assert len(emitted) == 1 and emitted[0].source == "poll"


# ---- C. 赛季级体育盘没有 end_date ----

def _no_end_market(tags):
    return MarketInfo(
        condition_id="0xcond", tick_size=0.01, min_size=5.0, neg_risk=False,
        accepting_orders=True, closed=False, end_ts=0.0, tags=tuple(tags),
    )


def test_missing_end_date_with_safe_tags_passes_horizon_gate(rig):  # noqa: F811
    engine, ledger, _, clob = rig
    engine.config.filters.min_days_to_resolution = 3.0
    engine.config.filters.blocked_tags = ["games", "esports"]
    clob.market = _no_end_market(["Sports", "football", "CFB", "CFP", "NCAAF"])
    submit_sync(engine, engine_trade(tx="0xc1"))
    assert ledger.signal_counts() == {"executed": 1}


def test_missing_end_date_without_tags_still_blocked(rig):  # noqa: F811
    engine, ledger, _, clob = rig
    engine.config.filters.min_days_to_resolution = 3.0
    engine.config.filters.blocked_tags = ["games"]
    clob.market = _no_end_market([])
    submit_sync(engine, engine_trade(tx="0xc2"))
    assert ledger.signal_counts() == {"filtered": 1}
    detail = ledger._conn.execute("SELECT detail FROM signals").fetchone()["detail"]
    assert detail == "市场缺少结束时间元数据，按短周期保守不开新仓"


def test_missing_end_date_with_blocked_tag_still_blocked(rig):  # noqa: F811
    engine, ledger, _, clob = rig
    engine.config.filters.min_days_to_resolution = 3.0
    engine.config.filters.blocked_tags = ["games"]
    clob.market = _no_end_market(["Sports", "Games"])
    assert engine._resolution_horizon_reason(clob.market) == (
        "市场缺少结束时间元数据，按短周期保守不开新仓"
    )
    submit_sync(engine, engine_trade(tx="0xc3"))
    assert ledger.signal_counts() == {"filtered": 1}
