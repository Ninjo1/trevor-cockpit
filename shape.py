"""Location, source, business, and money-owed rules for an ingest.

Unknown item businesses display as personal. Money owed is only 3D Maritime
and FiFi4. Anything else in `money_owed` is dropped before it is stored.
"""

SOURCE_KINDS = ("todoist", "clickup", "notion", "email", "calendar")
SOURCE_LABELS = {
    "todoist": "Todoist",
    "clickup": "ClickUp",
    "notion": "Notion",
    "email": "Email",
    "calendar": "Calendar",
}

# Canonical key, chip label. Echandia and FiFi4 stay separate.
BUSINESSES = (
    ("echandia", "Echandia"),
    ("fifi4", "FiFi4"),
    ("3dm", "3D Maritime"),
    ("554", "554"),
    ("personal", "Personal"),
)
BUSINESS_LABELS = dict(BUSINESSES)
BUSINESS_CHIPS = (("all", "All"),) + BUSINESSES
MONEY_BUSINESSES = ("3dm", "fifi4")

_ALIASES = {
    "echandia": "echandia",
    "fifi4": "fifi4",
    "fifi 4": "fifi4",
    "3dm": "3dm",
    "3d maritime": "3dm",
    "3dmaritime": "3dm",
    "554": "554",
    "554 llc": "554",
    "personal": "personal",
    "personal / own cos": "personal",
    "household": "personal",
}

DEFAULT_LOCATION_LABEL = "White Rock BC"
DEFAULT_LOCATION_TZ = "America/Vancouver"


def business_key(value, default="personal"):
    """Map a business or older area label onto a canonical key.

    Missing values use `default`. An unknown label also uses `default`,
    which is personal for items and None when the caller is filtering money.
    """
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    return _ALIASES.get(text, default)


def money_business(value):
    """Return 3dm or fifi4, or None when the row must not be shown."""
    key = business_key(value, default=None)
    if key in MONEY_BUSINESSES:
        return key
    return None


def source_key(item):
    """(kind, id) when the item has a known source, else None."""
    if not isinstance(item, dict):
        return None
    source = item.get("source")
    if not isinstance(source, dict):
        return None
    kind = str(source.get("kind") or "").strip().lower()
    sid = source.get("id")
    if kind not in SOURCE_KINDS or not isinstance(sid, str) or not sid.strip():
        return None
    return kind, sid.strip()


def drop_duplicate_items(items):
    """Keep the first item for each source kind+id, then hide `dupe_of` rows.

    Done state stays keyed by item id. Dropping a row does not change ticks.
    """
    if not isinstance(items, list):
        return []
    seen = set()
    stage = []
    for item in items:
        if isinstance(item, dict):
            key = source_key(item)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
        stage.append(item)
    ids = {item.get("id") for item in stage if isinstance(item, dict) and item.get("id")}
    kept = []
    for item in stage:
        target = item.get("dupe_of") if isinstance(item, dict) else None
        if isinstance(target, str) and target and target != item.get("id") and target in ids:
            continue
        kept.append(item)
    return kept


def kept_money_owed(rows):
    """Money owed to Trevor, and only 3D Maritime or FiFi4."""
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and money_business(row.get("business"))]


def prepare_payload(obj):
    """Drop source dupes and money rows this board must not store."""
    if not isinstance(obj, dict):
        return obj
    if isinstance(obj.get("items"), list):
        obj["items"] = drop_duplicate_items(obj["items"])
    if isinstance(obj.get("money_owed"), list):
        obj["money_owed"] = kept_money_owed(obj["money_owed"])
    return obj
