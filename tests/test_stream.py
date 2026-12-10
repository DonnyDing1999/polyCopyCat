import json

import pytest

from polycopycat.models import Trade
from polycopycat.stream import TradeStream

A1 = "0x" + "a" * 40
A2 = "0x" + "b" * 40


def make_stream(addresses=None, **kwargs):
    return TradeStream(addresses or [A1], on_trade=lambda t: None, **kwargs)


def payload(wallet=A1, tx="0x1"):
    return {
        "proxyWallet": wallet, "side": "BUY", "size": 1, "price": 0.5,
        "timestamp": 100, "transactionHash": tx,
    }


def wrap(p):
    return json.dumps({"topic": "activity", "type": "trades", "payload": p})


def test_extracts_trade_from_activity_message():
    trades = make_stream()._extract_trades(wrap(payload()))
    assert len(trades) == 1 and isinstance(trades[0], Trade)
    assert trades[0].proxy_wallet == A1


def test_extracts_from_list_payload_and_list_message():
    stream = make_stream()
    raw = json.dumps([
        {"topic": "activity", "type": "trades",
         "payload": [payload(tx="0x1"), payload(tx="0x2")]},
    ])
    assert [t.transaction_hash for t in stream._extract_trades(raw)] == ["0x1", "0x2"]


def test_bare_trade_dict_is_accepted():
    assert len(make_stream()._extract_trades(json.dumps(payload()))) == 1


def test_ignores_pings_garbage_and_other_topics():
    stream = make_stream()
    assert stream._extract_trades("pong") == []
    assert stream._extract_trades("PING") == []
    assert stream._extract_trades(b"") == []
    assert stream._extract_trades("not json{{") == []
    assert stream._extract_trades(
        json.dumps({"topic": "comments", "type": "comment_created", "payload": payload()})
    ) == []
    assert stream._extract_trades(
        json.dumps({"topic": "activity", "type": "orders_matched", "payload": payload()})
    ) == []


def test_filters_unwatched_addresses():
    assert make_stream([A1])._extract_trades(wrap(payload(wallet=A2))) == []


def test_requires_addresses():
    with pytest.raises(ValueError):
        TradeStream([], on_trade=lambda t: None)


def test_backoff_grows_and_caps():
    stream = make_stream(max_backoff=8.0)
    assert [stream._next_backoff() for _ in range(5)] == [1.0, 2.0, 4.0, 8.0, 8.0]


def test_proto_ping_defaults_tightened():
    s = make_stream()
    assert s.proto_ping_interval == 10.0 and s.proto_ping_timeout == 5.0
    s2 = make_stream(proto_ping_interval=20, proto_ping_timeout=10)
    assert s2.proto_ping_interval == 20.0 and s2.proto_ping_timeout == 10.0


def test_add_address_extends_client_filter():
    s = make_stream([A1])
    assert not s._extract_trades(wrap(payload(wallet=A2, tx="0x9")))
    assert s.add_address(A2) is True
    assert s.add_address(A2) is False
    trades = s._extract_trades(wrap(payload(wallet=A2, tx="0x9")))
    assert len(trades) == 1 and trades[0].proxy_wallet == A2


# ---- 静默看门狗：连接没断、ping 正常，但不再推任何成交 ----


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeSock:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


class FakeApp:
    """WebSocketApp 替身：只模拟看门狗用得到的 keep_running / sock / send。"""

    def __init__(self):
        self.keep_running = True
        self.sock = FakeSock()
        self.sent = []

    def send(self, data):
        self.sent.append(data)


def stale_stream(stale_s=30, on_gap=None, clock=None, **kwargs):
    clock = clock or FakeClock()
    stream = TradeStream(
        [A1], on_trade=lambda t: None, on_gap=on_gap,
        stream_stale_s=stale_s, clock=clock, **kwargs,
    )
    # 单测里不起后台 ping/看门狗线程，由测试直接驱动 _check_stale
    stream._spawn_helpers = lambda app: None
    return stream, clock


def connect(stream):
    app = FakeApp()
    stream._app = app
    stream._handle_open(app)
    return app


def test_stale_triggers_forced_reconnect_and_gap_poll(caplog):
    gaps = []
    stream, clock = stale_stream(30, on_gap=lambda: gaps.append(1))
    app = connect(stream)
    stream._handle_message(app, wrap(payload(wallet=A2)))  # 非目标成交也算数据
    clock.advance(29)
    assert stream._check_stale(app) is False and not app.sock.aborted
    clock.advance(2)
    with caplog.at_level("WARNING", logger="polycopycat.stream"):
        assert stream._check_stale(app) is True
    assert app.sock.aborted and app.keep_running is False
    assert "静默" in caplog.text and "31" in caplog.text
    assert gaps == []
    # run_forever 返回后 _run 会新建连接；重连成功即触发对账轮询
    app2 = connect(stream)
    assert gaps == [1]
    assert app2 is not app


def test_continuous_messages_never_trigger():
    stream, clock = stale_stream(30)
    app = connect(stream)
    for i in range(100):  # 1000 秒里每 10 秒一条全站成交
        clock.advance(10)
        stream._handle_message(app, wrap(payload(wallet=A2, tx=f"0x{i}")))
        assert stream._check_stale(app) is False
    assert not app.sock.aborted and app.keep_running


def test_pong_and_heartbeat_text_do_not_count_as_data():
    stream, clock = stale_stream(30)
    app = connect(stream)
    for _ in range(4):
        clock.advance(10)
        stream._handle_message(app, "pong")
        stream._handle_message(app, "PING")
        stream._handle_message(app, "")
    assert stream._check_stale(app) is True
    assert app.sock.aborted


def test_stale_counts_from_connect_even_without_first_message():
    stream, clock = stale_stream(30)
    app = connect(stream)
    clock.advance(30.5)
    assert stream._check_stale(app) is True


def test_stale_disabled_by_none_or_zero():
    for value in (None, 0):
        stream, clock = stale_stream(value)
        app = connect(stream)
        clock.advance(100000)
        assert stream._check_stale(app) is False
        assert not app.sock.aborted and app.keep_running


def test_timer_resets_after_reconnect():
    stream, clock = stale_stream(30)
    app = connect(stream)
    clock.advance(31)
    assert stream._check_stale(app) is True
    clock.advance(1)  # 退避等待
    app2 = connect(stream)
    clock.advance(29)
    assert stream._check_stale(app2) is False  # 新连接从连上时刻重新计时，不连环重连
    clock.advance(2)
    assert stream._check_stale(app2) is True


def test_old_connection_watchdog_is_inert():
    """旧连接的看门狗（线程可能还没退出）不能误杀新连接。"""
    stream, clock = stale_stream(30)
    old = connect(stream)
    clock.advance(31)
    assert stream._check_stale(old) is True
    new = connect(stream)
    clock.advance(31)
    assert stream._check_stale(old) is False
    assert not new.sock.aborted


def test_repeated_stale_reconnects_keep_backoff_growing():
    stream, clock = stale_stream(30, max_backoff=8.0)
    delays = []
    for _ in range(5):
        app = connect(stream)
        clock.advance(31)
        assert stream._check_stale(app) is True
        delays.append(stream._next_backoff())
    assert delays == [1.0, 2.0, 4.0, 8.0, 8.0]
    # 新连接真正收到数据后退避归位
    app = connect(stream)
    stream._handle_message(app, wrap(payload(wallet=A2)))
    assert stream._next_backoff() == 1.0


def test_clean_reconnect_still_resets_backoff():
    stream, _clock = stale_stream(30)
    stream._next_backoff()
    stream._next_backoff()
    connect(stream)
    assert stream._next_backoff() == 1.0


def test_stale_s_validation():
    assert stale_stream(None)[0].stream_stale_s is None
    assert stale_stream(0)[0].stream_stale_s is None
    assert stale_stream(30)[0].stream_stale_s == 30.0
    with pytest.raises(ValueError):
        stale_stream(-1)


def test_watchdog_thread_reconnects_end_to_end(monkeypatch):
    """真实跑 _run 循环 + 看门狗线程（假连接、假时钟，不连网）。"""
    import threading

    from polycopycat import stream as stream_mod

    apps = []
    gaps = threading.Event()

    class LoopApp(FakeApp):
        def __init__(self, url, on_open=None, on_message=None, on_error=None):
            super().__init__()
            self.on_open = on_open
            self.released = threading.Event()
            self.sock = self
            apps.append(self)

        def abort(self):
            self.released.set()

        def close(self):
            self.keep_running = False
            self.released.set()

        def run_forever(self, **_kw):
            self.on_open(self)
            self.released.wait(5)

    monkeypatch.setattr(stream_mod.websocket, "WebSocketApp", LoopApp)
    clock = FakeClock()
    s = TradeStream(
        [A1], on_trade=lambda t: None, on_gap=gaps.set,
        stream_stale_s=30, clock=clock, ping_interval=60,
    )
    s._stale_check_interval = 0.01
    s._backoff = 0.0
    monkeypatch.setattr(stream_mod, "_INITIAL_BACKOFF", 0.0)
    s.start()
    try:
        deadline = threading.Event()
        for _ in range(500):
            if apps:
                break
            deadline.wait(0.01)
        assert len(apps) == 1
        clock.advance(31)
        assert gaps.wait(5), "静默后应重连并触发 on_gap"
        assert len(apps) == 2 and apps[0].keep_running is False
        assert apps[1].keep_running is True
    finally:
        s.stop()


def test_cli_watch_stream_stale_flag():
    from polycopycat.cli import build_parser

    parser = build_parser()
    assert parser.parse_args(["watch", A1]).stream_stale == 30.0
    assert parser.parse_args(["watch", A1, "--stream-stale", "0"]).stream_stale is None
    assert parser.parse_args(["watch", A1, "--stream-stale", "60"]).stream_stale == 60.0
    for bad in ("2", "-1", "x"):
        with pytest.raises(SystemExit):
            parser.parse_args(["watch", A1, "--stream-stale", bad])
