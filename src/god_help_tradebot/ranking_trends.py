"""Optional, single-use M5 observations for main alternatives. Never delay a paper order."""
from datetime import datetime
from threading import Thread
from time import monotonic

from .execution_evidence import fresh, source_time
from .schedule import EASTERN, get_trading_session

SOURCE = "webull_sandbox_m5"


class TrendObserver:
    """At most two independent market-only requests per check, with a per-symbol cooldown."""

    def __init__(self, config):
        if not config.sandbox_mode or config.live_mode:
            raise ValueError("paper data only")
        self.config = config
        self.workers = []
        self.last = {}

    def observe(self, names):
        results = {}
        now = monotonic()
        self.workers = [w for w in self.workers if w.is_alive()]
        self.last = {name: stamp for name, stamp in self.last.items() if now - stamp < 2}
        for symbol in list(names)[:2]:
            if len(self.workers) >= 2 or len(self.last) >= 2 or symbol in self.last:
                continue
            self.last[symbol] = now
            worker = Thread(target=self._read, args=(symbol, results), name="paper-trend", daemon=True)
            worker.start()
            self.workers.append(worker)
        return results

    def _read(self, symbol, results):
        try:
            from .shadow_capture import _market_only, _quiet_sdk
            from .patterns import trend_direction
            with _quiet_sdk():
                feed = _market_only(self.config)
                feed.daily_peak_mode = True
                start = datetime.now(EASTERN)
                trend = trend_direction(feed, symbol)
                end = datetime.now(EASTERN)
            if trend in ("up", "down"):
                results[symbol] = dict(source=SOURCE, symbol=symbol, trend=trend,
                                       start=start.isoformat(), end=end.isoformat())
        except Exception:
            return  # Missing data disqualifies a replay requiring it.


def replay_checks(checks, raw, trace, when, allocation):
    """Only accept a second reading obtained during the correct paper checkpoint."""
    if raw.get("tier") != ("allocation" if allocation else "main"):
        return
    for symbol in trace.alternate_symbols:
        try:
            obs = raw["ranking_trends"][symbol]
            if (obs["source"] != SOURCE or obs["symbol"] != symbol or obs["trend"] not in ("up", "down")
                    or set(obs) != {"source", "symbol", "trend", "start", "end"}):
                continue
            stages = raw["stages"]
            start, end = source_time(obs["start"]), source_time(obs["end"])
            if not fresh(start, end, 30):
                continue
            if allocation:
                earliest = source_time(stages[0]["time"])
                latest = source_time(stages[-1]["time"]) if raw["entry"] else when
                key = symbol
            else:
                session = get_trading_session(when.astimezone(EASTERN).date())
                earliest = source_time(stages[-3]["time"]) if len(stages) > 2 else session.market_open
                latest = source_time(stages[-2]["time"])
                # Never substitute a validation reading for missing ranking data.
                key = symbol if len(stages) == 2 else symbol + ":recheck"
                if len(stages) > 2 and checks.get(symbol) not in ("up", "down", "unknown"):
                    continue
            if earliest <= start <= end <= latest <= when:
                checks.setdefault(key, obs["trend"])
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError):
            continue
