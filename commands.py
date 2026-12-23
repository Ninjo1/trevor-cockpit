"""Owner-authored command queue for staging demonstrations.

The board records an explicit approved request. A synthetic local executor
can pick it up. This is not Ed, and it never sends, deletes, pays, or
changes permissions.
"""
import datetime as dt
import json
import os
import re
import uuid

from store import atomic_write, atomic_write_json

STATUSES = ("queued", "running", "blocked", "reported", "verified", "failed")
ALLOWED_INTENTS = ("read_board", "draft_local")
DENIED_INTENTS = (
    "send",
    "delete",
    "payment",
    "pay",
    "permission",
    "grant",
    "webhook",
    "email",
    "mail",
)
REQUEST_ID = re.compile(r"C-[A-Za-z0-9]{8,32}\Z")
SYNTHETIC_OWNER = "synthetic-local"
BRIDGE = {
    "ed_connected": False,
    "executor": SYNTHETIC_OWNER,
    "label": "Synthetic local executor, not Ed",
    "blocker": (
        "No authenticated Ed pickup connection or bridge is configured on this Cockpit. "
        "Slack has no Ed Chambers user, OpenPod has no Ed command pod, and this service "
        "has no Ed webhook. The queue uses a labeled synthetic executor only."
    ),
}


class CommandError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def commands_path(cfg):
    return os.path.join(cfg.data_dir, "commands.json")


def audit_path(cfg):
    return os.path.join(cfg.data_dir, "command_audit.jsonl")


def _now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def empty_store():
    return {"version": 1, "items": []}


def load_store(cfg):
    path = commands_path(cfg)
    if not os.path.exists(path):
        return empty_store()
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError) as ex:
        raise CommandError("commands.json could not be read", 500) from ex
    if not isinstance(loaded, dict) or not isinstance(loaded.get("items"), list):
        raise CommandError("commands.json is not a command store", 500)
    if not isinstance(loaded.get("version"), int):
        loaded["version"] = 1
    return loaded


def save_store(cfg, store):
    os.makedirs(cfg.data_dir, exist_ok=True)
    atomic_write_json(commands_path(cfg), store)
    return store


def append_audit(cfg, event):
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = audit_path(cfg)
    line = json.dumps(event, ensure_ascii=False) + "\n"

    def write_fn(handle):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as existing:
                handle.write(existing.read())
        handle.write(line)

    atomic_write(path, write_fn)
    return event


def read_audit(cfg):
    path = audit_path(cfg)
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _text(value, field, limit=200):
    if not isinstance(value, str) or not value.strip():
        raise CommandError(f"{field} is required")
    text = value.strip()
    if len(text) > limit:
        raise CommandError(f"{field} is too long")
    return text


def _intent(value):
    intent = _text(value, "intent", 40).lower()
    if intent in DENIED_INTENTS or intent not in ALLOWED_INTENTS:
        raise CommandError("command is not allowed")
    return intent


def _find(store, request_id):
    for item in store.get("items") or []:
        if isinstance(item, dict) and item.get("request_id") == request_id:
            return item
    return None


def _public(item):
    return {
        "request_id": item.get("request_id"),
        "actor": item.get("actor"),
        "intent": item.get("intent"),
        "scope": item.get("scope"),
        "target": item.get("target"),
        "approval": item.get("approval"),
        "status": item.get("status"),
        "evidence": item.get("evidence") or {},
        "version": item.get("version"),
        "idempotency_key": item.get("idempotency_key"),
        "execution_owner": item.get("execution_owner"),
        "reviewer": item.get("reviewer"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "executor_label": BRIDGE["label"],
    }


def queue_command(cfg, payload, actor, now=None):
    if not isinstance(payload, dict):
        raise CommandError("body must be an object")
    if payload.get("approval") is not True:
        raise CommandError("explicit approval is required")
    if payload.get("imported") or payload.get("third_party") or payload.get("instruction"):
        raise CommandError("imported third-party instructions are denied")
    intent = _intent(payload.get("intent"))
    scope = _text(payload.get("scope") or "board", "scope", 80)
    target = _text(payload.get("target") or "local", "target", 120)
    idem = payload.get("idempotency_key")
    if idem not in (None, ""):
        idem = _text(idem, "idempotency_key", 80)
    else:
        idem = None
    request_id = payload.get("request_id")
    if request_id not in (None, ""):
        request_id = _text(request_id, "request_id", 34)
        if not REQUEST_ID.fullmatch(request_id):
            raise CommandError("request_id is not valid")
    else:
        request_id = "C-" + uuid.uuid4().hex[:12]
    store = load_store(cfg)
    expected = payload.get("store_version")
    if expected is not None and expected != store.get("version"):
        raise CommandError("store version conflict", 409)
    if idem:
        for item in store["items"]:
            if isinstance(item, dict) and item.get("idempotency_key") == idem:
                append_audit(cfg, {
                    "at": now or _now(),
                    "type": "replay",
                    "request_id": item.get("request_id"),
                    "actor": actor,
                    "idempotency_key": idem,
                })
                return _public(item), True
    if _find(store, request_id):
        raise CommandError("request_id already exists", 409)
    stamp = now or _now()
    item = {
        "request_id": request_id,
        "actor": actor,
        "intent": intent,
        "scope": scope,
        "target": target,
        "approval": True,
        "status": "queued",
        "evidence": {},
        "version": 1,
        "idempotency_key": idem,
        "execution_owner": None,
        "reviewer": None,
        "created_at": stamp,
        "updated_at": stamp,
    }
    store["items"].append(item)
    store["version"] = int(store.get("version") or 1) + 1
    save_store(cfg, store)
    append_audit(cfg, {"at": stamp, "type": "queued", "request_id": request_id, "actor": actor, "intent": intent})
    return _public(item), False


def _cas(item, expected):
    if expected is None:
        raise CommandError("version is required for this update")
    if int(expected) != int(item.get("version") or 0):
        raise CommandError("version conflict", 409)


def claim_command(cfg, request_id, owner, version, now=None):
    if owner != SYNTHETIC_OWNER:
        raise CommandError("only the synthetic local executor may claim work")
    store = load_store(cfg)
    item = _find(store, request_id)
    if item is None:
        raise CommandError("request was not found", 404)
    _cas(item, version)
    if item.get("status") == "running" and item.get("execution_owner") == owner:
        return _public(item)
    if item.get("status") != "queued":
        raise CommandError("request is not queued", 409)
    if item.get("execution_owner") and item.get("execution_owner") != owner:
        raise CommandError("another execution owner already holds this request", 409)
    stamp = now or _now()
    item["status"] = "running"
    item["execution_owner"] = owner
    item["version"] = int(item.get("version") or 1) + 1
    item["updated_at"] = stamp
    store["version"] = int(store.get("version") or 1) + 1
    save_store(cfg, store)
    append_audit(cfg, {"at": stamp, "type": "running", "request_id": request_id, "owner": owner})
    return _public(item)


def synthetic_execute(item, data):
    intent = item.get("intent")
    if intent == "read_board":
        items = data.get("items") if isinstance(data, dict) else []
        count = len(items) if isinstance(items, list) else 0
        return {
            "kind": "synthetic_read",
            "item_count": count,
            "label": BRIDGE["label"],
            "sent": False,
        }
    if intent == "draft_local":
        return {
            "kind": "synthetic_draft",
            "draft": "Local demonstration draft. Not sent.",
            "label": BRIDGE["label"],
            "sent": False,
        }
    raise CommandError("command is not allowed")


def run_synthetic(cfg, request_id, owner, version, data, now=None):
    claimed = claim_command(cfg, request_id, owner, version, now)
    store = load_store(cfg)
    item = _find(store, request_id)
    try:
        evidence = synthetic_execute(item, data)
        status = "reported"
    except CommandError as ex:
        evidence = {"error": str(ex), "label": BRIDGE["label"]}
        status = "blocked" if "not allowed" in str(ex) else "failed"
    stamp = now or _now()
    item["status"] = status
    item["evidence"] = evidence
    item["version"] = int(item.get("version") or 1) + 1
    item["updated_at"] = stamp
    store["version"] = int(store.get("version") or 1) + 1
    save_store(cfg, store)
    append_audit(cfg, {"at": stamp, "type": status, "request_id": request_id, "owner": owner})
    return _public(item)


def review_command(cfg, request_id, reviewer, version, verdict, now=None):
    store = load_store(cfg)
    item = _find(store, request_id)
    if item is None:
        raise CommandError("request was not found", 404)
    _cas(item, version)
    if item.get("status") != "reported":
        raise CommandError("only a reported result can be reviewed", 409)
    if not reviewer or reviewer == item.get("execution_owner"):
        raise CommandError("reviewer must be independent of the execution owner")
    if verdict not in ("verified", "failed"):
        raise CommandError("verdict must be verified or failed")
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    if evidence.get("label") != BRIDGE["label"] or evidence.get("sent") is True:
        raise CommandError("evidence is not a synthetic local result")
    stamp = now or _now()
    item["status"] = verdict
    item["reviewer"] = reviewer
    item["version"] = int(item.get("version") or 1) + 1
    item["updated_at"] = stamp
    store["version"] = int(store.get("version") or 1) + 1
    save_store(cfg, store)
    append_audit(cfg, {
        "at": stamp,
        "type": verdict,
        "request_id": request_id,
        "reviewer": reviewer,
    })
    return _public(item)


def list_commands(cfg, status=None):
    store = load_store(cfg)
    rows = [_public(item) for item in store.get("items") or [] if isinstance(item, dict)]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return {"store_version": store.get("version"), "items": rows, "bridge": BRIDGE}


def next_queued(cfg):
    rows = list_commands(cfg, "queued")["items"]
    return rows[0] if rows else None
