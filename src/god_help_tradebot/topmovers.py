"""Top Gainer / Top Loser lists: end-of-day archive, live ranks, and trade grading.

After each trading day's extended close, Webull's gainers/losers lists keep that
day's final standings until 04:00 on the next trading day. The bot archives them
once per day (data/top_movers/YYYY-MM-DD.json) and grades every main-strategy
trade against them: did the ticker finish among its direction's $1–$20 movers
(gainers for longs, losers for shorts), and in the top 3 of them?

The $1–$20 band applies to where a listed move STARTED, not where it finished.
A row's start is its board price / (1 + its change ratio): the previous close
behind a DAY_1 move. A competitor counts when its move started in the band, and
the pick also counts when the bot entered it in the band, so a $19 entry that
runs to $38 is still a $1–$20 mover. Webull returns a bounded board, not every
US stock.

Two review loggers grade every five graded main trades with a 4/5 target. Each
missed review raises a persistent level (0-4) that only ever tightens how the
main strategy orders and filters candidates by their live list rank, and records
an investigation: who actually led the list and why they were there. Level 0 is
the unchanged strategy. Fallback selection is never affected.
"""

from __future__ import annotations

import json
import math
import os
import re
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .config import BAND_MAX_PRICE, BAND_MIN_PRICE, EARLIER_EPOCHS, PEAK_PARAMETERS, STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .schedule import (
    EASTERN, equity_order_session, extended_close, get_trading_session, last_trading_minute,
    opening_scan, trading_period_day, trading_period_start,
)

LIST_TYPES = ("DAY_1", "PRE_MARKET", "AFTER_MARKET")
# Strategy epochs that grade a trade on the lists of the day it OPENED.
OPENING_DAY_STRATEGIES = ("premarket-v1", *EARLIER_EPOCHS, STRATEGY_EPOCH)
SIDES = {"gainers": "DESC", "losers": "ASC"}
LIST_LIMIT = 200
MOVER_RANK_RULES = "webull-start-price-1-20-v2"
TOP_RANK = 3
# Final-list leaders kept with every graded trade, so a missed review can say who actually led and why.
LEADER_COUNT = 5
CAPTURE_DELAY = timedelta(minutes=5)
CAPTURE_MARGIN = timedelta(minutes=5)
MAX_LEVEL = 4
KINDS = ("list", "top3")
# Live-rank cutoffs per level; the effective cutoff is the tightest active one.
LIST_CUTOFFS = {2: 200, 3: 100, 4: 50}
TOP3_CUTOFFS = {2: 50, 3: 25, 4: 10}
_ROW_FIELDS = ("symbol", "change_ratio", "price", "volume", "relative_volume_10d", "last_trade_time")
_CENT = Decimal("0.01")


def next_trading_day(day: date) -> date:
    candidate = day + timedelta(days=1)
    for _ in range(15):
        if get_trading_session(candidate) is not None:
            return candidate
        candidate += timedelta(days=1)
    return candidate


def capture_window(day: date) -> tuple[datetime, datetime] | None:
    """When the lists show `day`'s final standings: extended close + 5 min until the next 04:00 - 5 min."""
    last = last_trading_minute(day)
    if last is None:
        return None
    return last + timedelta(minutes=1) + CAPTURE_DELAY, trading_period_start(next_trading_day(day)) - CAPTURE_MARGIN


def capturable_day(now: datetime) -> date | None:
    now = now.astimezone(EASTERN)
    for back in range(8):
        day = now.date() - timedelta(days=back)
        window = capture_window(day)
        if window is not None and window[0] <= now < window[1]:
            return day
    return None


def capture_closed(day: date, now: datetime) -> bool:
    window = capture_window(day)
    return window is None or now.astimezone(EASTERN) >= window[1]


def session_rank_lists(now: datetime) -> tuple[str, ...]:
    """The list types holding the current session's standings (empty when closed)."""
    now = now.astimezone(EASTERN)
    session = equity_order_session(now)
    if session == "CORE":
        return ("DAY_1",)
    if session == "ALL":
        today = get_trading_session(now.date())
        if today is not None and now < today.market_open:
            return ("PRE_MARKET",)
        return ("DAY_1", "AFTER_MARKET")
    return ()


def _number(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (OverflowError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def board_price(row: dict[str, Any]) -> float | None:
    """Price on this provider board at capture, never a later quote or the bot's fill."""
    return _number(row.get("price") if row.get("price") is not None else row.get("close"))


def start_price(row: dict[str, Any]) -> float | None:
    """Where the row's listed move started: board price / (1 + change ratio), in whole cents.

    That is the previous close for DAY_1 and PRE_MARKET rows, the regular close for
    AFTER_MARKET rows and the price a few minutes earlier on the MIN_3/MIN_5 surge
    lists. None when the row cannot establish it.
    """
    price, change = board_price(row), _number(row.get("change_ratio"))
    if price is None or price <= 0 or change is None or change <= -1:
        return None
    try:
        start = (Decimal(str(price)) / (1 + Decimal(str(change)))).quantize(_CENT, ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return float(start)


def entered_in_band(trade: dict[str, Any]) -> bool:
    """Did the bot lock this pick in at $1-$20? Then the pick's move started in the band."""
    if trade.get("strategy") == STRATEGY_EPOCH:
        return True  # the installed strategy enters only on an in-band bid, ask and last
    try:
        average = (Decimal(str(trade["entry_average_price"])) if trade.get("entry_average_price") is not None
                   else Decimal(str(trade["entry_notional"])) / Decimal(str(trade["entry_quantity"])))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False
    return average.is_finite() and Decimal(str(BAND_MIN_PRICE)) <= average <= Decimal(str(BAND_MAX_PRICE))


def _symbol(row: dict[str, Any]) -> str:
    return str(row.get("symbol") or "").strip().upper()


def _board(rows: Sequence[dict[str, Any]] | None, side: str) -> list[tuple[str, dict[str, Any], bool]] | None:
    """Direction-matching rows in provider order as (symbol, row, move started at $1-$20).

    None means a missing board or a row whose direction, start or identity cannot be established.
    """
    if rows is None:
        return None
    board: list[tuple[str, dict[str, Any], bool]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        change = _number(row.get("change_ratio"))
        if change is None:
            return None
        if (side == "gainers" and change <= 0) or (side == "losers" and change >= 0):
            continue
        start = start_price(row)
        if start is None:
            return None
        qualifies = BAND_MIN_PRICE <= start <= BAND_MAX_PRICE
        symbol = _symbol(row)
        if not symbol:
            if qualifies:
                return None  # an anonymous qualifying row would shift every later rank
            continue
        if symbol not in seen:
            seen.add(symbol)
            board.append((symbol, row, qualifies))
    return board


def _band_board(rows: Sequence[dict[str, Any]] | None, side: str,
                include: str | None = None) -> list[dict[str, Any]] | None:
    """Rankable subset of the returned Webull board (not an exchange-wide price-filtered feed).

    Keeps rows whose listed move started at $1-$20, plus `include` (a pick the bot entered in
    the band) whatever its start. None means a missing board or a row whose eligibility/placement
    cannot be established. An empty list means no returned row qualified. Preserve the
    provider's move ordering.
    """
    board = _board(rows, side)
    if board is None:
        return None
    include = include.strip().upper() if include else None
    return [row for symbol, row, qualifies in board if qualifies or symbol == include][:LIST_LIMIT]


def list_rank(rows: Sequence[dict[str, Any]] | None, symbol: str, side: str, *,
              locked_in: bool = False) -> tuple[int | None, float | None]:
    """1-based position among direction-matching rows whose move started at $1-$20 on this provider board.

    `locked_in`: the pick was entered at $1-$20, so it is ranked among those rows whatever its own start.
    """
    symbol = symbol.strip().upper()
    for index, row in enumerate(_band_board(rows, side, symbol if locked_in else None) or ()):
        if _symbol(row) == symbol:
            return index + 1, round(float(row["change_ratio"]) * 100, 4)
    return None, None


def live_ranks(lists: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, int]]:
    """Best rank per symbol per side across the fetched lists: {"gainers": {SYM: rank}, ...}.

    Each rank is the one the symbol would be graded at if the bot locked it in now: its position
    among rows whose move started at $1-$20, counting itself. Discovery attaches ranks only to
    candidates it could enter in the band.
    """
    ranks: dict[str, dict[str, int]] = {"gainers": {}, "losers": {}}
    for key, rows in lists.items():
        side = key.split(":", 1)[0]
        if side not in ranks:
            continue
        board = _board(rows, side)
        if board is None:
            # A row of unknown start could displace every later rank. Do not certify this poll.
            return {"gainers": {}, "losers": {}}
        above = 0
        for symbol, _, qualifies in board:
            rank = above + 1
            if rank > LIST_LIMIT:
                break
            if rank < ranks[side].get(symbol, LIST_LIMIT + 1):
                ranks[side][symbol] = rank
            above += qualifies
    return ranks


def _trade_time(trade: dict[str, Any], field: str) -> datetime:
    return datetime.fromisoformat(trade[field]).astimezone(EASTERN)


def trade_day(trade: dict[str, Any]) -> date:
    """Current strategy: the opening day's boards. Historical trades keep their closing-period attribution."""
    field = "opened_at" if trade.get("strategy") in OPENING_DAY_STRATEGIES else "closed_at"
    return trading_period_day(_trade_time(trade, field))


def applicable_lists(trade: dict[str, Any]) -> tuple[str, ...]:
    """Grade current picks on their entry session's boards; legacy trades retain held-session rules."""
    opened = _trade_time(trade, "opened_at")
    day = trade_day(trade)
    session = get_trading_session(day)
    if trade.get("strategy") in (*EARLIER_EPOCHS, STRATEGY_EPOCH):
        return ("DAY_1",)
    if trade.get("strategy") == "premarket-v1":
        if session is not None and trading_period_start(day) <= opened < session.market_open:
            return ("DAY_1", "PRE_MARKET")
        return ("DAY_1",)
    closed = _trade_time(trade, "closed_at")
    names = ["DAY_1"]
    if session is not None:
        if opened < session.market_open and closed >= trading_period_start(day):
            names.append("PRE_MARKET")
        if closed >= session.market_close and opened < datetime.combine(day, extended_close(session), EASTERN):
            names.append("AFTER_MARKET")
    return tuple(names)


def list_leaders(rows: Sequence[dict[str, Any]] | None, side: str, count: int = LEADER_COUNT,
                 include: str | None = None) -> list[dict[str, Any]]:
    """The tickers that ACTUALLY held the top spots of a final list, with the numbers behind their moves."""
    leaders: list[dict[str, Any]] = []
    for index, row in enumerate((_band_board(rows, side, include) or [])[:count]):
        item: dict[str, Any] = {"rank": index + 1, "symbol": _symbol(row),
                                "change_percent": round(float(row["change_ratio"]) * 100, 2),
                                "start_price": start_price(row), "price": board_price(row)}
        for name, field in (("volume", "volume"), ("relative_volume", "relative_volume_10d")):
            try:
                value = float(row[field])
            except (KeyError, TypeError, ValueError):
                continue
            if value == value and abs(value) != float("inf"):
                item[name] = round(value, 4)
        leaders.append(item)
    return leaders


def adjustment_text(kind: str, level: int) -> str:
    """What a persistent level changes in the live main roster (mirrors apply_mover_levels)."""
    cutoff = (TOP3_CUTOFFS if kind == "top3" else LIST_CUTOFFS).get(level)
    if kind == "top3":
        order = "main candidates are ordered by their live board rank"
        return f"{order} and must hold a live rank within the top {cutoff}" if cutoff else order
    if cutoff:
        return f"main candidates must hold a live rank within the top {cutoff}"
    return "main candidates already on a live board now rank ahead of unlisted ones"


def investigation_text(line: dict[str, Any], review: dict[str, Any]) -> str:
    """One readable line for a missed review: where the pick finished versus who really led the list."""
    rank = line.get("rank")
    placed = f"finished #{rank}" if rank is not None else "was not on the list"
    shown = TOP_RANK if review.get("kind") == "top3" else LEADER_COUNT
    leaders = list(line.get("leaders") or ())[:shown]
    if leaders:
        led = "the list was actually led by " + "; ".join(
            f"#{item['rank']} {item['symbol']} {item['change_percent']:+.1f}%"
            + (f" from ${item['start_price']:g} to ${item['price']:g}"
               if item.get("start_price") is not None and item.get("price") is not None
               else f" at ${item['price']:g}" if item.get("price") is not None else "")
            + (f" on {item['relative_volume']:.1f}x relative volume" if "relative_volume" in item else "")
            for item in leaders
        )
        why = "; ".join(reason for reason in map(_leader_reason, leaders) if reason)
        if why:
            led += f" ({why})"
    else:
        led = "the list's leaders were not recorded"
    level = review["level"]
    return (f"{line['direction']} {line['day']}: {placed}; {led}. "
            f"Adjustment now in force (level {level}/4, persistent): {adjustment_text(review['kind'], level)}.")


def _leader_reason(item: dict[str, Any]) -> str:
    traits = []
    if item.get("relative_volume", 0) >= 3:
        traits.append("volume surge")
    if abs(item["change_percent"]) >= 15:
        traits.append("outsized move")
    return f"{item['symbol']}: {' + '.join(traits)}" if traits else ""


def placement_text(result: dict[str, Any]) -> str:
    """Where a graded pick placed, with the start and board prices behind its $1-$20 eligibility."""
    if not result.get("on_list"):
        return "not listed"
    name = result["best_list"]
    text = f"#{result['best_rank']} on {name}"
    placements: dict[str, Any] = result.get("lists") or {}
    placement: dict[str, Any] = placements.get(name) or {}
    start, board = placement.get("start_price"), placement.get("board_price")
    if start is not None and board is not None:
        text += f"; started ${start:.2f}, board ${board:.2f}"
        if not BAND_MIN_PRICE <= start <= BAND_MAX_PRICE:
            text += "; entered at $1-$20"
    return text


def grade_trade(trade: dict[str, Any], lists: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Grade the entry-day pick against the final standings of moves that started at $1-$20.

    A competitor counts when its listed move started in the band; the pick also counts when
    the bot entered it in the band. Where either finished (a $19 entry that ends at $38) is irrelevant.
    """
    side = "losers" if trade["direction"] == "short" else "gainers"
    symbol = str(trade["symbol"]).strip().upper()
    locked_in = entered_in_band(trade)
    placements: dict[str, dict[str, Any]] = {}
    for name in applicable_lists(trade):
        rows = lists.get(f"{side}:{name}")
        board = _board(rows, side)
        if (name == "DAY_1" and not rows) or rows is None or board is None:
            return {"status": "unavailable", "reason": f"missing or unrankable $1-$20 start board: {side}:{name}",
                    "best_rank": None, "side": side, "rank_rules": MOVER_RANK_RULES}
        rank, change = list_rank(rows, symbol, side, locked_in=locked_in)
        own = next((row for listed, row, _ in board if listed == symbol), None)
        if own is None:
            own = next((row for row in rows if _symbol(row) == symbol), None)
        placements[name] = {"rank": rank, "change_percent": change,
                            "board_price": board_price(own) if own is not None else None,
                            "start_price": start_price(own) if own is not None else None}
    ranked = [(item["rank"], name) for name, item in placements.items() if item["rank"] is not None]
    best_rank, best_list = min(ranked) if ranked else (None, None)
    return {"status": "graded", "side": side, "lists": placements, "best_rank": best_rank, "best_list": best_list,
            "rank_rules": MOVER_RANK_RULES, "entered_in_band": locked_in,
            "on_list": best_rank is not None, "top3": best_rank is not None and best_rank <= TOP_RANK,
            "leaders": list_leaders(lists.get(f"{side}:DAY_1"), side, include=symbol if locked_in else None)}


def _trim(row: dict[str, Any]) -> dict[str, Any]:
    trimmed = {field: row.get(field) for field in _ROW_FIELDS if row.get(field) is not None}
    if "price" not in trimmed and row.get("close") is not None:
        trimmed["price"] = row["close"]
    return trimmed


def _dominant_trade_day(rows: Iterable[dict[str, Any]]) -> date | None:
    """Most common Eastern date of the rows' last trades (overnight prints can't skew it)."""
    from collections import Counter
    from .orderflow import market_time

    stamps = [market_time(row.get("last_trade_time")) for row in rows if row.get("last_trade_time")]
    days = Counter(stamp.date() for stamp in stamps if stamp is not None)
    return days.most_common(1)[0][0] if days else None


def fetch_mover_lists(broker: Any, list_types: Sequence[str] = LIST_TYPES,
                      sides: Sequence[str] = tuple(SIDES)) -> dict[str, list[dict[str, Any]]]:
    """Fetch full gainers/losers lists; any failure raises so a capture is never partial."""
    from .broker import US_STOCK_CATEGORY

    screener = broker.session.data_client.screener
    lists: dict[str, list[dict[str, Any]]] = {}
    for list_type in list_types:
        for side in sides:
            response = screener.list_gainers_losers(rank_type=list_type, category=US_STOCK_CATEGORY,
                                                    sort_by="CHANGE_RATIO", direction=SIDES[side])
            status = getattr(response, "status_code", 200)
            if status == 429:
                raise RuntimeError("HTTP Status: 429; top mover list rate limited")
            if status != 200:
                raise ValueError(f"top mover list {side}:{list_type} returned HTTP {status}")
            payload = response.json()
            rows = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                raise ValueError(f"top mover list {side}:{list_type} has no rows")
            if _band_board(rows, side) is None:
                raise ValueError(f"unrankable {side}:{list_type} board: missing price or ranking data")
            lists[f"{side}:{list_type}"] = [_trim(row) for row in rows]
    return lists


class MoverListArchive:
    """One validated JSON file per trading day holding that day's final lists."""

    def __init__(self, root: str | Path = Path("data") / "top_movers") -> None:
        self.root = Path(root)

    def path(self, day: date) -> Path:
        return self.root / f"{day.isoformat()}.json"

    def load(self, day: date) -> dict[str, list[dict[str, Any]]] | None:
        path = self.path(day)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        lists = payload.get("lists") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or payload.get("day") != day.isoformat() or not isinstance(lists, dict) or any(
            not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows) for rows in lists.values()
        ):
            return None
        if any(not lists.get(f"{side}:DAY_1") or _band_board(lists[f"{side}:DAY_1"], side) is None for side in SIDES):
            return None
        return lists

    def save(self, day: date, lists: dict[str, list[dict[str, Any]]], captured_at: datetime) -> None:
        if not lists.get("gainers:DAY_1") or not lists.get("losers:DAY_1"):
            raise ValueError("final DAY_1 gainers/losers lists are empty")
        if any(_band_board(rows, key.split(":", 1)[0]) is None for key, rows in lists.items()):
            raise ValueError("unrankable final board: missing price or ranking data")
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"day": day.isoformat(), "captured_at": captured_at.isoformat(),
                   "source": "webull_screener_change_ratio", "limit": LIST_LIMIT, "lists": lists}
        temporary = self.path(day).with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(temporary, self.path(day))

    def capture(self, broker: Any, now: datetime,
                fetch: Callable[[Any], dict[str, list[dict[str, Any]]]] = fetch_mover_lists) -> date | None:
        """Archive the capturable day's lists once; returns the day archived, else None."""
        day = capturable_day(now)
        if day is None or self.load(day) is not None:
            return None
        lists = fetch(broker)
        if not lists.get("gainers:DAY_1") or not lists.get("losers:DAY_1"):
            raise ValueError("final DAY_1 gainers/losers lists are empty")
        shown = _dominant_trade_day(lists["gainers:DAY_1"] + lists["losers:DAY_1"])
        if shown is not None and shown != day:
            raise ValueError(f"lists show {shown.isoformat()} standings, expected {day.isoformat()}")
        self.save(day, lists, now)
        return day


def review_level(history: Sequence[dict[str, Any]]) -> int:
    return min(MAX_LEVEL, sum(review["wins"] < 4 for review in history))


def rank_cutoff(list_level: int, top3_level: int) -> int | None:
    cutoffs = [LIST_CUTOFFS[level] for level in (list_level,) if level in LIST_CUTOFFS]
    cutoffs += [TOP3_CUTOFFS[level] for level in (top3_level,) if level in TOP3_CUTOFFS]
    return min(cutoffs) if cutoffs else None


def apply_mover_levels(items: list[Any], rank_of: Callable[[Any], int | None],
                       list_level: int, top3_level: int) -> list[Any]:
    """Tighten an ordered main roster by live list rank; level 0/0 returns it unchanged.

    List level 1 moves listed candidates ahead (stable); top-3 level 1 orders by
    best rank. Levels 2-4 also drop candidates ranked worse than the cutoff.
    """
    if not list_level and not top3_level:
        return items
    cutoff = rank_cutoff(list_level, top3_level)
    if cutoff is not None:
        items = [item for item in items if (rank_of(item) or cutoff + 1) <= cutoff]
    if top3_level:
        return sorted(items, key=lambda item: rank_of(item) or LIST_LIMIT + 1)
    return sorted(items, key=lambda item: rank_of(item) is None)


# --- Research backtest: which persistent levels best capture final top-3 movers ---

STUDY_VERSION = 11
STUDY_MIN_DAYS = 10
STUDY_MIN_COVERAGE = 0.5
STUDY_MAX_DAYS = 60
STUDY_SAMPLE = timedelta(minutes=5)
STUDY_COMBOS = tuple((list_level, top3_level) for list_level in range(MAX_LEVEL + 1) for top3_level in range(MAX_LEVEL + 1))
_RANK_BUCKETS = ((1, 3, "1-3"), (4, 10, "4-10"), (11, 25, "11-25"), (26, 50, "26-50"), (51, LIST_LIMIT, "51-200"))
_STEP_TIME = re.compile(r'^\{"time":\s*"([^"]+)"')
_SHORT_PROFILES = ("fade", "loser")


def _study_roster(snapshots: list[Any], config: Any, shorts: bool) -> list[Any]:
    """The live main roster order (highest_score_priority), before any top-mover level."""
    from .screen import (
        ProfiledCandidate, screen_candidates, screen_fade_candidates, screen_loser_candidates, screen_prepop_candidates,
    )

    if config.timed_trailing_mode:
        from .screen import rank_opening_profiles
        return rank_opening_profiles(snapshots, config, allow_shorts=shorts)

    combined = [ProfiledCandidate(candidate, "momentum") for candidate in screen_candidates(snapshots, config)]
    combined += [ProfiledCandidate(candidate, "prepop") for candidate in screen_prepop_candidates(snapshots, config)]
    if shorts:
        combined += [ProfiledCandidate(candidate, "fade") for candidate in screen_fade_candidates(snapshots, config)]
        combined += [ProfiledCandidate(candidate, "loser") for candidate in screen_loser_candidates(snapshots, config)]
    priority = {"prepop": 0, "momentum": 1, "fade": 2, "loser": 3}
    combined.sort(key=lambda item: (-item.candidate.score, priority[item.profile], item.candidate.snapshot.symbol))
    return combined


def _study_rank(item: Any) -> int | None:
    snapshot = item.candidate.snapshot
    return snapshot.loser_rank if item.profile in _SHORT_PROFILES else snapshot.gainer_rank


def _study_day(path: Path, day: date, lists: dict[str, list[dict[str, Any]]], config: Any,
               now: datetime, sample: timedelta) -> dict[str, Any]:
    """Stream one recorded day; JSON-safe counts per level pair plus live-rank diagnostics."""
    from .backtest import _snapshot_from

    shorts = bool(getattr(config, "allow_shorts", False))
    lead = config.scan_lead_minutes
    final = live_ranks({key: rows for key, rows in lists.items() if key.endswith(":DAY_1")})
    counts = {f"{list_level},{top3_level}": [0, 0, 0, 0] for list_level, top3_level in STUDY_COMBOS}  # steps, picks, list hits, top3 hits
    buckets = {side: {label: [0, 0] for *_, label in _RANK_BUCKETS} | {"unranked": [0, 0]} for side in SIDES}
    last: datetime | None = None
    steps = 0
    session = get_trading_session(day)
    if session is None:
        raise ValueError("mover study requires a trading session")
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            match = _STEP_TIME.match(line)
            if match is None or '_rank"' not in line:
                continue
            try:
                stamp = datetime.fromisoformat(match.group(1))
                if stamp.tzinfo is None:
                    continue
                when = stamp.astimezone(EASTERN)
            except ValueError:
                continue
            if (when > now or when.date() != day or not opening_scan(when, lead)
                    or (last is not None and when - last < sample and not (last < session.market_open <= when))):
                continue
            try:
                rows = json.loads(line).get("snapshots") or []
                # The recorder keeps only a rotated subset of candidates. A historical global rank
                # cannot be reconstructed by renumbering that subset, even if its own rows have prices.
                if not rows or any(row.get("mover_rank_rules") != MOVER_RANK_RULES for row in rows):
                    continue
                snapshots = [_snapshot_from(item, when=when) for item in rows]
                snapshots = [item for item in snapshots
                             if all(config.accepts_price(price) for price in (item.price, item.bid, item.ask))]
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                continue
            if not any(snapshot.gainer_rank is not None or snapshot.loser_rank is not None for snapshot in snapshots):
                continue
            last = when
            steps += 1
            for snapshot in snapshots:
                for side, rank in (("gainers", snapshot.gainer_rank), ("losers", snapshot.loser_rank)):
                    if side == "losers" and not shorts:
                        continue
                    label = next((name for low, high, name in _RANK_BUCKETS if rank is not None and low <= rank <= high),
                                 "unranked")
                    finish = final[side].get(snapshot.symbol)
                    buckets[side][label][0] += 1
                    buckets[side][label][1] += finish is not None and finish <= TOP_RANK
            roster = _study_roster(snapshots, config, shorts)
            for combo in STUDY_COMBOS:
                item = counts[f"{combo[0]},{combo[1]}"]
                item[0] += 1
                head = apply_mover_levels(roster, _study_rank, *combo)
                if not head:
                    continue
                pick = head[0]
                finish = final["losers" if pick.profile in _SHORT_PROFILES else "gainers"].get(pick.candidate.snapshot.symbol)
                item[1] += 1
                item[2] += finish is not None
                item[3] += finish is not None and finish <= TOP_RANK
    return {"steps": steps, "counts": counts, "buckets": buckets}


def study_fingerprint(config: BotConfig, sample: timedelta = STUDY_SAMPLE) -> str:
    from .selection_signals import SELECTION_RULES
    import dataclasses
    import hashlib

    fields = {key: value for key, value in dataclasses.asdict(regular_session_strategy(config)).items()
              if key not in PEAK_PARAMETERS}
    payload = {"config": fields, "strategy_epoch": STRATEGY_EPOCH, "selection_rules": SELECTION_RULES, "study": STUDY_VERSION,
               "rank_rules": MOVER_RANK_RULES,
               "sample": sample.total_seconds(), "limit": LIST_LIMIT}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def run_top_mover_study(data_dir: str | Path, config: BotConfig, *, now: datetime, cache_path: str | Path | None = None,
                        max_days: int = STUDY_MAX_DAYS, sample: timedelta = STUDY_SAMPLE) -> dict[str, Any]:
    """Replay recorded main rosters against archived final lists for all 25 level combinations.

    Credential-free and streaming (one JSONL line at a time, sampled every 5
    minutes, from the pre-open scan through the three-minute selection window,
    graded against DAY_1). This measures roster ordering, not executable
    trades or confirmed peaks. The head under each
    (list, top3) level pair is graded against that day's final Top Gainer/Loser
    lists. Finished days are cached, so each is scanned once. A pair is
    recommended only with >= 10 days of picks, >= 50% of level 0/0's coverage,
    a strictly better top-3 rate, and no worse list rate than level 0/0.
    The same days select and score the pair: this is advisory, never live-policy evidence.
    """
    data_dir = Path(data_dir)
    config = regular_session_strategy(config)
    archive = MoverListArchive(data_dir / "top_movers")
    days = sorted(date.fromisoformat(path.stem) for path in archive.root.glob("*.json")
                  if len(path.stem) == 10 and path.stem[4] == "-")[-max_days:] if archive.root.exists() else []
    fingerprint = study_fingerprint(config, sample)
    cache: dict[str, Any] = {}
    if cache_path is not None and Path(cache_path).exists():
        try:
            stored = json.loads(Path(cache_path).read_text(encoding="utf-8"))
            if isinstance(stored, dict) and stored.get("fingerprint") == fingerprint and isinstance(stored.get("days"), dict):
                cache = stored["days"]
        except (OSError, ValueError):
            cache = {}
    results: dict[str, Any] = {}
    for day in days:
        path = data_dir / f"{day.isoformat()}.jsonl"
        lists = archive.load(day)
        window = capture_window(day)
        if (lists is None or any(f"{side}:DAY_1" not in lists for side in SIDES)
                or not path.exists() or window is None or now < window[0]):
            continue
        key = ":".join(f"{stat.st_size}:{stat.st_mtime_ns}" for stat in (path.stat(), archive.path(day).stat()))
        cached = cache.get(day.isoformat())
        if isinstance(cached, dict) and cached.get("key") == key:
            results[day.isoformat()] = cached
            continue
        results[day.isoformat()] = {"key": key, **_study_day(path, day, lists, config, now, sample)}
    if cache_path is not None:
        Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(cache_path).with_suffix(".tmp")
        temporary.write_text(json.dumps({"fingerprint": fingerprint, "days": results}, allow_nan=False), encoding="utf-8")
        os.replace(temporary, cache_path)

    ranked = [result for result in results.values() if result["steps"]]
    buckets = {side: {label: [0, 0] for *_, label in _RANK_BUCKETS} | {"unranked": [0, 0]} for side in SIDES}
    for result in ranked:
        for side, values in result["buckets"].items():
            for label, (seen, hits) in values.items():
                buckets[side][label][0] += seen
                buckets[side][label][1] += hits

    def summarize(combo: tuple[int, int]) -> dict[str, Any]:
        rows = [result["counts"][f"{combo[0]},{combo[1]}"] for result in ranked]
        steps = sum(row[0] for row in rows)
        picks = sum(row[1] for row in rows)
        days_with_picks = [row for row in rows if row[1]]
        count = len(days_with_picks)
        return {"list_level": combo[0], "top3_level": combo[1], "days_with_picks": count, "steps": steps, "picks": picks,
                "coverage": round(picks / steps, 4) if steps else 0.0,
                "list_rate": round(sum(row[2] / row[1] for row in days_with_picks) / count, 4) if count else 0.0,
                "top3_rate": round(sum(row[3] / row[1] for row in days_with_picks) / count, 4) if count else 0.0}

    combos = [summarize(combo) for combo in STUDY_COMBOS]
    baseline = combos[0]
    recommended, reason = None, "insufficient_data"
    if baseline["days_with_picks"] >= STUDY_MIN_DAYS:
        eligible = [item for item in combos[1:] if item["days_with_picks"] >= STUDY_MIN_DAYS
                    and item["coverage"] >= STUDY_MIN_COVERAGE * baseline["coverage"]
                    and item["top3_rate"] > baseline["top3_rate"] and item["list_rate"] >= baseline["list_rate"]]
        if eligible:
            best = max(eligible, key=lambda item: (item["top3_rate"], item["list_rate"], item["coverage"],
                                                   -item["list_level"] - item["top3_level"]))
            recommended = {"list": best["list_level"], "top3": best["top3_level"]}
            reason = "improves_top3_capture"
        else:
            reason = "no_combination_beats_level_0"
    return {"version": STUDY_VERSION, "fingerprint": fingerprint, "generated_at": now.isoformat(),
            "rank_rules": MOVER_RANK_RULES,
            "grade_basis": "returned DAY_1 rows whose move started at $1-$20; a pick in the band when sampled also counts",
            "advisory_only": True, "validation": "in_sample_no_holdout",
            "archived_days_examined": len(results),
            "days_with_ranked_steps": len(ranked), "ranked_steps": sum(result["steps"] for result in ranked),
            "sample_minutes": int(sample.total_seconds() // 60), "baseline": baseline, "combos": combos,
            "recommended": recommended, "reason": reason,
            "final_top3_rate_by_live_rank": {
                side: {label: {"observations": seen, "finished_top3": hits, "rate": round(hits / seen, 4) if seen else None}
                       for label, (seen, hits) in values.items()}
                for side, values in buckets.items()}}


__all__ = [
    "KINDS", "LIST_TYPES", "MAX_LEVEL", "MOVER_RANK_RULES", "MoverListArchive", "TOP_RANK", "adjustment_text", "applicable_lists",
    "apply_mover_levels", "capturable_day", "capture_closed", "capture_window", "entered_in_band", "fetch_mover_lists",
    "grade_trade", "investigation_text", "list_leaders", "list_rank", "live_ranks", "next_trading_day", "placement_text",
    "rank_cutoff", "review_level", "run_top_mover_study", "session_rank_lists", "start_price", "study_fingerprint", "trade_day",
]
