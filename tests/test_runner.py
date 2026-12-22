import logging
from types import SimpleNamespace

import pytest
from god_help_tradebot.monitor import LoopEvent

from god_help_tradebot import BotConfig
from god_help_tradebot import runner
from god_help_tradebot.broker import WebullSandboxBroker


def test_service_unavailable_classification_is_specific():
    from god_help_tradebot.broker import is_service_unavailable_error

    assert is_service_unavailable_error(RuntimeError("HTTP Status: 503, Code: SERVICE_NOT_AVAILABLE"))
    assert is_service_unavailable_error(SimpleNamespace(status_code=503))
    assert not is_service_unavailable_error(RuntimeError("Cannot verify server-side open orders"))
    assert not is_service_unavailable_error(RuntimeError("HTTP Status: 429, Code: TOO_MANY_REQUESTS"))


def test_startup_retries_only_service_unavailable(monkeypatch, caplog):
    sleeps = []
    attempts = []

    def account_check():
        attempts.append(1)
        if len(attempts) <= 6:
            raise RuntimeError("HTTP Status: 503, Code: SERVICE_NOT_AVAILABLE")
        return "verified"

    monkeypatch.setattr(runner.time, "sleep", sleeps.append)
    assert runner._retry_account_read(account_check, logging.getLogger("test-startup-retry"), None) == "verified"
    assert sleeps == [30, 60, 120, 240, 300, 300]
    assert "trading remains blocked" in caplog.text

    with pytest.raises(RuntimeError, match="unsafe order"):
        runner._retry_account_read(lambda: (_ for _ in ()).throw(RuntimeError("unsafe order")),
                                   logging.getLogger("test-startup-retry"), None)
    assert len(sleeps) == 6


def test_startup_retry_honors_stop_flag(monkeypatch):
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: pytest.fail("must stop before sleeping"))
    with pytest.raises(runner._StartupStopped):
        runner._retry_account_read(lambda: (_ for _ in ()).throw(RuntimeError("HTTP 503")),
                                   logging.getLogger("test-startup-stop"), lambda: True)


def test_remote_orders_503_is_retryable_but_other_responses_block():
    from god_help_tradebot.broker import is_service_unavailable_error

    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker._resolve_account_id = lambda: "test-account"
    response = SimpleNamespace(status_code=503)
    broker.session = SimpleNamespace(trade_client=SimpleNamespace(
        order_v3=SimpleNamespace(get_order_open=lambda *args, **kwargs: response)
    ))
    with pytest.raises(RuntimeError) as error:
        broker.assert_no_remote_open_orders()
    assert is_service_unavailable_error(error.value)


class _Broker:
    sandbox_mode = True
    live_mode = False

    def connect(self):
        return self

    def assert_no_remote_open_orders(self):
        pass

    def get_positions(self):
        return {}


def test_startup_rechecks_orders_after_positions_503(monkeypatch):
    class RecoveringBroker(_Broker):
        def __init__(self):
            self.calls = []

        def assert_no_remote_open_orders(self):
            self.calls.append("orders")

        def get_positions(self):
            self.calls.append("positions")
            if self.calls.count("positions") == 1:
                raise RuntimeError("HTTP 503")
            return {}

    broker = RecoveringBroker()
    monkeypatch.setattr(runner.WebullSandboxBroker, "from_env", lambda: broker)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-startup-reconcile"))
    result = runner.run_bot(config=BotConfig(), record_data=False, stop_flag=lambda: False, max_polls=0)
    assert result.polls == 0
    assert broker.calls == ["orders", "positions", "orders", "positions"]


class _Loop:
    max_consecutive_errors = 1
    error_backoff_seconds = 0

    def __init__(self, *args, **kwargs):
        self._consecutive_errors = 0

    def run_once(self, summary):
        summary.polls += 1
        self._consecutive_errors = self.max_consecutive_errors
        return summary


def test_fatal_error_halt_propagates_failure_to_systemd(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(runner.WebullSandboxBroker, "from_env", lambda: _Broker())
    monkeypatch.setattr(runner, "MonitorLoop", _Loop)
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-runner"))
    monkeypatch.setattr(runner.signal, "signal", lambda signum, handler: None)

    with pytest.raises(RuntimeError, match="halted after 1 consecutive poll errors"):
        runner.run_bot(
            config=BotConfig(),
            state_file=tmp_path / "state.json",
            log_file=tmp_path / "bot.log",
        )


@pytest.mark.parametrize("payload, allowed", [([], True), ([{"symbol": "RMSG"}], False), ({}, False), (None, False)])
def test_remote_orders_block_unsafe_startup(payload, allowed) -> None:
    response = SimpleNamespace(status_code=200, json=lambda: payload)
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker._resolve_account_id = lambda: "test-account"
    broker.session = SimpleNamespace(trade_client=SimpleNamespace(
        order_v3=SimpleNamespace(get_order_open=lambda *args, **kwargs: response)
    ))
    if allowed:
        broker.assert_no_remote_open_orders()
    else:
        with pytest.raises(RuntimeError, match="startup blocked"):
            broker.assert_no_remote_open_orders()


def test_remote_orders_block_untracked_order_on_second_page() -> None:
    tracked = [{"client_order_id": f"tracked-{number}"} for number in range(100)]
    calls = []

    def get_order_open(account_id, page_size, last_client_order_id=None):
        calls.append(last_client_order_id)
        payload = tracked if last_client_order_id is None else [{"client_order_id": "untracked"}]
        return SimpleNamespace(status_code=200, json=lambda: payload)

    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker._resolve_account_id = lambda: "test-account"
    broker.session = SimpleNamespace(trade_client=SimpleNamespace(
        order_v3=SimpleNamespace(get_order_open=get_order_open)
    ))
    with pytest.raises(RuntimeError, match="startup blocked"):
        broker.assert_no_remote_open_orders(allowed_client_order_ids=frozenset(item["client_order_id"] for item in tracked))
    assert calls == [None, "tracked-99"]


def _paged_order_broker(pages):
    calls = []

    def get_order_open(account_id, page_size, last_client_order_id=None):
        calls.append(last_client_order_id)
        status, payload = pages[len(calls) - 1]
        return SimpleNamespace(status_code=status, json=lambda: payload)

    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker._resolve_account_id = lambda: "test-account"
    broker.session = SimpleNamespace(trade_client=SimpleNamespace(
        order_v3=SimpleNamespace(get_order_open=get_order_open)
    ))
    return broker, calls


def test_remote_orders_follow_short_pages_until_empty() -> None:
    broker, calls = _paged_order_broker([
        (200, [{"client_order_id": "first"}]),
        (200, [{"client_order_id": "second"}]),
        (200, []),
    ])
    broker.assert_no_remote_open_orders(allowed_client_order_ids=frozenset({"first", "second"}))
    assert calls == [None, "first", "second"]


@pytest.mark.parametrize("second_page", [
    [{"client_order_id": "first"}],
    [{"client_order_id": ""}],
    [{"client_order_id": None}],
    [{"client_order_id": []}],
    [None],
    {"data": []},
])
def test_remote_orders_block_malformed_or_repeated_pages(second_page) -> None:
    broker, calls = _paged_order_broker([(200, [{"client_order_id": "first"}]), (200, second_page)])
    with pytest.raises(RuntimeError, match="startup blocked"):
        broker.assert_no_remote_open_orders(allowed_client_order_ids=frozenset({"first"}))
    assert calls == [None, "first"]


def test_remote_orders_later_page_503_remains_retryable() -> None:
    from god_help_tradebot.broker import is_service_unavailable_error

    broker, calls = _paged_order_broker([(200, [{"client_order_id": "first"}]), (503, None)])
    with pytest.raises(RuntimeError) as error:
        broker.assert_no_remote_open_orders(allowed_client_order_ids=frozenset({"first"}))
    assert is_service_unavailable_error(error.value)
    assert calls == [None, "first"]


def test_remote_orders_block_when_page_limit_is_reached(monkeypatch) -> None:
    from god_help_tradebot import broker as broker_module

    monkeypatch.setattr(broker_module, "MAX_OPEN_ORDER_PAGES", 2)
    broker, calls = _paged_order_broker([
        (200, [{"client_order_id": "first"}]),
        (200, [{"client_order_id": "second"}]),
    ])
    with pytest.raises(RuntimeError, match="pagination limit.*startup blocked"):
        broker.assert_no_remote_open_orders(allowed_client_order_ids=frozenset({"first", "second"}))
    assert calls == [None, "first"]


@pytest.mark.parametrize("buying_power, expected", [(1_000_000, "$1000000.00"), (None, "unavailable")])
def test_startup_reports_account_buying_power_before_polling(monkeypatch, tmp_path, caplog, buying_power, expected):
    broker = _Broker()
    calls = []

    def balance():
        calls.append("balance")
        return buying_power

    broker.get_buying_power = balance
    monkeypatch.setattr(runner.WebullSandboxBroker, "from_env", lambda: broker)
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-account-startup"))
    monkeypatch.setattr(runner.signal, "signal", lambda signum, handler: None)
    with caplog.at_level(logging.INFO):
        result = runner.run_bot(
            config=BotConfig(account_price_priority=True), state_file=tmp_path / "state.json",
            record_data=False, stop_flag=lambda: True,
        )
    assert result.polls == 0
    assert calls == ["balance"]
    assert "account_buying_power" in caplog.text
    assert expected in caplog.text


def test_startup_reports_masked_account_and_balance_for_full_account_allocation(monkeypatch, tmp_path, caplog):
    from types import SimpleNamespace

    class AccountBroker(_Broker):
        config = SimpleNamespace(account_suffix="M22A")

        @classmethod
        def from_env(cls):
            return cls()

        def get_buying_power(self):
            return 5_000

        def _resolve_account_id(self):
            return "test-account"

        def assert_no_remote_open_orders(self, **kwargs):
            pass

        def list_accounts(self):
            return [
                {"account_id": "...0042", "account_number": "...M22A", "account_type": "MARGIN", "selected": True},
                {"account_id": "...3CQB", "account_number": "...AAAA", "account_type": "MARGIN", "selected": False},
            ]

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "WebullSandboxBroker", AccountBroker)
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-account-ready"))
    monkeypatch.setattr(runner.signal, "signal", lambda signum, handler: None)
    with caplog.at_level(logging.INFO):
        runner.run_bot(config=BotConfig(full_account_allocation=True, trade_review_enabled=True),
                       state_file=tmp_path / "state.json", record_data=False, stop_flag=lambda: True)
    assert "[account_ready] sandbox: account_id=...0042 account_number=...M22A type=MARGIN required_suffix=M22A" in caplog.text
    assert "startup buying power $5000.00" in caplog.text
    assert "3CQB" not in caplog.text


def test_continuous_review_runner_bounds_recent_events(monkeypatch, tmp_path):
    class AccountBroker(_Broker):
        @classmethod
        def from_env(cls):
            return cls()

        def _resolve_account_id(self):
            return "test-account"

        def assert_no_remote_open_orders(self, **kwargs):
            pass

    class BusyLoop(_Loop):
        def run_once(self, summary):
            summary.polls += 1
            summary.events.extend([LoopEvent("test", "TEST", "event")] * 1500)
            return summary

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "WebullSandboxBroker", AccountBroker)
    monkeypatch.setattr(runner, "MonitorLoop", BusyLoop)
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-bounded-events"))
    monkeypatch.setattr(runner, "_maybe_run_study", lambda *args: None)
    monkeypatch.setattr(runner.signal, "signal", lambda *args: None)
    monkeypatch.setattr("time.sleep", lambda *args: None)
    stop = iter([False, True])
    result = runner.run_bot(config=BotConfig(), record_data=False, stop_flag=lambda: next(stop))
    assert result.polls == 1
    assert len(result.events) == 1000


def test_actual_trade_review_disables_automatic_replay_study(monkeypatch):
    monkeypatch.setattr(runner, "run_study", lambda *args, **kwargs: pytest.fail("must not replay during actual-trade review"))
    runner._maybe_run_study(logging.getLogger("test-review"), BotConfig(trade_review_enabled=True),
                            "unused", "unused", "unused")


def test_optional_events_wake_single_poll_owner_and_stop_with_runner(monkeypatch, tmp_path):
    from threading import Event
    from god_help_tradebot import monitor
    from webull.trade.events.types import EVENT_TYPE_ORDER, ORDER_STATUS_CHANGED
    from webull.trade import trade_events_client

    calls = []

    class Client:
        def __init__(self, key, secret, region, *, host):
            assert host == "events-api.sandbox.webull.com"

        def do_subscribe(self, accounts):
            assert accounts == ["selected"]
            self.on_events_message(EVENT_TYPE_ORDER, ORDER_STATUS_CHANGED, {}, None)

    class Process:
        def __init__(self, *, target, args, daemon):
            self.run = lambda: target(*args)

        def start(self):
            self.run()

        def is_alive(self):
            return True

        def terminate(self):
            calls.append("stop")

        def join(self):
            calls.append("join")

        def close(self):
            pass

    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.connect = lambda: broker
    broker.sandbox_mode, broker.live_mode = True, False
    broker.config = SimpleNamespace(api_key="test", api_secret="test")
    broker.session = SimpleNamespace()
    broker._resolve_account_id = lambda: "selected"
    broker.assert_no_remote_open_orders = lambda: None
    broker.get_positions = lambda: {}
    broker.sync_orders = lambda: calls.append("poll")
    broker.list_accounts = lambda: []
    monkeypatch.setattr(WebullSandboxBroker, "from_env", lambda: broker)
    monkeypatch.setattr(monitor.MonitorLoop, "_maybe_refresh_exchange_calendar", lambda *args: None)
    monkeypatch.setattr(monitor.multiprocessing, "get_context", lambda mode: SimpleNamespace(Event=Event, Process=Process))
    monkeypatch.setattr(trade_events_client, "TradeEventsClient", Client)
    monkeypatch.chdir(tmp_path)
    result = runner.run_bot(config=BotConfig(trade_review_enabled=False), allow_entries=False,
                            record_data=False, use_events=True, max_polls=2, poll_seconds=0)
    assert result.polls == 2 and calls == ["poll", "poll", "stop", "join"]


def test_research_failure_does_not_interrupt_deadline_exit(monkeypatch, tmp_path, caplog):
    from datetime import datetime
    from decimal import Decimal
    from god_help_tradebot import PaperBroker, Quote, monitor, research, webull_history
    from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperOrder, Position
    from god_help_tradebot.schedule import EASTERN
    from god_help_tradebot.state import EquityPerformanceStore

    class Sandbox(PaperBroker, _Broker):
        session = SimpleNamespace(data_client=SimpleNamespace(market_data=SimpleNamespace(get_batch_history_bar=None)))

        def _resolve_account_id(self):
            return "paper-test"

        def assert_no_remote_open_orders(self, **kwargs):
            pass

    now = datetime(2026, 11, 30, 19, 59, tzinfo=EASTERN)
    broker = Sandbox(100)
    broker.positions["TEST"] = Position(1, Decimal("10"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("9"), Decimal("9"), Decimal("9"))
    monkeypatch.chdir(tmp_path)
    ledger = EquityPerformanceStore(tmp_path / "equity_performance.json", "paper-test")
    ledger.record_fill(PaperOrder(0, "TEST", OrderSide.BUY, 1, OrderType.MARKET, status=OrderStatus.FILLED,
                                  fill_price=Decimal("10")), "ENTRY", now)
    monkeypatch.setattr(Sandbox, "from_env", lambda: broker, raising=False)
    monkeypatch.setattr(runner, "WebullSandboxBroker", Sandbox)
    monkeypatch.setattr(monitor, "_default_now", lambda: now)
    monkeypatch.setattr(research.ResearchWorker, "tick", lambda *args: (_ for _ in ()).throw(OSError("disk unavailable")))
    monkeypatch.setattr(webull_history.WebullHistoryResearch, "tick", lambda *args: {"status": "idle"})
    result = runner.run_bot(config=BotConfig(daily_peak_mode=True, research_enabled=True),
                            allow_entries=False, record_data=False, max_polls=1)
    assert "[research_wait]" in caplog.text
    exit_order, = result.exits
    assert (exit_order.side, exit_order.order_type, exit_order.quantity) == (OrderSide.SELL, OrderType.LIMIT, 1)


def test_runner_sleeps_for_rate_limit_cooldown(monkeypatch, tmp_path):
    sleeps = []

    class RateLimitedLoop(_Loop):
        max_consecutive_errors = 5
        error_backoff_seconds = 300
        _rate_limit_backoff_active = False

        def run_once(self, summary):
            summary.polls += 1
            self._consecutive_errors = 0
            self._rate_limit_backoff_active = True
            return summary

    monkeypatch.setattr(runner.WebullSandboxBroker, "from_env", lambda: _Broker())
    monkeypatch.setattr(runner, "MonitorLoop", RateLimitedLoop)
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-rate-limit-runner"))
    monkeypatch.setattr(runner.signal, "signal", lambda signum, handler: None)
    monkeypatch.setattr(runner, "_maybe_run_study", lambda *args: None)
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    stopped = {"value": False}

    def stop_after_cooldown():
        if sleeps:
            stopped["value"] = True
        return stopped["value"]

    result = runner.run_bot(config=BotConfig(), record_data=False, stop_flag=stop_after_cooldown)
    assert result.polls == 1
    assert sleeps == [300]


@pytest.fixture
def review_log_cleanup():
    yield
    for channel in runner.REVIEW_LOGS:
        review_logger = logging.getLogger(f"god_help_tradebot.review.{channel}")
        for handler in list(review_logger.handlers):
            handler.close()
            review_logger.removeHandler(handler)


def test_review_loggers_write_separate_files_beside_the_main_log_and_leave_the_lab_log_alone(tmp_path, review_log_cleanup, caplog):
    loggers = runner._review_loggers(tmp_path / "bot.log")
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "fallback.log", "peak_study.log", "top3_mover.log", "top_mover.log", "win_rate.log"]
    summary = runner.LoopSummary(events=[
        LoopEvent("fallback_performance_review", "account", "net=4/5"),
        LoopEvent("trade_completed", "AAA", "P&L $5.00 [win]"), LoopEvent("main_peak_result", "AAA", "peak=hit"),
        LoopEvent("peak_bar_extremes", "AAA", "validated bar minutes"), LoopEvent("exit_delayed", "AAA", "pending 35s"),
        LoopEvent("peak_news", "AAA", "cached headlines symbol=3"), LoopEvent("peak_news_wait", "AAA", "1 news source failing"),
        LoopEvent("top_mover_result", "AAA", "hit"), LoopEvent("top3_mover_result", "AAA", "miss"),
        LoopEvent("strategy_lab_report", "account", "lab ran"), LoopEvent("strategy_lab_applied", "account", "applied")])
    runner._log_events(logging.getLogger("test-review-files"), summary, 0, loggers)
    written = {name: (tmp_path / name).read_text(encoding="utf-8") for name in runner.REVIEW_LOGS.values()}
    assert "[trade_completed] AAA: P&L $5.00 [win]" in written["win_rate.log"]
    assert "main_peak_result" not in written["win_rate.log"]
    assert "[fallback_performance_review] account: net=4/5" in written["fallback.log"]
    assert "main_peak_result" not in written["fallback.log"]
    assert "[main_peak_result] AAA: peak=hit" in written["peak_study.log"]
    assert "[peak_bar_extremes] AAA: validated bar minutes" in written["peak_study.log"]
    assert "[peak_news] AAA: cached headlines symbol=3" in written["peak_study.log"]
    assert "[peak_news_wait] AAA: 1 news source failing" in written["peak_study.log"]
    assert "peak_news" not in written["win_rate.log"]
    assert any(r.levelno == logging.WARNING and r.getMessage() == "[exit_delayed] AAA: pending 35s" for r in caplog.records)
    assert "[top_mover_result] AAA: hit" in written["top_mover.log"]
    assert "[top3_mover_result] AAA: miss" in written["top3_mover.log"]
    # The lab's own process writes strategy_lab.log; the runner only reports its findings in the main log.
    assert not any("strategy_lab" in text for text in written.values())
    assert not (tmp_path / "strategy_lab.log").exists()


@pytest.mark.parametrize("moment, expected", [
    ((2026, 11, 24, 8, 59, 57), 3.0), ((2026, 11, 24, 9, 29, 59), 1.0),
    ((2026, 11, 24, 9, 28, 59), 30.0), ((2026, 11, 24, 9, 29, 0), 25.0),
    ((2026, 11, 24, 9, 30, 0), 2.5), ((2026, 11, 24, 9, 30, 55), 2.5),
    ((2026, 11, 24, 9, 30, 59), 1.0),
    ((2026, 11, 24, 9, 32, 50), 2.5), ((2026, 11, 24, 9, 32, 59), 1.0), ((2026, 11, 24, 9, 33, 0), 30.0),
    ((2026, 11, 24, 11, 0, 0), 30.0),
    ((2026, 11, 24, 15, 55, 59), 30.0), ((2026, 11, 24, 15, 56, 0), 5.0),
    ((2026, 11, 24, 16, 0, 59), 5.0), ((2026, 11, 24, 16, 1, 0), 30.0),
    ((2026, 11, 27, 12, 56, 0), 5.0),  # early close at 13:00
    ((2026, 11, 27, 15, 56, 0), 30.0),
    ((2026, 11, 26, 9, 30, 0), 30.0),  # Thanksgiving: no session
])
def test_flat_poll_interval_speeds_up_only_around_the_open_and_the_closing_minute(moment, expected):
    from datetime import datetime
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.schedule import EASTERN

    loop = SimpleNamespace(exit_plans={}, _pending_limit=None, _pending_exits={}, _now=lambda: datetime(*moment, tzinfo=EASTERN))
    assert runner._poll_interval(loop, regular_session_strategy(BotConfig()), 30.0) == expected


@pytest.mark.parametrize("busy", [{"exit_plans": {"AAA": object()}}, {"_pending_limit": {"symbol": "AAA"}},
                                  {"_pending_exits": {"AAA": {}}}])
def test_poll_interval_is_fast_while_a_position_or_order_is_live(busy):
    from datetime import datetime
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.schedule import EASTERN

    loop = SimpleNamespace(**{"exit_plans": {}, "_pending_limit": None, "_pending_exits": {}, **busy},
                           _now=lambda: datetime(2026, 11, 24, 11, 0, tzinfo=EASTERN))
    config = regular_session_strategy(BotConfig())
    assert runner._poll_interval(loop, config, 30.0) == 5.0
    assert runner._poll_interval(loop, config, 2.0) == 2.0
    assert runner._poll_interval(loop, BotConfig(), 30.0) == 30.0  # the legacy loop keeps its configured cadence
    if loop._pending_exits:
        loop._now = lambda: datetime(2026, 11, 27, 12, 59, 30, tzinfo=EASTERN)
        assert runner._poll_interval(loop, config, 30.0) == 2.5


def _daily_sandbox(monkeypatch, tmp_path, now, funds=5_000):
    from god_help_tradebot import PaperBroker, monitor

    class Sandbox(PaperBroker, _Broker):
        session = SimpleNamespace(data_client=SimpleNamespace(market_data=SimpleNamespace(get_batch_history_bar=None)))

        def _resolve_account_id(self):
            return "paper-test"

        def assert_no_remote_open_orders(self, **kwargs):
            pass

        def assert_margin_account(self):
            pass

        def get_buying_power(self):
            return funds

    broker = Sandbox(funds)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Sandbox, "from_env", lambda: broker, raising=False)
    monkeypatch.setattr(runner, "WebullSandboxBroker", Sandbox)
    monkeypatch.setattr(monitor, "_default_now", lambda: now)
    monkeypatch.setattr(runner.signal, "signal", lambda *args: None)
    monkeypatch.setattr("time.sleep", lambda *args: None)
    return broker


def test_daily_startup_announces_the_regular_session_policy_and_opens_the_review_logs(
        monkeypatch, tmp_path, caplog, review_log_cleanup):
    import dataclasses
    from datetime import datetime
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.schedule import EASTERN

    _daily_sandbox(monkeypatch, tmp_path, datetime(2026, 11, 24, 8, 0, tzinfo=EASTERN))
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-daily-startup"))
    config = dataclasses.replace(regular_session_strategy(BotConfig()), research_enabled=False)
    with caplog.at_level(logging.INFO):
        runner.run_bot(config=config, allow_entries=False, record_data=False, max_polls=0, log_file=tmp_path / "bot.log")
    assert ("[regular_session_mode] sandbox only; the pre-open scan starts 30 minutes before the open; CORE MARKET entries "
            "from 09:30 ET; cutoff 09:33, extended to 09:35 only after an entry share-limit rejection; "
            "fallback from 09:45, mandatory from 11:00 until the closing minute (holidays and early closes come from the exchange calendar)") in caplog.text
    assert ("[entry_chunk_policy] initial_cap=199999; definite share-limit reductions=6; "
            "displayed_share_cap=disabled (both tiers);") in caplog.text
    assert ("main = highest ranked confirmed LONG or SHORT with 30% range evidence (prior-session median range >= 25% and premarket range "
            ">= 30%), full available buying power; fallback = two-sided reversal, continuation or breakout "
            "with mandatory participation from 11:00 ET") in caplog.text
    assert ("MAIN holds a broker CORE GTC +30% take-profit and 10% stop-loss on every filled chunk; FALLBACK holds +4% "
            "and 2% protection; anything still open exits at MARKET in the closing minute (15:59 ET)") in caplog.text
    assert "[fallback_policy] enabled=True inverse=False starts=15m after the open; 4% target and 2% stop; closing-minute market exit;" in caplog.text
    # deploy-vps.sh refuses a deploy whose startup log lacks this exact ending.
    assert "scan_until=eligible_pick_or_cutoff; market_only=True; pages_per_poll=3; stop_chunks=distinct" in caplog.text
    assert "[daily_reviews_ready] strategy=dual-session-v4 " in caplog.text and "historical_carried=0" in caplog.text
    assert "[entry_universe] $1-$20 inclusive; spread cap=disabled (both tiers)" in caplog.text
    assert "competition volume>=50000 spread cap=disabled" in caplog.text
    assert "paused=False" in caplog.text and "[selection_signal_policy] rules=matched-m5-volume-market-strength-v1 " in caplog.text  # also deploy gates
    assert ("[reach_gate_policy] rules=prior-rth-median-range-premarket-range-v1; main needs prior-session median "
            "range >= 25% and premarket range >= 30% from completed M5 bars; missing evidence never passes; "
            "two-sided main tier; the fallback is not gated") in caplog.text
    assert ("[bracket_exit_ready] dual-bracket-30-10-4-2-v5; main: CORE GTC +30% "
            "take-profit limit and 10% stop-loss per filled chunk, priced from that chunk's fill and never repriced") in caplog.text
    assert "a refused pair degrades to a plain GTC stop-loss plus the software take-profit; fallback: CORE GTC +4% target and 2% stop" in caplog.text
    assert "contingency MARKET exit in the closing minute" in caplog.text
    assert not any(marker in caplog.text for marker in ("[peak_study_ready]", "[peak_context_ready]", "[peak_news_ready]",
                                                        "[trailing_stop_ready]", "1% bot-managed"))
    assert "broker legs survive a bot outage; a close missed by an outage exits at market at the next open" in caplog.text
    assert "[review_logs] win_rate.log, top_mover.log, top3_mover.log, fallback.log" in caplog.text
    assert "[account_buying_power] sandbox: startup buying power $5000.00 " in caplog.text
    assert {"win_rate.log", "top_mover.log", "top3_mover.log", "fallback.log"} <= {path.name for path in tmp_path.iterdir()}
    assert not {"peak_study.log", "trade_accuracy.log", "main_peak.log", "fallback_peak.log", "strategy_lab.log"} & {path.name for path in tmp_path.iterdir()}
    import re
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "scripts" / "deploy-vps.sh").read_text(encoding="utf-8")
    readiness = [marker for marker in re.findall(r'\*"(.+?)"\*', script) if marker != "[account_ready]"]
    assert len(readiness) >= 8 and [marker for marker in readiness if marker not in caplog.text] == []


def test_runner_gives_the_worker_the_log_directory_and_syncs_lab_findings_every_poll(
        monkeypatch, tmp_path, caplog, review_log_cleanup):
    from datetime import datetime
    from god_help_tradebot import research, webull_history
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.schedule import EASTERN

    seen = {}
    syncs = []

    class Worker:
        def __init__(self, root, data, log_dir=None):
            seen["worker"] = (root, data, log_dir)

        def tick(self, config):
            pass

        def close(self):
            seen["closed"] = True

    def sync(self, loop, summary=None, *, force=False):
        syncs.append((summary is not None, force))
        if len(syncs) == 2:
            raise ValueError("malformed findings")

    _daily_sandbox(monkeypatch, tmp_path, datetime(2026, 11, 24, 11, 0, tzinfo=EASTERN))
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-lab-wiring"))
    monkeypatch.setattr(research, "ResearchWorker", Worker)
    monkeypatch.setattr(research.ExecutionController, "tick", lambda *args: None)
    monkeypatch.setattr(research.ExecutionController, "sync_top_mover_floor", lambda *args: None)
    monkeypatch.setattr(research.ExecutionController, "sync_lab_findings", sync)
    monkeypatch.setattr(webull_history.WebullHistoryResearch, "tick", lambda *args: {"status": "idle"})
    with caplog.at_level(logging.INFO):
        result = runner.run_bot(config=regular_session_strategy(BotConfig()), allow_entries=False, record_data=False,
                                max_polls=2, log_file=tmp_path / "bot.log")
    assert result.polls == 2
    assert seen["worker"] == (tmp_path.resolve() / "research", tmp_path.resolve() / "data", tmp_path.resolve())
    assert seen["closed"]
    # one forced adoption at startup, then one per poll; a failing sync never stops the loop
    assert syncs == [(False, True), (True, False), (True, False)]
    assert "[research_wait] ValueError: strategy-lab sync error; account execution continues" in caplog.text


def _capture_loops(monkeypatch):
    from god_help_tradebot import monitor

    loops = []

    class Capturing(monitor.MonitorLoop):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            loops.append(self)

    monkeypatch.setattr(runner, "MonitorLoop", Capturing)
    return loops


def _daily_news_config(**changes):
    import dataclasses
    from peak_scenarios import legacy_peak_config as regular_session_strategy

    return dataclasses.replace(regular_session_strategy(BotConfig()), research_enabled=False, **changes)


def test_daily_startup_attaches_the_news_service_to_the_loop_and_says_what_it_reads(
        monkeypatch, tmp_path, caplog, review_log_cleanup):
    from datetime import datetime
    from god_help_tradebot.peaknews import PeakNewsService
    from god_help_tradebot.schedule import EASTERN

    _daily_sandbox(monkeypatch, tmp_path, datetime(2026, 11, 24, 8, 0, tzinfo=EASTERN))
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-news-startup"))
    loops = _capture_loops(monkeypatch)
    with caplog.at_level(logging.INFO):
        runner.run_bot(config=_daily_news_config(), allow_entries=False, record_data=False, max_polls=0,
                       log_file=tmp_path / "bot.log")
    assert isinstance(loops[0].peak_news, PeakNewsService)
    assert ("[peak_news_ready] Yahoo Finance headlines for the held stock plus Google News on the Fed and rates, inflation and jobs, "
            "world events, market movers and the stock's sector; weight=1.00; refreshed in the background, never blocks an order; "
            "news adds up to 12 points toward an exit when it threatens the position and takes up to 6 off when it supports the run, "
            "only after price, volume or order flow already show strain, and never exits alone") in caplog.text


@pytest.mark.parametrize("broken, weight, expected", [
    (ImportError("no module"), 1.0,
     "[peak_news_wait] ImportError: news unavailable; the peak read uses price, volume, momentum and order flow only"),
    (None, 0.0, "[peak_news_ready] disabled (peak_news_weight=0); the peak read uses price, volume, momentum and order flow only"),
])
def test_news_that_cannot_start_or_is_switched_off_leaves_startup_and_the_other_evidence_alone(
        monkeypatch, tmp_path, caplog, review_log_cleanup, broken, weight, expected):
    from datetime import datetime
    from god_help_tradebot import peaknews
    from god_help_tradebot.schedule import EASTERN

    if broken is not None:
        def unavailable(*args, **kwargs):
            raise broken

        monkeypatch.setattr(peaknews, "PeakNewsService", unavailable)
    _daily_sandbox(monkeypatch, tmp_path, datetime(2026, 11, 24, 8, 0, tzinfo=EASTERN))
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-news-unavailable"))
    loops = _capture_loops(monkeypatch)
    with caplog.at_level(logging.INFO):
        runner.run_bot(config=_daily_news_config(peak_news_weight=weight), allow_entries=False, record_data=False,
                       max_polls=0, log_file=tmp_path / "bot.log")
    assert loops[0].peak_news is None
    assert expected in caplog.text
    assert "[peak_study_ready]" in caplog.text and "[top_mover_ready]" in caplog.text


def test_the_poll_loop_hands_the_held_symbols_to_the_news_status_on_every_poll(
        monkeypatch, tmp_path, review_log_cleanup):
    from datetime import datetime
    from god_help_tradebot.schedule import EASTERN

    seen = []

    class Recorder:
        def __init__(self, service, emit):
            seen.append(type(service).__name__)

        def tick(self, held):
            seen.append(held)

    monkeypatch.setattr(runner, "_NewsStatusLog", Recorder)
    _daily_sandbox(monkeypatch, tmp_path, datetime(2026, 11, 24, 11, 0, tzinfo=EASTERN))
    monkeypatch.setattr(runner, "_setup_logging", lambda path: logging.getLogger("test-news-polls"))
    result = runner.run_bot(config=_daily_news_config(), allow_entries=False, record_data=False, max_polls=2,
                            log_file=tmp_path / "bot.log")
    assert result.polls == 2
    assert seen == ["PeakNewsService", (), ()]


class _NewsStatusStub:
    """The only thing the status reporter asks of the news service."""

    def __init__(self, **status):
        self.status_value = {"headlines": {"symbol": 8, "macro": 21, "sector": 4},
                             "refresh_age_s": {"yahoo:AAA": 4.0, "google:fed": 41.4}, "failing": {}, **status}
        self.calls = 0

    def status(self):
        self.calls += 1
        if isinstance(self.status_value, Exception):
            raise self.status_value
        return self.status_value


def _news_log(service):
    lines, clock = [], {"now": 1000.0}
    return runner._NewsStatusLog(service, lambda *line: lines.append(line), lambda: clock["now"]), lines, clock


def test_the_news_status_is_reported_after_a_minute_of_holding_then_every_quarter_hour_and_restarts_per_position():
    log, lines, clock = _news_log(_NewsStatusStub())
    for second in (0, 30, 59):
        clock["now"] = 1000.0 + second
        log.tick(("AAA",))
    assert lines == []
    clock["now"] = 1060.0
    log.tick(("AAA",))
    healthy = "cached headlines symbol=8 macro=21 sector=4; stalest refresh 41s ago; all sources healthy"
    assert lines == [(logging.INFO, "peak_news", "AAA", healthy)]
    clock["now"] = 1060.0 + 899.0
    log.tick(("AAA",))
    assert len(lines) == 1
    clock["now"] = 1060.0 + 900.0
    log.tick(("AAA",))
    assert len(lines) == 2
    log.tick(())  # flat: the next position gets its own first minute
    clock["now"] = 5000.0
    log.tick(("BBB",))
    clock["now"] = 5059.0
    log.tick(("BBB",))
    assert len(lines) == 2
    clock["now"] = 5060.0
    log.tick(("BBB",))
    assert lines[-1] == (logging.INFO, "peak_news", "BBB", healthy)


def test_a_failing_news_source_is_reported_at_once_and_again_only_when_the_failing_set_changes():
    service = _NewsStatusStub()
    log, lines, clock = _news_log(service)
    log.tick(("AAA",))
    service.status_value["failing"] = {"google:world": "URLError: <urlopen error timed out>"}
    clock["now"] = 1010.0  # no waiting for the first minute when something is wrong
    log.tick(("AAA",))
    assert lines == [(logging.WARNING, "peak_news_wait", "AAA",
                      "1 news source failing: google:world (URLError); their headlines are ignored, the peak read continues on the "
                      "other evidence and each source is retried after a back-off; cached headlines symbol=8 macro=21 sector=4; "
                      "stalest refresh 41s ago")]
    clock["now"] = 1020.0
    log.tick(("AAA",))
    assert len(lines) == 1
    service.status_value["failing"]["yahoo:AAA"] = "Timeout: slow"
    clock["now"] = 1030.0
    log.tick(("AAA",))
    assert lines[-1][:2] == (logging.WARNING, "peak_news_wait")
    assert lines[-1][3].startswith("2 news sources failing: google:world (URLError), yahoo:AAA (Timeout); ")
    service.status_value["failing"] = {}
    clock["now"] = 1040.0
    log.tick(("AAA",))
    assert lines[-1][:3] == (logging.INFO, "peak_news", "AAA") and lines[-1][3].endswith("all sources healthy")
    assert len(lines) == 3
    service.status_value["failing"] = {f"google:s{number}": "URLError: x" for number in range(6)}
    clock["now"] = 1050.0
    log.tick(("AAA",))
    assert ("6 news sources failing: google:s0 (URLError), google:s1 (URLError), google:s2 (URLError), google:s3 (URLError) "
            "and 2 more; ") in lines[-1][3]


def test_a_broken_news_status_is_reported_once_per_interval_and_a_flat_book_says_nothing():
    service = _NewsStatusStub()
    log, lines, clock = _news_log(service)
    log.tick(())
    assert service.calls == 0 and lines == []
    service.status_value = RuntimeError("boom")
    for second in range(0, 65, 5):
        clock["now"] = 1000.0 + second
        log.tick(("AAA",))
    assert lines == [(logging.WARNING, "peak_news_wait", "AAA",
                      "RuntimeError: news status unavailable; the peak read continues on the other evidence")]
    clock["now"] = 1065.0
    log.tick(("AAA",))
    assert len(lines) == 1


def test_a_news_status_with_no_completed_refresh_says_so():
    log, lines, clock = _news_log(_NewsStatusStub(refresh_age_s={"yahoo:AAA": None}, headlines={}))
    log.tick(("AAA",))
    clock["now"] = 1060.0
    log.tick(("AAA",))
    assert lines == [(logging.INFO, "peak_news", "AAA",
                      "cached headlines symbol=0 macro=0 sector=0; no refresh has completed yet; all sources healthy")]

def test_poll_wakes_for_leg_cancellation_at_exit_boundary():
    from datetime import datetime
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.schedule import EASTERN

    config = regular_session_strategy(BotConfig())
    loop = SimpleNamespace(exit_plans={"AAA": object()}, _pending_limit=None, _pending_exits={},
                           _now=lambda: datetime(2026, 11, 27, 12, 58, 59, tzinfo=EASTERN))
    assert runner._poll_interval(loop, config, 30.0) == 1.0
    loop._now = lambda: datetime(2026, 11, 27, 12, 59, 1, tzinfo=EASTERN)
    assert runner._poll_interval(loop, config, 30.0) == 2.5
