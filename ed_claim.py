"""Isolated Ed claim and receipt contract.

This module validates the future adapter shape. It does not issue a token,
open a route, or execute a command. Owner session, the ingest bearer, and
the synthetic executor are not Ed.
"""
import hashlib
import json

ALLOWED_INTENTS = ("read_board", "draft_local")
ALLOWED_SCOPES = ("board", "local")
ED_ACTOR = "ed"
FORBIDDEN_ACTORS = ("trevor", "owner", "synthetic-local", "ingest", "")


class ClaimError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


CONTRACT = {
    "enabled": False,
    "route": None,
    "owner_auth": "board session or Basic. The owner may queue and review only.",
    "actor_auth": (
        "A verified Ed identity, independent of the owner browser, the ingest bearer, "
        "and the synthetic executor."
    ),
    "privileges": (
        "claim one assigned synthetic request",
        "read that assigned request",
        "append one receipt for that request",
    ),
    "denied": (
        "send",
        "delete",
        "payment",
        "permission",
        "Slack",
        "ingest",
        "board mutation",
    ),
    "missing_capability": (
        "No verified Ed identity or independently authenticated claim endpoint is "
        "configured on this Cockpit. OpenPod Trevor HQ has no Ed member. "
        "VOICE_PICKUP_TOKEN is a voice draft pickup path, not Ed. INGEST_TOKEN "
        "cannot claim commands. Slack was not connected, so no Slack trigger was "
        "confirmed or enabled."
    ),
    "approval_ready_alternative": (
        "After owner approval, issue one dedicated Ed claim credential, separate from "
        "INGEST_TOKEN and the board password. Scope it to GET one assigned request_id "
        "and POST one receipt for that same request_id, actor, intent, and scope. "
        "Do not grant send, delete, payment, permission, Slack, or ingest rights. "
        "That credential is not issued here."
    ),
}


def fingerprint(payload):
    body = {
        "request_id": payload.get("request_id"),
        "actor": payload.get("actor"),
        "intent": payload.get("intent"),
        "scope": payload.get("scope"),
        "receipt": payload.get("receipt"),
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _require_ed(actor, auth_kind):
    if auth_kind in ("owner-session", "basic-owner", "ingest-bearer", "synthetic"):
        raise ClaimError("owner session, ingest bearer, and synthetic executor are not Ed", 403)
    if auth_kind != "ed-independent":
        raise ClaimError("Ed claim requires an independent authenticated actor", 403)
    if actor != ED_ACTOR or actor in FORBIDDEN_ACTORS:
        raise ClaimError("actor is not the verified Ed identity", 403)


def validate_claim(assigned, payload, actor, auth_kind):
    """Claim is allowed only for the owner-assigned request and exact fields."""
    _require_ed(actor, auth_kind)
    if not isinstance(assigned, dict) or not isinstance(payload, dict):
        raise ClaimError("claim body must be an object")
    request_id = payload.get("request_id")
    if not request_id or request_id != assigned.get("request_id"):
        raise ClaimError("claim must name the owner request id", 409)
    if payload.get("actor") != ED_ACTOR:
        raise ClaimError("claim actor must be ed", 403)
    if payload.get("intent") != assigned.get("intent") or payload.get("intent") not in ALLOWED_INTENTS:
        raise ClaimError("claim intent does not match the owner request", 409)
    if payload.get("scope") != assigned.get("scope") or payload.get("scope") not in ALLOWED_SCOPES:
        raise ClaimError("claim scope does not match the owner request", 409)
    if assigned.get("status") not in ("queued", "running"):
        raise ClaimError("request is not claimable", 409)
    return {
        "request_id": request_id,
        "actor": ED_ACTOR,
        "intent": assigned.get("intent"),
        "scope": assigned.get("scope"),
        "privilege": "claim-assigned-request",
    }


def validate_receipt(assigned, payload, actor, auth_kind, prior=None):
    """Append one receipt. Same payload replays. A changed payload is rejected."""
    claim = validate_claim(assigned, payload, actor, auth_kind)
    receipt = payload.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("sent") is True:
        raise ClaimError("receipt must be a local result that was not sent")
    digest = fingerprint(payload)
    if prior:
        if prior.get("fingerprint") == digest:
            return {**claim, "replay": True, "fingerprint": digest}
        raise ClaimError("receipt replay changed the payload", 409)
    return {**claim, "replay": False, "fingerprint": digest, "privilege": "append-receipt"}
