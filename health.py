"""Source-level freshness and Money owed feed truth.

Omitted metadata is unknown, never a verified check. A zero-row Money owed
list is a verified empty balance only when the 3D Maritime and FiFi4 feed
was fully covered, complete, and timestamped in the past.
"""
import datetime as dt

from dates import PACIFIC, calendar_day, parse_moment, pacific_now, pacific_today
from shape import MONEY_BUSINESSES, money_business

STATUSES = ("fresh", "stale", "missing", "error", "unknown")
FEED_STALE_HOURS = 24
FEED_AMBER_HOURS = 12
MONEY_FEED_KEYS = ("money_owed", "money-owed", "owed")
MONEY_SCOPE = tuple(MONEY_BUSINESSES)
COVERAGE_STAMPS = ("checked_at", "as_of", "generated_at", "at", "last_attempt_at", "last_complete_at")


def _status(value):
    text = str(value or "").strip().lower()
    if text in STATUSES:
        return text
    return None


def _clock(now):
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if getattr(now, "tzinfo", None) is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now


def stamp_is_future(value, now=None):
    """True when a source timestamp is after now. Date-only uses Pacific today."""
    if value in (None, ""):
        return False
    clock = _clock(now)
    moment = parse_moment(value)
    if moment is not None:
        return moment > clock
    day = calendar_day(value)
    if day is None:
        return False
    return day > pacific_today(clock)


def _hours_old(checked_at, now):
    if now is None:
        return None
    clock = _clock(now)
    moment = parse_moment(checked_at)
    if moment is None:
        day = calendar_day(checked_at)
        if day is None:
            return None
        moment = dt.datetime(day.year, day.month, day.day, tzinfo=PACIFIC)
    return (clock - moment).total_seconds() / 3600.0


def classify_row(row, now=None):
    """Return a normalized source-health row."""
    now = _clock(now)
    row = row if isinstance(row, dict) else {}
    source_id = str(row.get("id") or row.get("kind") or row.get("name") or "source").strip() or "source"
    label = str(row.get("label") or row.get("name") or source_id).strip() or source_id
    checked = row.get("last_complete_at") or row.get("checked_at") or row.get("as_of") or row.get("generated_at") or row.get("at")
    checked = checked if isinstance(checked, str) and checked.strip() else None
    explicit = _status(row.get("status"))
    hours = _hours_old(checked, now) if checked else None
    future = bool(checked and stamp_is_future(checked, now))
    if future:
        status = "unknown"
    elif explicit == "error":
        status = "error"
    elif explicit == "missing":
        status = "missing"
    elif explicit == "unknown":
        status = "unknown"
    elif not checked and explicit in (None, "fresh", "stale"):
        status = "unknown" if explicit != "stale" else "stale"
    elif hours is None and checked:
        status = "unknown"
    elif hours is not None and hours < 0:
        status = "unknown"
    elif hours is not None and hours >= FEED_STALE_HOURS:
        status = "stale"
    elif explicit == "stale":
        status = "stale"
    elif explicit == "fresh" or (explicit is None and checked):
        status = "fresh"
    else:
        status = explicit or "unknown"
    verified = (
        row.get("verified") is True
        and status == "fresh"
        and bool(checked)
        and not future
    )
    return {
        "id": source_id,
        "label": label,
        "status": status,
        "checked_at": checked,
        "verified": verified,
        "hours_old": hours,
        "future": future,
        "last_attempt_at": row.get("last_attempt_at") if isinstance(row.get("last_attempt_at"), str) else None,
        "last_complete_at": row.get("last_complete_at") if isinstance(row.get("last_complete_at"), str) else None,
    }


def _feed_from_payload(data):
    if not isinstance(data, dict):
        return None
    feeds = data.get("feeds")
    if isinstance(feeds, dict):
        for key in MONEY_FEED_KEYS:
            row = feeds.get(key)
            if isinstance(row, dict):
                return row
    rows = data.get("source_health")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            source_id = str(row.get("id") or row.get("kind") or "").strip().lower()
            if source_id in MONEY_FEED_KEYS:
                return row
    meta = data.get("money_owed_feed")
    if isinstance(meta, dict):
        return meta
    return None


def _account_keys(values):
    keys = []
    if not isinstance(values, list):
        return keys
    for value in values:
        key = money_business(value)
        if key and key not in keys:
            keys.append(key)
    return keys


def _int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def coverage_report(feed, rows=None):
    """Expected vs checked coverage for the 3D Maritime and FiFi4 money feed."""
    feed = feed if isinstance(feed, dict) else {}
    scope = _account_keys(feed.get("scope"))
    expected = _account_keys(feed.get("expected_accounts"))
    checked = _account_keys(feed.get("checked_accounts"))
    expected_pages = _int(feed.get("expected_pages"))
    checked_pages = _int(feed.get("checked_pages"))
    rejected = _int(feed.get("rejected_rows"))
    row_count = _int(feed.get("row_count"))
    actual = None
    if isinstance(rows, list):
        actual = len([row for row in rows if isinstance(row, dict) and money_business(row.get("business"))])
    last_attempt = feed.get("last_attempt_at") if isinstance(feed.get("last_attempt_at"), str) else None
    last_complete = feed.get("last_complete_at") if isinstance(feed.get("last_complete_at"), str) else None
    reasons = []
    if set(scope) != set(MONEY_SCOPE) or set(expected) != set(MONEY_SCOPE):
        reasons.append("scope")
    if set(checked) != set(MONEY_SCOPE):
        reasons.append("accounts")
    if expected_pages is None or checked_pages is None or expected_pages < 1 or checked_pages != expected_pages:
        reasons.append("pages")
    if rejected is None or rejected != 0:
        reasons.append("rejected")
    if row_count is None or (actual is not None and row_count != actual):
        reasons.append("count")
    if not last_attempt or not last_complete:
        reasons.append("timestamps")
    complete = not reasons
    return {
        "complete": complete,
        "reasons": reasons,
        "scope": list(MONEY_SCOPE),
        "expected_accounts": expected,
        "checked_accounts": checked,
        "expected_pages": expected_pages,
        "checked_pages": checked_pages,
        "rejected_rows": rejected,
        "row_count": row_count,
        "actual_rows": actual,
        "last_attempt_at": last_attempt,
        "last_complete_at": last_complete,
    }


def feed_is_partial_or_error(data, now=None):
    """True when a money feed must not replace the last good snapshot."""
    raw = _feed_from_payload(data)
    if raw is None:
        return True
    status = _status(raw.get("status"))
    if status in ("error", "missing", "unknown", "stale"):
        return True
    coverage = coverage_report(raw, data.get("money_owed") if isinstance(data, dict) else None)
    if not coverage["complete"]:
        return True
    stamp = coverage["last_complete_at"] or raw.get("checked_at")
    if stamp_is_future(stamp, now):
        return True
    return False


def preserve_last_good(previous, incoming, now=None):
    """Keep the prior complete money snapshot when the new import is partial or failed."""
    if not isinstance(incoming, dict):
        return incoming
    if not isinstance(previous, dict):
        return incoming
    prev_rows = previous.get("money_owed")
    if not isinstance(prev_rows, list):
        return incoming
    prev_feed = _feed_from_payload(previous)
    prev_coverage = coverage_report(prev_feed, prev_rows) if prev_feed else {"complete": False}
    if not prev_coverage.get("complete"):
        return incoming
    if not feed_is_partial_or_error(incoming, now):
        return incoming
    incoming["money_owed"] = list(prev_rows)
    kept = dict(prev_feed or {})
    new_feed = _feed_from_payload(incoming) or {}
    attempt = new_feed.get("last_attempt_at") or new_feed.get("checked_at") or kept.get("last_attempt_at")
    kept["last_attempt_at"] = attempt
    kept["status"] = "error" if _status(new_feed.get("status")) == "error" else "stale"
    kept["verified"] = False
    kept["preserved_last_good"] = True
    feeds = incoming.get("feeds") if isinstance(incoming.get("feeds"), dict) else {}
    feeds = dict(feeds)
    feeds["money_owed"] = kept
    incoming["feeds"] = feeds
    incoming["money_owed_feed"] = kept
    return incoming


def money_feed_state(data, now=None):
    """Truthful Money owed feed state for rendering.

    verified_zero is True only when the scoped 3dm/fifi4 list is present and
    empty, coverage is complete, the feed is fresh, and timestamps are real.
    """
    now = _clock(now)
    present = isinstance(data, dict) and "money_owed" in data and data.get("money_owed") is not None
    rows = data.get("money_owed") if present and isinstance(data.get("money_owed"), list) else None
    raw = _feed_from_payload(data)
    if not present:
        classified = classify_row({"id": "money_owed", "label": "Money owed", "status": "unknown"}, now)
        classified["present"] = False
        classified["empty"] = False
        classified["verified_zero"] = False
        classified["omitted"] = True
        classified["coverage"] = coverage_report(raw, None)
        classified["scope"] = list(MONEY_SCOPE)
        return classified
    if raw is None:
        classified = classify_row({"id": "money_owed", "label": "Money owed", "status": "unknown"}, now)
        classified["present"] = True
        classified["empty"] = rows == []
        classified["verified_zero"] = False
        classified["omitted"] = True
        classified["coverage"] = coverage_report(None, rows)
        classified["scope"] = list(MONEY_SCOPE)
        return classified
    classified = classify_row({**raw, "id": raw.get("id") or "money_owed", "label": raw.get("label") or "Money owed"}, now)
    coverage = coverage_report(raw, rows)
    empty = rows == []
    classified["present"] = True
    classified["empty"] = empty
    classified["omitted"] = False
    classified["coverage"] = coverage
    classified["scope"] = list(MONEY_SCOPE)
    classified["preserved_last_good"] = raw.get("preserved_last_good") is True
    classified["verified_zero"] = bool(
        empty
        and classified["verified"]
        and classified["status"] == "fresh"
        and classified["checked_at"]
        and coverage["complete"]
        and not classified.get("future")
        and not classified["preserved_last_good"]
    )
    if not coverage["complete"] and classified["status"] == "fresh":
        classified["status"] = "unknown"
        classified["verified"] = False
        classified["verified_zero"] = False
    return classified


def stamp_pacific(value):
    """Pacific display stamp for a source timestamp, or empty."""
    moment = parse_moment(value)
    if moment is None:
        day = calendar_day(value)
        return day.isoformat() if day else ""
    local = moment.astimezone(PACIFIC)
    hour = local.strftime("%I").lstrip("0") or "12"
    day = local.strftime("%a %b ") + str(local.day)
    return f"{day}, {hour}:{local.strftime('%M %p')} PT"


def board_rows(data, last_ingest=None, now=None):
    """Rows for the source-health section. Board clocks are not included."""
    now = _clock(now)
    rows = []
    generated = data.get("generated_at") if isinstance(data, dict) else None
    rows.append(classify_row({
        "id": "board",
        "label": "Board data",
        "status": "unknown" if not generated else None,
        "checked_at": generated if isinstance(generated, str) else None,
    }, now))
    ingest_at = None
    if isinstance(last_ingest, dict):
        ingest_at = last_ingest.get("at")
    rows.append(classify_row({
        "id": "ingest",
        "label": "Last ingest",
        "status": "missing" if not ingest_at else None,
        "checked_at": ingest_at if isinstance(ingest_at, str) else None,
    }, now))
    seen = {"board", "ingest"}
    payload_rows = data.get("source_health") if isinstance(data, dict) else None
    if isinstance(payload_rows, list) and payload_rows:
        for row in payload_rows:
            classified = classify_row(row, now)
            if classified["id"] in seen:
                continue
            seen.add(classified["id"])
            rows.append(classified)
    else:
        rows.append(classify_row({
            "id": "sources",
            "label": "Named sources",
            "status": "unknown",
        }, now))
    money = money_feed_state(data, now)
    if "money_owed" not in seen and "money-owed" not in seen:
        rows.append(money)
    return rows


def snapshot(data, last_ingest=None, now=None):
    """JSON-safe health snapshot for the API."""
    now = _clock(now)
    rows = []
    for row in board_rows(data, last_ingest, now):
        rows.append({
            "id": row["id"],
            "label": row["label"],
            "status": row["status"],
            "checked_at": row.get("checked_at"),
            "verified": bool(row.get("verified")),
        })
    money = money_feed_state(data, now)
    coverage = money.get("coverage") or {}
    return {
        "as_of": pacific_now(now).isoformat(),
        "zone": "America/Vancouver",
        "sources": rows,
        "money_owed": {
            "status": money["status"],
            "checked_at": money.get("checked_at"),
            "verified": bool(money.get("verified")),
            "verified_zero": bool(money.get("verified_zero")),
            "present": bool(money.get("present")),
            "empty": bool(money.get("empty")),
            "scope": list(MONEY_SCOPE),
            "coverage_complete": bool(coverage.get("complete")),
            "last_attempt_at": coverage.get("last_attempt_at"),
            "last_complete_at": coverage.get("last_complete_at"),
        },
    }
