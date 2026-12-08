"""长线敞口上限：距结算很远的持仓单独封顶，不挤占短线机会。"""

import sqlite3
import time

import pytest

from polycopycat.engine.clob import MarketInfo
from polycopycat.engine.config import ConfigError, RiskConfig
from polycopycat.engine.ledger import Ledger
from polycopycat.engine.risk import RiskGate
from polycopycat.engine.signals import OrderIntent

DAY = 86400


@pytest.fixture
def ledger():
    ledger = Ledger(":memory:")
    yield ledger
    ledger.close()


def market(end_ts=0.0, cond="0xcond"):
    return MarketInfo(
        condition_id=cond, tick_size=0.01, min_size=5.0,
        neg_risk=False, accepting_orders=True, closed=False, end_ts=end_ts,
    )


def intent(*, token="tok1", cond="0xcond", size=100.0, limit=0.5, end_ts=0.0, side="BUY"):
    return OrderIntent(
        token_id=token, condition_id=cond, side=side, limit_price=limit,
        size=size, ref_price=limit, neg_risk=False, title="T", outcome="Yes",
        end_ts=end_ts,
    )


def fill(ledger, **kwargs):
    it = intent(**kwargs)
    ledger.record_order(1, it, mode="paper", status="filled",
                        filled_size=it.size, avg_price=it.limit_price)


def gate(ledger, cap=100.0, days=30.0):
    cfg = RiskConfig(
        kill_switch_file="", max_market_exposure_usdc=None, max_total_exposure_usdc=None,
        daily_max_loss_usdc=None, max_long_horizon_exposure_usdc=cap,
        long_horizon_exposure_days=days,
    )
    return RiskGate(cfg, ledger)


def test_config_defaults_and_validation():
    cfg = RiskConfig()
    assert cfg.max_long_horizon_exposure_usdc is None
    assert cfg.long_horizon_exposure_days == 30.0
    with pytest.raises(ConfigError):
        RiskConfig(long_horizon_exposure_days=0)
    with pytest.raises(ConfigError):
        RiskConfig(max_long_horizon_exposure_usdc=-5)


def test_long_horizon_buy_blocked_over_cap(ledger):
    far = time.time() + 400 * DAY
    fill(ledger, token="old", cond="0xold", size=160, end_ts=far)  # 长线已有 $80
    g = gate(ledger, cap=100.0)
    ok, _ = g.check(intent(size=30, end_ts=far), market(end_ts=far))  # 80+15 <= 100
    assert ok
    ok, reason = g.check(intent(size=60, end_ts=far), market(end_ts=far))  # 80+30 > 100
    assert not ok
    assert "长线敞口（距结算≥30天）" in reason and "$110.00" in reason and "$100.00" in reason


def test_short_horizon_buy_passes_when_long_over_cap(ledger):
    far = time.time() + 400 * DAY
    fill(ledger, token="old", cond="0xold", size=400, end_ts=far)  # 长线 $200，远超上限
    g = gate(ledger, cap=100.0)
    soon = time.time() + 3 * DAY
    assert g.check(intent(size=60, end_ts=soon), market(end_ts=soon))[0]
    # 结束时间未知的市场按短线放行
    assert g.check(intent(size=60), market(end_ts=0.0))[0]
    # 卖出不受影响
    assert g.check(intent(side="SELL", token="old", cond="0xold", size=60, end_ts=far),
                   market(end_ts=far, cond="0xold"))[0]


def test_disabled_does_not_block(ledger):
    far = time.time() + 400 * DAY
    fill(ledger, token="old", cond="0xold", size=4000, end_ts=far)
    cfg = RiskConfig(kill_switch_file="", max_market_exposure_usdc=None,
                     max_total_exposure_usdc=None, daily_max_loss_usdc=None)
    ok, reason = RiskGate(cfg, ledger).check(intent(size=60, end_ts=far), market(end_ts=far))
    assert ok, reason


def test_unknown_end_ts_positions_not_counted(ledger):
    now = time.time()
    fill(ledger, token="unknown", cond="0xa", size=400)                    # end_ts=0
    fill(ledger, token="short", cond="0xb", size=400, end_ts=now + 5 * DAY)
    fill(ledger, token="long", cond="0xc", size=100, end_ts=now + 90 * DAY)
    assert ledger.long_horizon_cost(now + 30 * DAY) == pytest.approx(50.0)
    far = now + 400 * DAY
    # 只有 $50 计入长线：再开 $40 长线仓仍在 $100 上限内
    assert gate(ledger, cap=100.0).check(intent(size=80, end_ts=far), market(end_ts=far))[0]


def test_buy_fill_records_end_ts_and_keeps_it_on_sell(ledger):
    far = time.time() + 400 * DAY
    fill(ledger, size=100, end_ts=far)
    fill(ledger, size=20, side="SELL")  # 卖出 intent 不带 end_ts，不应清掉已知值
    assert ledger.long_horizon_cost(time.time() + 30 * DAY) == pytest.approx(40.0)


def test_old_ledger_without_end_ts_column_opens(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE positions (
            token_id TEXT PRIMARY KEY, condition_id TEXT NOT NULL, title TEXT, outcome TEXT,
            size REAL NOT NULL, avg_cost REAL NOT NULL,
            realized_pnl REAL NOT NULL DEFAULT 0, updated_ts REAL NOT NULL)"""
    )
    conn.execute("INSERT INTO positions VALUES ('tok1','0xcond','T','Yes',100,0.5,0,1)")
    conn.commit()
    conn.close()

    ledger = Ledger(path)
    try:
        cols = {r["name"] for r in ledger._conn.execute("PRAGMA table_info(positions)")}
        assert "end_ts" in cols
        assert ledger.total_cost() == pytest.approx(50.0)
        assert ledger.long_horizon_cost(0.0) == 0.0  # 老行 end_ts=0，不算长线
        assert ledger.backfill_position_end_ts("tok1", time.time() + 100 * DAY)
        assert ledger.long_horizon_cost(time.time()) == pytest.approx(50.0)
    finally:
        ledger.close()
    Ledger(path).close()  # 再开一次：迁移幂等


def test_backfill_only_fills_zero(ledger):
    fill(ledger, size=100)
    assert not ledger.backfill_position_end_ts("tok1", 0.0)
    assert ledger.backfill_position_end_ts("tok1", 2000.0)
    assert not ledger.backfill_position_end_ts("tok1", 3000.0)  # 已有值不覆盖
    assert ledger.long_horizon_cost(2000.0) == pytest.approx(50.0)
    assert ledger.long_horizon_cost(2500.0) == 0.0


def test_settle_check_backfills_end_ts():
    from tests.test_engine_m3 import make_rig, seed_position

    engine, ledger, _, clob = make_rig()
    seed_position(engine, ledger)  # FakeClob 市场 end_ts=0 → 持仓 end_ts=0
    assert ledger.long_horizon_cost(0.0) == 0.0
    far = time.time() + 400 * DAY
    clob.market = market(end_ts=far)  # 结算检查拉到的新鲜市场带结束时间、尚未结算
    engine.reconcile_once()
    assert len(ledger.positions()) == 1
    assert ledger.long_horizon_cost(time.time() + 30 * DAY) == pytest.approx(
        ledger.total_cost())
    assert ledger.total_cost() > 0


def test_engine_buy_records_market_end_ts():
    """引擎构造 BUY intent 时从 MarketInfo.end_ts 填入，成交后持仓带上结束时间。"""
    from tests.test_engine_m3 import make_rig, seed_position

    engine, ledger, _, clob = make_rig()
    far = time.time() + 400 * DAY
    clob.market = market(end_ts=far)
    seed_position(engine, ledger)
    assert ledger.long_horizon_cost(time.time() + 30 * DAY) == pytest.approx(
        ledger.total_cost())
