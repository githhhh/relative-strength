"""Market-session and publication contract; RS ranking formula stays in rs_ranking."""
from __future__ import annotations

import csv
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# A conservative fail-closed guard against truncated Yahoo/NASDAQ downloads.
MIN_BASELINE_RATIO = 0.95
RATING_FIELDS = ("Percentile", "1M_RS_Percentile", "3M_RS_Percentile", "6M_RS_Percentile")


def latest_completed_session(now: datetime | None = None, calendar=None) -> date:
    """Resolve the latest completed XNYS session, including holidays/early closes."""
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if calendar is None:
        import exchange_calendars
        calendar = exchange_calendars.get_calendar("XNYS")
    local_date = now.astimezone(ZoneInfo("America/New_York")).date()
    session = calendar.date_to_session(local_date.isoformat(), direction="previous")
    if session.date() == local_date and now < calendar.session_close(session):
        session = calendar.previous_session(session)
    return session.date()


def previous_market_session(session: date, calendar=None) -> date:
    """Previous actual XNYS trading session (not previous calendar day)."""
    if calendar is None:
        import exchange_calendars
        calendar = exchange_calendars.get_calendar("XNYS")
    return calendar.previous_session(session.isoformat()).date()


def publication_lag(session: date, expected: date) -> int:
    if session == expected:
        return 0
    if session == previous_market_session(expected):
        return 1
    raise ValueError(f"RS session {session} is outside the allowed window for {expected}")


def download_window(session: date) -> tuple[date, date]:
    # yfinance end is exclusive. Keep the same 18-month history window.
    return session - timedelta(days=365 + 183), session + timedelta(days=1)


def candle_session(candles: list[dict]) -> date:
    if not candles:
        raise ValueError("missing candles")
    # yfinance ignore_tz=True produces date-labelled daily bars.
    last = candles[-1]
    close = float(last["close"])
    if not math.isfinite(close) or close <= 0:
        raise ValueError("invalid latest close")
    return datetime.fromtimestamp(last["datetime"], timezone.utc).date()


def is_current(candles: list[dict], session: date) -> bool:
    try:
        return candle_session(candles) == session
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


class ReferenceHistoryError(ValueError):
    """A downloaded benchmark did not meet the requested session/coverage."""

    def __init__(self, ticker: str, expected: date, actual: date | None, count: int):
        self.actual_session = actual
        self.candle_count = count
        super().__init__(
            f"Reference {ticker} lacks complete history for {expected}: "
            f"latest={actual}, candles={count} (required >=252)"
        )


def validate_reference(candles: list[dict], session: date, ticker: str) -> None:
    """Fail closed with the observed reference date and coverage, not a guessed date."""
    try:
        actual = candle_session(candles)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        actual = None
    if actual != session or len(candles) < 252:
        raise ReferenceHistoryError(ticker, session, actual, len(candles))


def should_generate(previous: Path | None, session: date) -> bool:
    if previous is None:
        return True
    manifest = previous / "rs_meta.json"
    if not manifest.exists():
        return True  # first autonomous publication
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    if meta.get("schema_version") != 1:
        raise ValueError("invalid previous RS manifest")
    prior = date.fromisoformat(meta["market_session"])
    if prior > session:
        raise ValueError("publication would regress the market session")
    return prior < session


def read_rows(path: Path, required: tuple[str, ...]) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not set(required) <= set(reader.fieldnames):
            raise ValueError(f"{path.name}: missing required columns")
        rows = list(reader)
    if not rows:
        raise ValueError(f"{path.name}: empty output")
    return rows


def index_rows(rows: list[dict], key: str) -> dict[str, dict]:
    result = {}
    for row in rows:
        name = (row.get(key) or "").strip()
        if not name or name in result:
            raise ValueError(f"missing/duplicate {key}: {name}")
        for field in RATING_FIELDS:
            if field not in row:
                raise ValueError(f"missing rating {field}")
            value = float(row[field])
            if not math.isfinite(value) or not 0 <= value <= 99:
                raise ValueError(f"invalid {field} for {name}")
        result[name] = row
    return result


def validate_anchors(path: Path, session: date) -> None:
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    if len(rows) != 35 or any(len(row) != 6 for row in rows):
        raise ValueError("RSRATING.csv must contain 35 six-column rows")
    dates = [datetime.strptime(row[0], "%Y%m%dT").date() for row in rows]
    values = [float(row[4]) for row in rows]
    if (max(dates) != session or dates != sorted(set(dates))
            or any(not math.isfinite(v) or v <= 0 for v in values)
            or len(set(values)) != 7 or any(values.count(v) != 5 for v in set(values))):
        raise ValueError("RSRATING.csv dates/anchors are invalid")


def validate_and_manifest(output: Path, session: date, previous: Path | None, *, expected_session: date | None = None) -> dict:
    """Validate a single coherent CSV bundle before writing the publication marker."""
    expected_session = expected_session or session
    lag = publication_lag(session, expected_session)
    if not should_generate(previous, session):
        raise ValueError(f"RS session {session} is already published")
    stock_fields = ("Ticker", "Industry", *RATING_FIELDS)
    industry_fields = ("Industry", "Tickers", *RATING_FIELDS)
    stocks = index_rows(read_rows(output / "rs_stocks.csv", stock_fields), "Ticker")
    industries = index_rows(read_rows(output / "rs_industries.csv", industry_fields), "Industry")
    top = index_rows(read_rows(output / "rs_stocks_1.csv", stock_fields), "Ticker")
    bottom = index_rows(read_rows(output / "rs_stocks_2.csv", stock_fields), "Ticker")
    if (top.keys() & bottom.keys() or {**top, **bottom} != stocks
            or any(float(r["Percentile"]) < 50 for r in top.values())
            or any(float(r["Percentile"]) >= 50 for r in bottom.values())):
        raise ValueError("split stock outputs do not match full stock output")
    seen = set()
    for name, row in industries.items():
        members = [symbol.strip() for symbol in row["Tickers"].split(",")]
        if len(members) < 2 or len(set(members)) != len(members):
            raise ValueError(f"invalid members: {name}")
        for symbol in members:
            if symbol not in stocks or stocks[symbol]["Industry"] != name or symbol in seen:
                raise ValueError(f"inconsistent industry membership: {name}/{symbol}")
            seen.add(symbol)
    validate_anchors(output / "RSRATING.csv", session)

    if previous is not None:
        for filename, key, count in (
            ("rs_stocks.csv", "Ticker", len(stocks)),
            ("rs_industries.csv", "Industry", len(industries)),
        ):
            baseline = len(read_rows(previous / filename, (key,)))
            if count < baseline * MIN_BASELINE_RATIO:
                raise ValueError(f"{filename}: coverage {count}/{baseline} below {MIN_BASELINE_RATIO:.0%}")

    meta = {
        "schema_version": 1,
        "market_session": session.isoformat(),
        "expected_market_session": expected_session.isoformat(),
        "lag_sessions": lag,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "stock_count": len(stocks),
        "industry_count": len(industries),
    }
    (output / "rs_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta
