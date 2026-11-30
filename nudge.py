"""Queue a waiting-on nudge for the morning job.

The board never sends mail and never calls a mail API. A tap only stores
the item id. The job reads the queue, writes an Outlook draft, and acks.
"""

from done_sync import acks_from_body


def _pending(state):
    pending = state.get("nudge_queue")
    if not isinstance(pending, dict):
        pending = {}
        state["nudge_queue"] = pending
    return pending


def queue(state, item_id, now_iso):
    """Remember that this waiting row needs a draft. No message is sent."""
    _pending(state)[item_id] = {"at": now_iso}
    return {"id": item_id, "at": now_iso}


def list_pending(state):
    rows = []
    for item_id, row in _pending(state).items():
        if not isinstance(item_id, str) or not isinstance(row, dict):
            continue
        rows.append({"id": item_id, "at": row.get("at") or ""})
    rows.sort(key=lambda row: (row["at"], row["id"]))
    return rows


def is_queued(state, item_id):
    row = _pending(state).get(item_id)
    return isinstance(row, dict)


def ack(state, entries):
    """Drop queued ids. An `at` that does not match leaves the newer request."""
    pending = _pending(state)
    acked = []
    for item_id, at in entries:
        row = pending.get(item_id)
        if not isinstance(row, dict):
            continue
        if at is not None and row.get("at") != at:
            continue
        pending.pop(item_id, None)
        acked.append(item_id)
    return acked


def acks_from_request(body):
    """Same ack shape as done-sync: `acks` of ids or `{id, at}`, or `ids`."""
    return acks_from_body(body)
