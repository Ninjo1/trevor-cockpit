"""Server-rendered cockpit page. The same HTML works with JavaScript off.

Clocks are the current location, Vancouver (Home), and Amsterdam. Current
location comes from the payload `location` object. When that is missing, a
dated place in the payload is used, then HOME_TZ, then White Rock BC in
America/Vancouver. The browser does not replace those clocks. Calendar
times use the payload location when it names a zone, otherwise DISPLAY_TZ,
then HOME_TZ, then America/Vancouver.
"""
import datetime as dt
import hashlib
import html
import json
import os
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import watches as watchmod
from actions import AREAS, FILTER_AREAS, area_of
from dates import calendar_day, overdue_days, pacific_today, waiting_days
from health import board_rows, money_feed_state, stamp_pacific
from shape import (
    BUSINESS_CHIPS,
    BUSINESS_LABELS,
    DEFAULT_LOCATION_LABEL,
    DEFAULT_LOCATION_TZ,
    MONEY_BUSINESSES,
    SOURCE_LABELS,
    business_key,
    drop_duplicate_items,
    money_business,
    source_key,
)
from textclean import clean_text

FALLBACK_ZONE = "America/Vancouver"
AMSTERDAM_ZONE = "Europe/Amsterdam"
CAL_WINDOW = 8  # today and the next 7 days
FLIGHT = re.compile(
    r"\b(?:DL|UA|AC|WS|AA|AS|NH|KE|TG|JL|OZ|SQ|CX|BA|LH|AF|KL)\s?\d{2,4}\b|\bflight\b",
    re.I,
)
DIRECTIONS = {"owed_to_me": "Owed to you", "i_owe": "You owe"}

e = lambda value: html.escape(clean_text(value), quote=True)
e_raw = lambda value: html.escape("" if value is None else str(value), quote=True)


def zone_city(iana):
    """Last segment of an IANA name, with underscores as spaces."""
    return str(iana).rstrip("/").split("/")[-1].replace("_", " ")


def parse_zone(name):
    text = (name or "").strip()
    if not text:
        return None
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _env(env):
    return os.environ if env is None else env


def resolve_display(env=None):
    """Return (zone, label). DISPLAY_TZ, else HOME_TZ, else Vancouver."""
    env = _env(env)
    chosen = parse_zone(env.get("DISPLAY_TZ")) or parse_zone(env.get("HOME_TZ")) or ZoneInfo(FALLBACK_ZONE)
    key = getattr(chosen, "key", None) or FALLBACK_ZONE
    return chosen, zone_city(key)


def home_clock(env=None):
    """Return (label, iana key) for the current-location clock.

    HOME_TZ and HOME_LABEL are Trevor's current location, the Here clock,
    not his home. Vancouver is always the Home clock. Do not rename these
    env vars.
    """
    env = _env(env)
    chosen = parse_zone(env.get("HOME_TZ")) or ZoneInfo(FALLBACK_ZONE)
    key = getattr(chosen, "key", None) or FALLBACK_ZONE
    label = (env.get("HOME_LABEL") or "").strip() or zone_city(key)
    return label, key


def _place_zone(loc):
    """Return (city label, IANA key) when a payload place names a real zone."""
    if isinstance(loc, str):
        zone = parse_zone(loc)
        if not zone:
            return None
        key = getattr(zone, "key", None) or loc.strip()
        return zone_city(key), key
    if not isinstance(loc, dict):
        return None
    zone = parse_zone(loc.get("tz") or loc.get("zone") or loc.get("timezone"))
    if not zone:
        return None
    key = getattr(zone, "key", None) or ""
    label = (loc.get("label") or loc.get("name") or loc.get("city") or "").strip() or zone_city(key)
    return label, key


def payload_here(data, today=None):
    """City for today from the payload, when that place includes a time zone.

    A top-level location object wins. Otherwise a restaurant location whose
    dates contain today is used, then a here object. A name alone is not enough.
    """
    if not isinstance(data, dict):
        return None
    found = _place_zone(data.get("location"))
    if found:
        return found
    day = today or dt.datetime.now(dt.timezone.utc).date()
    iso = day.isoformat() if hasattr(day, "isoformat") else str(day)
    locs = data.get("restaurant_locations") if isinstance(data.get("restaurant_locations"), list) else []
    matches = []
    for loc in locs:
        if not isinstance(loc, dict):
            continue
        start = str(loc.get("from") or "0001-01-01")
        until = str(loc.get("until") or "9999-12-31")
        if start <= iso <= until:
            parsed = _place_zone(loc)
            if parsed:
                matches.append((start, parsed))
    if matches:
        matches.sort(key=lambda item: item[0], reverse=True)
        return matches[0][1]
    return _place_zone(data.get("location")) or _place_zone(data.get("here"))


def here_fallback(env=None, data=None, today=None):
    """Where you are when the device zone is unknown.

    Payload location, then HOME_TZ. HOME_TZ is the current location, not
    the Vancouver Home clock.
    """
    found = payload_here(data, today)
    if found:
        return found
    env = _env(env)
    if parse_zone(env.get("HOME_TZ")):
        return home_clock(env)
    return DEFAULT_LOCATION_LABEL, DEFAULT_LOCATION_TZ


def ritual_zone(env=None, data=None, moment=None):
    """Zone whose midnight resets the Robbins questions.

    This is the current-location zone the Here clock is built from: today's
    payload location when it includes a time zone, otherwise HOME_TZ.
    HOME_TZ is the current location, not Vancouver. The browser zone is not
    used, and the pinned Vancouver Home clock is not used. If neither the
    payload nor HOME_TZ names a zone, the fallback is America/Vancouver.
    """
    env = _env(env)
    moment = moment or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    home = parse_zone(env.get("HOME_TZ"))
    provisional = home or ZoneInfo(FALLBACK_ZONE)
    found = payload_here(data, moment.astimezone(provisional).date())
    if found:
        zone = parse_zone(found[1])
        if zone:
            return zone
    if home:
        return home
    return ZoneInfo(FALLBACK_ZONE)


def ritual_day(env=None, data=None, moment=None):
    """Return (YYYY-MM-DD, IANA key) for the Robbins day."""
    moment = moment or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    zone = ritual_zone(env, data, moment)
    key = getattr(zone, "key", None) or FALLBACK_ZONE
    return moment.astimezone(zone).date().isoformat(), key


def question_id(section, text):
    """Stable id from the section and the question text, not the list index."""
    raw = clean_text(text)
    digest = hashlib.sha256(f"{section}\n{raw}".encode("utf-8")).hexdigest()[:10]
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:32]
    ident = f"{section}-{slug}-{digest}" if slug else f"{section}-{digest}"
    return ident[:81]


def _same_city(label, city):
    return (label or "").strip().lower() == city.lower()


def zone_from_location(data):
    """(zone, label) when the payload location names a real time zone."""
    if not isinstance(data, dict):
        return None
    place = _place_zone(data.get("location"))
    if not place:
        return None
    zone = parse_zone(place[1])
    if not zone:
        return None
    return zone, place[0]


def clock_rows(env=None, data=None, today=None):
    """Current location, then Vancouver (Home), then Amsterdam.

    Each row is (city, iana, mark, current, role). White Rock and Vancouver
    share a zone and still show as two clocks. A current location that is
    already the Vancouver or Amsterdam clock is not repeated.
    """
    label, key = here_fallback(env, data, today)
    if key == FALLBACK_ZONE and _same_city(label, "Vancouver"):
        return [
            ("Vancouver", FALLBACK_ZONE, "Here", True, "here home"),
            ("Amsterdam", AMSTERDAM_ZONE, "", False, "amsterdam"),
        ]
    if key == AMSTERDAM_ZONE and _same_city(label, "Amsterdam"):
        return [
            ("Amsterdam", AMSTERDAM_ZONE, "Here", True, "here amsterdam"),
            ("Vancouver", FALLBACK_ZONE, "Home", False, "home"),
        ]
    rows = [
        (label, key, "Here", True, "here"),
        ("Vancouver", FALLBACK_ZONE, "Home", False, "home"),
    ]
    if not (key == AMSTERDAM_ZONE and _same_city(label, "Amsterdam")):
        rows.append(("Amsterdam", AMSTERDAM_ZONE, "", False, "amsterdam"))
    return rows


def utc(value):
    if not value or not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def day_label(day):
    return day.strftime("%a %b ") + str(day.day)


def clock_time(moment):
    hour = moment.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{moment.strftime('%M %p')}"


def safe_href(url):
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not (text.startswith("https://") or text.startswith("http://") or text.startswith("mailto:")):
        return None
    if any(char in text for char in " \n\r\t\"<>"):
        return None
    return text


def dom_id(prefix, raw):
    slug = re.sub(r"[^A-Za-z0-9_-]", "", str(raw))[:24]
    digest = hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{slug}-{digest}" if slug else f"{prefix}-{digest}"


def fx_view(data):
    fx = data.get("fx")
    as_of = ""
    source = "data file"
    raw = None
    if isinstance(fx, dict):
        raw = fx.get("usdcad", fx.get("rate"))
        as_of = str(fx.get("as_of") or fx.get("date") or "")
        source = str(fx.get("source") or "data file")
    elif isinstance(fx, (int, float)) and not isinstance(fx, bool):
        raw = fx
    elif isinstance(data.get("fx_usdcad"), (int, float)) and not isinstance(data.get("fx_usdcad"), bool):
        raw = data.get("fx_usdcad")
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        return None
    if rate <= 0:
        return None
    return {"rate": rate, "as_of": as_of, "source": source}


def merged(data, state):
    todos = state.get("todos") or {}
    emails = state.get("emails") or {}
    out = []
    visible = drop_duplicate_items([item for item in (data.get("items") or []) if isinstance(item, dict)])
    for item in visible:
        if not item.get("id"):
            continue
        overlay = todos.get(item["id"]) or {}
        mail = emails.get(item["id"]) or {}
        kind = item.get("kind") or "task"
        if kind in ("email", "draft") and "handled" in mail:
            done = bool(mail.get("handled"))
            done_at = mail.get("handled_at")
        elif "done" in overlay:
            done = bool(overlay.get("done"))
            done_at = overlay.get("done_at")
        else:
            done = bool(item.get("done"))
            done_at = None
        if "due" in overlay and overlay.get("due") is not None:
            due = overlay.get("due") or ""
        else:
            due = item.get("due") or ""
        if "notes" in overlay and overlay.get("notes") is not None:
            note = overlay.get("notes") or ""
        else:
            note = item.get("note") or ""
        snooze = mail.get("snooze") if kind in ("email", "draft") else overlay.get("snooze")
        pending, done_links = _voice_flags(state)
        out.append(
            {
                "id": item["id"],
                "kind": kind,
                "section": item.get("section") or "open",
                "priority": item.get("priority"),
                "links": item.get("links") or [],
                "ledger_ids": item.get("ledger_ids") or [],
                "refs": item.get("refs") or [],
                "done_note": item.get("done_note") or "",
                "area": area_of(overlay.get("area") or item.get("area")),
                "title": overlay.get("title") or item.get("title") or "",
                "done": done,
                "done_at": done_at if done else None,
                "due": due or "",
                "snooze": snooze or None,
                "note": note,
                "custom": False,
                "quadrant": overlay.get("quadrant") or item.get("quadrant"),
                "quadrant_manual": overlay.get("quadrant") in ("do_now", "schedule", "delegate", "delete"),
                "webLink": item.get("webLink") or "",
                "attachments": item.get("attachments") if isinstance(item.get("attachments"), list) else [],
                "voice_pending": item["id"] in pending,
                "voice_weblink": done_links.get(item["id"]) or "",
                "important": item.get("important") if item.get("important") is not None else overlay.get("important"),
                "owner": overlay.get("owner") or item.get("owner") or "",
                "source": item.get("source") if source_key(item) else None,
                "business": business_key(item.get("business") or item.get("area")),
            }
        )
    for custom in state.get("custom") or []:
        if not isinstance(custom, dict) or not custom.get("id"):
            continue
        overlay = todos.get(custom["id"]) or {}
        pending, done_links = _voice_flags(state)
        out.append(
            {
                "id": custom["id"],
                "kind": "task",
                "section": custom.get("section") or "open",
                "priority": custom.get("priority"),
                "links": [],
                "ledger_ids": [],
                "refs": [],
                "done_note": "",
                "area": area_of(custom.get("area")),
                "title": custom.get("title") or "",
                "done": bool(overlay.get("done")),
                "done_at": overlay.get("done_at"),
                "due": custom.get("due") or "",
                "snooze": custom.get("snooze") or overlay.get("snooze"),
                "note": custom.get("notes") or "",
                "custom": True,
                "quadrant": overlay.get("quadrant") or custom.get("quadrant"),
                "quadrant_manual": overlay.get("quadrant") in ("do_now", "schedule", "delegate", "delete"),
                "webLink": "",
                "attachments": [],
                "voice_pending": custom["id"] in pending,
                "voice_weblink": done_links.get(custom["id"]) or "",
                "important": custom.get("important"),
                "owner": custom.get("owner") or "",
                "source": None,
                "business": business_key(custom.get("business")),
            }
        )
    return out


def due_badge(due, today):
    day = calendar_day(due)
    if day is None:
        return ""
    delta = (today - day).days
    if delta > 0:
        return f'<span class="b over">{delta}d overdue</span>'
    if delta == 0:
        return '<span class="b today">Today</span>'
    if delta == -1:
        return '<span class="b soon">Tomorrow</span>'
    return f'<span class="b">Due {e(day_label(day))}</span>'


def due_input_value(due):
    """YYYY-MM-DD for a date input, using the Pacific calendar day."""
    day = calendar_day(due)
    return day.isoformat() if day else ""


def _http_href(url):
    href = safe_href(url)
    if href and href.startswith("http"):
        return href
    return None


def _short_label(text, limit=28):
    raw = clean_text(text) or "File"
    if len(raw) <= limit:
        return raw
    return raw[: limit - 3].rstrip() + "..."


def _anchor(href, label, css=""):
    klass = f' class="{css}"' if css else ""
    return (
        f'<a{klass} href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">{e(label)}</a>'
    )


def _description_links(links):
    """ClickUp or Notion links that point at the full description."""
    found = []
    for link in links:
        if not isinstance(link, dict) or link.get("kind") == "draft":
            continue
        href = _http_href(link.get("href") or link.get("url"))
        if not href:
            continue
        lowered = href.lower()
        kind = link.get("kind")
        if kind in ("clickup", "notion") or "clickup.com" in lowered or "notion.so" in lowered or "notion.site" in lowered:
            found.append((href, link.get("label") or ("Notion" if "notion." in lowered else "ClickUp")))
    return found


def _open_email_href(item, links):
    direct = _http_href(item.get("webLink"))
    if direct:
        return direct
    for link in links:
        if not isinstance(link, dict):
            continue
        if link.get("kind") not in ("outlook", "mail", "email"):
            continue
        href = _http_href(link.get("href") or link.get("url"))
        if href:
            return href
    if item.get("kind") in ("email", "draft"):
        for link in links:
            if not isinstance(link, dict) or link.get("kind") == "draft":
                continue
            href = _http_href(link.get("href") or link.get("url"))
            lowered = (href or "").lower()
            if href and ("outlook." in lowered or "/mail" in lowered):
                return href
    return None


def _voice_flags(state):
    pending = set()
    done_links = {}
    for row in (state or {}).get("voice_drafts") or []:
        if not isinstance(row, dict) or not row.get("item_id"):
            continue
        if row.get("status") == "pending":
            pending.add(row["item_id"])
        elif row.get("status") == "done":
            href = _http_href(row.get("draft_weblink"))
            if href:
                done_links.setdefault(row["item_id"], href)
    return pending, done_links


def row_links_html(item):
    """One tight line: Draft ready, Open email, other links, then file names."""
    links = [link for link in (item.get("links") or []) if isinstance(link, dict)]
    parts = []
    draft_linked = False
    for link in links:
        if link.get("kind") != "draft":
            continue
        href = _http_href(link.get("url") or link.get("href"))
        if href:
            parts.append(_anchor(href, "Draft ready", "draftready"))
            draft_linked = True
            break
    if not draft_linked and item.get("voice_pending"):
        parts.append('<span class="draftwait">Draft requested</span>')
    elif not draft_linked and item.get("voice_weblink"):
        href = _http_href(item.get("voice_weblink"))
        if href:
            parts.append(_anchor(href, "Draft ready", "draftready"))
    email_href = _open_email_href(item, links)
    if email_href:
        parts.append(_anchor(email_href, "Open email"))
    used = {email_href} if email_href else set()
    source = item.get("source") if isinstance(item.get("source"), dict) else {}
    source_href = _http_href(source.get("url"))
    if source_href:
        used.add(source_href)
    for href, label in _description_links(links):
        if href in used:
            continue
        used.add(href)
        parts.append(_anchor(href, label or "Description"))
    for link in links:
        if link.get("kind") in ("draft", "outlook", "mail", "email", "clickup", "notion"):
            continue
        href = _http_href(link.get("href") or link.get("url"))
        if not href or href in used:
            continue
        lowered = href.lower()
        if "clickup.com" in lowered or "notion.so" in lowered or "notion.site" in lowered or "outlook." in lowered:
            continue
        used.add(href)
        parts.append(_anchor(href, link.get("label") or "Open"))
    files = []
    for row in item.get("attachments") or []:
        if not isinstance(row, dict):
            continue
        href = _http_href(row.get("url"))
        if not href:
            continue
        files.append(_anchor(href, _short_label(row.get("name") or "File"), "file"))
    parts.extend(files[:3])
    extra = files[3:]
    if extra:
        parts.append(
            f'<details class="morefiles"><summary>+{len(extra)} more</summary>'
            + '<span class="dot"> · </span>'.join(extra)
            + "</details>"
        )
    if not parts:
        return ""
    return '<div class="rowlinks">' + '<span class="dot"> · </span>'.join(parts) + "</div>"


NOTE_PREFIX = re.compile(r"^\s*From Reminders:\s*(?:(?:ENA|Reminders)\b\s*)?", re.I)
NOTE_STEP = re.compile(r"\s+(?=\d{1,2}\.\s)")


def note_parts(note):
    """First line for the card, then every line for the tap. The source tag already names Reminders."""
    text = NOTE_PREFIX.sub("", str(note or "")).strip()
    if not text:
        return "", []
    lines = []
    for raw in text.splitlines():
        lines.extend(part.strip() for part in NOTE_STEP.split(raw) if part.strip())
    return (lines[0] if lines else text), lines


def note_html(note):
    first, lines = note_parts(note)
    if not first:
        return ""
    rest = "".join(f"<p>{e(line)}</p>" for line in lines) if len(lines) > 1 else ""
    if not rest and len(first) <= 90:
        return f'<div class="note"><span class="noteline">{e(first)}</span></div>'
    body = rest or f"<p>{e(first)}</p>"
    return (
        f'<details class="note"><summary><span class="noteline">{e(first)}</span></summary>'
        f'<div class="notebody">{body}</div></details>'
    )


def link_html(link):
    if not isinstance(link, dict):
        return ""
    href = safe_href(link.get("href"))
    if not href:
        return ""
    kind = link.get("kind")
    if kind not in ("clickup", "outlook", "teams", "calendar", "mail", "web"):
        lowered = href.lower()
        if "clickup.com" in lowered:
            kind = "clickup"
        elif lowered.startswith("mailto:"):
            kind = "mail"
        elif "teams.microsoft" in lowered or "meetup-join" in lowered:
            kind = "teams"
        elif "outlook.office" in lowered or "outlook.live" in lowered:
            kind = "outlook"
        else:
            kind = "web"
    external = "" if href.startswith("mailto:") else ' target="_blank" rel="noopener noreferrer"'
    label = link.get("label") or "Open"
    return f'<a class="lk {e_raw(kind)}" href="{e_raw(href)}"{external}>{e(label)}</a>'


def _hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{e_raw(value)}">'


def readonly_mark():
    return '<span class="ro">read-only</span>'


def _tick_form(action, item_id, done, field="done", email=False, area=None, text=None, form_class="act", box_class=""):
    """A real checkbox. Without JavaScript, Save posts the form."""
    if email:
        verb = "Mark not handled" if done else "Mark handled"
    else:
        verb = "Undo done" if done else "Mark done"
    checked = " checked" if done else ""
    classes = "ck"
    if box_class:
        classes += " " + box_class
    if email:
        classes += " em"
    hidden_area = _hidden("area", area) if area is not None else ""
    if text is None:
        control = (
            f'<label class="{classes}">'
            f'<input type="checkbox" name="{field}" value="1"{checked} aria-label="{e(verb)}">'
            f"</label>"
        )
    else:
        control = (
            f'<label class="{classes}">'
            f'<input type="checkbox" name="{field}" value="1"{checked}>'
            f'<span class="qtext">{e(text)}</span></label>'
        )
    return (
        f'<form class="{form_class}" method="post" action="form/{action}">'
        f'{_hidden("id", item_id)}{hidden_area}{control}'
        f'<noscript><button class="btn" type="submit">Save</button></noscript></form>'
    )


def source_html(item):
    """Small source tag. The href is the source link and stays separate from the tick."""
    source = item.get("source") if isinstance(item, dict) else None
    if not isinstance(source, dict):
        return ""
    kind = str(source.get("kind") or "").strip().lower()
    label = SOURCE_LABELS.get(kind)
    if not label:
        return ""
    href = _http_href(source.get("url"))
    if href:
        return (
            f'<a class="src-tag src-{e_raw(kind)}" href="{e_raw(href)}" target="_blank" '
            f'rel="noopener noreferrer">{e(label)}</a>'
        )
    return f'<span class="src-tag src-{e_raw(kind)}">{e(label)}</span>'


def same_label(area, business_label):
    """True when the area tag would repeat the business tag, such as Echandia twice."""
    a = re.sub(r"[^a-z0-9]+", "", str(area or "").lower())
    b = re.sub(r"[^a-z0-9]+", "", str(business_label or "").lower())
    return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))


def item_html(item, today, area_query):
    email = item.get("kind") in ("email", "draft")
    op = "email/handled" if email else "todo/toggle"
    field = "handled" if email else "done"
    biz = item.get("business") or business_key(item.get("area"))
    biz_label = BUSINESS_LABELS.get(biz, "Personal")
    meta = ""
    if not same_label(item["area"], biz_label):
        meta += f'<span class="tag t-{e_raw(str(item["area"]).lower().split()[0])}">{e(item["area"])}</span>'
    meta += f'<span class="tag biztag biz-{e_raw(biz)}">{e(biz_label)}</span>'
    meta += source_html(item)
    if not item["done"]:
        meta += due_badge(item.get("due"), today)
    if item.get("priority") == "low" and not item["done"]:
        meta += '<span class="b low">Low</span>'
    if item.get("snooze"):
        meta += f'<span class="b soon">Back {e(item["snooze"])}</span>'
    refs = []
    for ref in list(item.get("ledger_ids") or []) + list(item.get("refs") or []):
        if ref and ref not in refs:
            refs.append(ref)
    if refs:
        meta += f'<span class="refs">{e(" ".join(str(ref) for ref in refs))}</span>'
    if item.get("custom"):
        meta += '<span class="refs">Added by you</span>'
    if not email:
        meta += f'<span class="why">{e(quadrant_reason(item, today))}</span>'
    note = item.get("done_note") if item["done"] and item.get("done_note") else item.get("note")
    links = row_links_html(item)
    area_value = "" if area_query == "All" else area_query
    kind = "email" if email else "todo"
    edit = (
        f'<details class="fold"><summary>Edit</summary>'
        f'<form method="post" action="form/todo/edit" autocomplete="off">{_hidden("id", item["id"])}{_hidden("area_q", area_value)}'
        f'<label>Title<input name="title" required value="{e(item["title"])}"></label>'
        f'<label>Area<select name="area">{"".join(f"<option{' selected' if item['area']==a else ''}>{e(a)}</option>" for a in AREAS)}</select></label>'
        f'<label>Due<input type="date" name="due" value="{e_raw(due_input_value(item.get("due")))}"></label>'
        f'<label>Notes<textarea name="notes" rows="2">{e(item.get("note") or "")}</textarea></label>'
        f'<button class="btn" type="submit">Save edit</button></form></details>'
    )
    snooze = (
        f'<details class="fold"><summary>Snooze</summary>'
        f'<form method="post" action="form/snooze">{_hidden("id", item["id"])}{_hidden("kind", kind)}{_hidden("area_q", area_value)}'
        f'<label>Back on<input type="date" name="until" value="{e_raw(item.get("snooze") or "")}"></label>'
        f'<button class="btn" type="submit">Snooze</button>'
        f'<button class="btn ghost" type="submit" name="clear" value="1">Clear snooze</button></form></details>'
    )
    current_q = item.get("quadrant_resolved") or "do_now"
    options = "".join(
        f'<option value="{key}"{" selected" if key == current_q else ""}>{e(label)}</option>'
        for key, label in (
            ("do_now", "Do now"),
            ("schedule", "Schedule"),
            ("delegate", "Delegate"),
            ("delete", "Delete or drop"),
        )
    )
    move = (
        f'<form class="move" method="post" action="form/todo/quadrant">{_hidden("id", item["id"])}{_hidden("area_q", area_value)}'
        f'<select name="quadrant" aria-label="Move to quadrant">{options}</select>'
        f'<button class="btn ghost" type="submit">Move</button></form>'
    )
    return (
        f'<li class="it{" done" if item["done"] else ""}" id="{e_raw(dom_id("i", item["id"]))}" data-id="{e_raw(item["id"])}" data-area="{e_raw(item["area"])}" data-business="{e_raw(biz)}">'
        + _tick_form(op, item["id"], item["done"], field=field, email=email, area=area_value)
        + f'<div class="bd"><div class="ttl">{e(item["title"])}</div><div class="meta">{meta}</div>'
        + (note_html(note) if note else "")
        + links
        + (f'<div class="nt">Owner {e(item.get("owner"))}</div>' if item.get("owner") else "")
        + f'<div class="rowtools">{edit}{snooze}{move}</div></div></li>'
    )


def list_html(items, today, area_query, group):
    if not items:
        return '<p class="empty">Nothing here.</p>'
    if not group:
        return "<ul>" + "".join(item_html(item, today, area_query) for item in items) + "</ul>"
    html_out = ""
    known = [area for area in AREAS if any(item["area"] == area for item in items)]
    extra = []
    for item in items:
        if item["area"] not in AREAS and item["area"] not in extra:
            extra.append(item["area"])
    for area in known + extra:
        rows = [item for item in items if item["area"] == area]
        if not rows:
            continue
        slug = re.sub(r"[^a-z0-9]+", "", area.lower()) or "other"
        html_out += f'<h3 class="ah t-{e_raw(slug)}">{e(area)}</h3><ul>'
        html_out += "".join(item_html(item, today, area_query) for item in rows)
        html_out += "</ul>"
    return html_out


def flight_like(event):
    subject = event.get("subject") or ""
    note = event.get("note") or ""
    if event.get("clash"):
        return True
    if re.search(r"clash", str(note), re.I):
        return True
    return bool(FLIGHT.search(str(subject)))


def classify_clashes(events):
    """Return (flight_clash_ids, other_overlap_ids) for timed events that overlap."""
    flight, overlap = set(), set()
    timed = []
    for event in events:
        if not isinstance(event, dict) or event.get("allDay"):
            continue
        start = utc(event.get("start"))
        end = utc(event.get("end"))
        if start and end and start < end:
            timed.append((event, start, end))
    for index, (left, start_left, end_left) in enumerate(timed):
        for right, start_right, end_right in timed[index + 1 :]:
            if start_left < end_right and start_right < end_left:
                if flight_like(left) or flight_like(right):
                    flight.add(left.get("id"))
                    flight.add(right.get("id"))
                else:
                    overlap.add(left.get("id"))
                    overlap.add(right.get("id"))
    for event in events:
        if isinstance(event, dict) and flight_like(event) and (
            event.get("clash") or re.search(r"clash", str(event.get("note") or ""), re.I)
        ):
            flight.add(event.get("id"))
    overlap -= flight
    return flight, overlap


def drop_clones(events):
    """Drop a '(Clone)' event when a real event shares its start."""
    def clone(event):
        return (event.get("subject") or "").rstrip().endswith("(Clone)")
    real = {event.get("start") for event in events if isinstance(event, dict) and not clone(event)}
    kept = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if clone(event) and event.get("start") in real:
            continue
        kept.append(event)
    return kept


def tidy_note(note, zone_label):
    text = clean_text(note)
    if not text:
        return ""
    text = re.sub(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)?\s*(?:Bangkok|ICT)\b", "", text, flags=re.I)
    if zone_label:
        text = re.sub(rf"\b\d{{1,2}}:\d{{2}}\s*(?:AM|PM)?\s*{re.escape(str(zone_label))}\b", "", text, flags=re.I)
    return re.sub(r"\s{2,}", " ", text).strip(" ,")


def calendar_html(data, today, zone=None, zone_label=""):
    zone = zone or resolve_display()[0]
    events = drop_clones([event for event in (data.get("calendar") or []) if isinstance(event, dict)])
    flight, overlap = classify_clashes(events)
    now = dt.datetime.now(dt.timezone.utc)
    timed = [event for event in events if not event.get("allDay") and utc(event.get("start"))]
    upcoming = [
        event
        for event in sorted(timed, key=lambda event: event.get("start") or "")
        if utc(event.get("start")) and utc(event.get("start")) > now and not event.get("stale")
    ]
    nxt = upcoming[0] if upcoming else None
    blocks = []
    empty_days = []
    for offset in range(CAL_WINDOW):
        day = today + dt.timedelta(days=offset)
        iso = day.isoformat()
        if offset == 0:
            label = f"Today, {day_label(day)}"
        elif offset == 1:
            label = f"Tomorrow, {day_label(day)}"
        else:
            label = day_label(day)
        all_day = [
            event
            for event in events
            if event.get("allDay") and str(event.get("start") or "") <= iso < str(event.get("end") or "")
        ]
        same_day = []
        for event in timed:
            start = utc(event.get("start"))
            if start and start.astimezone(zone).date() == day:
                same_day.append(event)
        same_day.sort(key=lambda event: event.get("start") or "")
        if not all_day and not same_day:
            if offset == 0:
                blocks.append(f'<article class="day"><h3>{e(label)}</h3><p class="empty">Nothing scheduled.</p></article>')
            else:
                empty_days.append(day_label(day))
            continue
        rows = '<ul class="cal">'
        for event in all_day + same_day:
            start = utc(event.get("start"))
            end = utc(event.get("end"))
            if event.get("allDay"):
                when = "All day"
            elif start and end:
                when = f'{clock_time(start.astimezone(zone))}<small>to {clock_time(end.astimezone(zone))}</small>'
            else:
                when = e(event.get("start") or "")
            past = bool(end and not event.get("allDay") and end <= now)
            happening = bool(start and end and not event.get("allDay") and start <= now < end)
            classes = " ".join(
                part
                for part in (
                    "past" if past else "",
                    "stale" if event.get("stale") else "",
                    "clash" if event.get("id") in flight else "",
                    "overlap" if event.get("id") in overlap else "",
                )
                if part
            )
            title = e(event.get("subject") or "Untitled")
            web = safe_href(event.get("webLink"))
            if web:
                title = f'<a href="{e_raw(web)}" target="_blank" rel="noopener noreferrer">{title}</a>'
            tags = ""
            if happening:
                tags += '<span class="b now">Now</span>'
            if nxt is not None and nxt is event:
                tags += '<span class="b next">Next</span>'
            if event.get("id") in flight:
                tags += '<span class="b over">Flight clash</span>'
            elif event.get("id") in overlap:
                tags += '<span class="b soon">Overlap</span>'
            bits = ""
            if event.get("location"):
                bits += f'<div class="nt">{e(event["location"])}</div>'
            note = tidy_note(event.get("note"), zone_label)
            if note:
                bits += f'<div class="nt">{e(note)}</div>'
            links = []
            join = safe_href(event.get("join"))
            join_url = safe_href(event.get("join_url"))
            if join:
                links.append(f'<a class="lk teams" href="{e_raw(join)}" target="_blank" rel="noopener noreferrer">Join Teams</a>')
            if join_url and join_url != join:
                links.append(f'<a class="lk" href="{e_raw(join_url)}" target="_blank" rel="noopener noreferrer">Join</a>')
            if links:
                bits += f'<div class="lks">{"".join(links)}</div>'
            rows += (
                f'<li class="ev {classes}"><div class="tm">{when}</div><div class="bd">'
                f'<div class="et">{readonly_mark()} {tags}{title}</div>{bits}</div></li>'
            )
        rows += "</ul>"
        blocks.append(f'<article class="day"><h3>{e(label)}</h3>{rows}</article>')
    empty = ""
    if empty_days:
        empty = f'<p class="empty">Nothing scheduled {e(", ".join(empty_days))}.</p>'
    return '<div class="days">' + "".join(blocks) + "</div>" + empty


VANCOUVER = ZoneInfo("America/Vancouver")


def _countdown(start, now):
    seconds = (start - now).total_seconds()
    if seconds < 60:
        return "in under a minute"
    hours = int(seconds // 3600)
    if hours < 1:
        return f"in {max(1, int(seconds // 60))} min"
    if hours < 24:
        return "in 1 hour" if hours == 1 else f"in {hours} hours"
    days = int(seconds // 86400)
    return "in 1 day" if days == 1 else f"in {days} days"


def _when_local_and_display(moment, zone, zone_label):
    local = clock_time(moment)
    shown = moment.astimezone(zone)
    if shown.utcoffset() == moment.utcoffset():
        return local
    return f'{local} <small>{clock_time(shown)} {e(zone_label)}</small>'


def _is_midnight(moment):
    return moment.hour == 0 and moment.minute == 0 and moment.second == 0 and moment.microsecond == 0


def _date_label(moment, zone, zone_label):
    label = day_label(moment.date())
    shown = moment.astimezone(zone)
    if shown.utcoffset() != moment.utcoffset() and shown.date() != moment.date():
        return f'{e(label)} <small>{e(day_label(shown.date()))} {e(zone_label)}</small>'
    return e(label)


def _moment_label(moment, zone, zone_label):
    if _is_midnight(moment):
        return _date_label(moment, zone, zone_label)
    return _when_local_and_display(moment, zone, zone_label)


def _travel_times(kind, start, end, zone, zone_label):
    if start and end and start == end:
        end = None
    if kind == "hotel":
        parts = []
        if start:
            parts.append("Check-in " + day_label(start.date()))
        if end:
            parts.append("Check-out " + day_label(end.date()))
        return e(" · ".join(parts))
    if not start:
        return _moment_label(end, zone, zone_label) if end else ""
    text = _moment_label(start, zone, zone_label)
    if end:
        text += " to " + _moment_label(end, zone, zone_label)
    return text


def friendly_day(iso, today):
    text = str(iso or "")[:10]
    try:
        day = dt.date.fromisoformat(text)
    except ValueError:
        return text
    if today and day == today:
        return "Today"
    if today and day == today + dt.timedelta(days=1):
        return "Tomorrow"
    return day_label(day)


def _link_or_text(text, url):
    href = safe_href(url)
    label = e(text)
    if not href:
        return label
    return f'<a href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">{label}</a>'


def weather_card(rows, today=None):
    if not rows:
        return ""
    body = ""
    any_ok = False
    for row in rows:
        if not isinstance(row, dict) or row.get("unavailable") or row.get("temp") is None:
            body += f'<p class="empty">{e(row.get("name") if isinstance(row, dict) else "")}: weather unavailable</p>'
            continue
        any_ok = True
        line = f'{row.get("temp")} C, {row.get("sky") or ""}'
        if row.get("wind") is not None:
            line += f', wind {row["wind"]} km/h'
        outlook = []
        for day in row.get("days") or []:
            if not isinstance(day, dict):
                continue
            high = day.get("high")
            low = day.get("low")
            span = ""
            if high is not None and low is not None:
                span = f"{high}/{low} C"
            elif high is not None:
                span = f"{high} C"
            outlook.append(
                f'<li><b>{e(friendly_day(day.get("date"), today))}</b> {e(day.get("sky") or "")} {e(span)}</li>'
            )
        body += (
            f'<div class="wx"><h3 class="place">{e(row.get("name"))}</h3>'
            f'<p class="wxnow">{e(line)}</p>'
            + (f'<ul class="wxdays">{"".join(outlook)}</ul>' if outlook else "")
            + "</div>"
        )
    if not any_ok and rows:
        return '<article class="card glance-card" id="weather"><h2>Weather</h2><p>weather unavailable</p></article>'
    return f'<article class="card glance-card" id="weather"><h2>Weather</h2>{body}</article>'


def _flight_codes(text):
    found = re.findall(r"\b([A-Za-z]{2})\s*(\d{2,4})\b", str(text or ""))
    return {f"{airline.upper()}{number}" for airline, number in found}


def _route_airports(route):
    parts = re.split(r"[^A-Za-z]+", str(route or "").upper())
    return [part for part in parts if len(part) == 3]


def _upgrade_match(upgrade, trip, start):
    """True when this upgrade belongs on this trip.

    A flight number match wins. A route match also counts when the dates agree.
    """
    codes = _flight_codes(upgrade.get("flight"))
    trip_codes = _flight_codes(trip.get("title")) | _flight_codes(trip.get("confirmation"))
    date = str(upgrade.get("date") or "")[:10]
    trip_date = start.date().isoformat() if start else ""
    dated = not date or date == trip_date
    if codes and codes & trip_codes and dated:
        return True
    airports = _route_airports(upgrade.get("route"))
    if len(airports) >= 2 and date and date == trip_date:
        origin = str(trip.get("from") or "").upper()
        dest = str(trip.get("to") or "").upper()
        if airports[0] in origin and airports[1] in dest:
            return True
    return False


def _upgrade_html(row, zone):
    title = _link_or_text(row.get("flight") or "Flight", row.get("url"))
    bits = [e(part) for part in (row.get("date"), row.get("route"), row.get("requested_cabin")) if part]
    checked = row.get("checked_at")
    moment = utc(checked) if isinstance(checked, str) else None
    if moment:
        checked_text = "Checked " + day_label(moment.astimezone(zone).date()) + ", " + clock_time(moment.astimezone(zone))
    elif checked:
        checked_text = "Checked " + clean_text(checked)
    else:
        checked_text = ""
    position = row.get("position")
    pos = f"Position {position}" if position not in (None, "") else ""
    return (
        f'<div class="up"><div class="ttl">{title}</div>'
        f'<div class="meta"><span class="b">{e(row.get("status") or "")}</span>'
        + (f"<span>{e(pos)}</span>" if pos else "")
        + "</div>"
        + (f'<div class="nt">{" · ".join(bits)}</div>' if bits else "")
        + (f'<div class="src">{e(checked_text)}</div>' if checked_text else "")
        + "</div>"
    )


def _upgrade_rows(data):
    rows = data.get("upgrades") if isinstance(data, dict) and isinstance(data.get("upgrades"), list) else None
    if not rows:
        return []
    kept = [row for row in rows if isinstance(row, dict)]
    return kept[:12]


def travel_card(data, zone, zone_label, now):
    rows = data.get("travel") if isinstance(data, dict) and isinstance(data.get("travel"), list) else None
    upgrades = _upgrade_rows(data)
    upcoming = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        end = utc(row.get("end"))
        start = utc(row.get("start"))
        if end and end <= now:
            continue
        upcoming.append((start or end or now, row, start, end))
    upcoming.sort(key=lambda item: item[0])
    if not upcoming and not upgrades:
        return ""
    assigned = {index: [] for index in range(len(upcoming))}
    loose = []
    for upgrade in upgrades:
        match_at = None
        for index, (_sort, trip, start, _end) in enumerate(upcoming):
            if _upgrade_match(upgrade, trip, start):
                match_at = index
                break
        if match_at is None:
            loose.append(upgrade)
        else:
            assigned[match_at].append(upgrade)

    def one_trip(index, row, start, end):
        kind = row.get("kind") or "other"
        route = " to ".join(part for part in (clean_text(row.get("from")), clean_text(row.get("to"))) if part)
        times = _travel_times(kind, start, end, zone, zone_label)
        flags = []
        if start and start > now:
            flags.append(f'<span class="b soon">{e(_countdown(start, now))}</span>')
        elif start and end and start <= now < end:
            flags.append('<span class="b now">Underway</span>')
        if kind == "flight" and start and end and end > now and 0 < (start - now).total_seconds() <= 24 * 3600:
            flags.append('<span class="b today">Check-in open</span>')
        if row.get("status"):
            flags.append(f'<span class="b">{e(row.get("status"))}</span>')
        title = _link_or_text(row.get("title") or "Trip", row.get("url"))
        extra = ""
        if row.get("confirmation"):
            extra += f'<div class="nt">Confirmation {e(row.get("confirmation"))}</div>'
        details = clean_text(row.get("details") or "")
        if details:
            if " · " in str(row.get("details") or "") or len(details) > 80:
                extra += f'<details class="fold"><summary>Details</summary><div class="nt">{e(details)}</div></details>'
            else:
                extra += f'<div class="nt">{e(details)}</div>'
        extra += "".join(_upgrade_html(item, zone) for item in assigned[index])
        return (
            f'<div class="trip"><div class="meta"><span class="tag">{e(kind)}</span>{"".join(flags)}</div>'
            f'<div class="ttl">{title}</div>'
            + (f'<div class="nt">{e(route)}</div>' if route else "")
            + (f'<div class="tm">{times}</div>' if times else "")
            + extra
            + "</div>"
        )

    shown = "".join(one_trip(index, row, start, end) for index, (_sort, row, start, end) in enumerate(upcoming[:5]))
    hidden = "".join(one_trip(index, row, start, end) for index, (_sort, row, start, end) in enumerate(upcoming[5:], start=5))
    if loose:
        shown += "".join(_upgrade_html(item, zone) for item in loose)
    if hidden:
        shown += f'<details class="fold"><summary>Show all</summary>{hidden}</details>'
    return f'<article class="card glance-card" id="next-up"><h2>Next up</h2>{shown}</article>'


def today_meetings_card(data, zone, zone_label, now):
    events = drop_clones([event for event in (data.get("calendar") or []) if isinstance(event, dict)])
    if not events:
        return ""
    today = now.astimezone(zone).date()
    horizon = now + dt.timedelta(hours=24)
    chosen = []
    for event in events:
        start = utc(event.get("start")) if not event.get("allDay") else None
        end = utc(event.get("end")) if not event.get("allDay") else None
        if event.get("allDay"):
            start_day = str(event.get("start") or "")
            end_day = str(event.get("end") or "")
            if start_day <= today.isoformat() < end_day:
                chosen.append((start_day, event))
            continue
        if not start:
            continue
        if end and end <= now:
            continue
        on_today = start.astimezone(zone).date() == today
        soon = now <= start <= horizon
        if on_today or soon:
            chosen.append((start.isoformat(), event))
    if not chosen:
        return ""
    chosen.sort(key=lambda item: item[0])
    body = ""
    for _key, event in chosen:
        start = utc(event.get("start"))
        end = utc(event.get("end"))
        if event.get("allDay") or not start:
            when = "All day"
            van = ""
        else:
            when = clock_time(start.astimezone(zone))
            if end:
                when += f" to {clock_time(end.astimezone(zone))}"
            van_time = clock_time(start.astimezone(VANCOUVER))
            van = f'<small class="van">{e(van_time)} Vancouver</small>'
        href = safe_href(event.get("join_url") or event.get("join"))
        join = ""
        if href:
            join = (
                f'<div class="lks"><a class="lk joinbig" href="{e_raw(href)}" target="_blank" '
                f'rel="noopener noreferrer">Join</a></div>'
            )
        title = e(event.get("subject") or "Meeting")
        web = safe_href(event.get("webLink"))
        if web:
            title = f'<a href="{e_raw(web)}" target="_blank" rel="noopener noreferrer">{title}</a>'
        body += (
            f'<div class="meet"><div class="tm">{when}{van}</div>'
            f'<div class="ttl">{readonly_mark()} {title}</div>{join}</div>'
        )
    return body


def watches_html(state, zone, zone_label, now):
    """One compact card per watch, just above Next up. Times use PT and the display zone."""
    rows = watchmod.visible(state)
    if not rows:
        return ""
    pt = ZoneInfo("America/Los_Angeles")
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    cards = []
    for row in rows:
        try:
            instant = watchmod.parse_instant(row.get("target_iso"), row.get("target_tz") or "America/Los_Angeles")
        except ValueError:
            continue
        deadline = instant.strftime("%Y-%m-%dT%H:%M:%SZ")
        left = watchmod.remaining_phrase((instant - now).total_seconds(), with_seconds=True)
        pt_when = instant.astimezone(pt)
        local_when = instant.astimezone(zone)
        pt_line = f"PT {day_label(pt_when.date())}, {clock_time(pt_when)}"
        local_line = f"{zone_label} {day_label(local_when.date())}, {clock_time(local_when)}"
        title = e(row.get("title") or row.get("id") or "Watch")
        href = safe_href(row.get("url"))
        if href:
            title = f'<a href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">{title}</a>'
        status = e(row.get("status") or "")
        note = e(row.get("note") or "")
        cards.append(
            f'<article class="card watch" data-id="{e_raw(row.get("id") or "")}">'
            f"<h2>{title}</h2>"
            f'<p class="left" data-deadline="{e_raw(deadline)}">{e(left)}</p>'
            f'<p class="when">{e(pt_line)}</p>'
            f'<p class="when">{e(local_line)}</p>'
            + (f'<p class="status">{status}</p>' if status else "")
            + (f'<p class="note">{note}</p>' if note else "")
            + "</article>"
        )
    if not cards:
        return ""
    return f'<section class="watches" aria-label="Domain watches">{"".join(cards)}</section>'


def glance_html(data, zone, zone_label, weather=None, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    places = data.get("weather_places") if isinstance(data, dict) else None
    weather_rows = weather
    if isinstance(places, list) and places and weather_rows is None:
        try:
            from weather import get_forecasts

            weather_rows = get_forecasts(places)
        except Exception:
            weather_rows = [{"name": "", "unavailable": True}]
    cards = []
    if isinstance(places, list) and places:
        cards.append(weather_card(weather_rows or [{"name": "", "unavailable": True}], now.astimezone(zone).date()))
    if isinstance(data, dict):
        cards.append(travel_card(data, zone, zone_label, now))
    cards = [card for card in cards if card]
    if not cards:
        return ""
    return f'<section class="glance" aria-label="At a glance">{"".join(cards)}</section>'


def pick_restaurant_place(data, today):
    """Location whose date range contains today. Flat restaurants are the fallback."""
    locs = data.get("restaurant_locations") if isinstance(data.get("restaurant_locations"), list) else []
    iso = today.isoformat() if today else ""
    matches = []
    for loc in locs:
        if not isinstance(loc, dict):
            continue
        start = str(loc.get("from") or "0001-01-01")
        until = str(loc.get("until") or "9999-12-31")
        if start <= iso <= until:
            matches.append(loc)
    if matches:
        matches.sort(key=lambda loc: str(loc.get("from") or ""), reverse=True)
        chosen = matches[0]
        return {
            "name": chosen.get("name") or "Here",
            "currency": (chosen.get("currency") or "").upper(),
            "eat": chosen.get("eat") or [],
            "delivery": chosen.get("delivery") or [],
        }
    restaurants = data.get("restaurants") if isinstance(data.get("restaurants"), dict) else {}
    if restaurants.get("eat") or restaurants.get("delivery"):
        return {
            "name": restaurants.get("city") or "Here",
            "currency": "CAD",
            "as_of": restaurants.get("as_of") or "",
            "eat": restaurants.get("eat") or [],
            "delivery": restaurants.get("delivery") or [],
        }
    return None


def cad_price_hint(price, currency, rates):
    if not rates or not currency or currency == "CAD":
        return ""
    per = (rates.get("cad_per") or {}).get(currency)
    match = re.search(r"\d+(?:\.\d+)?", str(price or ""))
    if not per or not match:
        return ""
    amount = float(match.group(0)) * float(per)
    shown = f"{amount:.0f}" if amount >= 10 else f"{amount:.2f}"
    return f" · about {shown} CAD"


def _restaurant_link(href, text, row, kind, place):
    """Same map or delivery link, with ids the click handler can log. No note text."""
    return (
        f'<a class="lk" href="{e_raw(href)}" target="_blank" rel="noopener noreferrer"'
        f' data-rkind="{e_raw(kind)}" data-rlabel="{e_raw(row.get("name") or "")}"'
        f' data-rarea="{e_raw(row.get("area") or "")}" data-rplace="{e_raw(place or "")}">{text}</a>'
    )


def restaurants_html(data, today=None, rates=None):
    place = pick_restaurant_place(data, today or dt.date.today())
    if not place:
        return ""
    city = place.get("name") or ""
    as_of = place.get("as_of") or ""
    currency = place.get("currency") or ""
    eat = place.get("eat") if isinstance(place.get("eat"), list) else []
    delivery = place.get("delivery") if isinstance(place.get("delivery"), list) else []
    sub = ", ".join(part for part in (clean_text(city), clean_text(as_of)) if part)
    summary = "Restaurants" + (f" <small>{e(sub)}</small>" if sub else "")

    def eat_card(row):
        if not isinstance(row, dict):
            return ""
        href = safe_href(row.get("map_url"))
        link = _restaurant_link(href, "Map", row, "eat", city) if href else ""
        price = row.get("price")
        hint = cad_price_hint(price, currency, rates)
        price_html = f'<span class="b">{e(str(price or "") + hint)}</span>' if price not in (None, "") else ""
        return (
            f'<article class="card"><h3 class="place">{e(row.get("name") or "Untitled")}</h3>'
            f'<div class="meta"><span class="tag">{e(row.get("area") or "")}</span>'
            f'<span>{e(row.get("cuisine") or "")}</span>{price_html}</div>'
            f'<p>{e(row.get("why") or "")}</p>'
            + (f'<div class="lks">{link}</div>' if link else "")
            + "</article>"
        )

    def delivery_card(row):
        if not isinstance(row, dict):
            return ""
        href = safe_href(row.get("url"))
        link = _restaurant_link(href, "Open " + e(row.get("app") or "app"), row, "delivery", city) if href else ""
        return (
            f'<article class="card"><h3 class="place">{e(row.get("name") or "Untitled")}</h3>'
            f'<div class="meta"><span class="b">{e(row.get("app") or "")}</span></div>'
            f'<p>{e(row.get("why") or "")}</p>'
            + (f'<div class="lks">{link}</div>' if link else "")
            + "</article>"
        )

    body = "<h3>Eat</h3>"
    body += '<div class="cards">' + "".join(eat_card(row) for row in eat) + "</div>" if eat else '<p class="empty">No places to eat in this data.</p>'
    body += "<h3>Delivery</h3>"
    body += (
        '<div class="cards">' + "".join(delivery_card(row) for row in delivery) + "</div>"
        if delivery
        else '<p class="empty">No delivery options in this data.</p>'
    )
    return f'<details id="restaurants" class="keep"><summary>{summary}</summary>{body}</details>'


def money_html(data, today, area):
    rows = []
    for row in data.get("money") or []:
        if isinstance(row, dict):
            rows.append(row)
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "money" or item.get("section") in ("owed", "money"):
            rows.append(
                {
                    "id": item.get("id"),
                    "who": item.get("title"),
                    "direction": "owed_to_me",
                    "amount": item.get("amount") or "",
                    "currency": item.get("currency") or "",
                    "area": item.get("area") or "Personal",
                    "due": item.get("due") or "",
                    "note": item.get("note") or "",
                    "href": (item.get("links") or [{}])[0].get("href") if item.get("links") else "",
                }
            )
    if area != "All":
        rows = [row for row in rows if area_of(row.get("area")) == area]
    if not rows:
        if isinstance(data, dict) and isinstance(data.get("money_owed"), list):
            return ""
        body = '<p class="empty">Nothing owed in this data.</p>'
    else:
        body = "<ul>"
        for row in rows:
            amount = row.get("amount")
            if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                shown = f"{amount:,.2f}"
            else:
                shown = clean_text(amount)
            currency = clean_text(row.get("currency") or "")
            if currency and currency not in shown:
                shown = f"{currency} {shown}".strip()
            direction = DIRECTIONS.get(row.get("direction"), "Owed")
            href = safe_href(row.get("href"))
            who = e(row.get("who") or "Unknown")
            if href:
                who = f'<a href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">{who}</a>'
            legacy_biz = business_key(row.get("business") or row.get("area"))
            body += (
                f'<li class="money biz-{e_raw(legacy_biz)}" data-area="{e_raw(area_of(row.get("area")))}" data-business="{e_raw(legacy_biz)}">'
                f'<div class="ttl">{readonly_mark()} {who}</div>'
                f'<div class="meta"><span class="tag">{e(area_of(row.get("area")))}</span>'
                f'<span class="b">{e(direction)}</span><span class="amt">{e(shown)}</span>'
                f'{due_badge(row.get("due") or "", today)}</div>'
                + (f'<div class="nt">{e(row.get("note") or "")}</div>' if row.get("note") else "")
                + "</li>"
            )
        body += "</ul>"
    return (
        f'<section id="money"><h2><span>Money owed <small>{len(rows)}</small></span>'
        f'{readonly_mark()}</h2>{body}</section>'
    )


def _amount_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", "").strip())
        except ValueError:
            return None
    return None


def _money_feed_note(feed):
    """One truthful line about the Money owed feed. Never implies a verified zero."""
    status = feed.get("status") or "unknown"
    stamp = stamp_pacific(feed.get("checked_at")) if feed.get("checked_at") else ""
    when = f"Last source time {stamp}." if stamp else "No source timestamp."
    if feed.get("verified_zero"):
        return (
            f'<p class="feed-note" data-feed="money_owed" data-status="fresh">'
            f"Verified zero outstanding for 3D Maritime and FiFi4 only. Checked {e(stamp)}.</p>"
        )
    if status == "missing":
        return f'<p class="feed-note stale-amber" data-feed="money_owed" data-status="missing">Money owed feed is missing. {e(when)}</p>'
    if status == "error":
        return f'<p class="feed-note stale-red" data-feed="money_owed" data-status="error">Money owed feed returned an error. {e(when)}</p>'
    if status == "stale":
        return f'<p class="feed-note stale-amber" data-feed="money_owed" data-status="stale">Money owed feed is stale. {e(when)}</p>'
    if status == "fresh" and not feed.get("verified"):
        return f'<p class="feed-note" data-feed="money_owed" data-status="unverified">Money owed feed is fresh but not verified. {e(when)}</p>'
    return f'<p class="feed-note stale-amber" data-feed="money_owed" data-status="unknown">Money owed feed is unverified. {e(when)}</p>'


def money_owed_html(data, today, now=None):
    """Money owed to Trevor. Only 3D Maritime and FiFi4, with no combined total.

    The key must be present. An empty list is a verified zero only when the
    feed metadata says the check was fresh and verified. Otherwise the panel
    states that the feed is missing, stale, errored, or unverified.
    Overdue counts are recomputed from due dates in Pacific time.
    """
    if not isinstance(data, dict):
        data = {}
    present = "money_owed" in data and data.get("money_owed") is not None
    raw = data.get("money_owed") if present else None
    rows = []
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            key = money_business(row.get("business"))
            if not key:
                continue
            rows.append((key, row))
    feed = money_feed_state(data, now)
    scope = (
        '<p class="scope-note" data-scope="3dm fifi4">This panel covers 3D Maritime and FiFi4 only. '
        "Echandia, Trustara, TRD, and other businesses are out of scope. "
        "A zero here is not a statement that every debt is zero.</p>"
    )
    coverage = feed.get("coverage") or {}
    coverage_line = ""
    if coverage:
        pages = ""
        if coverage.get("expected_pages") is not None or coverage.get("checked_pages") is not None:
            pages = f" Pages {coverage.get('checked_pages') or 0} of {coverage.get('expected_pages') or 0}."
        attempt = stamp_pacific(coverage.get("last_attempt_at")) if coverage.get("last_attempt_at") else "none"
        complete = stamp_pacific(coverage.get("last_complete_at")) if coverage.get("last_complete_at") else "none"
        coverage_line = (
            f'<p class="coverage-note">Coverage {"complete" if coverage.get("complete") else "incomplete"}.'
            f"{pages} Last attempt {e(attempt)}. Last complete {e(complete)}.</p>"
        )
    preserved = ""
    if feed.get("preserved_last_good"):
        preserved = '<p class="feed-note stale-amber">Showing the last complete snapshot. The latest import was partial or failed.</p>'
    head = (
        '<section id="money-owed"><h2><span>Money owed</span>'
        f"{readonly_mark()}</h2>"
        + scope
        + _money_feed_note(feed)
        + coverage_line
        + preserved
    )
    if not present:
        return head + '<p class="empty">Money owed is unknown. The feed key is missing. This is not a verified zero balance.</p></section>'
    if not rows:
        if feed.get("verified_zero"):
            return head + '<p class="empty">Nothing outstanding for 3D Maritime and FiFi4.</p></section>'
        if feed.get("status") == "stale":
            empty = "No rows in the last stale feed. This is not a verified zero balance."
        elif feed.get("status") == "error":
            empty = "The money owed feed failed. This is not a verified zero balance."
        elif feed.get("status") == "missing":
            empty = "The money owed feed is missing. This is not a verified zero balance."
        else:
            empty = "Money owed is unverified. An empty list is not a verified zero balance."
        return head + f'<p class="empty">{empty}</p></section>'

    def sort_key(pair):
        row = pair[1]
        days = overdue_days(row.get("due"), today)
        if days is None:
            return (1, 0, str(row.get("who") or ""))
        return (0, -float(days), str(row.get("who") or ""))

    rows.sort(key=sort_key)
    groups = []
    for key in MONEY_BUSINESSES:
        group = [row for biz, row in rows if biz == key]
        if not group:
            continue
        body = "<ul>"
        totals = {}
        for row in group:
            currency = clean_text(row.get("currency") or "")
            number = _amount_number(row.get("amount"))
            if number is None:
                shown = "amount unknown"
            else:
                shown = f"{number:,.2f}"
                if currency:
                    totals[currency] = totals.get(currency, 0.0) + number
            if not currency:
                shown = f"{shown} currency unknown".strip()
            elif currency not in shown:
                shown = f"{currency} {shown}".strip()
            href = safe_href(row.get("url"))
            who = e(row.get("who") or "Unknown")
            if href:
                who = f'<a href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">{who}</a>'
            due_raw = row.get("due") or ""
            due_day = calendar_day(due_raw)
            overdue = ""
            due_text = ""
            if due_day is not None:
                count = (today - due_day).days
                if count > 0:
                    overdue = f'<span class="b over">{count}d overdue</span>'
                elif count == 0:
                    overdue = '<span class="b today">Due today</span>'
                due_text = f'<span class="b">Due {e(day_label(due_day))}</span>'
            elif due_raw:
                due_text = '<span class="b">Due date missing</span>'
            ref = clean_text(row.get("ref") or "")
            body += (
                f'<li class="money biz-{e_raw(key)}" data-business="{e_raw(key)}">'
                f'<div class="ttl">{readonly_mark()} {who}</div>'
                f'<div class="meta"><span class="tag biztag biz-{e_raw(key)}">{e(BUSINESS_LABELS[key])}</span>'
                + (f'<span class="refs">{e(ref)}</span>' if ref else "")
                + f'<span class="amt">{e(shown)}</span>{overdue}{due_text}'
                + "</div></li>"
            )
        body += "</ul>"
        subtotals = ""
        for currency in sorted(totals):
            subtotals += (
                f'<p class="subtotal" data-business="{e_raw(key)}" data-currency="{e_raw(currency)}">'
                f'{e(BUSINESS_LABELS[key])} {e(currency)} {totals[currency]:,.2f}</p>'
            )
        groups.append(
            f'<div class="owed-group biz-{e_raw(key)}" data-business="{e_raw(key)}">'
            f"<h3>{e(BUSINESS_LABELS[key])}</h3>{body}{subtotals}</div>"
        )
    return head + "".join(groups) + "</section>"


def commands_html(commands=None, bridge=None, store_version=1):
    """Owner Ask Ed queue. Done and Notion refresh do not change these rows."""
    bridge = bridge or {}
    rows = commands if isinstance(commands, list) else []
    blocker = bridge.get("blocker") or "No authenticated Ed bridge is configured."
    label = bridge.get("label") or "Ask Ed queue. No verified Ed identity is connected."
    synthetic = bridge.get("synthetic_enabled") is True
    form = (
        '<form class="cmd" method="post" action="form/commands" autocomplete="off">'
        f'{_hidden("store_version", str(store_version))}'
        '<label>Intent<select name="intent" aria-label="Command intent">'
        '<option value="read_board">Read board</option>'
        '<option value="draft_local">Draft local</option>'
        "</select></label>"
        '<label>Scope<select name="scope" aria-label="Command scope">'
        '<option value="board">board</option><option value="local">local</option>'
        "</select></label>"
        '<label>Target<select name="target" aria-label="Command target">'
        '<option value="local">local</option>'
        "</select></label>"
        '<label class="ck"><input type="checkbox" name="approval" value="1"> Approve this local demonstration</label>'
        '<button class="btn" type="submit">Queue command</button></form>'
    )
    body = ""
    if not rows:
        body = '<p class="empty">No commands queued.</p>'
    else:
        body = "<ul>"
        for row in rows:
            if not isinstance(row, dict):
                continue
            status = row.get("status") or "queued"
            rid = row.get("request_id") or ""
            version = row.get("version") or 1
            actions = ""
            if status == "queued" and synthetic:
                actions += (
                    f'<form method="post" action="form/commands/run">{_hidden("request_id", rid)}'
                    f'{_hidden("version", str(version))}'
                    f'<button class="btn" type="submit">Run synthetic pickup</button></form>'
                )
            elif status == "queued":
                actions += '<span class="when">Synthetic executor disabled. Waiting for a verified Ed claim path.</span>'
            if status == "reported":
                actions += (
                    f'<form method="post" action="form/commands/review">{_hidden("request_id", rid)}'
                    f'{_hidden("version", str(version))}{_hidden("verdict", "verified")}'
                    f'<button class="btn" type="submit">Verify evidence</button></form>'
                    f'<form method="post" action="form/commands/review">{_hidden("request_id", rid)}'
                    f'{_hidden("version", str(version))}{_hidden("verdict", "failed")}'
                    f'<button class="btn ghost" type="submit">Reject evidence</button></form>'
                )
            evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
            evid_bits = []
            if evidence.get("kind"):
                evid_bits.append(str(evidence.get("kind")))
            if evidence.get("draft"):
                evid_bits.append(str(evidence.get("draft")))
            if evidence.get("label"):
                evid_bits.append(str(evidence.get("label")))
            if evidence.get("sent") is False:
                evid_bits.append("not sent")
            evid = clean_text(" ".join(evid_bits))
            body += (
                f'<li class="cmd-row" data-status="{e_raw(status)}" data-id="{e_raw(rid)}">'
                f'<b>{e(rid)}</b> <span class="st">{e(status)}</span> '
                f'<span>{e(row.get("intent") or "")}</span> '
                f'<span>{e(row.get("scope") or "")}</span> '
                f'<span>{e(row.get("target") or "")}</span> '
                + (f'<span class="when">{e(evid)}</span>' if evid else "")
                + f'<div class="rowtools">{actions}</div></li>'
            )
        body += "</ul>"
    return (
        '<section id="commands"><h2>Ask Ed</h2>'
        f'<p class="meta">{e(label)} {e(blocker)}</p>'
        '<p class="meta">Done and Notion refresh do not change Ask Ed status.</p>'
        f"{form}{body}</section>"
    )


def source_health_html(data, last_ingest=None, now=None):
    """Per-source freshness, separate from the world clocks."""
    rows = board_rows(data if isinstance(data, dict) else {}, last_ingest, now)
    body = "<ul>"
    for row in rows:
        status = row.get("status") or "unknown"
        stamp = stamp_pacific(row.get("checked_at")) if row.get("checked_at") else "no source timestamp"
        klass = "src"
        if status in ("stale", "unknown", "missing"):
            klass += " stale-amber"
        elif status == "error":
            klass += " stale-red"
        elif status == "fresh":
            klass += " fresh"
        body += (
            f'<li class="{klass}" data-source="{e_raw(row.get("id"))}" data-status="{e_raw(status)}">'
            f'<b>{e(row.get("label") or row.get("id"))}</b> '
            f'<span class="st">{e(status)}</span> '
            f'<span class="when">{e(stamp)}</span></li>'
        )
    body += "</ul>"
    return (
        '<section id="source-health"><h2>Source health</h2>'
        '<p class="meta">Freshness is separate from the clocks. Times use America/Vancouver.</p>'
        f"{body}</section>"
    )


DEFAULT_MUSK = {
    "title": "Musk 5-step algorithm",
    "bottleneck": "Name the one constraint. Everything else can wait.",
    "steps": [
        ["Question the requirement", "Does this need to exist?"],
        ["Delete", "Remove the step that does not change the result."],
        ["Simplify", "One list, one owner, one next action."],
        ["Accelerate", "Do the remaining step now."],
        ["Automate", "If it will happen again, make the next run automatic."],
    ],
}
DEFAULT_ROBBINS = {
    "title": "Robbins RPM",
    "rpm_result": "The outcome for today, in one sentence.",
    "rpm_purpose": "Why that outcome matters.",
    "rpm_plan": ["Name the result.", "Do the first action.", "Clear the delete list."],
    "standards": ["Important work is scheduled, not left in a pile."],
    "pain": "A day spent on other people's urgency.",
    "pleasure": "A short list that is actually finished.",
    "morning": ["What result am I committed to today?"],
    "evening": ["What did I delete or finish?"],
    "values": ["Clarity", "Follow-through"],
    "kaizen": "One less open loop than yesterday.",
}


def question_list(title, section, values, checked):
    if not isinstance(values, list) or not values:
        return ""
    rows = ""
    for item in values:
        if not isinstance(item, str) or not item.strip():
            continue
        qid = question_id(section, item)
        entry = checked.get(qid) if isinstance(checked, dict) else None
        done = bool(entry.get("done")) if isinstance(entry, dict) else False
        rows += (
            f'<li class="q{" done" if done else ""}" id="{e_raw(dom_id("i", qid))}">'
            + _tick_form(
                "question/toggle",
                qid,
                done,
                text=item,
                form_class="qform",
                box_class="qck",
            )
            + "</li>"
        )
    if not rows:
        return ""
    head = f'<div class="lab">{e(title)}</div>' if title else ""
    return f'{head}<ul class="qs">{rows}</ul>'


def principles_html(data, delete_count=0, checked=None):
    checked = checked if isinstance(checked, dict) else {}
    principles = data.get("principles") if isinstance(data.get("principles"), dict) else {}
    if "principles" not in (data or {}) or not principles:
        musk, robbins = DEFAULT_MUSK, DEFAULT_ROBBINS
    else:
        musk = principles.get("musk") if isinstance(principles.get("musk"), dict) and principles.get("musk") else DEFAULT_MUSK
        robbins = principles.get("robbins") if isinstance(principles.get("robbins"), dict) and principles.get("robbins") else DEFAULT_ROBBINS

    def bullets(values, ordered=False):
        if not isinstance(values, list) or not values:
            return ""
        tag = "ol" if ordered else "ul"
        return f"<{tag}>" + "".join(f"<li>{e(item)}</li>" for item in values) + f"</{tag}>"

    html_out = (
        '<details id="principles" class="keep pr"><summary>First principles <small>Question, delete, simplify, accelerate, automate</small></summary>'
        f'<p class="attr"><a href="#quadrant-delete">Delete candidates: {int(delete_count)}</a></p><div class="prg">'
    )
    if musk:
        html_out += f'<article class="card"><div class="lab">{e(musk.get("title") or "Musk 5-step algorithm")}</div>'
        if musk.get("bottleneck"):
            html_out += f'<p class="one"><b>The one bottleneck.</b> {e(musk["bottleneck"])}</p>'
        steps = musk.get("steps") if isinstance(musk.get("steps"), list) else []
        step_text = []
        for step in steps:
            if isinstance(step, (list, tuple)) and len(step) >= 2:
                step_text.append(f"{step[0]}. {step[1]}")
            elif isinstance(step, str) and step.strip():
                step_text.append(step)
        html_out += question_list("", "musk", step_text, checked) + "</article>"
    if robbins:
        html_out += f'<article class="card"><div class="lab">{e(robbins.get("title") or "Robbins")}</div>'
        html_out += f'<p><b>Result.</b> {e(robbins.get("rpm_result") or "")}</p>'
        html_out += f'<p><b>Purpose.</b> {e(robbins.get("rpm_purpose") or "")}</p>'
        if robbins.get("rpm_plan"):
            html_out += question_list("Massive action plan", "plan", robbins.get("rpm_plan"), checked)
        html_out += "</article><article class=\"card\">"
        if robbins.get("standards"):
            html_out += '<div class="lab">Raised standards</div>' + bullets(robbins.get("standards"))
        if robbins.get("pain"):
            html_out += f'<p><b>Cost of not acting.</b> {e(robbins["pain"])}</p>'
        if robbins.get("pleasure"):
            html_out += f'<p><b>Payoff of acting.</b> {e(robbins["pleasure"])}</p>'
        if robbins.get("kaizen"):
            html_out += f'<p><b>Kaizen, today\'s 1 percent.</b> {e(robbins["kaizen"])}</p>'
        html_out += "</article><article class=\"card\">"
        if robbins.get("morning"):
            html_out += question_list("Morning questions", "morning", robbins.get("morning"), checked)
        if robbins.get("evening"):
            html_out += question_list("Evening questions", "evening", robbins.get("evening"), checked)
        if robbins.get("values"):
            html_out += '<div class="lab">Top values</div>' + bullets(robbins.get("values"), ordered=True)
        html_out += "</article>"
    html_out += (
        "</div><p class=\"attr\">Principles inspired by Tony Robbins, "
        "<i>Awaken the Giant Within</i>, and Elon Musk's 5-step algorithm.</p></details>"
    )
    return html_out


def numbers_html(data):
    numbers = data.get("numbers") if isinstance(data.get("numbers"), list) else []
    if not numbers:
        return ""
    html_out = f'<details id="numbers" class="keep"><summary>Key numbers ({len(numbers)})</summary><div class="nums">'
    for number in numbers:
        if not isinstance(number, dict):
            continue
        html_out += (
            f'<article class="num"><div class="lab">{e(number.get("label"))}</div>'
            f'<div class="nv">{e(number.get("value"))}</div>'
            + (f'<div class="nt">{e(number["sub"])}</div>' if number.get("sub") else "")
            + (f'<div class="src">{e(number["source"])}</div>' if number.get("source") else "")
            + "</article>"
        )
    return html_out + "</div></details>"


def bottleneck_html(data):
    principles = data.get("principles") if isinstance(data.get("principles"), dict) else {}
    musk = principles.get("musk") if isinstance(principles.get("musk"), dict) else {}
    text = musk.get("bottleneck")
    if not text:
        return ""
    return (
        '<section class="bn"><div class="tag">Top bottleneck</div>'
        f"<p>{e(text)}</p></section>"
    )


def _decision_buttons(kind, target):
    if kind == "draft":
        pairs = (("approve", "Approve"), ("skip", "Skip"))
    elif kind == "meeting":
        pairs = (("accept", "Accept"), ("decline", "Decline"))
    else:
        pairs = (("checkin", "Check in"),)
    buttons = ""
    for choice, label in pairs:
        buttons += (
            f'<form class="dform" method="post" action="form/decision">{_hidden("type", kind)}'
            f'{_hidden("target", target)}{_hidden("choice", choice)}'
            f'<button class="btn" type="submit">{e(label)}</button></form>'
        )
    return buttons


def _decision_undo(kind, target):
    return (
        f'<form class="dform" method="post" action="form/decision">{_hidden("type", kind)}'
        f'{_hidden("target", target)}{_hidden("undo", "1")}'
        f'<button class="btn ghost" type="submit">Undo</button></form>'
    )


def decisions_html(data, state, now):
    """Slim strip. Omitted entirely when there is nothing to show."""
    import decisions as decisions_mod

    offered = decisions_mod.proposals(data, now)
    stored = [row for row in (state or {}).get("decisions") or [] if isinstance(row, dict)]
    latest = {}
    for row in stored:
        key = (row.get("type"), row.get("target"))
        current = latest.get(key)
        if row.get("status") == "queued" or current is None or current.get("status") != "queued":
            latest[key] = row
    cards = ""
    seen = set()
    for prop in offered:
        key = (prop["type"], prop["target"])
        seen.add(key)
        cards += _decision_card(prop, latest.get(key))
    for key, row in latest.items():
        if key in seen or row.get("status") not in ("queued", "done", "failed"):
            continue
        cards += _decision_card({"type": key[0], "target": key[1], "label": key[1]}, row)
    if not cards:
        return ""
    return (
        '<details id="decisions" class="dstrip"><summary>Decisions <small>Tap to review</small></summary>'
        f'{cards}<p class="dnote">Taps queue actions for your assistant. Nothing is sent until you confirm in chat.</p></details>'
    )


def _decision_card(prop, decision):
    kind = prop.get("type") or ""
    target = prop.get("target") or ""
    label = e(prop.get("label") or target)
    heading = {"draft": "Email draft", "meeting": "Meeting invite", "checkin": "Flight"}.get(kind, kind)
    link = ""
    href = prop.get("href")
    if kind == "checkin" and href:
        link = f'<a href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">Delta check-in</a>'
    elif kind == "draft" and href:
        link = f'<a class="draftready" href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">Draft ready</a>'
    if decision and decision.get("status") in ("queued", "done", "failed"):
        status = str(decision.get("status"))
        shown_status = {"queued": "Queued", "done": "Done", "failed": "Failed"}.get(status, status)
        note = decision.get("result_note") or ""
        undo = _decision_undo(kind, target) if status == "queued" else ""
        note_html = f'<span class="dnote">{e(note)}</span>' if note else ""
        return (
            f'<div class="dcard"><span class="tag">{e(heading)}</span><span>{label}</span>'
            f'<span class="b">{e(shown_status)}</span><span>{e(decision.get("choice") or "")}</span>'
            f'{note_html}{link}{undo}</div>'
        )
    return (
        f'<div class="dcard"><span class="tag">{e(heading)}</span><span>{label}</span>'
        f'{_decision_buttons(kind, target)}{link}</div>'
    )


def add_form(area):
    selected = area if area in AREAS else "Personal"
    options = "".join(
        f'<option value="{e(name)}"{" selected" if name == selected else ""}>{e(name)}</option>' for name in AREAS
    )
    area_q = "" if area == "All" else area
    return (
        f'<form id="add" class="add" method="post" action="form/todo/add" autocomplete="off">'
        f'<input type="hidden" name="area_q" value="{e_raw(area_q)}">'
        f'<input name="title" required placeholder="Add a task" aria-label="New task" maxlength="300">'
        f'<select name="area" aria-label="Area">{options}</select>'
        f'<input type="date" name="due" aria-label="Due date">'
        f'<button class="btn" type="submit">Add</button></form>'
    )


def areas_on_board(data, state):
    """Board areas on tasks, mail, and money. Restaurant neighborhoods are not areas."""
    found = set()
    for item in merged(data or {}, state or {}):
        if item.get("area"):
            found.add(item["area"])
    for row in (data or {}).get("money") or []:
        if isinstance(row, dict):
            found.add(area_of(row.get("area")))
    return found


def business_chips_html():
    """One tap per business. The page script remembers the choice."""
    parts = []
    for key, label in BUSINESS_CHIPS:
        on = " on" if key == "all" else ""
        parts.append(
            f'<button type="button" class="chip{on}" data-business="{e_raw(key)}">{e(label)}</button>'
        )
    return f'<nav id="biz" aria-label="Filter by business">{"".join(parts)}</nav>'


def brief_html(data):
    href = _http_href((data or {}).get("notion_brief_url")) if isinstance(data, dict) else None
    if not href:
        return ""
    return (
        f'<a class="brief" href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">Today\'s brief</a>'
    )


def chips_html(area, data=None, state=None):
    present = areas_on_board(data, state)
    names = ["All", *AREAS]
    for name in FILTER_AREAS:
        if name in present:
            names.append(name)
    parts = []
    for name in names:
        href = "./" if name == "All" else "./?area=" + quote(name)
        on = " on" if name == area else ""
        parts.append(f'<a class="chip{on}" data-area="{e(name)}" href="{href}">{e(name)}</a>')
    return f'<nav id="chips" aria-label="Filter by area">{"".join(parts)}</nav>'


def area_bar_html(area):
    """The business row is the one filter. An old ?area= link still works and shows how to clear it."""
    if not area or area == "All":
        return ""
    return (
        '<nav id="chips" aria-label="Area from link">'
        '<a class="chip" data-area="All" href="./">Show all</a>'
        f'<a class="chip on" data-area="{e(area)}" href="./?area={quote(area)}">{e(area)}</a></nav>'
    )


def _snoozed(item, today):
    snooze = item.get("snooze")
    return bool(snooze and isinstance(snooze, str) and snooze > today.isoformat())


QUADRANTS = ("do_now", "schedule", "delegate", "delete")
QUAD_LABELS = {
    "do_now": "Do now",
    "schedule": "Schedule",
    "delegate": "Delegate",
    "delete": "Delete or drop",
}


def _quadrant_signals(item, today):
    """Same importance and urgency signals derive_quadrant uses."""
    due = item.get("due") or ""
    important = item.get("important") is True or item.get("priority") in ("high", "urgent") or item.get("section") == "now"
    urgent = item.get("section") == "now"
    days = None
    if due:
        due_day = calendar_day(due)
        if due_day is None:
            due = ""
        else:
            days = (due_day - today).days
            urgent = urgent or days <= 2
    return important, urgent, due, days


def derive_quadrant(item, today):
    explicit = item.get("quadrant")
    if explicit in QUADRANTS:
        return explicit
    important, urgent, due, _days = _quadrant_signals(item, today)
    owner = item.get("owner") or ""
    if owner and not important:
        return "delegate"
    if item.get("section") == "waiting":
        return "delegate"
    if important and urgent:
        return "do_now"
    if important:
        return "schedule"
    if urgent:
        return "delegate"
    return "delete"


def quadrant_reason(item, today):
    """One short line for why a task sits in its quadrant. No dashes."""
    if item.get("quadrant_manual"):
        return "Moved manually"
    important, urgent, due, days = _quadrant_signals(item, today)
    if important:
        lead = "Important"
    elif urgent:
        lead = "Urgent"
    else:
        lead = "Not urgent"
    if not due or days is None:
        if important and urgent:
            return "Important, urgent"
        if urgent:
            return "Urgent, no due date"
        if important:
            return "Important, no due date"
        return "Not urgent, no due date"
    if days < 0:
        count = -days
        timing = f"overdue {count} day" if count == 1 else f"overdue {count} days"
    elif days == 0:
        timing = "due today"
    elif days == 1:
        timing = "due in 1 day"
    else:
        timing = f"due in {days} days"
    return f"{lead}, {timing}"


def freshness_class(generated, now):
    if not generated or not now:
        return ""
    hours = (now - generated).total_seconds() / 3600
    if hours >= 24:
        return "stale-red"
    if hours >= 12:
        return "stale-amber"
    return ""


def _status_class(number):
    raw = str((number or {}).get("status") or "").lower()
    if raw in ("red", "amber", "green"):
        return raw
    text = f"{number.get('label') or ''} {number.get('value') or ''}".lower()
    if "overdue" in text or "critical" in text:
        return "red"
    if "watch" in text or "pending" in text:
        return "amber"
    return "green"


def board_counts(numbers, tasks, today):
    """The Do now tile uses the board's own rows, so the tile and the list agree."""
    if not isinstance(numbers, list):
        return numbers
    buckets, _hidden = eisenhower_buckets(list(tasks), today)
    out = []
    for number in numbers:
        label = str((number or {}).get("label") or "").strip().lower() if isinstance(number, dict) else ""
        if label.startswith("do now"):
            number = {
                **number,
                "value": str(len(buckets["do_now"])),
                "sub": f'{len(buckets["schedule"])} schedule, {len(buckets["delegate"])} delegate, '
                f'{len(buckets["delete"])} delete',
            }
            number.pop("source", None)
        out.append(number)
    return out


def jarvis_html(data, tasks, today):
    jarvis = data.get("jarvis") if isinstance(data.get("jarvis"), dict) else {}
    do_now = [item for item in tasks if derive_quadrant(item, today) == "do_now" and not item.get("done")]
    on_fire = jarvis.get("on_fire") or ""
    if not on_fire:
        principles = data.get("principles") if isinstance(data.get("principles"), dict) else {}
        musk = principles.get("musk") if isinstance(principles.get("musk"), dict) else {}
        on_fire = musk.get("bottleneck") or (do_now[0]["title"] if do_now else "Nothing is flagged on fire.")
    decision = jarvis.get("decision") or (do_now[0]["title"] if do_now else "No decision is queued for today.")
    numbers = jarvis.get("numbers") if isinstance(jarvis.get("numbers"), list) else None
    if numbers is None:
        numbers = [n for n in (data.get("numbers") or []) if isinstance(n, dict)]
    if not numbers:
        owed = [row for row in (data.get("money") or []) if isinstance(row, dict)]
        if owed:
            numbers = [{
                "label": "Money rows",
                "value": str(len(owed)),
                "status": "amber",
                "sub": "From the money list",
            }]
    numbers = board_counts(numbers, tasks, today)
    cards = ""
    if numbers:
        for number in numbers[:5]:
            cards += (
                f'<article class="kpi {_status_class(number)}"><div class="lab">{e(number.get("label"))}</div>'
                f'<div class="nv">{e(number.get("value"))}</div>'
                + (f'<div class="src">{e(number.get("sub") or number.get("source") or "")}</div>' if number.get("sub") or number.get("source") else "")
                + "</article>"
            )
    else:
        cards = '<p class="empty">No key numbers in this data.</p>'
    return (
        '<section class="jarvis" id="jarvis">'
        f'<p class="fire"><span class="lab">On fire</span> {e(on_fire)}</p>'
        f'<p class="decide"><span class="lab">Decision today</span> {e(decision)}</p>'
        f'<div class="kpis">{cards}</div></section>'
    )


def quadrant_html(items, today, area, group):
    dated = [item for item in items if item.get("due")]
    undated = [item for item in items if not item.get("due")]
    html_out = list_html(dated, today, area, group) if dated else ""
    if undated:
        html_out += (
            f'<details class="keep"><summary>Undated ({len(undated)})</summary>'
            + list_html(undated, today, area, False)
            + "</details>"
        )
    return html_out


FOLDED = ("schedule", "delegate", "delete")
STALE_DELETE_DAYS = 30


def stale_delete(item, today):
    """An automatic Delete row whose due date passed more than 30 days ago. Manual moves always show."""
    if item.get("quadrant_manual") or item.get("custom"):
        return False
    due = calendar_day(item.get("due"))
    if due is None:
        return False
    return (today - due).days > STALE_DELETE_DAYS


def quadrant_block(key, rows, today, area, group, hidden=0):
    note = ""
    if hidden:
        noun = "item" if hidden == 1 else "items"
        verb = "is" if hidden == 1 else "are"
        note = (
            f'<p class="quad-hidden">{hidden} {noun} more than {STALE_DELETE_DAYS} days past due {verb} not shown. '
            "They stay in their own app.</p>"
        )
    if not rows:
        return f'<p class="quad-line" id="quadrant-{key}">{e(QUAD_LABELS[key])}: nothing.</p>' + note
    body = quadrant_html(rows, today, area, group) + note
    if key in FOLDED:
        return (
            f'<details class="keep quad q-{key}" id="quadrant-{key}">'
            f'<summary><span>{e(QUAD_LABELS[key])} <small>{len(rows)}</small></span></summary>'
            + body
            + "</details>"
        )
    return (
        f'<section class="quad q-{key}" id="quadrant-{key}">'
        f'<h2>{e(QUAD_LABELS[key])} <small>{len(rows)}</small></h2>'
        + body
        + "</section>"
    )


def eisenhower_buckets(tasks, today):
    buckets = {key: [] for key in QUADRANTS}
    hidden = 0
    for item in tasks:
        resolved = derive_quadrant(item, today)
        item["quadrant_resolved"] = resolved
        if resolved == "delete" and stale_delete(item, today):
            hidden += 1
            continue
        buckets[resolved].append(item)
    return buckets, hidden


def eisenhower_blocks(tasks, today, area, group):
    buckets, hidden = eisenhower_buckets(tasks, today)
    blocks = {
        key: quadrant_block(key, buckets[key], today, area, group, hidden if key == "delete" else 0)
        for key in QUADRANTS
    }
    return blocks, len(buckets["delete"])


def _draft_href(row):
    if not isinstance(row, dict):
        return None
    for link in row.get("links") or []:
        if not isinstance(link, dict) or str(link.get("kind") or "").lower() != "draft":
            continue
        href = _http_href(link.get("url") or link.get("href"))
        if href:
            return href
    return None


def nudge_control(item_id, state, draft_href):
    """Draft nudge, then Queued, then Draft ready. Nothing here sends mail."""
    if draft_href:
        return (
            f'<a class="btn draftready" href="{e_raw(draft_href)}" target="_blank" '
            f'rel="noopener noreferrer">Draft ready</a>'
        )
    pending = (state or {}).get("nudge_queue") if isinstance(state, dict) else None
    if isinstance(pending, dict) and isinstance(pending.get(item_id), dict):
        return '<span class="btn queued">Queued</span>'
    return (
        f'<form class="nudge" method="post" action="form/nudge">{_hidden("id", item_id)}'
        f'<button class="btn" type="submit">Draft nudge</button></form>'
    )


def waiting_html(data, state, today, area):
    items_by_id = {}
    for item in (data or {}).get("items") or []:
        if isinstance(item, dict) and item.get("id"):
            items_by_id[item["id"]] = item
    source = data.get("waiting_on") if isinstance(data.get("waiting_on"), list) else None
    rows = []
    if source is not None:
        raw_rows = source
    else:
        raw_rows = []
        for item in data.get("items") or []:
            if isinstance(item, dict) and item.get("section") == "waiting":
                raw_rows.append({
                    "id": item.get("id"),
                    "who": item.get("owner") or "Someone",
                    "what": item.get("title"),
                    "since": item.get("since") or item.get("due") or "",
                    "channel": "email" if item.get("kind") in ("email", "draft") else "meeting",
                    "url": ((item.get("links") or [{}])[0] or {}).get("href") if item.get("links") else "",
                    "area": item.get("area") or "Personal",
                    "links": item.get("links") or [],
                    "source": item.get("source"),
                    "business": item.get("business"),
                })
    todos = (state or {}).get("todos") or {}
    for row in raw_rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        if area != "All" and area_of(row.get("area")) != area:
            continue
        overlay = todos.get(row["id"]) or {}
        if overlay.get("done"):
            continue
        snooze = overlay.get("snooze")
        if snooze and isinstance(snooze, str) and snooze > today.isoformat():
            continue
        since = row.get("since") or ""
        since_day = calendar_day(since)
        days = waiting_days(since, today)
        rows.append((-(days if days is not None else -9999), days, row, overlay, since_day))
    rows.sort(key=lambda item: item[0])
    if not rows:
        return '<p class="quad-line" id="waiting-on">Waiting on: nothing.</p>'
    body = ""
    for _key, days, row, overlay, since_day in rows:
        hot = " hot" if days is not None and days > 5 else ""
        who = row.get("who") or "Someone"
        what = row.get("what") or row.get("title") or "Waiting"
        href = safe_href(row.get("url") or row.get("href"))
        title = e(what)
        if href:
            title = f'<a href="{e_raw(href)}" target="_blank" rel="noopener noreferrer">{title}</a>'
        day_text = f"{days}d waiting" if days is not None else "date missing"
        since_shown = since_day.isoformat() if since_day is not None else ""
        linked = items_by_id.get(row["id"]) if isinstance(items_by_id.get(row["id"]), dict) else {}
        draft_href = _draft_href(row) or _draft_href(linked)
        raw_biz = row.get("business") if row.get("business") not in (None, "") else linked.get("business")
        if raw_biz in (None, ""):
            raw_biz = row.get("area") or linked.get("area")
        biz = business_key(raw_biz)
        source_row = row if source_key(row) else linked
        since_html = f'<span>since {e(since_shown)}</span>' if since_shown else '<span>since date missing</span>'
        body += (
            f'<li class="it wait{hot} biz-{e_raw(biz)}" id="{e_raw(dom_id("i", row["id"]))}" data-id="{e_raw(row["id"])}" data-business="{e_raw(biz)}">'
            + _tick_form("todo/toggle", row["id"], False)
            + f'<div class="bd"><div class="ttl">{title}</div>'
            f'<div class="meta"><span class="tag">{e(row.get("channel") or "email")}</span>'
            f'<span class="tag biztag biz-{e_raw(biz)}">{e(BUSINESS_LABELS.get(biz, "Personal"))}</span>'
            f'{source_html(source_row)}'
            f'<span>{e(who)}</span><span class="b{" over" if hot else ""}">{e(day_text)}</span>'
            f'{since_html}</div>'
            + nudge_control(row["id"], state, draft_href)
            + f'<details class="fold"><summary>Snooze</summary>'
            f'<form method="post" action="form/snooze">{_hidden("id", row["id"])}{_hidden("kind", "todo")}'
            f'<label>Back on<input type="date" name="until" value="{e_raw(overlay.get("snooze") or "")}"></label>'
            f'<button class="btn" type="submit">Snooze</button></form></details></div></li>'
        )
    return (
        f'<section id="waiting-on"><h2>Waiting on <small>{len(rows)}</small></h2>'
        f'<ul>{body}</ul></section>'
    )


def render_main(data, state, area="All", today=None, zone=None, zone_label=None, weather=None, now=None, rates=None, env=None, last_ingest=None, commands=None, bridge=None, store_version=1):
    if zone is None:
        located = zone_from_location(data)
        if located:
            zone, zone_label = located
        else:
            zone, zone_label = resolve_display(env)
    elif not zone_label:
        zone_label = zone_city(getattr(zone, "key", FALLBACK_ZONE))
    clock = now or dt.datetime.now(dt.timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=dt.timezone.utc)
    cal_today = today or clock.astimezone(zone).date()
    today = today or pacific_today(clock)
    area = area if area in AREAS or area in FILTER_AREAS else "All"
    rows = [item for item in merged(data, state) if area == "All" or item["area"] == area]
    emails = [item for item in rows if item.get("kind") in ("email", "draft")]
    tasks = [
        item
        for item in rows
        if item.get("kind") not in ("email", "draft", "money") and item.get("section") not in ("owed", "money")
    ]
    active = [item for item in tasks if not item["done"] and not _snoozed(item, today)]
    snoozed = [item for item in tasks if not item["done"] and _snoozed(item, today)]
    done = sorted([item for item in tasks if item["done"]], key=lambda item: item.get("done_at") or "", reverse=True)
    mail_live = [item for item in emails if not item["done"] and not _snoozed(item, today)]
    mail_done = [item for item in emails if item["done"]]
    group = area == "All"
    active_tasks = [item for item in active if item.get("section") != "waiting"]
    for item in active_tasks:
        item["quadrant_resolved"] = derive_quadrant(item, today)
    blocks, delete_count = eisenhower_blocks(active_tasks, today, area, group)
    jarvis = jarvis_html(data, active_tasks, today)
    html_out = source_health_html(data, last_ingest, clock)
    html_out += commands_html(commands, bridge, store_version)
    html_out += decisions_html(data, state, clock)
    html_out += f'<div class="home-top">{blocks["do_now"]}{waiting_html(data, state, today, area)}</div>'
    html_out += (
        f'<div class="quad-rest">{blocks["schedule"]}{blocks["delegate"]}{blocks["delete"]}</div>'
    )
    meetings = today_meetings_card(data, zone, zone_label, clock)
    place = f"{day_label(cal_today)} {zone_label}"
    html_out += (
        f'<section id="calendar"><h2><span>Today\'s calendar <small>Meetings today {e(place)}</small></span>'
        f'{readonly_mark()}</h2>'
    )
    html_out += meetings if meetings else '<p class="empty">Nothing on today.</p>'
    html_out += f'<h2>Today and the next 7 days <small>{e(zone_label)}</small></h2>'
    html_out += calendar_html(data, cal_today, zone, zone_label) + "</section>"
    html_out += restaurants_html(data, cal_today, rates)
    html_out += watches_html(state, zone, zone_label, clock)
    html_out += glance_html(data, zone, zone_label, weather=weather, now=clock)
    html_out += f'<section id="emails"><h2>Emails waiting <small>{len(mail_live)}</small></h2>'
    html_out += list_html(mail_live, today, area, group)
    if mail_done:
        html_out += f'<details class="keep"><summary>Handled mail ({len(mail_done)})</summary>' + list_html(mail_done, today, area, False) + "</details>"
    html_out += "</section>"
    html_out += add_form(area)
    if snoozed:
        html_out += f'<details class="keep"><summary>Snoozed ({len(snoozed)})</summary>' + list_html(snoozed, today, area, False) + "</details>"
    html_out += f'<details id="donebox" class="keep"><summary>Done ({len(done)})</summary>' + list_html(done, today, area, False) + "</details>"
    html_out += money_html(data, today, area)
    html_out += money_owed_html(data, today, clock)
    ritual, _ritual_zone = ritual_day(env, data, clock)
    questions = (state or {}).get("questions") if isinstance(state, dict) else None
    checked = questions.get(ritual) if isinstance(questions, dict) else None
    html_out += principles_html(data, delete_count, checked if isinstance(checked, dict) else {})
    generated = utc(data.get("generated_at")) if isinstance(data, dict) else None
    if generated:
        local = generated.astimezone(zone)
        when = day_label(local.date()) + ", " + clock_time(local)
    else:
        when = "unknown"
    parts = [
        f"Data refreshed {when} {zone_label}.",
        "Ticks stay on the server when data is refreshed.",
    ]
    for note in data.get("notes") or []:
        if isinstance(note, str) and note.strip():
            parts.append(clean_text(note))
    sources = data.get("sources") if isinstance(data.get("sources"), dict) else {}
    connected = sources.get("connected") if isinstance(sources.get("connected"), list) else []
    needed = sources.get("needed") if isinstance(sources.get("needed"), list) else []
    if connected:
        parts.append("Connected: " + ", ".join(clean_text(item) for item in connected) + ".")
    if needed:
        parts.append("Still needed: " + ", ".join(clean_text(item) for item in needed) + ".")
    html_out += "<footer>" + e(" ".join(parts)) + "</footer>"
    do_now_count = sum(1 for item in active_tasks if item.get("quadrant_resolved") == "do_now")
    counts = f"{do_now_count} now, {len(mail_live)} email, {len(done)} done"
    return html_out, counts, jarvis


def clocks_html(moment=None, env=None, data=None, today=None):
    moment = moment or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    parts = []
    for label, zone_name, mark, current, role in clock_rows(env, data, today):
        local = moment.astimezone(ZoneInfo(zone_name))
        hour = local.hour
        weekday = local.strftime("%a")
        open_now = 8 <= hour < 18 and weekday not in ("Sat", "Sun")
        classes = "clk" + (" current" if current else "") + (" on" if open_now else "")
        role_html = f'<span class="role">{e(mark)}</span>' if mark else ""
        parts.append(
            f'<div class="{classes}" data-tz="{e_raw(zone_name)}" data-role="{e_raw(role)}">'
            f'<b>{e(label)}</b>'
            f'<span class="ct">{clock_time(local)}</span>'
            f'<span class="cd">{e(day_label(local.date()))}</span>{role_html}</div>'
        )
    return "".join(parts)


def _fx_pair(code, rates):
    cad = (rates or {}).get("cad_per") or {}
    try:
        value = float(cad.get(code))
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    shown = f"{value:.6f}".rstrip("0").rstrip(".")
    return f' <span class="fxpair">{e(code)} to CAD <b id="fx{code.lower()}">{e(shown)}</b></span>'


def fx_html(data, rates=None):
    view = fx_view(data or {})
    pairs = _fx_pair("THB", rates) + _fx_pair("JPY", rates)
    if not view:
        return (
            '<p class="fxline" id="fxchip" data-rate="" data-asof="" data-source="">'
            'USD to CAD <b id="fxr">unavailable</b>'
            + pairs
            + ' <span id="fxd"></span> <span id="fxs">Bank of Canada Valet loads when this page is online.</span></p>'
        )
    rate = f"{view['rate']:.4f}"
    return (
        f'<p class="fxline" id="fxchip" data-rate="{e_raw(rate)}" data-asof="{e_raw(view["as_of"])}" '
        f'data-source="{e(view["source"])}">USD to CAD <b id="fxr">{e(rate)}</b>'
        + pairs
        + f' <span id="fxd">{e(view["as_of"])}</span>'
        f' <span id="fxs">{e(view["source"])}</span></p>'
    )


def asof_html(data, zone=None, zone_label=None):
    if zone is None:
        zone, zone_label = resolve_display()
    elif not zone_label:
        zone_label = zone_city(getattr(zone, "key", FALLBACK_ZONE))
    generated = utc((data or {}).get("generated_at")) if isinstance(data, dict) else None
    if not generated:
        return f"Data time is not in this file. Board times use {zone_label}."
    local = generated.astimezone(zone)
    stamp = day_label(local.date()) + ", " + clock_time(local)
    return f"Data as of {stamp} {zone_label}."


def json_for_script(rates):
    payload = rates or {"cad_per": {"CAD": 1}, "usd_per": {"CAD": 1}, "source": "unavailable", "date": ""}
    return json.dumps(payload).replace("<", "\\u003c")


def fill(template, data, state, area="All", today=None, env=None, weather=None, now=None, rates=None, last_ingest=None, commands=None, bridge=None, store_version=1):
    located = zone_from_location(data)
    if located:
        zone, zone_label = located
    else:
        zone, zone_label = resolve_display(env)
    _label, home_key = here_fallback(env, data, today)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if getattr(moment, "tzinfo", None) is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    main, counts, jarvis = render_main(
        data, state, area, today=today, zone=zone, zone_label=zone_label, weather=weather, now=moment, rates=rates, env=env, last_ingest=last_ingest, commands=commands, bridge=bridge, store_version=store_version
    )
    clock_day = today or moment.astimezone(zone).date()
    generated = utc((data or {}).get("generated_at")) if isinstance(data, dict) else None
    fresh = freshness_class(generated, moment if getattr(moment, "tzinfo", None) else None)
    return (
        template.replace("<!--PRE_MAIN-->", main)
        .replace("<!--PRE_JARVIS-->", jarvis)
        .replace("<!--PRE_CHIPS-->", area_bar_html(area if area in AREAS or area in FILTER_AREAS else "All"))
        .replace("<!--PRE_BIZ-->", business_chips_html())
        .replace("<!--PRE_BRIEF-->", brief_html(data))
        .replace("<!--PRE_CLOCKS-->", clocks_html(moment, env=env, data=data, today=clock_day))
        .replace("<!--PRE_HOME_TZ-->", e_raw(home_key))
        .replace("<!--PRE_COUNTS-->", e(counts))
        .replace("<!--PRE_FX-->", fx_html(data, rates))
        .replace("<!--PRE_ASOF-->", e(asof_html(data, zone, zone_label)))
        .replace("<!--PRE_FRESH-->", e_raw(fresh))
        .replace("<!--PRE_FX_JSON-->", json_for_script(rates))
    )
