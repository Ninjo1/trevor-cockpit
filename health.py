"""Source-level freshness and Money owed feed truth.

Omitted metadata is unknown, never a verified check. A zero-row Money owed
list is a verified empty balance only when the feed says it was checked.
"""
import datetime as dt

from dates import PACIFIC, calendar_day, parse_moment, pacific_now

STATUSES = ("fresh", "stale", "missing", "error", "unknown")
FEED_STALE_HOURS = 24
FEED_AMBER_HOURS = 12
MONEY_FEED_KEYS = ("money_owed", "money-owed", "owed")


def _status(value):
    text = str(value or "").strip().lower()
    if text in STATUSES:
        return text
    return None


def _hours_old(checked_at, now):
    moment = parse_moment(checked_at)
    if moment is None or now is None:
        return None
    clock = now if getattr(now, "tzinfo", None) else now.replace(tzinfo=dt.timezone.utc)
    return (clock - moment).total_seconds() / 3600.0


def classify_row(row, now=None):
    """Return a normalized source-health row."""
    row = row if isinstance(row, dict) else {}
    source_id = str(row.get("id") or row.get("kind") or row.get("name") or "source").strip() or "source"
    label = str(row.get("label") or row.get("name") or source_id).strip() or source_id
    checked = row.get("checked_at") or row.get("as_of") or row.get("generated_at") or row.get("at")
    checked = checked if isinstance(checked, str) and checked.strip() else None
    explicit = _status(row.get("status"))
    hours = _hours_old(checked, now) if checked else None
    if explicit == "error":
        status = "error"
    elif explicit == "missing":
        status = "missing"
    elif explicit == "unknown":
        status = "unknown"
    elif not checked and explicit in (None, "fresh", "stale"):
        status = "unknown" if explicit != "stale" else "stale"
    elif hours is None and checked:
        status = "unknown"
    elif hours is not None and hours >= FEED_STALE_HOURS:
        status = "stale"
    elif explicit == "stale":
        status = "stale"
    elif explicit == "fresh" or (explicit is None and checked):
        status = "fresh"
    else:
        status = explicit or "unknown"
    verified = row.get("verified") is True and status == "fresh" and bool(checked)
    return {
        "id": source_id,
        "label": label,
        "status": status,
        "checked_at": checked,
        "verified": verified,
        "hours_old": hours,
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


def money_feed_state(data, now=None):
    """Truthful Money owed feed state for rendering.

    verified_zero is True only when the list is present and empty, the feed
    is fresh, a source timestamp exists, and verified is explicitly true.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    present = isinstance(data, dict) and "money_owed" in data and data.get("money_owed") is not None
    rows = data.get("money_owed") if present and isinstance(data.get("money_owed"), list) else None
    raw = _feed_from_payload(data)
    if not present:
        classified = classify_row({"id": "money_owed", "label": "Money owed", "status": "missing"}, now)
        classified["present"] = False
        classified["empty"] = False
        classified["verified_zero"] = False
        classified["omitted"] = True
        return classified
    if raw is None:
        classified = classify_row({"id": "money_owed", "label": "Money owed", "status": "unknown"}, now)
        classified["present"] = True
        classified["empty"] = rows == []
        classified["verified_zero"] = False
        classified["omitted"] = True
        return classified
    classified = classify_row({**raw, "id": raw.get("id") or "money_owed", "label": raw.get("label") or "Money owed"}, now)
    empty = rows == []
    classified["present"] = True
    classified["empty"] = empty
    classified["omitted"] = False
    classified["verified_zero"] = bool(
        empty
        and classified["verified"]
        and classified["status"] == "fresh"
        and classified["checked_at"]
    )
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
    now = now or dt.datetime.now(dt.timezone.utc)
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
    now = now or dt.datetime.now(dt.timezone.utc)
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
        },
    }
