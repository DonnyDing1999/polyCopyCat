import time

from polycopycat.models import Position, Trade
from polycopycat.scout.metrics import replay
from polycopycat.scout.score import (
    REASON_KEYS,
    ScoutConfig,
    evaluate,
    evaluate_health,
    wilson_lower_bound,
)

ADDR = "0x" + "a" * 40
NOW = 1_800_000_000
DAY = 86400


def tape_winner(n_markets=10, size=500, buy=0.40, sell=0.55):
    """跨多个市场、持仓两天、全部止盈的理想目标。"""
    tape = []
    for i in range(n_markets):
        base = NOW - (n_markets - i) * DAY
        tape.append(Trade(proxy_wallet=ADDR, side="BUY", asset=f"tok{i}",
                          condition_id=f"0xc{i}", size=size, price=buy,
                          timestamp=base, transaction_hash=f"0xb{i}"))
        tape.append(Trade(proxy_wallet=ADDR, side="SELL", asset=f"tok{i}",
                          condition_id=f"0xc{i}", size=size, price=sell,
                          timestamp=base + 2 * DAY if base + 2 * DAY < NOW else NOW - 3600,
                          transaction_hash=f"0xs{i}"))
    return tape


def test_winner_is_eligible_and_scored():
    stats = replay(ADDR, tape_winner())
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert verdict.eligible, verdict.reasons
    assert verdict.score > 50
    assert verdict.to_dict()["win_rate"] == 1.0


def test_small_sample_excluded():
    stats = replay(ADDR, tape_winner(n_markets=2))
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert not verdict.eligible
    assert any("样本不足" in r for r in verdict.reasons)


def test_small_notional_excluded():
    stats = replay(ADDR, tape_winner(size=5))
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert any("成交额太小" in r for r in verdict.reasons)


def test_inactive_excluded():
    old = [Trade(proxy_wallet=ADDR, side="BUY", asset="tok1", condition_id="0xc",
                 size=100, price=0.5, timestamp=NOW - 30 * DAY, transaction_hash="0x1")]
    stats = replay(ADDR, tape_winner()[:-1] + old)
    stats.last_ts = NOW - 30 * DAY
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert any("不活跃" in r for r in verdict.reasons)


def test_market_maker_excluded():
    tape = []
    for i in range(10):
        base = NOW - 3600 + i * 120
        tape.append(Trade(proxy_wallet=ADDR, side="BUY", asset="tok1", condition_id="0xc",
                          size=200, price=0.50, timestamp=base, transaction_hash=f"0xb{i}"))
        tape.append(Trade(proxy_wallet=ADDR, side="SELL", asset="tok1", condition_id="0xc",
                          size=200, price=0.505, timestamp=base + 20, transaction_hash=f"0xs{i}"))
    stats = replay(ADDR, tape)
    verdict = evaluate(stats, [], ScoutConfig(min_trades=10, min_notional_usdc=100), now=NOW)
    assert not verdict.eligible
    assert any("做市" in r for r in verdict.reasons)


def test_loser_excluded():
    stats = replay(ADDR, tape_winner(buy=0.55, sell=0.40))
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert any("亏损" in r for r in verdict.reasons)


def test_low_win_rate_excluded():
    # 5 胜 + 7 负 → 胜率 42%，低于 50% 阈值
    tape = tape_winner(n_markets=5, buy=0.40, sell=0.55) + tape_winner(
        n_markets=7, buy=0.55, sell=0.40
    )
    for i, t in enumerate(tape[10:]):  # 后 7 个市场换 id，避免与前 5 个混仓
        object.__setattr__(t, "asset", f"tokx{i // 2}")
        object.__setattr__(t, "condition_id", f"0xcx{i // 2}")
    stats = replay(ADDR, tape)
    assert stats.matched_sells == 12 and stats.wins == 5
    verdict = evaluate(stats, [], ScoutConfig(min_realized_pnl=-10_000), now=NOW)
    assert any("胜率过低" in r for r in verdict.reasons)


def test_structural_arb_win_rate_excluded():
    # 60 笔配对卖出、100% 胜率：人类做不到，是结构性套利的signature
    stats = replay(ADDR, tape_winner(n_markets=60))
    assert stats.matched_sells == 60 and stats.win_rate == 1.0
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert not verdict.eligible
    assert any("结构性套利" in r for r in verdict.reasons)


def test_dead_position_drag_excluded():
    # 持仓成本 $500，按市价浮亏 98% → 死仓/藏亏嫌疑
    positions = [Position(proxy_wallet=ADDR, asset="tok1", condition_id="0xc",
                          size=1000, avg_price=0.50, cur_price=0.01)]
    stats = replay(ADDR, tape_winner())
    verdict = evaluate(stats, positions, ScoutConfig(), now=NOW)
    assert not verdict.eligible
    assert any("死仓" in r for r in verdict.reasons)


def test_small_exposure_skips_drawdown_rule():
    # 持仓成本 $40 低于判定门槛，浮亏比例再高也不触发
    positions = [Position(proxy_wallet=ADDR, asset="tok1", condition_id="0xc",
                          size=100, avg_price=0.40, cur_price=0.01)]
    stats = replay(ADDR, tape_winner())
    verdict = evaluate(stats, positions, ScoutConfig(), now=NOW)
    assert verdict.eligible, verdict.reasons


def test_frequency_cap_tightened():
    # 每天 120 笔（>100）应被判为机器人
    tape = []
    for i in range(120):
        tape.append(Trade(proxy_wallet=ADDR, side="BUY", asset=f"t{i}",
                          condition_id=f"0xc{i}", size=100, price=0.5,
                          timestamp=NOW - 3600 + i * 20, transaction_hash=f"0x{i}"))
    stats = replay(ADDR, tape)
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert any("机器人" in r for r in verdict.reasons)


def test_buy_and_hold_excluded_by_judgeability_gate():
    # 纯买入持有：默认招聘口径下被可判性闸拦（零配对卖出，战绩无法自证）
    tape = [Trade(proxy_wallet=ADDR, side="BUY", asset=f"tok{i}", condition_id=f"0xc{i}",
                  size=300, price=0.5, timestamp=NOW - i * 3600, transaction_hash=f"0x{i}")
            for i in range(25)]
    stats = replay(ADDR, tape)
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert not verdict.eligible
    assert any("无法自证" in r for r in verdict.reasons)
    # 关掉可判性闸（考核口径同款）后才进入打分：纯买入胜率未知给中性偏低分
    scored = evaluate(stats, [], ScoutConfig(min_judgeable_sells=0), now=NOW)
    assert scored.eligible
    assert scored.to_dict()["win_rate"] is None


def test_positions_exposure_and_unrealized():
    positions = [Position(proxy_wallet=ADDR, asset="tok1", condition_id="0xc",
                          size=100, avg_price=0.40, cur_price=0.50)]
    stats = replay(ADDR, tape_winner())
    verdict = evaluate(stats, positions, ScoutConfig(), now=NOW)
    assert abs(verdict.exposure_usdc - 40.0) < 1e-9
    assert abs(verdict.unrealized_pnl - 10.0) < 1e-9


def test_fresh_activity_scores_higher_than_stale():
    stats = replay(ADDR, tape_winner())
    fresh = evaluate(stats, [], ScoutConfig(), now=stats.last_ts + 3600).score
    stale = evaluate(stats, [], ScoutConfig(max_inactive_days=30),
                     now=stats.last_ts + 6 * DAY).score
    assert fresh > stale


# ---- evaluate_health：试用期考核口径（活仓浮亏 + 窗口净盈亏，老死仓不追溯）----

def _pos(asset, size, avg, cur, wallet="0x" + "a" * 40):
    from polycopycat.models import Position
    return Position(proxy_wallet=wallet, asset=asset, condition_id="0xc",
                    size=size, avg_price=avg, cur_price=cur)


def _tape_with_assets(wallet, assets, n_per=12, notional_each=300.0):
    """给定资产列表造一条健康成交带（窗口内买过这些资产）。"""
    import time as _t
    now = int(_t.time())
    trades = []
    i = 0
    for asset in assets:
        for _ in range(n_per):
            trades.append(Trade(
                proxy_wallet=wallet, side="BUY", asset=asset, condition_id=f"0xc{asset}",
                size=notional_each * 2, price=0.5, timestamp=now - i * 1800,
                title="T", outcome="Yes", transaction_hash=f"0xh{i}",
            ))
            i += 1
    return trades


def test_health_old_corpses_not_counted():
    """老死仓（窗口内没买过的资产）不追溯——b5b3 案例。"""
    from polycopycat.scout.score import evaluate_health
    wallet = "0x" + "a" * 40
    tape = _tape_with_assets(wallet, ["live1", "live2"])
    stats = replay(wallet, tape)
    positions = [
        _pos("oldDead", 2000, 0.5, 0.0),   # $1000 老死仓，asset 不在窗口内
        _pos("live1", 100, 0.5, 0.48),     # 活仓小幅浮亏
    ]
    verdict = evaluate_health(stats, positions, tape, ScoutConfig())
    assert verdict.eligible, verdict.reasons


def test_health_recent_corpses_trigger_window_loss():
    """窗口内买入后归零 → 窗口净亏损 → 暂停——90c2 案例。"""
    from polycopycat.scout.score import evaluate_health
    wallet = "0x" + "a" * 40
    tape = _tape_with_assets(wallet, ["deadA", "deadB", "deadC"])
    stats = replay(wallet, tape)
    positions = [
        _pos("deadA", 1000, 0.5, 0.0),
        _pos("deadB", 800, 0.5, 0.0),
        _pos("deadC", 600, 0.5, 0.0),
    ]
    verdict = evaluate_health(stats, positions, tape, ScoutConfig())
    assert not verdict.eligible
    assert any("窗口净亏损" in r for r in verdict.reasons)


def test_health_recent_wins_offset_corpses():
    """窗口内也有未赎回赢仓，净额为正 → 不暂停。"""
    from polycopycat.scout.score import evaluate_health
    wallet = "0x" + "a" * 40
    tape = _tape_with_assets(wallet, ["dead1", "won1"])
    stats = replay(wallet, tape)
    positions = [
        _pos("dead1", 400, 0.5, 0.0),    # -$200
        _pos("won1", 600, 0.5, 1.0),     # +$300 未赎回
    ]
    verdict = evaluate_health(stats, positions, tape, ScoutConfig())
    assert verdict.eligible, verdict.reasons


def test_health_live_drawdown_still_pauses():
    """活仓被套超过阈值 → 暂停（规则保留）。"""
    from polycopycat.scout.score import evaluate_health
    wallet = "0x" + "a" * 40
    tape = _tape_with_assets(wallet, ["deep1"])
    stats = replay(wallet, tape)
    positions = [_pos("deep1", 2000, 0.5, 0.20)]  # 成本 $1000，浮亏 60%
    verdict = evaluate_health(stats, positions, tape, ScoutConfig())
    assert not verdict.eligible
    assert any("活仓浮亏" in r for r in verdict.reasons)


def test_health_small_corpse_sample_tolerated():
    """孤立一具小尸体（样本不足）不触发窗口亏损规则。"""
    from polycopycat.scout.score import evaluate_health
    wallet = "0x" + "a" * 40
    tape = _tape_with_assets(wallet, ["x1", "x2"])
    stats = replay(wallet, tape)   # 纯买入：matched_sells=0
    positions = [_pos("x1", 20, 0.5, 0.0)]  # 仅 -$10、1 个事件 < min_pnl_sample
    verdict = evaluate_health(stats, positions, tape, ScoutConfig())
    assert verdict.eligible, verdict.reasons


def test_health_base_exclusions_still_apply():
    """招聘版的其余排除（不活跃/频率等）在考核版照常生效。"""
    from polycopycat.scout.score import evaluate_health
    wallet = "0x" + "a" * 40
    verdict = evaluate_health(
        replay(wallet, []), [], [], ScoutConfig()
    )
    assert not verdict.eligible  # 空成交带 → 样本不足


# ---- 跨场馆套利单腿指纹排除 ----

def _tape_high_close(wallet, n_win, sell_price, buy_price=0.5, markets=25):
    """造 n_win 笔「买入后高价平仓」的赢单，跨多个市场，胜率100%。"""
    import time as _t
    now = int(_t.time())
    trades = []
    for i in range(n_win):
        asset = f"tok{i}"; cond = f"0xc{i % markets}"
        trades.append(Trade(proxy_wallet=wallet, side="BUY", asset=asset, condition_id=cond,
                            size=200, price=buy_price, timestamp=now - i*7200 - 3600,
                            title="M", outcome="Yes", transaction_hash=f"0xb{i}"))
        trades.append(Trade(proxy_wallet=wallet, side="SELL", asset=asset, condition_id=cond,
                            size=200, price=sell_price, timestamp=now - i*7200,
                            title="M", outcome="Yes", transaction_hash=f"0xs{i}"))
    return trades


def test_arb_single_leg_excluded():
    """胜率100% + 全在0.95平仓 + 大样本 → 疑似套利单腿，排除。"""
    wallet = "0x" + "3" * 40
    stats = replay(wallet, _tape_high_close(wallet, 30, sell_price=0.95))
    assert stats.high_close_ratio == 1.0 and stats.win_rate == 1.0
    v = evaluate(stats, [], ScoutConfig())
    assert not v.eligible
    assert any("套利单腿" in r for r in v.reasons)


def test_directional_winner_not_flagged_as_arb():
    """真方向性赢家：胜率72%、卖价分散 → 不该被套利规则误杀。"""
    wallet = "0x" + "f" * 40
    import time as _t
    now = int(_t.time()); trades=[]
    # 40 笔：29 赢（卖价0.6-0.8）、11 亏（卖价0.3），胜率72%，高价平仓占比低
    for i in range(40):
        asset=f"t{i}"; cond=f"0xc{i%20}"; win = i % 10 < 7
        trades.append(Trade(proxy_wallet=wallet, side="BUY", asset=asset, condition_id=cond,
                            size=200, price=0.5, timestamp=now-i*7200-3600, title="M",
                            outcome="Yes", transaction_hash=f"0xb{i}"))
        trades.append(Trade(proxy_wallet=wallet, side="SELL", asset=asset, condition_id=cond,
                            size=200, price=(0.70 if win else 0.30), timestamp=now-i*7200,
                            title="M", outcome="Yes", transaction_hash=f"0xs{i}"))
    stats = replay(wallet, trades)
    assert stats.high_close_ratio == 0.0  # 卖价都<0.9
    v = evaluate(stats, [], ScoutConfig())
    assert not any("套利单腿" in r for r in v.reasons)  # 不被套利规则命中


def test_arb_rule_needs_sample():
    """样本不足（<arb_min_sample=10 配对卖出）时套利规则不触发，避免误杀小样本。

    arb_min_sample 已由 20 收紧到 10：用 9 笔（<10）验证阈下不触发；min_trades 降到 10
    让这条 18 笔的短带不被「样本不足」先行排除，从而干净地隔离套利规则本身。
    """
    wallet = "0x" + "7" * 40
    stats = replay(wallet, _tape_high_close(wallet, 9, sell_price=0.97))
    assert stats.win_rate == 1.0 and stats.high_close_ratio == 1.0 and stats.matched_sells == 9
    v = evaluate(stats, [], ScoutConfig(min_trades=10))
    assert v.eligible, v.reasons
    assert not any("套利单腿" in r for r in v.reasons)


def test_high_close_ratio_metric():
    wallet = "0x" + "9" * 40
    import time as _t
    now=int(_t.time())
    # 2 笔高价平仓 + 2 笔低价平仓 → ratio 0.5
    trades=[]
    for i,(sp) in enumerate([0.95,0.92,0.6,0.55]):
        trades.append(Trade(proxy_wallet=wallet,side="BUY",asset=f"t{i}",condition_id="0xc",
                            size=100,price=0.5,timestamp=now-i*100-50,title="M",outcome="Y",
                            transaction_hash=f"b{i}"))
        trades.append(Trade(proxy_wallet=wallet,side="SELL",asset=f"t{i}",condition_id="0xc",
                            size=100,price=sp,timestamp=now-i*100,title="M",outcome="Y",
                            transaction_hash=f"s{i}"))
    stats=replay(wallet,trades)
    assert stats.high_close_sells == 2 and stats.high_close_ratio == 0.5


# ---- 慢速做市/流动性提供排除 ----

def _tape_market_maker(wallet, n_tokens=15, cycles=3, spread=0.03):
    """做市：每个 token 反复买卖多轮，薄点差。"""
    import time as _t
    now=int(_t.time()); trades=[]; k=0
    for tk in range(n_tokens):
        asset=f"mm{tk}"; cond=f"0xmm{tk}"
        for cyc in range(cycles):
            trades.append(Trade(proxy_wallet=wallet,side="BUY",asset=asset,condition_id=cond,
                                size=200,price=0.50,timestamp=now-(k:=k+1)*300,title="M",
                                outcome="Y",transaction_hash=f"b{tk}_{cyc}"))
            trades.append(Trade(proxy_wallet=wallet,side="SELL",asset=asset,condition_id=cond,
                                size=200,price=0.50+spread,timestamp=now-(k:=k+1)*300,title="M",
                                outcome="Y",transaction_hash=f"s{tk}_{cyc}"))
    return trades


def test_slow_market_maker_excluded():
    """同一 token 反复双向循环、薄点差、慢速（持仓时长长）→ 做市排除。"""
    wallet="0x"+"e"*40
    # 拉大持仓间隔避免被 quick_flip 抓（证明是新规则抓的）
    stats=replay(wallet,_tape_market_maker(wallet,n_tokens=15,cycles=3,spread=0.03))
    assert stats.churn_notional_ratio > 0.9
    assert stats.median_two_side_spread is not None and stats.median_two_side_spread < 0.06
    v=evaluate(stats,[],ScoutConfig())
    assert not v.eligible
    assert any("慢速做市" in r for r in v.reasons)


def test_directional_with_wide_spread_not_mm():
    """双向成交但点差宽（真进出）→ 不判做市。"""
    wallet="0x"+"d"*40
    stats=replay(wallet,_tape_market_maker(wallet,n_tokens=15,cycles=3,spread=0.25))
    assert stats.churn_notional_ratio > 0.9   # 也在双向循环
    assert stats.median_two_side_spread > 0.06  # 但点差宽
    v=evaluate(stats,[],ScoutConfig())
    assert not any("慢速做市" in r for r in v.reasons)  # 点差宽不算做市


def test_single_roundtrip_not_mm():
    """每个 token 只买一次卖一次（非深度循环）→ 不算做市。"""
    wallet="0x"+"a"*40
    import time as _t
    now=int(_t.time()); trades=[]
    for i in range(50):
        trades.append(Trade(proxy_wallet=wallet,side="BUY",asset=f"t{i}",condition_id=f"c{i}",
                            size=100,price=0.5,timestamp=now-i*600-300,title="M",outcome="Y",
                            transaction_hash=f"b{i}"))
        trades.append(Trade(proxy_wallet=wallet,side="SELL",asset=f"t{i}",condition_id=f"c{i}",
                            size=100,price=0.55,timestamp=now-i*600,title="M",outcome="Y",
                            transaction_hash=f"s{i}"))
    stats=replay(wallet,trades)
    assert stats.churn_notional_ratio == 0.0   # 每 token 只买1卖1，无深度循环
    v=evaluate(stats,[],ScoutConfig())
    assert not any("慢速做市" in r for r in v.reasons)


def test_churn_metrics_computed():
    wallet="0x"+"b"*40
    stats=replay(wallet,_tape_market_maker(wallet,n_tokens=5,cycles=2,spread=0.02))
    assert 0.99 < stats.churn_notional_ratio <= 1.0
    assert abs(stats.median_two_side_spread - 0.02) < 1e-6


# ---- 打分 v2：Wilson 下界 ----

def test_wilson_lower_bound_known_values():
    # 标准 95%（z=1.96）已知值
    assert abs(wilson_lower_bound(10, 10) - 0.7225) < 1e-3
    assert abs(wilson_lower_bound(50, 100) - 0.4038) < 1e-3
    assert abs(wilson_lower_bound(90, 100) - 0.8256) < 1e-3
    assert wilson_lower_bound(0, 0) == 0.0
    assert wilson_lower_bound(0, 10) == 0.0  # 0 胜下界为 0


def test_wilson_lower_bound_penalizes_small_sample():
    # 同为 80% 胜率，样本越大下界越高（惩罚小样本运气户）
    assert wilson_lower_bound(8, 10) < wilson_lower_bound(80, 100)
    # 100% 但样本小 → 下界被压到 1 以下
    assert wilson_lower_bound(10, 10) < 1.0
    assert wilson_lower_bound(100, 100) > wilson_lower_bound(10, 10)


# ---- 打分 v2：各分量端点与权重（隔离单轴，delta 应等于该轴权重）----

def _axis_config():
    # 关掉持仓/套利排除，让各轴变体都能进入打分段做隔离对比
    return ScoutConfig(min_median_holding_s=0.0, max_win_rate_sample=10**9,
                       arb_min_sample=10**9)


def _axis_base():
    # 干净合格画像：40 市场、长持、盈利分散、无极端价买入
    return replay(ADDR, tape_winner(n_markets=40))


def test_roi_axis_endpoint_weight_30():
    cfg = _axis_config()
    lo = _axis_base(); lo.realized_pnl = 0.0                     # ROI 0 → 0 分
    hi = _axis_base(); hi.realized_pnl = hi.notional * 0.10      # ROI 0.10 → 拉满 30
    d = evaluate(hi, [], cfg, now=NOW).score - evaluate(lo, [], cfg, now=NOW).score
    assert abs(d - 30.0) < 0.15


def test_wilson_axis_endpoint_weight_20():
    cfg = _axis_config()
    lo = _axis_base(); lo.wins = 20   # 20/40=50% → Wilson 下界 ~0.35 < floor 0.5 → 0 分
    hi = _axis_base(); hi.wins = 40   # 40/40 → 下界 ~0.91 > target 0.8 → 拉满 20
    d = evaluate(hi, [], cfg, now=NOW).score - evaluate(lo, [], cfg, now=NOW).score
    assert abs(d - 20.0) < 0.15


def test_holding_axis_endpoints_and_log_interp():
    cfg = _axis_config()
    lo = _axis_base(); lo.median_holding_s = 1800.0    # ≤ floor → 0
    hi = _axis_base(); hi.median_holding_s = 86400.0   # ≥ target → 拉满 15
    mid = _axis_base(); mid.median_holding_s = (1800.0 * 86400.0) ** 0.5  # 几何中点
    s_lo = evaluate(lo, [], cfg, now=NOW).score
    s_hi = evaluate(hi, [], cfg, now=NOW).score
    s_mid = evaluate(mid, [], cfg, now=NOW).score
    assert abs((s_hi - s_lo) - 15.0) < 0.15
    # log10 插值：几何中点 ≈ 半程（7.5 分）
    assert abs((s_mid - s_lo) - 7.5) < 0.2


def test_extreme_axis_endpoint_weight_10():
    cfg = _axis_config()
    lo = _axis_base(); lo.buy_notional_extreme = lo.buy_notional_total * 0.50  # ≥ ceil → 0
    hi = _axis_base(); hi.buy_notional_extreme = hi.buy_notional_total * 0.10  # ≤ floor → 10
    d = evaluate(hi, [], cfg, now=NOW).score - evaluate(lo, [], cfg, now=NOW).score
    assert abs(d - 10.0) < 0.15


def test_consistency_axis_endpoint_weight_15():
    cfg = _axis_config()
    lo = _axis_base(); lo.sell_pnls = [80.0, 5.0, 5.0, 5.0, 5.0]   # top_win_share 0.8 → 0
    hi = _axis_base(); hi.sell_pnls = [20.0, 20.0, 20.0, 20.0, 20.0]  # 0.2 → 拉满 15
    d = evaluate(hi, [], cfg, now=NOW).score - evaluate(lo, [], cfg, now=NOW).score
    assert abs(d - 15.0) < 0.15


# ---- 打分 v2：速刷持仓时长闸（招聘 + 考核口径都生效）----

def _tape_speed(wallet, markets, hold_s=1800, buy=0.40, sell=0.55, n_win=None, size=500):
    """markets 个市场，每市场买后 hold_s 卖出；默认全赢。"""
    now = NOW
    n_win = markets if n_win is None else n_win
    tape = []
    for i in range(markets):
        base = now - (markets - i) * 4 * DAY
        sp = sell if i < n_win else buy - 0.10
        tape.append(Trade(proxy_wallet=wallet, side="BUY", asset=f"t{i}", condition_id=f"0xc{i}",
                          size=size, price=buy, timestamp=base, title="M", outcome="Yes",
                          transaction_hash=f"0xb{i}"))
        tape.append(Trade(proxy_wallet=wallet, side="SELL", asset=f"t{i}", condition_id=f"0xc{i}",
                          size=size, price=sp, timestamp=base + hold_s, title="M", outcome="Yes",
                          transaction_hash=f"0xs{i}"))
    return tape


def test_median_holding_gate_excludes_recruit_and_health():
    """持仓中位 30 分钟（<1h）+ 配对卖出≥5 → 招聘与考核口径都排除。"""
    wallet = "0x" + "5" * 40
    # 12 市场、持仓 1800s、10 赢 2 亏（胜率 83%，避开结构性套利/高胜率闸的干扰）
    tape = _tape_speed(wallet, 12, hold_s=1800, n_win=10)
    stats = replay(wallet, tape)
    assert stats.matched_sells == 12 and stats.median_holding_s == 1800.0
    v = evaluate(stats, [], ScoutConfig(), now=stats.last_ts)
    assert not v.eligible
    assert any("延迟复制" in r for r in v.reasons)
    # 考核口径不豁免此闸（evaluate_health 只覆盖死仓/盈亏/可判性三项）
    h = evaluate_health(stats, [], tape, ScoutConfig(), now=stats.last_ts)
    assert not h.eligible
    assert any("延迟复制" in r for r in h.reasons)


def test_median_holding_gate_needs_sample():
    """配对卖出不足 min_quick_sample（5）时不触发，避免误杀小样本。"""
    wallet = "0x" + "6" * 40
    tape = _tape_speed(wallet, 4, hold_s=600, size=800)  # 4 笔快速卖出（<5）
    stats = replay(wallet, tape)
    assert stats.matched_sells == 4
    v = evaluate(stats, [], ScoutConfig(min_trades=8), now=stats.last_ts)
    assert not any("延迟复制" in r for r in v.reasons)


# ---- 打分 v2：两个实证画像的分数对比（速刷户 vs 97.8h 长持户）----

def _tape_long_hold(wallet):
    """97.8h 长持、40 笔配对卖出、35 赢/5 亏（胜率 87.5%）、盈利分散、无极端价买入。"""
    hold = int(97.8 * 3600)
    tape = []
    for i in range(40):
        base = NOW - (40 - i) * 4 * DAY
        win = i < 35
        tape.append(Trade(proxy_wallet=wallet, side="BUY", asset=f"t{i}", condition_id=f"0xc{i}",
                          size=200, price=0.40, timestamp=base, title="M", outcome="Yes",
                          transaction_hash=f"0xb{i}"))
        tape.append(Trade(proxy_wallet=wallet, side="SELL", asset=f"t{i}", condition_id=f"0xc{i}",
                          size=200, price=(0.60 if win else 0.30), timestamp=base + hold,
                          title="M", outcome="Yes", transaction_hash=f"0xs{i}"))
    return tape


def test_speedrunner_excluded_longhold_ranks_above():
    long_w, speed_w = "0x" + "1" * 40, "0x" + "2" * 40
    long_stats = replay(long_w, _tape_long_hold(long_w))
    # 速刷户：19 笔、100% 胜率、持仓中位 0.5h（实证漏网画像）
    speed_stats = replay(speed_w, _tape_speed(speed_w, 19, hold_s=1800, size=200))
    assert speed_stats.matched_sells == 19 and speed_stats.win_rate == 1.0
    assert speed_stats.median_holding_s == 1800.0

    # 默认口径：速刷户被排除（持仓时长闸 + 结构性套利），长持户合格且高分
    lv = evaluate(long_stats, [], ScoutConfig(), now=long_stats.last_ts)
    sv = evaluate(speed_stats, [], ScoutConfig(), now=speed_stats.last_ts)
    assert lv.eligible and lv.score > 90        # 实测 95.9
    assert not sv.eligible
    assert any("延迟复制" in r for r in sv.reasons)
    assert any("结构性套利" in r for r in sv.reasons)

    # 即便强行关掉排除，长持户分数仍明显高于速刷户（差距来自持仓时长轴）
    lenient = ScoutConfig(min_median_holding_s=0.0, max_win_rate_sample=10**9,
                          arb_min_sample=10**9)
    ls = evaluate(long_stats, [], lenient, now=long_stats.last_ts).score
    ss = evaluate(speed_stats, [], lenient, now=speed_stats.last_ts).score
    assert ls > ss and (ls - ss) > 8            # 实测 95.9 vs 85.0


# ---- 可跟性预检（只在发现/招聘口径）----

def _followability_config(**kw):
    return ScoutConfig(unfollowable_title_patterns=["vs "], **kw)


def test_unfollowable_gate_boundary_at_default_threshold():
    """0.7 是「允许一半比赛盘一半长线的人进来」的分界：恰好 0.70 放行，0.71 排除。"""
    stats = replay(ADDR, tape_winner())
    stats.unfollowable_buy_ratio = 0.70
    assert evaluate(stats, [], _followability_config(), now=NOW).eligible

    stats.unfollowable_buy_ratio = 0.71
    verdict = evaluate(stats, [], _followability_config(), now=NOW)
    assert not verdict.eligible
    assert any("可跟信号不足" in r for r in verdict.reasons)


def test_unfollowable_gate_off_without_patterns():
    """没配 patterns（默认）= 闸关闭：占比再高也不排除。"""
    stats = replay(ADDR, tape_winner())
    stats.unfollowable_buy_ratio = 1.0
    assert evaluate(stats, [], ScoutConfig(), now=NOW).eligible


def test_unfollowable_gate_threshold_configurable():
    stats = replay(ADDR, tape_winner())
    stats.unfollowable_buy_ratio = 0.4
    assert evaluate(stats, [], _followability_config(), now=NOW).eligible
    assert not evaluate(
        stats, [], _followability_config(max_unfollowable_ratio=0.3), now=NOW
    ).eligible


def test_unfollowable_gate_not_applied_to_health():
    """考核口径不用这条：入口闸归入口，在跟目标的实际跟单率由零跟单率解聘管。"""
    tape = tape_winner()
    stats = replay(ADDR, tape)
    stats.unfollowable_buy_ratio = 1.0
    config = _followability_config()
    assert not evaluate(stats, [], config, now=NOW).eligible
    assert evaluate_health(stats, [], tape, config, now=NOW).eligible


# ---- 稳定规则键（reason_keys）：文案会变、键不变，引擎侧的巡检迟滞靠它跨轮比对 ----

def test_reason_keys_parallel_and_ordered_with_reasons():
    """每条排除都带一个键，与文案平行同序，且都在 REASON_KEYS 词表里。"""
    stats = replay(ADDR, tape_winner(n_markets=2, size=5))  # 样本/成交额/可判性三条
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert not verdict.eligible
    assert verdict.reason_keys == ["insufficient_sample", "low_notional", "judgeability"]
    assert len(verdict.reason_keys) == len(verdict.reasons)
    assert "样本不足" in verdict.reasons[0]
    assert "成交额太小" in verdict.reasons[1]
    assert "无法自证" in verdict.reasons[2]
    assert set(verdict.reason_keys) <= set(REASON_KEYS)


def test_reason_keys_empty_when_eligible_and_exposed_in_to_dict():
    stats = replay(ADDR, tape_winner())
    verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
    assert verdict.eligible and verdict.reason_keys == []
    assert verdict.to_dict()["reason_keys"] == []

    excluded = evaluate(replay(ADDR, tape_winner(n_markets=2)), [], ScoutConfig(), now=NOW)
    assert excluded.to_dict()["reason_keys"] == excluded.reason_keys


def test_every_recruit_rule_reports_its_key():
    """逐条造命中场景：招聘口径的每个键都真有规则会产出（词表不空挂、不写错名）。"""
    cases = {
        "insufficient_sample": replay(ADDR, tape_winner(n_markets=2)),
        "low_notional": replay(ADDR, tape_winner(size=5)),
        "inactive": _stats_inactive(),
        "quick_flip": replay(ADDR, _tape_market_maker(ADDR, n_tokens=3, cycles=3)),
        "median_holding": replay(ADDR, _tape_speed(ADDR, 12, hold_s=1800, n_win=10)),
        "slow_mm": replay(ADDR, _tape_market_maker(ADDR, n_tokens=15, cycles=3, spread=0.03)),
        "bot_frequency": _stats_bot(),
        "judgeability": replay(ADDR, tape_winner(n_markets=2)),
        "replay_loss": replay(ADDR, tape_winner(buy=0.55, sell=0.40)),
        "low_win_rate": _stats_low_win_rate(),
        "structural_win_rate": replay(ADDR, tape_winner(n_markets=60)),
        "arb_single_leg": replay(ADDR, _tape_high_close(ADDR, 30, sell_price=0.95)),
    }
    seen = set()
    for key, stats in cases.items():
        verdict = evaluate(stats, [], ScoutConfig(), now=NOW)
        assert key in verdict.reason_keys, (key, verdict.reasons)
        seen |= set(verdict.reason_keys)
    # 另两条要靠持仓/配置才触发
    dead = evaluate(
        replay(ADDR, tape_winner()),
        [_pos("tok1", 1000, 0.50, 0.01, wallet=ADDR)], ScoutConfig(), now=NOW,
    )
    assert "dead_drawdown" in dead.reason_keys
    unfollowable = replay(ADDR, tape_winner())
    unfollowable.unfollowable_buy_ratio = 1.0
    unfollowable_keys = evaluate(unfollowable, [], _followability_config(), now=NOW).reason_keys
    assert "unfollowable" in unfollowable_keys
    seen |= set(dead.reason_keys) | set(unfollowable_keys)
    # 招聘口径应该覆盖词表里除考核专属两条以外的全部键
    assert set(REASON_KEYS) - seen == {"live_drawdown", "window_loss"}
    assert seen <= set(REASON_KEYS)


def _stats_inactive():
    stats = replay(ADDR, tape_winner())
    stats.last_ts = NOW - 30 * DAY
    return stats


def _stats_bot():
    tape = [Trade(proxy_wallet=ADDR, side="BUY", asset=f"t{i}", condition_id=f"0xc{i}",
                  size=100, price=0.5, timestamp=NOW - 3600 + i * 20,
                  transaction_hash=f"0x{i}")
            for i in range(120)]
    return replay(ADDR, tape)


def _stats_low_win_rate():
    tape = tape_winner(n_markets=5, buy=0.40, sell=0.55) + tape_winner(
        n_markets=7, buy=0.55, sell=0.40
    )
    for i, t in enumerate(tape[10:]):
        object.__setattr__(t, "asset", f"tokx{i // 2}")
        object.__setattr__(t, "condition_id", f"0xcx{i // 2}")
    return replay(ADDR, tape)


# ---- 窗口净亏损的实质性下限（考核口径）：-$1.56 停掉主力目标的直接修复 ----

def _health_window_stats(wallet, assets=("d1", "d2", "d3")):
    tape = _tape_with_assets(wallet, list(assets))
    return replay(wallet, tape), tape


def test_window_loss_ignores_noise_below_threshold():
    """净亏 -$49 属噪声不触发，-$51 才触发（默认下限 $50）。"""
    wallet = "0x" + "a" * 40
    stats, tape = _health_window_stats(wallet)
    near = [_pos("d1", 30, 0.5, 0.0), _pos("d2", 30, 0.5, 0.0), _pos("d3", 38, 0.5, 0.0)]
    verdict = evaluate_health(stats, near, tape, ScoutConfig())
    assert verdict.eligible, verdict.reasons          # -$49：不动手

    over = near[:2] + [_pos("d3", 42, 0.5, 0.0)]      # -$51
    verdict = evaluate_health(stats, over, tape, ScoutConfig())
    assert not verdict.eligible
    assert verdict.reason_keys == ["window_loss"]
    assert any("窗口净亏损" in r for r in verdict.reasons)


def test_window_loss_threshold_configurable():
    wallet = "0x" + "a" * 40
    stats, tape = _health_window_stats(wallet)
    near = [_pos("d1", 30, 0.5, 0.0), _pos("d2", 30, 0.5, 0.0), _pos("d3", 38, 0.5, 0.0)]
    tight = evaluate_health(stats, near, tape, ScoutConfig(min_window_loss_usdc=10.0))
    assert not tight.eligible                          # 下限调到 $10 → -$49 就该停
    assert tight.reason_keys == ["window_loss"]
    loose = evaluate_health(stats, near, tape, ScoutConfig(min_window_loss_usdc=1000.0))
    assert loose.eligible, loose.reasons


def test_health_reason_keys_cover_base_and_health_rules():
    """考核口径既透传基础规则的键，也带自己追加的两条，且平行同序。"""
    wallet = "0x" + "a" * 40
    base = evaluate_health(replay(wallet, []), [], [], ScoutConfig())
    assert base.reason_keys == ["insufficient_sample", "low_notional", "inactive"]
    assert len(base.reason_keys) == len(base.reasons)

    tape = _tape_with_assets(wallet, ["deep1", "d1", "d2", "d3"])
    stats = replay(wallet, tape)
    positions = [
        _pos("deep1", 2000, 0.5, 0.2),   # 活仓成本 $1000、浮亏 60%
        _pos("d1", 200, 0.5, 0.0), _pos("d2", 200, 0.5, 0.0), _pos("d3", 200, 0.5, 0.0),
    ]
    verdict = evaluate_health(stats, positions, tape, ScoutConfig())
    assert verdict.reason_keys == ["live_drawdown", "window_loss"]
    assert "活仓浮亏" in verdict.reasons[0] and "窗口净亏损" in verdict.reasons[1]
    assert set(verdict.reason_keys) <= set(REASON_KEYS)
