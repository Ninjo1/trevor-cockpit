"""Owner-authored Ask Ed queue.

State and the append-only audit commit through a write-ahead record so a
crash between those writes recovers one event id. The synthetic executor
stays off unless COCKPIT_SYNTHETIC_EXECUTOR is set. This is not Ed.
"""
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import threading
import uuid

from store import atomic_write, atomic_write_json

STATUSES = ("queued", "running", "blocked", "reported", "verified", "failed")
ALLOWED_INTENTS = ("read_board", "draft_local")
ALLOWED_SCOPES = ("board", "local")
ALLOWED_TARGETS = ("local",)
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
ALLOWED_KEYS = {
    "intent",
    "scope",
    "target",
    "approval",
    "request_id",
    "idempotency_key",
    "store_version",
}
REQUEST_ID = re.compile(r"C-[A-Za-z0-9]{8,32}\Z")
SYNTHETIC_OWNER = "synthetic-local"
RETENTION = "Commands and the audit log stay in DATA_DIR. Nothing is pruned automatically."
BRIDGE = {
    "ed_connected": False,
    "executor": None,
    "label": "Ask Ed queue. No verified Ed identity is connected.",
    "blocker": (
        "Actual Ed needs a verified identity that is not the owner browser and not the "
        "synthetic executor. The single narrow connector that would enable a background "
        "route is an owner-approved, independently authenticated Ed claim token, separate "
        "from INGEST_TOKEN and the board password, scoped only to claim and receipt of "
        "queued commands. That token is not issued here. Slack was not connected."
    ),
    "synthetic_enabled": False,
    "retention": RETENTION,
}

_THREAD_GUARD = threading.Lock()
_THREAD_LOCKS = {}
_CRASH_AFTER = None


class CommandError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def synthetic_enabled():
    flag = (os.environ.get("COCKPIT_SYNTHETIC_EXECUTOR") or "").strip().lower()
    return flag in ("1", "true", "yes")


def bridge_state():
    enabled = synthetic_enabled()
    state = dict(BRIDGE)
    state["synthetic_enabled"] = enabled
    state["ed_claim_contract"] = {
        "enabled": False,
        "route": None,
        "missing_capability": (
            "No verified Ed identity or independently authenticated claim endpoint is configured."
        ),
    }
    state["executor"] = SYNTHETIC_OWNER if enabled else None
    if enabled:
        state["label"] = "Synthetic local executor, not Ed. Disabled in production by default."
    return state


def commands_path(cfg):
    return os.path.join(cfg.data_dir, "commands.json")


def audit_path(cfg):
    return os.path.join(cfg.data_dir, "command_audit.jsonl")


def pending_path(cfg):
    return os.path.join(cfg.data_dir, "command_pending.json")


def lock_path(cfg):
    return os.path.join(cfg.data_dir, "commands.lock")


def frozen_path(cfg):
    return os.path.join(cfg.data_dir, "commands.frozen")


def _now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def empty_store():
    return {"version": 1, "last_event_id": None, "items": []}


def _thread_lock(data_dir):
    with _THREAD_GUARD:
        return _THREAD_LOCKS.setdefault(data_dir, threading.RLock())


class StoreLock:
    def __init__(self, cfg):
        self.cfg = cfg
        self.fd = None
        self.thread_lock = _thread_lock(cfg.data_dir)

    def __enter__(self):
        os.makedirs(self.cfg.data_dir, exist_ok=True)
        self.thread_lock.acquire()
        try:
            self.fd = os.open(lock_path(self.cfg), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            recover(self.cfg)
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
        self.thread_lock.release()
        return False


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_store_unlocked(cfg):
    path = commands_path(cfg)
    if not os.path.exists(path):
        return empty_store()
    try:
        loaded = _read_json(path)
    except (OSError, ValueError) as ex:
        freeze(cfg, "commands.json could not be read")
        raise CommandError("commands.json could not be read", 500) from ex
    if not isinstance(loaded, dict) or not isinstance(loaded.get("items"), list):
        freeze(cfg, "commands.json is not a command store")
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
    existing = ""
    if os.path.exists(path):
        read_audit(cfg)
        with open(path, encoding="utf-8") as handle:
            existing = handle.read()
        if existing and not existing.endswith("\n"):
            freeze(cfg, "command audit log is truncated")
            raise CommandError("command audit log is truncated", 500)
    line = json.dumps(event, ensure_ascii=False) + "\n"

    def write_fn(handle):
        handle.write(existing)
        handle.write(line)

    atomic_write(path, write_fn)
    return event


def read_audit(cfg):
    """Return audit rows. A malformed or truncated line fails closed and leaves the log unchanged."""
    path = audit_path(cfg)
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as handle:
        raw = handle.read()
    if raw and not raw.endswith("\n"):
        freeze(cfg, "command audit log is truncated")
        raise CommandError("command audit log is truncated", 500)
    for index, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as ex:
            freeze(cfg, f"command audit log line {index} is malformed")
            raise CommandError("command audit log is malformed", 500) from ex
        if not isinstance(row, dict):
            freeze(cfg, f"command audit log line {index} is not an object")
            raise CommandError("command audit log is malformed", 500)
        rows.append(row)
    return rows


def freeze(cfg, reason):
    os.makedirs(cfg.data_dir, exist_ok=True)
    atomic_write(frozen_path(cfg), lambda handle: handle.write(reason + "\n"))


def is_frozen(cfg):
    return os.path.exists(frozen_path(cfg))


def _audit_ids(cfg):
    return {row.get("event_id") for row in read_audit(cfg) if row.get("event_id")}


def recover(cfg):
    """Finish or fail closed after a crash between store and audit writes."""
    pending = pending_path(cfg)
    if os.path.exists(pending):
        try:
            record = _read_json(pending)
        except (OSError, ValueError) as ex:
            freeze(cfg, "command_pending.json could not be read")
            raise CommandError("command store recovery failed", 500) from ex
        if not isinstance(record, dict) or not isinstance(record.get("store"), dict) or not isinstance(record.get("event"), dict):
            freeze(cfg, "command_pending.json is not a recovery record")
            raise CommandError("command store recovery failed", 500)
        event = record["event"]
        event_id = event.get("event_id")
        if not event_id:
            freeze(cfg, "pending command event has no id")
            raise CommandError("command store recovery failed", 500)
        save_store(cfg, record["store"])
        if event_id not in _audit_ids(cfg):
            append_audit(cfg, event)
        os.remove(pending)
        return
    store = load_store_unlocked(cfg)
    last = store.get("last_event_id")
    ids = _audit_ids(cfg)
    if last and last not in ids:
        freeze(cfg, "store event is missing from the audit log")
        raise CommandError("command store is frozen after an ambiguous crash", 500)
    if last and last not in ids:
        freeze(cfg, "audit and store disagree")
        raise CommandError("command store is frozen after an ambiguous crash", 500)


def commit(cfg, store, event):
    if is_frozen(cfg):
        raise CommandError("command store is frozen after an ambiguous crash", 500)
    event = dict(event)
    event_id = event.get("event_id") or ("E-" + uuid.uuid4().hex[:16])
    event["event_id"] = event_id
    store["last_event_id"] = event_id
    atomic_write_json(pending_path(cfg), {"event": event, "store": store})
    if _CRASH_AFTER == "pending":
        raise CommandError("simulated crash after pending write", 500)
    save_store(cfg, store)
    if _CRASH_AFTER == "store":
        raise CommandError("simulated crash after store write", 500)
    if event_id not in _audit_ids(cfg):
        append_audit(cfg, event)
    if _CRASH_AFTER == "audit":
        raise CommandError("simulated crash after audit write", 500)
    if os.path.exists(pending_path(cfg)):
        os.remove(pending_path(cfg))
    return event_id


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


def _choice(value, field, allowed, default):
    text = _text(value or default, field, 80).lower()
    if text not in allowed:
        raise CommandError(f"{field} is not allowed")
    return text


def _reject_extra(payload):
    extra = [key for key in payload.keys() if key not in ALLOWED_KEYS]
    if extra:
        raise CommandError("imported or arbitrary command text is denied")
    for key in ("instruction", "imported", "third_party", "text", "body", "message", "prompt"):
        if key in payload:
            raise CommandError("imported third-party instructions are denied")


def fingerprint(payload, actor):
    body = {
        "actor": actor,
        "intent": payload.get("intent"),
        "scope": payload.get("scope"),
        "target": payload.get("target"),
        "approval": payload.get("approval") is True,
        "request_id": payload.get("request_id"),
        "idempotency_key": payload.get("idempotency_key"),
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _find(store, request_id):
    for item in store.get("items") or []:
        if isinstance(item, dict) and item.get("request_id") == request_id:
            return item
    return None


def _find_idem(store, idem):
    if not idem:
        return None
    for item in store.get("items") or []:
        if isinstance(item, dict) and item.get("idempotency_key") == idem:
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
        "fingerprint": item.get("fingerprint"),
        "last_event_id": item.get("last_event_id"),
        "executor_label": bridge_state()["label"],
    }


def _require_cas(store, expected):
    if expected is None or expected == "":
        raise CommandError("store_version is required")
    try:
        version = int(expected)
    except (TypeError, ValueError) as ex:
        raise CommandError("store_version is required") from ex
    if version != int(store.get("version") or 0):
        raise CommandError("store version conflict", 409)


def queue_command(cfg, payload, actor, now=None):
    if not isinstance(payload, dict):
        raise CommandError("body must be an object")
    _reject_extra(payload)
    if payload.get("approval") is not True:
        raise CommandError("explicit approval is required")
    intent = _intent(payload.get("intent"))
    scope = _choice(payload.get("scope"), "scope", ALLOWED_SCOPES, "board")
    target = _choice(payload.get("target"), "target", ALLOWED_TARGETS, "local")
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
    canon = {
        "intent": intent,
        "scope": scope,
        "target": target,
        "approval": True,
        "request_id": request_id,
        "idempotency_key": idem,
    }
    digest = fingerprint(canon, actor)
    with StoreLock(cfg):
        store = load_store_unlocked(cfg)
        _require_cas(store, payload.get("store_version"))
        existing = _find(store, request_id) or _find_idem(store, idem)
        if existing:
            if existing.get("fingerprint") == digest:
                return _public(existing), True
            raise CommandError("request_id or idempotency_key was reused with a different payload", 409)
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
            "fingerprint": digest,
        }
        store["items"].append(item)
        store["version"] = int(store.get("version") or 1) + 1
        event_id = commit(cfg, store, {
            "at": stamp,
            "type": "queued",
            "request_id": request_id,
            "actor": actor,
            "intent": intent,
        })
        item["last_event_id"] = event_id
        return _public(item), False


def _cas_item(item, expected):
    if expected is None or expected == "":
        raise CommandError("version is required for this update")
    if int(expected) != int(item.get("version") or 0):
        raise CommandError("version conflict", 409)


def _require_synthetic():
    if not synthetic_enabled():
        raise CommandError("synthetic executor is disabled", 503)
    if os.environ.get("RENDER") and not synthetic_enabled():
        raise CommandError("synthetic executor is disabled", 503)


def claim_command(cfg, request_id, owner, version, now=None):
    _require_synthetic()
    if owner != SYNTHETIC_OWNER:
        raise CommandError("only the synthetic local executor may claim work")
    with StoreLock(cfg):
        if is_frozen(cfg):
            raise CommandError("command store is frozen after an ambiguous crash", 500)
        store = load_store_unlocked(cfg)
        item = _find(store, request_id)
        if item is None:
            raise CommandError("request was not found", 404)
        _cas_item(item, version)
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
        event_id = commit(cfg, store, {"at": stamp, "type": "running", "request_id": request_id, "owner": owner})
        item["last_event_id"] = event_id
        return _public(item)


def synthetic_execute(item, data):
    intent = item.get("intent")
    if intent == "read_board":
        items = data.get("items") if isinstance(data, dict) else []
        count = len(items) if isinstance(items, list) else 0
        return {
            "kind": "synthetic_read",
            "item_count": count,
            "label": bridge_state()["label"],
            "sent": False,
        }
    if intent == "draft_local":
        return {
            "kind": "synthetic_draft",
            "draft": "Local demonstration draft. Not sent.",
            "label": bridge_state()["label"],
            "sent": False,
        }
    raise CommandError("command is not allowed")


def run_synthetic(cfg, request_id, owner, version, data, now=None):
    claimed = claim_command(cfg, request_id, owner, version, now)
    with StoreLock(cfg):
        store = load_store_unlocked(cfg)
        item = _find(store, request_id)
        if item is None:
            raise CommandError("request was not found", 404)
        if item.get("status") != "running":
            return _public(item)
        try:
            evidence = synthetic_execute(item, data)
            status = "reported"
        except CommandError as ex:
            evidence = {"error": str(ex), "label": bridge_state()["label"], "sent": False}
            status = "blocked" if "not allowed" in str(ex) else "failed"
        stamp = now or _now()
        item["status"] = status
        item["evidence"] = evidence
        item["version"] = int(item.get("version") or 1) + 1
        item["updated_at"] = stamp
        store["version"] = int(store.get("version") or 1) + 1
        event_id = commit(cfg, store, {"at": stamp, "type": status, "request_id": request_id, "owner": owner})
        item["last_event_id"] = event_id
        return _public(item)


def review_command(cfg, request_id, reviewer, version, verdict, now=None):
    with StoreLock(cfg):
        store = load_store_unlocked(cfg)
        item = _find(store, request_id)
        if item is None:
            raise CommandError("request was not found", 404)
        _cas_item(item, version)
        if item.get("status") != "reported":
            raise CommandError("only a reported result can be reviewed", 409)
        if not reviewer or reviewer == item.get("execution_owner"):
            raise CommandError("reviewer must be independent of the execution owner")
        if verdict not in ("verified", "failed"):
            raise CommandError("verdict must be verified or failed")
        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        if evidence.get("sent") is True:
            raise CommandError("evidence is not a local result")
        stamp = now or _now()
        item["status"] = verdict
        item["reviewer"] = reviewer
        item["version"] = int(item.get("version") or 1) + 1
        item["updated_at"] = stamp
        store["version"] = int(store.get("version") or 1) + 1
        event_id = commit(cfg, store, {
            "at": stamp,
            "type": verdict,
            "request_id": request_id,
            "reviewer": reviewer,
        })
        item["last_event_id"] = event_id
        return _public(item)


def list_commands(cfg, status=None):
    with StoreLock(cfg):
        store = load_store_unlocked(cfg)
        rows = [_public(item) for item in store.get("items") or [] if isinstance(item, dict)]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        return {
            "store_version": store.get("version"),
            "items": rows,
            "bridge": bridge_state(),
            "frozen": is_frozen(cfg),
        }


def next_queued(cfg):
    rows = list_commands(cfg, "queued")["items"]
    return rows[0] if rows else None
