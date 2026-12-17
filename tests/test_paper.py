from decimal import Decimal

import pytest

from god_help_tradebot import OrderSide, OrderStatus, OrderType, PaperBroker, Quote
from god_help_tradebot.broker import BrokerAdapter, CoverCheckFailed, OrderPreview, WebullSandboxBroker, WebullSdkSession
from god_help_tradebot.settings import load_webull_config


def test_buying_power_reads_unleveraged_usd_cash_from_webull_sandbox_balance():
    from types import SimpleNamespace

    # Field shape returned by the Webull sandbox for the M22A margin account (no `buying_power` key).
    asset = {"currency": "USD", "net_liquidation_value": "1085989.08", "cash_balance": "1085989.08",
             "option_buying_power": "1085989.08", "day_buying_power": "4343956.32",
             "overnight_buying_power": "2171978.16", "night_trading_buying_power": "1085989.08"}
    payload = {"total_asset_currency": "USD", "total_net_liquidation_value": "1085989.08",
               "total_cash_balance": "1085989.08", "account_currency_assets": [asset]}
    requested = []

    def balance(account_id):
        requested.append(account_id)
        return SimpleNamespace(status_code=200, json=lambda: payload)

    adapter = WebullSandboxBroker.__new__(WebullSandboxBroker)
    adapter._resolve_account_id = lambda: "margin-test"
    adapter.session = SimpleNamespace(trade_client=SimpleNamespace(
        account_v2=SimpleNamespace(get_account_balance=balance)
    ))
    assert adapter.get_buying_power() == Decimal("1085989.08")
    asset["buying_power"] = "0"
    assert adapter.get_buying_power() == Decimal("0")
    del asset["buying_power"], asset["cash_balance"]
    assert adapter.get_buying_power() is None
    assert requested == ["margin-test"] * 3


def quote(bid: float, ask: float, last: float) -> Quote:
    return Quote("TEST", Decimal(str(bid)), Decimal(str(ask)), Decimal(str(last)))


def test_market_entry_creates_virtual_position() -> None:
    broker = PaperBroker(1_000)
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)

    filled = broker.process_quote(quote(2.00, 2.01, 2.005))

    assert filled == [order]
    assert order.status is OrderStatus.FILLED
    assert order.fill_price == Decimal("2.01")
    assert broker.positions["TEST"].quantity == 10
    assert broker.cash == Decimal("979.90")


def test_target_fill_cancels_stop_and_records_pnl() -> None:
    broker = PaperBroker(1_000)
    broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    broker.process_quote(quote(2.00, 2.01, 2.005))
    stop, target = broker.submit_long_bracket("TEST", 10, 1.90, 2.30)

    filled = broker.process_quote(quote(2.30, 2.31, 2.30))

    assert filled == [target]
    assert target.status is OrderStatus.FILLED
    assert stop.status is OrderStatus.CANCELED
    assert broker.positions["TEST"].quantity == 0
    assert broker.realized_pnl == Decimal("2.90")


def test_stop_fill_cancels_target() -> None:
    broker = PaperBroker(1_000)
    broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    broker.process_quote(quote(2.00, 2.01, 2.005))
    stop, target = broker.submit_long_bracket("TEST", 10, 1.90, 2.30)

    filled = broker.process_quote(quote(1.89, 1.91, 1.89))

    assert filled == [stop]
    assert stop.status is OrderStatus.FILLED
    assert target.status is OrderStatus.CANCELED
    assert broker.realized_pnl == Decimal("-1.20")


def test_paper_broker_matches_adapter_contract() -> None:
    broker = PaperBroker(1_000)
    assert isinstance(broker, BrokerAdapter)

    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    broker.process_quote(quote(11.00, 11.05, 11.02))

    assert broker.get_position("TEST").quantity == 10
    assert broker.get_positions()["TEST"].quantity == 10
    assert broker.get_latest_quote("TEST").last == Decimal("11.02")

    open_order = broker.submit_order("TEST", OrderSide.SELL, 2, OrderType.LIMIT, limit_price=12.00)
    assert broker.cancel_order(open_order.order_id) is open_order
    assert open_order.status is OrderStatus.CANCELED


def test_webull_sandbox_adapter_is_safe_by_default() -> None:
    adapter = WebullSandboxBroker()
    assert adapter.sandbox_mode is True
    assert adapter.live_mode is False

    try:
        adapter.get_positions()
        raise AssertionError("WebullSandboxBroker should not fetch positions without a configured session")
    except RuntimeError:
        pass


def test_webull_preview_order_is_dry_run_only() -> None:
    adapter = WebullSandboxBroker()
    preview = adapter.preview_order("TEST", OrderSide.BUY, 5, OrderType.LIMIT, limit_price=12.25)

    assert isinstance(preview, OrderPreview)
    assert preview.dry_run is True
    assert preview.symbol == "TEST"
    assert preview.side is OrderSide.BUY
    assert preview.quantity == 5
    assert preview.limit_price == Decimal("12.25")


def test_load_webull_config_reads_dotenv_file(monkeypatch, tmp_path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("WEBULL_API_KEY=demo_key\nWEBULL_API_SECRET=demo_secret\nWEBULL_ACCOUNT_ID=abc123\n", encoding="utf-8")

    monkeypatch.delenv("WEBULL_API_KEY", raising=False)
    monkeypatch.delenv("WEBULL_API_SECRET", raising=False)
    monkeypatch.delenv("WEBULL_ACCOUNT_ID", raising=False)

    config = load_webull_config(env_file=env_path)

    assert config.api_key == "demo_key"
    assert config.api_secret == "demo_secret"
    assert config.account_id == "abc123"
    assert config.sandbox_mode is True
    assert config.live_mode is False


def test_webull_session_config_from_env_reads_dotenv_file(monkeypatch, tmp_path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("WEBULL_API_KEY=demo_key\nWEBULL_API_SECRET=demo_secret\nWEBULL_ACCOUNT_ID=abc123\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WEBULL_API_KEY", raising=False)
    monkeypatch.delenv("WEBULL_API_SECRET", raising=False)
    monkeypatch.delenv("WEBULL_ACCOUNT_ID", raising=False)

    config = WebullSandboxBroker.from_env().config

    assert config.api_key == "demo_key"
    assert config.api_secret == "demo_secret"
    assert config.account_id == "abc123"
    assert config.sandbox_mode is True
    assert config.live_mode is False


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _FakeMarketData:
    def __init__(self, payload, status_code: int = 200) -> None:
        self._payload = payload
        self._status_code = status_code

    def get_snapshot(self, symbols, category):
        return _FakeResponse(self._payload, self._status_code)


class _FakeDataClient:
    def __init__(self, payload, status_code: int = 200) -> None:
        self.market_data = _FakeMarketData(payload, status_code)


class _FakeAccountV2:
    def __init__(self, accounts=None, positions=None) -> None:
        self._accounts = accounts or []
        self._positions = positions or []
        self.requested_account_id = None

    def get_account_list(self):
        return _FakeResponse(self._accounts)

    def get_account_position(self, account_id):
        self.requested_account_id = account_id
        return _FakeResponse(self._positions)


class _FakeOrderV3:
    def __init__(self) -> None:
        self.placed = []
        self.modified = []
        self.previewed = []
        self.canceled = []
        self.details: dict[str, dict] = {}

    def preview_order(self, account_id, preview_orders, client_combo_order_id=None):
        self.previewed.append((account_id, preview_orders))
        return _FakeResponse({"data": [{"estimated_cost": "0.11"}]})

    def place_order(self, account_id, new_orders, client_combo_order_id=None):
        self.placed.append((account_id, new_orders))
        if client_combo_order_id:
            return _FakeResponse({"client_combo_order_id": client_combo_order_id, "combo_order_id": "remote"})
        return _FakeResponse({"client_order_id": new_orders[0]["client_order_id"]})

    def cancel_order(self, account_id, client_order_id):
        self.canceled.append((account_id, client_order_id))
        return _FakeResponse({"client_order_id": client_order_id})

    def replace_order(self, account_id, modify_orders):
        self.modified.append((account_id, modify_orders))
        return _FakeResponse({})

    def get_order_detail(self, account_id, client_order_id):
        record = self.details.get(client_order_id)
        orders = [{"client_order_id": client_order_id, **record}] if record is not None else []
        return _FakeResponse({"orders": orders})


class _FakeTradeClient:
    def __init__(self, account_v2, order_v3=None) -> None:
        self.account_v2 = account_v2
        self.order_v3 = order_v3 or _FakeOrderV3()


def _sdk_session(accounts=None, positions=None, quote_payload=None, account_id="cfg-1", quote_status: int = 200) -> WebullSdkSession:
    return WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts, positions)),
        data_client=_FakeDataClient(quote_payload or [], quote_status),
        account_id=account_id,
    )


def test_webull_quote_maps_snapshot_to_quote() -> None:
    session = _sdk_session(quote_payload=[{"symbol": "NIVF", "price": "0.1010", "bid": "0.10", "ask": "0.11"}])
    adapter = WebullSandboxBroker(session=session)

    result = adapter.get_latest_quote("nivf")

    assert result.symbol == "NIVF"
    assert result.last == Decimal("0.1010")
    assert result.bid == Decimal("0.10")
    assert result.ask == Decimal("0.11")
    # With a live session the adapter refetches every call; the cache is only an offline fallback.
    assert adapter._quote_cache["NIVF"] == result


def test_webull_quote_http_error_raises() -> None:
    session = _sdk_session(quote_payload={"error": "nope"}, quote_status=500)
    adapter = WebullSandboxBroker(session=session)

    try:
        adapter.get_latest_quote("NIVF")
        raise AssertionError("expected RuntimeError on non-200 response")
    except RuntimeError:
        pass


def test_webull_positions_map_from_sandbox() -> None:
    account_v2 = _FakeAccountV2(
        accounts=[{"account_id": "a1"}, {"account_id": "cfg-1"}],
        positions=[{"symbol": "NIVF", "quantity": "10", "cost_price": "0.25"}],
    )
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(account_v2),
        data_client=_FakeDataClient([]),
        account_id="cfg-1",
    )
    adapter = WebullSandboxBroker(session=session)

    positions = adapter.get_positions()

    assert account_v2.requested_account_id == "cfg-1"
    assert positions["NIVF"].quantity == 10
    assert positions["NIVF"].average_price == Decimal("0.25")
    assert adapter.get_position("OTHER") is None


@pytest.mark.parametrize("payload", [{}, None, [None], [{}], [{"symbol": "NIVF"}],
                                    [{"symbol": "NIVF", "quantity": "0.5"}],
                                    [{"symbol": "NIVF", "quantity": "NaN"}],
                                    [{"symbol": "NIVF", "quantity": "1"}, {"symbol": "NIVF", "quantity": "2"}]])
def test_webull_positions_reject_malformed_payloads(payload) -> None:
    account_v2 = _FakeAccountV2(accounts=[{"account_id": "cfg-1"}])
    account_v2.get_account_position = lambda account_id: _FakeResponse(payload)
    adapter = WebullSandboxBroker(session=WebullSdkSession(
        trade_client=_FakeTradeClient(account_v2), data_client=_FakeDataClient([]), account_id="cfg-1",
    ))
    with pytest.raises((RuntimeError, ValueError)):
        adapter.get_positions()


@pytest.mark.parametrize("account_type", ["CASH", "UNKNOWN", "MARGIN"])
def test_webull_shorting_requires_confirmed_margin_account(account_type):
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts=[{"account_id": "margin-test", "account_type": account_type}])),
        data_client=_FakeDataClient([]), account_id="margin-test",
    )
    adapter = WebullSandboxBroker(session=session)
    if account_type == "MARGIN":
        adapter.assert_margin_account()
    else:
        with pytest.raises(RuntimeError, match="MARGIN"):
            adapter.assert_margin_account()


def test_webull_positions_reject_stale_configured_account() -> None:
    account_v2 = _FakeAccountV2(accounts=[{"account_id": "sandbox-first"}], positions=[])
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(account_v2),
        data_client=_FakeDataClient([]),
        account_id="stale-config-id",
    )
    adapter = WebullSandboxBroker(session=session)

    with pytest.raises(RuntimeError, match="Configured Webull sandbox account ID"):
        adapter.get_positions()
    assert account_v2.requested_account_id is None


_SUFFIX_ACCOUNTS = [
    {"account_id": "id-aaaa-3CQB", "account_number": "5NN1AAAA", "account_type": "MARGIN"},
    {"account_id": "id-bbbb-0042", "account_number": "5MQ6M22A", "account_type": "MARGIN"},
]


def _suffix_adapter(configured, suffix, accounts=None):
    from god_help_tradebot.broker import WebullSessionConfig

    account_v2 = _FakeAccountV2(accounts=_SUFFIX_ACCOUNTS if accounts is None else accounts)
    return WebullSandboxBroker(
        session=WebullSdkSession(
            trade_client=_FakeTradeClient(account_v2), data_client=_FakeDataClient([]),
            account_id=configured, account_suffix=suffix,
        ),
        config=WebullSessionConfig(account_id=configured, account_suffix=suffix),
    )


def test_account_suffix_selects_the_matching_account_by_number_or_id() -> None:
    assert _suffix_adapter(None, "m22a")._resolve_account_id() == "id-bbbb-0042"
    assert _suffix_adapter(None, "3cqb")._resolve_account_id() == "id-aaaa-3CQB"
    assert _suffix_adapter("id-bbbb-0042", "M22A")._resolve_account_id() == "id-bbbb-0042"
    assert _suffix_adapter("", "M22A")._resolve_account_id() == "id-bbbb-0042"


@pytest.mark.parametrize("configured, suffix", [("id-aaaa-3CQB", "M22A"), (None, "ZZZZ"), (None, "A")])
def test_account_suffix_mismatch_blocks_the_account(configured, suffix) -> None:
    adapter = _suffix_adapter(configured, suffix)
    with pytest.raises(RuntimeError, match="required|ending in"):
        adapter._resolve_account_id()
    with pytest.raises(RuntimeError):
        adapter.get_positions()


def test_account_without_suffix_keeps_previous_selection_rules() -> None:
    with pytest.raises(RuntimeError, match="Multiple"):
        _suffix_adapter(None, None)._resolve_account_id()
    assert _suffix_adapter("id-aaaa-3CQB", "  ")._resolve_account_id() == "id-aaaa-3CQB"


def test_account_suffix_is_read_from_the_environment(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WEBULL_ACCOUNT_SUFFIX", raising=False)
    assert load_webull_config(env={}).account_suffix is None
    assert load_webull_config(env={"WEBULL_ACCOUNT_SUFFIX": " m22a "}).account_suffix == "M22A"
    assert WebullSandboxBroker.from_env({"WEBULL_ACCOUNT_SUFFIX": "m22a"}).config.account_suffix == "M22A"


def test_check_account_shows_masked_accounts_and_live_buying_power(monkeypatch, capsys) -> None:
    from god_help_tradebot import cli

    adapter = _suffix_adapter(None, "M22A")
    adapter.session.trade_client.account_v2.get_account_balance = lambda account_id: _FakeResponse(
        {"account_currency_assets": [{"buying_power": "1234.5"}]}
    )
    adapter.connect = lambda: adapter
    monkeypatch.setattr(WebullSandboxBroker, "from_env", classmethod(lambda cls, env=None: adapter))

    assert cli.main(["--check-account"]) == 0
    output = capsys.readouterr().out
    assert "account_id ...0042  account_number ...M22A  type MARGIN  <-- used by the bot" in output
    assert "account_id ...3CQB" in output
    assert "required suffix: M22A" in output
    assert "buying power: $1,234.50" in output
    assert "5MQ6M22A" not in output and "id-bbbb-0042" not in output

    adapter = _suffix_adapter(None, "ZZZZ")
    adapter.connect = lambda: adapter
    monkeypatch.setattr(WebullSandboxBroker, "from_env", classmethod(lambda cls, env=None: adapter))
    assert cli.main(["--check-account"]) == 1
    assert "account selection blocked" in capsys.readouterr().out


def test_webull_submit_order_places_sandbox_order_with_correct_payload() -> None:
    order_v3 = _FakeOrderV3()
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts=[{"account_id": "cfg-1"}]), order_v3),
        data_client=_FakeDataClient([]),
        account_id="cfg-1",
    )
    adapter = WebullSandboxBroker(session=session)

    order = adapter.submit_order("nivf", OrderSide.BUY, 5, OrderType.LIMIT, limit_price=0.11)

    assert order.symbol == "NIVF"
    assert order.status is OrderStatus.OPEN
    assert order.client_order_id
    account_id, new_orders = order_v3.placed[0]
    assert account_id == "cfg-1"
    payload = new_orders[0]
    assert payload["client_order_id"] == order.client_order_id
    assert payload["combo_type"] == "NORMAL"
    assert payload["symbol"] == "NIVF"
    assert payload["instrument_type"] == "EQUITY"
    assert payload["market"] == "US"
    assert payload["order_type"] == "LIMIT"
    assert payload["limit_price"] == "0.1100"
    assert payload["quantity"] == "5"
    assert payload["side"] == "BUY"
    assert payload["time_in_force"] == "DAY"
    assert payload["support_trading_session"] == "CORE"
    assert payload["entrust_type"] == "QTY"


def test_webull_submit_order_maps_stop_to_stop_loss() -> None:
    order_v3 = _FakeOrderV3()
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts=[{"account_id": "cfg-1"}]), order_v3),
        data_client=_FakeDataClient([]),
        account_id="cfg-1",
    )
    adapter = WebullSandboxBroker(session=session)

    order = adapter.submit_order("NIVF", OrderSide.SELL, 5, OrderType.STOP, stop_price=0.09,
                                 time_in_force="GTC", client_order_id="persistent-stop")

    payload = order_v3.placed[0][1][0]
    assert payload["order_type"] == "STOP_LOSS"
    assert payload["stop_price"] == "0.0900"
    assert "limit_price" not in payload
    assert order.stop_price == Decimal("0.09")
    assert payload["time_in_force"] == "GTC" and payload["support_trading_session"] == "CORE"
    assert payload["client_order_id"] == "persistent-stop" and order.broker_status is None
    with pytest.raises(ValueError, match="CORE"):
        adapter.submit_order("NIVF", OrderSide.SELL, 5, OrderType.STOP, stop_price=0.09, trading_session="ALL")
    assert len(order_v3.placed) == 1


def _position_pair(adapter):
    return adapter.submit_position_bracket(
        "test", OrderSide.SELL, 10, take_profit=Decimal("1.30"), stop_loss=Decimal("0.90"),
        take_profit_id="profit", stop_loss_id="risk", combo_id="pair",
    )


def _cover_pair(adapter, quantity=10, key="pair"):
    return adapter.submit_position_bracket(
        "test", OrderSide.BUY, quantity, take_profit=Decimal("0.70"), stop_loss=Decimal("1.10"),
        take_profit_id=f"{key}-profit", stop_loss_id=f"{key}-risk", combo_id=key,
    )


def test_short_cover_is_one_buy_oco_sdk_request_for_verified_shares(monkeypatch):
    from types import SimpleNamespace
    from webull.trade.trade.v3.order_operation_v3 import OrderOperationV3

    requests, position_reads = [], []

    def respond(request):
        requests.append(request.get_body_params())
        return _FakeResponse({"client_combo_order_id": "pair", "combo_order_id": "remote"})

    def positions(account_id):
        position_reads.append(account_id)
        return _FakeResponse([{"symbol": "TEST", "quantity": "-10", "cost_price": "1.00"}])

    monkeypatch.setattr("god_help_tradebot.broker.monotonic", lambda: 1000.)
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}])
    session.trade_client.account_v2.get_account_position = positions
    session.trade_client.order_v3 = OrderOperationV3(SimpleNamespace(get_response=respond))
    adapter = WebullSandboxBroker(session=session)
    assert adapter.get_positions()["TEST"].quantity == -10
    target, stop = _cover_pair(adapter)
    assert position_reads == ["cfg-1"]  # reuse the immediately preceding monitor read
    base = dict(symbol="TEST", market="US", instrument_type="EQUITY", quantity="10", side="BUY",
                combo_type="OCO", time_in_force="GTC", support_trading_session="CORE", entrust_type="QTY")
    assert requests == [{
        "account_id": "cfg-1", "client_combo_order_id": "pair",
        "new_orders": [
            dict(base, order_type="LIMIT", client_order_id="pair-profit", limit_price="0.7000"),
            dict(base, order_type="STOP_LOSS", client_order_id="pair-risk", stop_price="1.10"),
        ],
    }]
    assert (target.leg, stop.leg) == ("take_profit", "stop_loss")
    assert target.side is stop.side is OrderSide.BUY
    assert target.broker_status is stop.broker_status is None


@pytest.mark.parametrize("held, instrument", [(0, "EQUITY"), (10, "EQUITY"), (-9, "EQUITY"), (-10, "OPTION")])
def test_buy_oco_cannot_exceed_or_open_position(held, instrument):
    position = {"symbol": "TEST", "quantity": str(held), "instrument_type": instrument}
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}], positions=[position])
    adapter = WebullSandboxBroker(session=session)
    with pytest.raises(CoverCheckFailed):
        _cover_pair(adapter)
    assert not session.trade_client.order_v3.placed and not adapter.open_orders()


def test_unavailable_position_read_revokes_cached_cover_permission():
    position = {"symbol": "TEST", "quantity": "-10", "instrument_type": "EQUITY"}
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}], positions=[position])
    adapter = WebullSandboxBroker(session=session)
    assert adapter.get_position("TEST").quantity == -10
    session.trade_client.account_v2.get_account_position = lambda account: _FakeResponse({"error_code": "throttled"})
    with pytest.raises(RuntimeError):
        adapter.get_positions()
    with pytest.raises(CoverCheckFailed, match="unavailable"):
        _cover_pair(adapter)
    assert not session.trade_client.order_v3.placed and not adapter.open_orders()


def test_cover_guard_reserves_each_pair_once_and_refreshes_stale_short(monkeypatch):
    clock = [1000.]
    monkeypatch.setattr("god_help_tradebot.broker.monotonic", lambda: clock[0])
    position = {"symbol": "TEST", "quantity": "-17"}
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}], positions=[position])
    adapter = WebullSandboxBroker(session=session)
    adapter.opening_strategy = True
    _cover_pair(adapter)
    _cover_pair(adapter, 7, "second")
    with pytest.raises(CoverCheckFailed):
        _cover_pair(adapter, 1, "extra")
    with pytest.raises(CoverCheckFailed):
        adapter.submit_order("TEST", OrderSide.BUY, 1, OrderType.STOP, stop_price=1.10, time_in_force="GTC")
    assert len(session.trade_client.order_v3.placed) == 2
    position["quantity"] = "-20"
    clock[0] += 3
    adapter.submit_order("TEST", OrderSide.BUY, 2, OrderType.STOP, stop_price=1.10, time_in_force="GTC")
    with pytest.raises(CoverCheckFailed):
        _cover_pair(adapter, 2, "extra")
    position["quantity"] = "0"
    clock[0] += 3
    with pytest.raises(CoverCheckFailed):
        _cover_pair(adapter, 1, "extra")
    assert len(session.trade_client.order_v3.placed) == 3


def test_short_oco_missing_detail_revokes_confirmation_without_assuming_cancel():
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}], positions=[{"symbol": "TEST", "quantity": "-10"}])
    adapter = WebullSandboxBroker(session=session)
    adapter.opening_strategy = True
    target, stop = _cover_pair(adapter)
    rows = [{"client_order_id": order.client_order_id, "status": "SUBMITTED", "side": "BUY"}
            for order in (target, stop)]
    session.trade_client.order_v3.get_order_open = lambda *a, **kw: _FakeResponse([{"orders": rows}])
    adapter.sync_orders()
    assert target.broker_status == stop.broker_status == "SUBMITTED"
    rows.pop()
    adapter.sync_orders()
    assert stop.broker_status is None and stop.status is OrderStatus.OPEN
    assert target.broker_status == "SUBMITTED" and len(adapter.open_orders()) == 2


@pytest.mark.parametrize("winning_leg, price", [("profit", "0.70"), ("risk", "1.11")])
def test_short_oco_one_group_detail_reconciles_both_legs(winning_leg, price):
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}], positions=[{"symbol": "TEST", "quantity": "-10"}])
    adapter = WebullSandboxBroker(session=session)
    adapter.opening_strategy = True
    target, stop = _cover_pair(adapter)
    sdk = session.trade_client.order_v3
    sdk.get_order_open = lambda *a, **kw: _FakeResponse([])
    calls = []

    def detail(account, key):
        calls.append(key)
        rows = []
        for leg in ("risk", "profit"):  # order of response rows is immaterial
            fills = (dict(status="FILLED", filled_quantity="10", filled_price=price)
                     if leg == winning_leg else dict(status="CANCELLED", filled_quantity="0"))
            rows.append(dict(client_order_id=f"pair-{leg}", client_combo_order_id="pair", symbol="TEST",
                             side="BUY", total_quantity="10", **fills))
        return _FakeResponse({"orders": rows})

    sdk.get_order_detail = detail
    adapter.sync_orders()
    assert calls == ["pair-profit"]
    filled, canceled = (target, stop) if winning_leg == "profit" else (stop, target)
    assert filled.status is OrderStatus.FILLED and filled.fill_price == Decimal(price)
    assert canceled.status is OrderStatus.CANCELED and not canceled.filled_quantity
    assert not adapter.open_orders()


def test_cover_rejects_details_from_a_different_combo():
    session = _sdk_session(accounts=[{"account_id": "cfg-1"}], positions=[{"symbol": "TEST", "quantity": "-10"}])
    adapter = WebullSandboxBroker(session=session)
    target, stop = _cover_pair(adapter)
    with pytest.raises(RuntimeError, match="Mismatched Webull bracket leg"):
        adapter.apply_order_status(stop, {"status": "SUBMITTED", "client_combo_order_id": "other"})
    assert stop.broker_status is None and adapter.open_orders() == [target, stop]


@pytest.mark.parametrize("covered", [4, 10])
def test_paper_oco_never_opens_long_after_another_cover(covered):
    broker = PaperBroker(1000)
    broker.submit_order("TEST", OrderSide.SHORT, 10, OrderType.MARKET)
    broker.process_quote(quote(1, 1, 1))
    target, stop = _cover_pair(broker)
    with pytest.raises(ValueError, match="unreserved"):
        _cover_pair(broker, 1, "extra")
    broker.submit_order("TEST", OrderSide.BUY, covered, OrderType.MARKET)
    broker.process_quote(quote(1, 1, 1))
    broker.process_quote(quote(.68, .70, .69))
    assert broker.get_position("TEST").quantity == 0
    assert target.filled_quantity == 10 - covered
    assert stop.status is OrderStatus.CANCELED
    assert broker.realized_pnl == Decimal("0.30") * (10 - covered)


def test_webull_position_pair_uses_one_sdk_request_without_a_master():
    from types import SimpleNamespace
    from webull.trade.trade.v3.order_operation_v3 import OrderOperationV3

    requests = []

    def respond(request):
        requests.append(request)
        return _FakeResponse({"client_combo_order_id": "pair", "combo_order_id": "remote"})

    session = _sdk_session(accounts=[{"account_id": "cfg-1"}])
    session.trade_client.order_v3 = OrderOperationV3(SimpleNamespace(get_response=respond))
    adapter = WebullSandboxBroker(session=session)
    target, stop = _position_pair(adapter)
    request, = requests
    base = dict(symbol="TEST", market="US", instrument_type="EQUITY", quantity="10", side="SELL",
                time_in_force="GTC", support_trading_session="CORE", entrust_type="QTY")
    assert request.get_body_params() == {
        "account_id": "cfg-1", "client_combo_order_id": "pair",
        "new_orders": [
            dict(base, combo_type="STOP_PROFIT", order_type="LIMIT", client_order_id="profit", limit_price="1.30"),
            dict(base, combo_type="STOP_LOSS", order_type="STOP_LOSS", client_order_id="risk", stop_price="0.9000"),
        ],
    }
    assert target.combo_id == stop.combo_id == "pair"
    assert (target.leg, stop.leg) == ("take_profit", "stop_loss")
    assert not target.broker_status and not stop.broker_status
    assert adapter.open_orders() == [target, stop]


@pytest.mark.parametrize("receipt", [
    None, {}, {"client_combo_order_id": "unexpected"}, {"client_combo_order_id": "pair", "error_code": "failed"},
    {"combo_order_id": True}, {"combo_order_id": "   "},
])
def test_webull_ambiguous_pair_acknowledgement_requires_reconciliation(receipt):
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    adapter.session.trade_client.order_v3.place_order = lambda *a, **kw: _FakeResponse(receipt)
    with pytest.raises(RuntimeError, match="reconciliation"):
        _position_pair(adapter)
    assert not adapter.open_orders()


def test_webull_grouped_bracket_tracks_each_leg_and_reconciles_reduced_fill():
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    adapter.opening_strategy = True
    api = adapter.session.trade_client.order_v3
    target, stop = _position_pair(adapter)
    group = {"combo_order_id": "remote", "orders": [
        {"client_order_id": "risk", "status": "SUBMITTED", "stop_price": "0.9000"},
        {"client_order_id": "profit", "status": "PARTIAL_FILLED", "filled_quantity": "3", "filled_price": "1.31"},
    ]}
    api.get_order_open = lambda *a, **kw: _FakeResponse([group])
    adapter.sync_orders()
    assert target.filled_quantity == 3 and target.fill_price == Decimal("1.31")
    assert stop.broker_status == "SUBMITTED" and not stop.filled_quantity
    api.get_order_open = lambda *a, **kw: _FakeResponse([])
    api.details["profit"] = {"status": "CANCELLED", "filled_quantity": "3"}
    api.details["risk"] = {"status": "FILLED", "total_quantity": "7", "filled_quantity": "7", "filled_price": "0.89"}
    adapter.sync_orders()
    assert target.status is OrderStatus.CANCELED and stop.status is OrderStatus.FILLED
    assert target.filled_quantity + stop.filled_quantity == 10
    assert not adapter.open_orders()


def test_webull_nested_orders_cannot_hide_an_untracked_leg_on_restart():
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    api = adapter.session.trade_client.order_v3
    group = {"client_order_id": "profit", "orders": [{"client_order_id": "profit"}, {"client_order_id": "risk"}]}
    cursors = []

    def page(account, page_size, last_client_order_id=None):
        cursors.append(last_client_order_id)
        return _FakeResponse([group] if last_client_order_id is None else [])

    api.get_order_open = page
    with pytest.raises(RuntimeError, match="startup blocked"):
        adapter.assert_no_remote_open_orders(allowed_client_order_ids=frozenset({"profit"}))
    adapter.assert_no_remote_open_orders(allowed_client_order_ids=frozenset({"profit", "risk"}))
    assert cursors == [None, None, "risk"]


@pytest.mark.parametrize("side, old, target, tighter", [
    (OrderSide.SELL, "90", "99.50", "100"), (OrderSide.BUY, "110", "100.50", "100"),
])
def test_webull_amends_same_stop_and_waits_for_confirmed_price(side, old, target, tighter):
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    sdk = adapter.session.trade_client.order_v3
    order = adapter.submit_order("TEST", side, 10, OrderType.STOP, stop_price=float(old), time_in_force="GTC")
    sdk.details[order.client_order_id] = {"status": "SUBMITTED", "stop_price": old}
    adapter.replace_stop_order(order.order_id, Decimal(target))
    assert sdk.modified == [("cfg-1", [{"client_order_id": order.client_order_id, "stop_price": target}])]
    assert not sdk.canceled and len(sdk.placed) == 1
    assert order.stop_price == Decimal(old) and order.pending_stop_price == Decimal(target)
    adapter.apply_order_status(order, {"status": "SUBMITTED"})
    assert order.pending_stop_price == Decimal(target)  # HTTP 200 or a status without price is not confirmation
    adapter.apply_order_status(order, {"status": "SUBMITTED", "stop_price": tighter})
    assert order.pending_stop_price is None and order.stop_price == Decimal(tighter)
    with pytest.raises(ValueError, match="loosened"):
        adapter.replace_stop_order(order.order_id, Decimal(old))


def test_webull_pending_stop_survives_timeout_and_restore():
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    order = adapter.submit_order("TEST", OrderSide.SELL, 10, OrderType.STOP, stop_price=90, time_in_force="GTC")
    def timeout(*args):
        raise TimeoutError("unknown modification outcome")
    adapter.session.trade_client.order_v3.replace_order = timeout
    with pytest.raises(TimeoutError):
        adapter.replace_stop_order(order.order_id, Decimal("99.50"))
    assert order.stop_price == Decimal("90") and order.pending_stop_price == Decimal("99.50")
    restored = adapter.restore_tracked_order(order.client_order_id, {
        "symbol": "TEST", "side": "SELL", "quantity": 10, "order_type": "STOP", "stop_price": "90",
        "pending_stop_price": "99.50", "time_in_force": "GTC"})
    adapter.apply_order_status(restored, {"status": "PARTIAL_FILLED", "filled_quantity": "3", "filled_price": "99.40",
                                        "stop_price": "99.50"})
    assert restored.pending_stop_price is None and restored.filled_quantity == 3
    assert restored.fill_price == Decimal("99.40")


def test_webull_preview_order_remote_calls_sdk() -> None:
    order_v3 = _FakeOrderV3()
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts=[{"account_id": "cfg-1"}]), order_v3),
        data_client=_FakeDataClient([]),
        account_id="cfg-1",
    )
    adapter = WebullSandboxBroker(session=session)

    estimate = adapter.preview_order_remote("NIVF", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=0.10)

    account_id, preview_orders = order_v3.previewed[0]
    assert account_id == "cfg-1"
    assert preview_orders[0]["symbol"] == "NIVF"
    assert estimate["data"][0]["estimated_cost"] == "0.11"


def test_webull_cancel_order_by_local_id_marks_canceled() -> None:
    order_v3 = _FakeOrderV3()
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts=[{"account_id": "cfg-1"}]), order_v3),
        data_client=_FakeDataClient([]),
        account_id="cfg-1",
    )
    adapter = WebullSandboxBroker(session=session)
    order = adapter.submit_order("NIVF", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=0.10)

    canceled = adapter.cancel_order(order.order_id)

    assert canceled is order
    assert order.status is OrderStatus.CANCELED
    assert order_v3.canceled == [("cfg-1", order.client_order_id)]


def test_webull_cancel_order_unknown_id_returns_none() -> None:
    adapter = WebullSandboxBroker(session=_sdk_session())
    assert adapter.cancel_order(999) is None


def test_webull_submit_order_still_requires_session() -> None:
    adapter = WebullSandboxBroker()

    try:
        adapter.submit_order("NIVF", OrderSide.BUY, 1, OrderType.MARKET)
        raise AssertionError("submit_order should require a session")
    except RuntimeError:
        pass


def test_webull_connect_requires_credentials(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WEBULL_API_KEY", raising=False)
    monkeypatch.delenv("WEBULL_API_SECRET", raising=False)
    monkeypatch.delenv("WEBULL_ACCOUNT_ID", raising=False)

    adapter = WebullSandboxBroker()
    try:
        adapter.connect()
        raise AssertionError("connect() should require credentials")
    except ValueError:
        pass


def test_webull_sync_orders_marks_filled_and_cancelled() -> None:
    order_v3 = _FakeOrderV3()
    order_v3.details = {
        "cid-fill": {"status": "FILLED", "filled_avg_price": "0.11"},
        "cid-cancel": {"status": "CANCELLED"},
        "cid-open": {"status": "WORKING"},
    }
    session = WebullSdkSession(
        trade_client=_FakeTradeClient(_FakeAccountV2(accounts=[{"account_id": "cfg-1"}]), order_v3),
        data_client=_FakeDataClient([]),
        account_id="cfg-1",
    )
    adapter = WebullSandboxBroker(session=session)
    filled = adapter.submit_order("NIVF", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=0.11)
    cancelled = adapter.submit_order("NIVF", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=0.10)
    still_open = adapter.submit_order("NIVF", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=0.09)
    filled.client_order_id = "cid-fill"
    cancelled.client_order_id = "cid-cancel"
    still_open.client_order_id = "cid-open"

    adapter.sync_orders()

    assert filled.status is OrderStatus.FILLED
    assert filled.fill_price == Decimal("0.11")
    assert cancelled.status is OrderStatus.CANCELED
    assert still_open.status is OrderStatus.OPEN
    assert adapter.open_orders() == [still_open]


def test_chunk_sync_batches_working_orders_but_reconciles_disappearing_ids():
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    adapter.opening_strategy = True
    api = adapter.session.trade_client.order_v3
    active, gone = [adapter.submit_order("TEST", OrderSide.SELL, n, OrderType.STOP, stop_price=8)
                    for n in (23, 31)]
    api.get_order_open = lambda *a, **kw: _FakeResponse([{"client_order_id": active.client_order_id, "status": "SUBMITTED"}])
    details = []
    def detail(account, key):
        details.append(key)
        return _FakeResponse({"orders": [{"client_order_id": key, "status": "FILLED", "filled_price": "7.98"}]})
    api.get_order_detail = detail
    adapter.sync_orders()
    assert details == [gone.client_order_id]
    assert gone.filled_quantity == 31 and gone.fill_price == Decimal("7.98")
    assert active.broker_status == "SUBMITTED" and active.status is OrderStatus.OPEN


def test_depth_budget_reserves_opening_requests_and_isolates_throttling(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from god_help_tradebot import broker, schedule
    from god_help_tradebot.paper import WEBULL_DEPTH_BASIS
    clock = [1000.]
    monkeypatch.setattr(broker, "monotonic", lambda: clock[0])
    phase = ["ALL"]
    monkeypatch.setattr(schedule, "equity_order_session", lambda now: phase[0])
    adapter = WebullSandboxBroker(session=_sdk_session())
    adapter.opening_strategy = True
    calls = []
    def depth(symbol, *args, **kwargs):
        calls.append(symbol)
        return _FakeResponse({"symbol": symbol, "quote_time": datetime.now(timezone.utc).isoformat(),
                              "bids": [{"price": "2.60", "size": "8"}], "asks": [{"price": "2.65", "size": "5"}]})
    api = adapter.session.data_client.market_data
    api.get_quotes = depth
    for _ in range(20):
        adapter.get_execution_quote("PRE")
    assert len(calls) == 10
    phase[0] = "CORE"
    assert adapter.get_execution_quote("TEST").reference_price_basis == WEBULL_DEPTH_BASIS
    from god_help_tradebot.config import BotConfig, regular_session_strategy
    from god_help_tradebot.monitor import MonitorLoop
    from god_help_tradebot.state import EquityPerformanceStore
    bell = datetime(2026, 12, 15, 9, 30, tzinfo=schedule.EASTERN)
    moment = [bell]
    loop = MonitorLoop(adapter, regular_session_strategy(BotConfig()), now_provider=lambda: moment[0],
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test"))
    while adapter.depth_available(reserve=loop._scan_reserve()):
        adapter.get_execution_quote("TEST")
    assert len(calls) == 17
    moment[0] = bell.replace(minute=31, second=55)
    assert not adapter.depth_available(reserve=loop._scan_reserve())
    moment[0] = bell.replace(minute=32, second=15)
    assert adapter.depth_available(reserve=loop._scan_reserve())
    moment[0] = bell.replace(minute=32, second=55)
    while adapter.depth_available(reserve=loop._scan_reserve()):
        adapter.get_execution_quote("TEST")
    assert len(calls) == 26  # two final checks plus one reduced retry still possible
    for _ in range(30):
        adapter.get_execution_quote("TEST")
    assert len(calls) == 29
    clock[0] += 61
    api.get_quotes = lambda *a, **kw: _FakeResponse({}, 429)
    assert adapter.get_execution_quote("TEST") is None
    api.get_quotes = depth
    assert adapter.get_execution_quote("TEST") is None
    clock[0] += 61
    assert adapter.get_execution_quote("TEST").bid == Decimal("2.60")


def test_order_detail_uses_matching_id_and_rejects_contradictory_fill():
    adapter = WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))
    records = [
        {"client_order_id": "other", "status": "FILLED", "filled_quantity": "10", "filled_price": "7"},
        {"client_order_id": "ours", "status": "FILLED", "filled_quantity": "0", "filled_price": "8"},
    ]
    adapter.session.trade_client.order_v3.get_order_detail = lambda *args: _FakeResponse({"orders": records})
    order = adapter.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    order.client_order_id = "ours"
    with pytest.raises(RuntimeError, match="filled quantity"):
        adapter.sync_orders()
    assert order.status is OrderStatus.OPEN and not order.filled_quantity
    records[1]["filled_quantity"] = "10"
    adapter.sync_orders()
    assert order.status is OrderStatus.FILLED and order.fill_price == Decimal("8")
