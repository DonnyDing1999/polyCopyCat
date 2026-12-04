import pytest
import requests

from polycopycat.data_api import (
    MAX_PAGE_LIMIT,
    DataApiClient,
    DataApiError,
    normalize_address,
)

ADDR = "0x" + "A" * 40


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, params=None, timeout=None):
        self.requests.append((url, dict(params or {})))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_client(responses, **kwargs):
    session = FakeSession(responses)
    kwargs.setdefault("backoff", 0.0)
    return DataApiClient("https://fake.test", session=session, **kwargs), session


def test_normalize_address():
    assert normalize_address(f"  {ADDR} ") == ADDR.lower()
    for bad in ["", "0x123", "not-an-address", "1" * 42]:
        with pytest.raises(ValueError):
            normalize_address(bad)


def test_get_trades_builds_params_and_parses():
    payload = [{"proxyWallet": ADDR, "side": "BUY", "size": 5, "price": 0.5,
                "timestamp": 100, "transactionHash": "0x1"}]
    client, session = make_client([FakeResponse(payload=payload)])
    trades = client.get_trades(ADDR, limit=7, taker_only=True)

    url, params = session.requests[0]
    assert url == "https://fake.test/v2/trades"
    assert params["user"] == ADDR.lower()
    assert params["limit"] == 7
    assert params["taker_only"] == "true"
    assert "offset" not in params   # v2 带 offset 直接 400
    assert len(trades) == 1 and trades[0].size == 5.0


def test_get_trades_clamps_limit():
    client, session = make_client([FakeResponse(payload=[])])
    client.get_trades(ADDR, limit=99999)
    assert session.requests[0][1]["limit"] == MAX_PAGE_LIMIT


def test_get_trades_rejects_bad_address():
    client, session = make_client([FakeResponse(payload=[])])
    with pytest.raises(ValueError):
        client.get_trades("0xzz")
    assert not session.requests


def test_retries_on_server_error_then_succeeds():
    client, session = make_client(
        [FakeResponse(status_code=500),
         requests.ConnectionError("boom"),
         FakeResponse(payload=[])]
    )
    assert client.get_trades(ADDR) == []
    assert len(session.requests) == 3


def test_raises_after_exhausting_retries():
    client, _ = make_client(
        [FakeResponse(status_code=503)] * 3, max_retries=3
    )
    with pytest.raises(DataApiError):
        client.get_trades(ADDR)


def test_non_list_payload_raises():
    client, _ = make_client([FakeResponse(payload={"error": "nope"})])
    with pytest.raises(DataApiError):
        client.get_trades(ADDR)


def test_client_error_is_not_retried():
    client, session = make_client([FakeResponse(status_code=404, payload={})])
    with pytest.raises(DataApiError):
        client.get_trades(ADDR)
    assert len(session.requests) == 1


def test_get_positions_builds_params_and_parses():
    payload = [{
        "proxyWallet": ADDR, "asset": "tok1", "conditionId": "0xcond",
        "size": "120.5", "avgPrice": 0.42, "curPrice": "0.55",
        "realizedPnl": "3.2", "redeemable": True,
        "title": "Will X happen?", "outcome": "Yes",
    }]
    client, session = make_client([FakeResponse(payload=payload)])
    positions = client.get_positions(ADDR)

    url, params = session.requests[0]
    assert url == "https://fake.test/v2/positions"
    assert params["user"] == ADDR.lower()
    assert len(positions) == 1
    p = positions[0]
    assert p.size == 120.5 and p.avg_price == 0.42
    assert p.redeemable is True and p.outcome == "Yes"


def test_get_positions_non_list_raises():
    client, _ = make_client([FakeResponse(payload={"error": "x"})])
    with pytest.raises(DataApiError):
        client.get_positions(ADDR)


# ---- Data API v2：{data, pagination} 包壳、snake_case 字段、cursor 翻页 ----

def _envelope(rows, next_cursor=None):
    return {"data": rows, "pagination": {
        "limit": len(rows), "offset": 0,
        "has_more": next_cursor is not None, "next_cursor": next_cursor,
    }}


def test_v2_trades_envelope_and_snake_case_fields():
    row = {
        "proxy_wallet": ADDR, "side": "BUY", "token_id": "tok9",
        "condition_id": "0xcond", "size": 5.2, "price": 0.46, "timestamp": 1796402979,
        "title": "T", "slug": "s", "event_slug": "ev", "outcome": "Down",
        "outcome_index": 1, "name": "", "pseudonym": "Swift",
        "transaction_hash": "0xabc",
    }
    client, session = make_client([FakeResponse(payload=_envelope([row]))])
    (trade,) = client.get_trades(ADDR, limit=1, market="0xcond")

    params = session.requests[0][1]
    assert params["condition"] == "0xcond" and "market" not in params
    assert trade.proxy_wallet == ADDR.lower()
    assert trade.asset == "tok9" and trade.condition_id == "0xcond"
    assert trade.event_slug == "ev" and trade.outcome_index == 1
    assert trade.transaction_hash == "0xabc" and trade.trader_name == "Swift"


def test_v2_positions_renamed_fields():
    row = {
        "proxy_wallet": ADDR, "token_id": "tok1", "condition_id": "0xcond",
        "current_size": 10.0, "total_size": 99.0, "avg_price": 0.4,
        "current_price": 0.55, "realized_pnl": 3.2, "redeemable": True,
        "title": "Q", "outcome": "Yes", "event_slug": "ev",
    }
    client, _ = make_client([FakeResponse(payload=_envelope([row]))])
    (p,) = client.get_positions(ADDR)
    assert p.asset == "tok1" and p.size == 10.0   # current_size，不是 total_size
    assert p.avg_price == 0.4 and p.cur_price == 0.55 and p.realized_pnl == 3.2
    assert p.redeemable is True and p.event_slug == "ev"


def test_v2_null_data_is_empty_not_error():
    client, _ = make_client([FakeResponse(payload={"data": None, "pagination": {}})])
    assert client.get_trades(ADDR) == []


def test_v2_offset_walks_cursor_and_resends_filters():
    rows = [{"proxy_wallet": ADDR, "side": "BUY", "size": i, "price": 0.5,
             "timestamp": i, "transaction_hash": f"0x{i}"} for i in range(5)]
    client, session = make_client([
        FakeResponse(payload=_envelope(rows[:2], next_cursor="c1")),   # 短页但未到底
        FakeResponse(payload=_envelope(rows[2:5], next_cursor="c2")),
    ])
    trades = client.get_trades(ADDR, limit=2, offset=2, side="buy")

    assert [t.size for t in trades] == [2.0, 3.0]
    first, second = (params for _, params in session.requests)
    assert first["limit"] == 4 and "cursor" not in first and "offset" not in first
    assert second["cursor"] == "c1" and "limit" not in second
    for params in (first, second):   # 过滤条件每页原样重发
        assert params["user"] == ADDR.lower() and params["side"] == "BUY"


def test_v2_stops_when_cursor_is_null():
    client, session = make_client([FakeResponse(payload=_envelope([], next_cursor=None))])
    assert client.get_recent_trades(limit=500, offset=500) == []
    assert len(session.requests) == 1


def test_ping_uses_v2_path():
    client, session = make_client([FakeResponse(payload=_envelope([]))])
    assert client.ping() == (True, "可达")
    assert session.requests[0][0] == "https://fake.test/v2/trades"
