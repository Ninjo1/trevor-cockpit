# Cockpit

Private board for Trevor Small. Open one URL on a phone, tablet, or laptop. Ticks, custom tasks, edits, snoozes, and handled mail are stored on the server and stay put across devices and reloads.

The page is a small Python 3 program from the standard library. Render serves it over HTTPS. A morning job on the Mac builds `data.json` and pushes it. That push never clears a tick unless the payload lists the id in `undone_ids`.

`sample/data.json` is fake data for local development and tests. Do not commit a real `data.json`, `state.json`, ledger, or secret.

## Deploy on Render

1. Merge this repo to the branch Render should track.
2. In the Render dashboard choose **New > Blueprint**.
3. Select this repository. Render reads `render.yaml`.
4. When asked, set **INGEST_TOKEN** and **BASIC_AUTH_PASS_SHA256**. Leave them out of git. `BASIC_AUTH_USER` is already `trevor`. `DATA_DIR` is already `/var/data`. `BASIC_AUTH_PASS` can stay empty.
5. Apply the Blueprint. The service is named `trevor-cockpit`, on the starter plan, with a 1 GB disk mounted at `/var/data`. The health check is `/healthz`.
6. Open the service URL. It sends you to `/login`. Sign in as `trevor` with the password whose hash you set.

The process listens on `$PORT`. If neither `BASIC_AUTH_PASS` nor `BASIC_AUTH_PASS_SHA256` is set, every route including `/healthz` returns 503 and the deploy stays unhealthy. If `INGEST_TOKEN` is missing, `POST /api/ingest` returns 503.

`BASIC_AUTH_PASS_SHA256` is the lowercase hex SHA-256 of the UTF-8 password. When it is set, that hash is the Basic auth check and `BASIC_AUTH_PASS` is optional. If both are set, the hash wins and the plaintext value is ignored. Compute it without a trailing newline:

```sh
printf '%s' 'the password' | sha256sum | cut -d' ' -f1
```

Sign-in is a page at `/login`, not the browser's pop-up box. A good sign-in sets a signed `cockpit_session` cookie (HttpOnly, Secure on Render, SameSite=Lax) that lasts 30 days. The cookie key is a random secret kept in `$DATA_DIR/.session_secret` plus the configured password, so changing the password or deleting that file signs every device out. Eight failed tries from one address in 15 minutes pause sign-in for that address. Scripts can still send HTTP Basic, for example `curl -u trevor:...`, and the server never asks for it, so no browser shows a pop-up.

Sign out with `/logout`. That clears the cookie on this device.

Each good `POST /api/ingest` writes `$DATA_DIR/last_ingest.json` and prints one line to the Render log with the push time, item count, and `generated_at`. At startup the server prints the last push it has on record. `GET /api/state` includes it as `last_ingest`.

To put the board on the iPhone home screen, open it in Safari, then Share, then Add to Home Screen. The page includes a web app manifest and an apple touch icon. iOS sometimes asks for the password again before it can fetch the icon, because the icon is behind the same login as the rest of the board.

## What you must set

| Variable | Where it is set | Purpose |
| --- | --- | --- |
| `BASIC_AUTH_USER` | Blueprint, value `trevor` | Sign-in name |
| `BASIC_AUTH_PASS_SHA256` | Render dashboard, secret | Lowercase hex SHA-256 of the sign-in password. Preferred. When set, Basic auth checks this hash |
| `BASIC_AUTH_PASS` | Render dashboard, secret | Plaintext sign-in password. Optional when the hash is set. Ignored if the hash is also set |
| `INGEST_TOKEN` | Render dashboard, secret | Bearer token for `POST /api/ingest`, `GET` and `POST /api/done-sync`, and an alternate login for `GET /api/state` |
| `VOICE_PICKUP_TOKEN` | Render dashboard, secret | Bearer token for the voice draft pickup routes and `GET /api/events`. Leave it unset until you choose a value. If it is unset those routes return 503 |
| `DATA_DIR` | Blueprint, value `/var/data` | Disk directory for `state.json`, `data.json`, and backups |
| `HOME_TZ` | Render dashboard | Current location, the Here clock, not Vancouver. Vancouver is always the Home clock. These names stay as they are. Robbins questions reset at midnight in this zone, or in today's payload `location.tz` when that place includes a time zone. If neither is set, that reset uses America/Vancouver (White Rock BC). Example: `America/Vancouver` |
| `HOME_LABEL` | Render dashboard, optional | City name for the current location. If empty, the city is taken from the zone (`Asia/Bangkok` becomes Bangkok). This is not the Vancouver home label |
| `DISPLAY_TZ` | Render dashboard | Zone for calendar times, which day an event falls on, and the refreshed line. Due badges, waiting age, and overdue counts use America/Vancouver. If empty, `HOME_TZ` is used, then `America/Vancouver` |

One of `BASIC_AUTH_PASS_SHA256` or `BASIC_AUTH_PASS` must be set or the app refuses to serve.

The board shows three clocks in one row: the current location, Vancouver, and Amsterdam. Current location comes from the payload `location` object (`label` and `tz`). When that is missing, a dated place in the payload is used, then `HOME_TZ`, then White Rock BC in America/Vancouver. Vancouver is marked Home. Amsterdam is the third clock. San Diego is not shown. Bangkok is not a default. If the current location is already the Vancouver or Amsterdam clock, that clock is marked Here and is not repeated. White Rock and Vancouver share a time zone and still show as two clocks. The device time zone does not replace these clocks.

Local run:

```sh
export BASIC_AUTH_PASS_SHA256="$(printf '%s' 'choose-a-password' | sha256sum | cut -d' ' -f1)"
export INGEST_TOKEN='choose-a-long-token'
export DATA_DIR="$PWD/var/data"
python3 server.py
```

Then open `http://127.0.0.1:8080`.

## Push data

From the Mac, after the morning build has written a `data.json`:

```sh
curl --fail-with-body -sS -X POST "https://YOUR-SERVICE.onrender.com/api/ingest" \
  -H "Authorization: Bearer $INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  --data-binary @data.json
```

Or `./scripts/push_data.sh data.json` with `BASE_URL` and `INGEST_TOKEN` set.

A good push responds with `{"ok": true, "items": N, "calendar": N, "restaurants": N, "done_ids": N, "undone_ids": N, "done_ack": N}`. The previous file is kept at `$DATA_DIR/data.json.prev`. `state.json` is left alone unless the payload includes `done_ids`, `undone_ids`, or `done_ack`.

A bad body responds with 400 and an `error` string. The current `data.json` stays as it was. Basic auth is not accepted on this route. There is only one `Authorization` header, and this route requires the bearer token.

Read ticks back for the ledger:

```sh
curl -sS -H "Authorization: Bearer $INGEST_TOKEN" "https://YOUR-SERVICE.onrender.com/api/state"
```

The same call accepts `-u trevor:$BASIC_AUTH_PASS`. The body is `todos`, `custom`, `emails`, `updated_at`, and `server_time`. `todos` holds done flags and per-item edits. `emails` holds handled flags. `custom` holds tasks added in the browser.

## Done sync

The board does not call Notion. There is no Notion token on this service. The morning job on the Mac does the Notion read and write, then tells the board. The Actions database is `e818c3a4e6314e02be0e61ef0c232a52`. Match rows on the **Item ID** property (the board item id, such as `L-C-030`) and the **Done** checkbox.

`POST /api/ingest` accepts three optional keys beside the usual board payload. Auth is still `Authorization: Bearer $INGEST_TOKEN`.

| Key | Shape | Effect |
| --- | --- | --- |
| `done_ids` | list of item ids | Mark those ids done in `state.json` |
| `undone_ids` | list of item ids | Mark those ids not done. This is the only way a refresh reopens a tick |
| `done_ack` | list of ids, or `{id, at}` | Drop those ids from the pending sync list |

Leaving an id out of both lists does not change it. An id in both lists is treated as undone. A board tick or untick that is still pending is not overwritten. An id acked in the same payload is also left as the board set it; the next ingest can change it.

```json
{
  "done_ids": ["L-C-030", "L-C-043"],
  "undone_ids": ["L-C-056"],
  "done_ack": [{"id": "L-C-058", "at": "2026-11-25T01:23:45Z"}]
}
```

`GET /api/done-sync` (Bearer token or Basic auth) returns board toggles not yet confirmed:

```json
{"ok": true, "pending": [{"id": "L-C-030", "done": true, "at": "2026-11-25T01:23:45Z"}], "server_time": "2026-11-25T01:24:00Z"}
```

`done` is the board's current value. `at` is when that toggle was saved. Robbins questions and handled mail are not in this list.

`POST /api/done-sync` with the same auth acks them. Send the `at` you read so a newer toggle is kept.

```json
{"acks": [{"id": "L-C-030", "at": "2026-11-25T01:23:45Z"}]}
```

`{"ids": ["L-C-030"]}` acks whatever is pending for those ids. The response is `{"ok": true, "acked": ["L-C-030"], "pending": []}`.

Morning job order:

1. `GET /api/done-sync`.
2. For each pending row, set that Item ID's Done box in Notion.
3. `POST /api/done-sync` with `acks` of `{id, at}` for the rows you wrote.
4. Read Notion. `done_ids` is every Item ID whose Done box is checked. `undone_ids` is every Item ID whose Done box is unchecked.
5. `POST /api/ingest` with the board payload plus those two lists.

Do not send an id in both lists. After step 3, a ticked row should be in `done_ids` only.

## What is stored

| File | Contents |
| --- | --- |
| `/var/data/state.json` | Ticks, custom tasks, edits, snoozes, handled mail |
| `/var/data/backups/state-YYYY-MM-DD.json` | One backup per America/Vancouver date, kept 14 days including today. The name stays on that zone when `DISPLAY_TZ` changes |
| `/var/data/data.json` | Latest pushed board |
| `/var/data/data.json.prev` | The board from the push before that |

Writes go to a temp file in the same directory, then `os.replace`, so a crash does not leave a half-written file. If `state.json` is not valid JSON, the server refuses to overwrite it.

Until the first push, the server shows `sample/data.json` and does not copy it onto the disk.

## data.json

Top-level object. Unknown keys are kept. These are required:

| Field | Shape |
| --- | --- |
| `items` | List of tasks, emails, and drafts. May be empty |
| `calendar` | List of events. May be empty |
| `restaurants` | `{city, as_of, eat: [...], delivery: [...]}` |

`restaurants.city` and `restaurants.as_of` are strings. `eat` entries need `name`, `area`, `cuisine`, `price` (string or number), `why`, and `map_url`. `delivery` entries need `name`, `app`, `why`, and `url`. Use empty strings when a value is unknown. The Restaurants section is open on first load.

Each item needs `id` and `title`. `id` matches `[A-Za-z0-9][A-Za-z0-9._:-]{0,80}`. Useful fields, matching the Mac board:

| Field | Values |
| --- | --- |
| `area` | `Echandia`, `FiFi4`, `Personal`, and also `554 LLC` or `Aurora`. Older labels `Personal / Own cos` and `Household` display as Personal. The 554 LLC and Aurora chips appear only when a task, email, or money row uses that area |
| `kind` | `task`, `email`, `draft`, `meeting`, `money` |
| `section` | `now`, `open`, `waiting`, `watch`, `owed`, `money` |
| `due` | `YYYY-MM-DD`, an ISO 8601 timestamp, or `""`. Date-only values are Pacific calendar dates. Timestamps convert to America/Vancouver before the due day is taken |
| `priority` | `low` or null |
| `done` | bool. A tick in `state.json` wins over this. To record Notion's checkbox, send `done_ids` / `undone_ids` (see Done sync). A later push does not reopen a ticked item just because this field is false |
| `note`, `done_note` | strings. The note is one line until tapped, then it expands. This is a tap, not a hover |
| `webLink` | Outlook message URL. Any email-sourced item (kind `email` or `draft`, or a `webLink` / Outlook link on another kind) renders Open email |
| `ledger_ids`, `refs` | lists of strings |
| `links` | `[{label, href, kind}]`. `kind` may be `clickup`, `outlook`, `teams`, `calendar`, `mail`, `web`, or `draft`. A draft link is `{kind: "draft", url, label optional}` and `url` must be http or https. When present, the row leads with Draft ready. When absent, that link is omitted |
| `attachments` | Optional `[{name, url}]`. `url` must be http or https. `name` is at most 80 characters. Old payloads without this field still validate. Each file is a link on the same line as the other links. More than three files show the first three and `+N more` |

Email and draft rows render under Emails waiting with Handled and Undo. Other rows are tasks: Done, Undo, Edit, and Snooze. The area chips filter tasks, waiting rows, mail, and money.

Calendar events need `id`, `subject`, `start`, and `end`. `start` and `end` are UTC `YYYY-MM-DDTHH:MM:SSZ`, or `YYYY-MM-DD` for all-day events (end is the morning after the last day). Optional: `allDay`, `location`, `join` (Teams), `webLink` (Outlook), `note`, `stale`, `response`. `response` is `none`, `tentative`, `accepted`, or `declined`. Omit it and the board does not offer Accept or Decline. `none` and `tentative` do. The page shows today and the next 7 days in `DISPLAY_TZ`. Timed events that overlap, when one looks like a flight, are marked Flight clash. Area chips load that filter from the server. If the in-page request is refused, the chip follows its normal link, which matters on iPad Safari when Basic auth is not sent with `fetch`.

Optional:

| Field | Shape |
| --- | --- |
| `generated_at` | UTC timestamp string |
| `schema` | integer, currently 3 |
| `source_health` | `[{id, label, status, checked_at, verified}]`. Optional. Omitted means unknown |
| `feeds` | `{money_owed: {status, checked_at, verified}}`. Optional. Needed to show a verified zero balance |
| `fx` | number, or `{usdcad or rate, as_of, source}`. Also `fx_usdcad` as a number. Shown until the browser loads the Bank of Canada Valet FXUSDCAD series |
| `money` | `[{id, who, direction, amount, currency, area, due, note, href}]`. `direction` is `owed_to_me` or `i_owe` |
| `principles` | `{musk: {title, bottleneck, steps: [[name, text], ...]}, robbins: {title, rpm_result, rpm_purpose, rpm_plan, standards, pain, pleasure, morning, evening, values, kaizen}}`. The panel is collapsed |
| `numbers` | `[{label, value, sub, source}]` |
| `notes` | list of strings, shown in the footer |
| `sources` | `{connected: [...], needed: [...]}` |
| `weather_places` | `[{name, lat, lon}]`. The server asks Open-Meteo for current conditions, today's high and low, and a 3-day outlook, in C and km/h. Outlook days read Today, Tomorrow, or a short date such as Sun Nov 1. Cached about 30 minutes. A failed fetch shows "weather unavailable" and the rest of the page still loads. Omit the key to hide the card |
| `travel` | `[{id, kind, title, start, end, from, to, confirmation, details, status, url}]`. `kind` is `flight`, `hotel`, `car`, `train`, or `other`. `start` and `end` are ISO 8601 with an offset. Next up lists items whose end has not passed, soonest first, five at a time, with Show all for the rest. A midnight time is the date only. A hotel is Check-in and Check-out dates. The same start and end show once. Long details sit behind Details. Times use the item's own zone, plus `DISPLAY_TZ` when those differ. A flight departing within 24 hours is marked check-in open. `url` is the link |
| `upgrades` | `[{flight, date, route, requested_cabin, status, position, checked_at, url}]`. Each row is a line inside Next up. It attaches to the trip with the same flight number, or the same route and date. Anything that does not match still appears in that card. Status, position, cabin, route, date, link, and the checked time all stay. Omit the key, or send an empty list, and no upgrade line is shown |

Calendar events may also include `join_url` (Teams, Zoom, or Meet). Today's card lists meetings for today and the next 24 hours in `DISPLAY_TZ`, with a Join link when `join_url` or `join` is set, and the Vancouver time in small text. Omit any of these keys and that card stays hidden. A wrong type is rejected and the previous file is kept.

The page does not show emoji or exclamation points. Those characters are stripped from visible text.

## Full ingest example

A scheduled job can post this shape. Omit a key to hide that card. `quadrant` may be `do_now`, `schedule`, `delegate`, or `delete`. If it is missing, an important item that is overdue or due within 48 hours lands in Do now, important later work in Schedule, someone else's urgent work in Delegate, and the rest in Delete or drop. Undated tasks stay collapsed inside their quadrant. Moving a task on the board stores `quadrant` in `state.json` and survives the next ingest.

`waiting_on` is mail you sent or decisions other people owe you: `who`, `what`, `since` (`YYYY-MM-DD` or an ISO 8601 timestamp), `channel` (`email`, `meeting`, or `slack`), `url`, and `id`. The board recomputes waiting age from `since` against the current Pacific date. A payload `days_waiting` value is ignored so the age and the sent date cannot disagree. Rows older than 5 days are highlighted.

`restaurant_locations` is a list of `{name, from, until, currency, eat, delivery}`. Optional `tz` is an IANA zone. The page shows the range that contains today. `from` and `until` are inclusive. Prices in THB or JPY also show an approximate CAD figure from the live rate. If this list is absent, the flat `restaurants` object is used. The current-location clock uses a top-level `location` object when it includes `tz`. Otherwise a restaurant place for today that includes `tz` is used, then `HOME_TZ`, then White Rock BC.

`location` is `{"label": "White Rock BC", "tz": "America/Vancouver"}`. `notion_brief_url` is an https link for the Today's brief button. Omit it to hide the button. Each item may set `business` to `echandia`, `fifi4`, `3dm`, `554`, or `personal` (missing means personal). Each item may set `source` to `{"kind": "todoist"|"clickup"|"notion"|"email"|"calendar", "id", "url"}`. A later item with the same source kind and id is dropped. `dupe_of` hides that item when the other id is in the same push. Done ticks stay keyed by item id.

`money_owed` is money owed to Trevor: `[{id, who, business, ref, amount, currency, due, days_overdue, url}]`. Only `3dm` and `fifi4` are stored. Echandia, Trustara, TRD, and anything else are dropped and are not shown. The panel says that scope in the page itself. A zero in this panel is never a statement that every debt is zero. If the `money_owed` key is missing, the panel stays visible and says the feed is unknown. Overdue days are recomputed from `due` in Pacific time. A payload `days_overdue` value is ignored. An empty list shows a scoped zero only when `feeds.money_owed` has complete coverage: `scope`, `expected_accounts`, and `checked_accounts` covering `3dm` and `fifi4`, matching `expected_pages` and `checked_pages`, `rejected_rows` 0, `row_count` matching the stored rows, distinct `last_attempt_at` and `last_complete_at`, `status: "fresh"`, `verified: true`, and timestamps that are not in the future. If that coverage is omitted or partial, the panel says the feed is unverified. A partial or error import keeps the last complete snapshot.

The Ask Ed queue accepts only owner-approved `read_board` and `draft_local` demonstrations. Sends, deletes, payments, permission changes, imported third-party instructions, arbitrary text, and unknown commands are denied. New writes require `store_version`. A retry with the same request id and the same payload returns the same result. A changed payload is rejected. Command state and the append-only audit log live in `DATA_DIR` and commit through `command_pending.json`, so a crash between those writes recovers one event id. An ambiguous crash freezes the queue and refuses execution. Done and Notion refresh do not change Ask Ed status.

`GET /api/commands` and `GET /api/commands/bridge` require the owner sign-in. The ingest bearer cannot read or claim command content. The synthetic executor is disabled unless `COCKPIT_SYNTHETIC_EXECUTOR=1`, and it stays off in production by default. Actual Ed needs a verified identity that is not the owner browser and not the synthetic executor. The single narrow connector that would enable that route is an owner-approved, independently authenticated Ed claim token, separate from `INGEST_TOKEN`, scoped only to claim and receipt. That token is not issued here.

`python3 scripts/export_synthetic_archive.py` writes a source archive with synthetic fixtures and no secrets or live records.

The Ed claim and receipt contract lives in `ed_claim.py`. It is disabled. No claim route is enabled, and no Ed token is issued. A future adapter would need a verified Ed identity separate from the owner session, the ingest bearer, and the synthetic executor, and it could only claim one assigned request and append one receipt.

`source_health` is an optional list of `{id, label, status, checked_at, verified}`. `status` is `fresh`, `stale`, `missing`, `error`, or `unknown`. The board shows these in a Source health section, separate from the location clocks. `generated_at` and the last ingest time appear there too. A push that omits `source_health` still loads. Those sources show as unknown.

Due badges, overdue counts, waiting age, and Do now urgency use the America/Vancouver calendar day. Calendar meetings still use the current-location zone.

Waiting rows can include a `links` entry `{kind: "draft", url}` (an Outlook draft web link). The board shows Draft ready and does not send mail. `POST /api/nudge` with `{id}` queues a draft request. `GET /api/nudge-queue` and `POST /api/nudge-queue` with `{acks: [ids]}` use the ingest bearer or Basic auth, same as `/api/done-sync`.

`jarvis.on_fire` and `jarvis.decision` are the two lines at the top. `jarvis.numbers` or `numbers` supplies up to five figures. Each number may set `status` to `red`, `amber`, or `green`.

`generated_at` is the "Data as of" time. It turns amber after 12 hours and red after 24. That freshness line is separate from the world clocks.

There is no `build_cockpit_payload` script in this repo. The job that builds `data.json` should follow this example:

```json
{
  "generated_at": "2026-10-31T18:00:00Z",
  "schema": 3,
  "fx": {"usdcad": 1.396, "as_of": "2026-10-30", "source": "Bank of Canada Valet"},
  "jarvis": {
    "on_fire": "One checklist is still open before the demo.",
    "decision": "Approve the sample budget figure today.",
    "numbers": [
      {"label": "Open now", "value": "3", "status": "red", "sub": "Due inside 48 hours"},
      {"label": "Waiting", "value": "2", "status": "amber"},
      {"label": "Scheduled", "value": "4", "status": "green"}
    ]
  },
  "items": [
    {
      "id": "S-1",
      "area": "Echandia",
      "kind": "task",
      "section": "now",
      "quadrant": "do_now",
      "important": true,
      "owner": "",
      "due": "2026-10-31",
      "priority": null,
      "title": "Confirm the demo checklist",
      "note": "",
      "done": false,
      "links": [{"label": "ClickUp", "href": "https://app.clickup.com/t/sample", "kind": "clickup"}]
    }
  ],
  "waiting_on": [
    {"id": "W-1", "who": "Demo Person", "what": "Reply on the date", "since": "2026-10-20", "channel": "email", "url": "https://outlook.office.com/mail/sample", "area": "Echandia"}
  ],
  "calendar": [
    {"id": "cal-1", "subject": "Harbor check-in", "allDay": false, "start": "2026-10-31T17:00:00Z", "end": "2026-10-31T18:00:00Z", "join_url": "https://teams.microsoft.com/l/meetup-join/sample", "webLink": "https://outlook.office.com/calendar/item/sample", "note": "", "stale": false}
  ],
  "travel": [
    {"id": "T-1", "kind": "flight", "title": "Sample flight", "start": "2026-11-03T09:30:00+07:00", "end": "2026-11-03T12:00:00+07:00", "from": "BKK", "to": "KIX", "confirmation": "ABC123", "details": "", "status": "confirmed", "url": "https://example.com/flight"}
  ],
  "upgrades": [
    {"flight": "DL 100", "date": "2026-11-03", "route": "BKK-KIX", "requested_cabin": "First", "status": "Waitlisted", "position": "4", "checked_at": "2026-10-31T12:00:00Z", "url": "https://example.com/delta"}
  ],
  "weather_places": [
    {"name": "Bangkok", "lat": 13.75, "lon": 100.5}
  ],
  "restaurant_locations": [
    {"name": "Bangkok", "from": "2026-10-01", "until": "2026-11-06", "currency": "THB", "eat": [{"name": "Sample noodle", "area": "Sukhumvit", "cuisine": "Noodles", "price": "120", "why": "Near the hotel.", "map_url": "https://example.com/noodle"}], "delivery": []},
    {"name": "Osaka", "from": "2026-11-07", "until": "2026-11-10", "currency": "JPY", "eat": [{"name": "Sample counter", "area": "Namba", "cuisine": "Grill", "price": "2000", "why": "One seat at the counter.", "map_url": "https://example.com/osaka"}], "delivery": []}
  ],
  "restaurants": {"city": "Sample Harbor", "as_of": "2026-10-30", "eat": [], "delivery": []},
  "money": [
    {"id": "M-1", "who": "Sample Labs", "direction": "owed_to_me", "amount": "100.00", "currency": "USD", "area": "Echandia", "due": "2026-11-15", "note": "Sample invoice.", "href": "https://example.com/invoice"}
  ],
  "numbers": [
    {"label": "Sample figure", "value": "1 of 1", "status": "green", "sub": "Not a real metric.", "source": "sample"}
  ],
  "principles": {
    "musk": {"title": "Musk 5-step algorithm", "bottleneck": "One checklist.", "steps": [["Question the requirement", "Does this need a meeting?"], ["Delete", "Drop the duplicate."], ["Simplify", "One list."], ["Accelerate", "Send it today."], ["Automate", "Let the morning push refresh the board."]]},
    "robbins": {"title": "Robbins RPM", "rpm_result": "Checklist closed.", "rpm_purpose": "A clean day.", "rpm_plan": ["Read it.", "Tick it."], "standards": ["One owner per item."], "pain": "An open loop.", "pleasure": "A short list.", "morning": ["What is the result?"], "evening": ["What did I finish?"], "values": ["Clarity"], "kaizen": "One less open loop."}
  },
  "notes": ["Sample data."],
  "sources": {"connected": ["Sample file"], "needed": []}
}
```

If `principles` is omitted, the page uses a built-in Musk 5-step list and a short Robbins block. The Delete candidates link jumps to the Delete or drop quadrant.

A minimal restaurants object, if the morning file does not have one yet:

```json
"restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []}
```

## Other routes

| Method | Path | Auth | Effect |
| --- | --- | --- | --- |
| GET | `/healthz` | none | `{"ok": true}` when a password or password hash is set and the data directory is writable |
| GET | `/` | Basic | The board. Works with JavaScript off |
| GET | `/api/fragment?area=` | Basic | HTML fragment used by the page script |
| GET | `/api/data` | Basic | Current data plus state |
| GET | `/api/state` | Bearer or Basic | Ticks for the morning sync |
| POST | `/api/ingest` | Bearer | Replace `data.json`. Optional `done_ids`, `undone_ids`, and `done_ack` merge into `state.json` |
| GET | `/api/done-sync` | Bearer or Basic | Pending board ticks not yet acked to Notion |
| POST | `/api/done-sync` | Bearer or Basic | Ack pending ticks by `ids` or `acks` |
| POST | `/api/todo/toggle` | Basic | `{id, done}` |
| POST | `/api/nudge` | Basic | `{id}` queues a waiting-row draft request. No mail is sent |
| GET | `/api/nudge-queue` | Bearer or Basic | Pending nudge ids |
| POST | `/api/nudge-queue` | Bearer or Basic | `{acks: [ids]}` drops those ids, same rules as `/api/done-sync` |
| POST | `/api/todo/add` | Basic | `{title, area, due, notes}` |
| POST | `/api/todo/edit` | Basic | `{id, title, area, due, notes}` |
| POST | `/api/email/handled` | Basic | `{id, handled}` |
| POST | `/api/snooze` | Basic | `{id, kind: "todo" or "email", until: "YYYY-MM-DD"}`. `clear: true` removes a snooze |
| POST | `/form/...` | Basic | Same actions as a normal form, then a redirect. Used when JavaScript is off |
| GET | `/logout` | none | 401 so the browser drops the password prompt |
| POST | `/api/voice/draft_request` | Basic | Queue an Outlook draft. Body `{item_id, text}`. The server copies `message_id`, `conversation_id`, and `subject` from that item |
| GET | `/api/voice/draft_requests?status=pending` | Bearer `VOICE_PICKUP_TOKEN` | `{requests: [...]}`. 503 if the token is unset. `status` may be `pending` or `done` |
| POST | `/api/voice/draft_requests/<id>/done` | Bearer `VOICE_PICKUP_TOKEN` | Body `{draft_weblink?}`. Marks that queued draft done |
| POST | `/api/voice/ask` | Basic | Body `{text}`. Returns `{ok, answer}` from the board. No outside model |
| POST | `/api/decisions` | Basic | Body `{type, target, choice}`. `type` is `draft`, `meeting`, or `checkin`. Choices are `approve` or `skip`, `accept` or `decline`, and `checkin`. The same target while queued updates that row instead of adding another. `{type, target, undo: true}` removes a queued row |
| GET | `/api/decisions?status=queued` | Bearer `VOICE_PICKUP_TOKEN` | `{decisions: [...]}`. 503 if the token is unset. `status` may be `queued`, `done`, or `failed` |
| POST | `/api/decisions/<id>/result` | Bearer `VOICE_PICKUP_TOKEN` | Body `{status: "done" or "failed", note?}`. Stores the note on `result_note` |
| GET | `/api/events?since=<ISO>&limit=<n>` | Bearer `VOICE_PICKUP_TOKEN` | `{events: [...], next_since}`. 503 if the token is unset. `since` is exclusive. It is an ISO UTC time, or a bare `YYYY-MM-DD` which means midnight UTC that day. `limit` defaults to 1000 and must be 1 to 5000. Oldest first |
| POST | `/api/events` | Basic | Body `{type: "filter", area}` or `{type: "restaurant", label, kind, area?, place?}`. Records an area chip or a restaurant link. Other event types are written by the action itself |
| POST | `/api/watches/<id>` | Bearer `VOICE_PICKUP_TOKEN` | Body `{title?, target_iso?, target_tz?, status?, note?, url?}`. Updates that watch. 503 if the token is unset. A `target_iso` with no offset is local time in `target_tz` |

The Decisions strip is omitted when there is nothing to approve, accept, or check in, and no queued result. A flight check-in is offered only in the 24 hours before departure, with a link to `https://www.delta.com/mytrips/` and the confirmation number when the trip has one. Taps only queue a record. Nothing is sent.

Board actions also append a learning event in `state.events`. Rows older than 180 days are removed. An event is `{id, ts, type, item_id?, area?, data}`. `ts` is ISO UTC with milliseconds. `data` holds ids, labels, and areas. Email bodies and note text are not stored.

| type | When | data |
| --- | --- | --- |
| `task_tick` | Task tick or untick | `{done, label?}` |
| `snooze` | Snooze or clear | `{kind: "todo" or "email", until: "YYYY-MM-DD" or null, label?}` |
| `quadrant` | Move | `{from?, to, label?}`. `from` and `to` are `do_now`, `schedule`, `delegate`, or `delete` |
| `email_handled` | Email handled or reopened | `{handled, label?}` |
| `decision` | Decision tap, including undo | `{decision_type, target, choice?, decision_id?, undo?, label?}` |
| `filter` | Area chip | `{area}` and the same value on the event `area` (`All`, `Echandia`, `FiFi4`, or `Personal`) |
| `robbins` | Robbins question tick | `{done, day, section?, label?}`. `item_id` is the question id |
| `restaurant` | Map or delivery link | `{label, kind: "eat" or "delivery", place?}`. `area` is the neighborhood when the place has one |

`GET /api/events` returns those objects in `events`, oldest first. `next_since` is the `ts` of the last row in that page. Pass it as `since` on the next poll. Events at that exact time are not returned again. An empty page echoes `since`, or the server time when `since` was omitted. `since` may be a full ISO UTC time or a bare `YYYY-MM-DD`, which means midnight UTC on that date.

A domain watch sits above Next up. With nothing saved, the tile is fifi4.com, counting down to `2026-11-05T00:00:00` in `America/Los_Angeles`, and it also shows that instant in the display zone (`DISPLAY_TZ`, then `HOME_TZ`). After the instant, the countdown reads `Target reached, checking status`.

Change it without a deploy. Either include this on an ingest, which updates only the ids you send and leaves every other saved watch in place:

```json
"watches": [{"id": "fifi4.com", "title": "fifi4.com", "target_iso": "2026-11-05T00:00:00", "target_tz": "America/Los_Angeles", "status": "Expired at Dynadot Oct 6. Watching every 2 h for auction or renewal.", "note": "Nov 5 is an estimate based on Dynadot's 30-day grace period.", "url": "https://fifi4.com"}]
```

`target_iso` with no offset is local time in `target_tz`. Or `POST /api/watches/fifi4.com` with the bearer token and any of `{title, target_iso, target_tz, status, note, url}`. An ingest that omits `watches` does not remove the saved row. If neither the payload nor a POST has set one, the tile uses the default above.

An email item may include optional `message_id`, `conversation_id`, and `subject`. The mic button queues a reply. It does not talk to Outlook. A pending queue row shows Draft requested on that email until a `kind: "draft"` link arrives, or until the pickup call stores `draft_weblink`. Spoken questions are answered on the server from the current board. The local intents are due today, Do now, the next trip, today's meetings, waiting on, and upgrade status. Anything else returns `I can't answer that from the board yet`. `voice.answer` is the function to replace if a model is added later.

Browser posts must come from the same host. `curl` sends no `Origin` header and is allowed.

## Tests

```sh
python3 -m unittest discover -s tests -v
python3 verify_ui.py
```

`verify_ui.py` starts a temporary server on the sample file, checks auth, the main sections, and that a tick is still on the page after a reload.
