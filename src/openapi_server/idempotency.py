"""Idempotency-Key support for POST /orders and POST /orders/{id}/confirm.

How it works (all inside the request's own transaction):

1. INSERT (user_id, key, request_hash) ... ON CONFLICT DO NOTHING.
   If another request with the same key is still running, Postgres makes this
   INSERT wait on the unique index until that request commits or rolls back.
2. If the INSERT went through, this request owns the key: it does the work and
   stores the response in the same row before committing.
3. If the key already existed:
     - different request (other body, other order, other endpoint) -> 409
     - same request -> replay the stored response, status code included
       (so a double-clicked "Pay" that got a 402 gets the same 402 again).

What is recorded: successful responses, and errors whose effects were
committed (commit_first, e.g. a decline that cancelled the order). Errors that
changed nothing (409 seat taken, 400 bad input) roll the key back with
everything else, so the client may retry with the same key.

Keys are scoped per user: one user's key never replays another user's response.
"""

import hashlib
import hmac
import json
from typing import Any, Callable, Optional, Tuple

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from openapi_server import auth, clock
from openapi_server.db.models import IdempotencyKey
from openapi_server.errors import ApiError

MAX_KEY_LENGTH = 255
REPLAYED_HEADER = "Idempotent-Replayed"


def request_hash(method: str, path: str, body: Optional[BaseModel]) -> str:
    """Keyed hash of the request. Secrets inside the body (card numbers) are
    included so a different card is a different request, but an HMAC with a
    server-side key means the stored hash can't be brute-forced back."""
    payload = body.model_dump(mode="python", by_alias=True, exclude_unset=True) if body else None
    canonical = json.dumps([method, path, payload], sort_keys=True, default=_reveal)
    key = hmac.new(auth.JWT_SECRET.encode(), b"idempotency-key", hashlib.sha256).digest()
    return hmac.new(key, canonical.encode(), hashlib.sha256).hexdigest()


def _reveal(value: Any) -> str:
    if hasattr(value, "get_secret_value"):
        return value.get_secret_value()
    return str(value)


def _validate(key: str) -> None:
    if not key or len(key) > MAX_KEY_LENGTH or not all(33 <= ord(c) <= 126 for c in key):
        raise ApiError(
            400,
            "INVALID_IDEMPOTENCY_KEY",
            f"Idempotency-Key must be 1-{MAX_KEY_LENGTH} printable ASCII characters without spaces.",
        )


def run(
    session: Session,
    user_id: int,
    key: Optional[str],
    fingerprint: str,
    success_status: int,
    work: Callable[[], BaseModel],
) -> Tuple[Any, bool]:
    """Run `work` at most once per (user, key). Returns (response, replayed)."""
    if key is None:
        return work(), False
    _validate(key)

    row_id = session.scalar(
        insert(IdempotencyKey)
        .values(user_id=user_id, key=key, request_hash=fingerprint, created_at=clock.now())
        .on_conflict_do_nothing(index_elements=["user_id", "key"])
        .returning(IdempotencyKey.id)
    )
    if row_id is None:
        stored = session.scalar(
            select(IdempotencyKey).where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
        )
        if not hmac.compare_digest(stored.request_hash, fingerprint):
            raise ApiError(
                409,
                "IDEMPOTENCY_KEY_REUSED",
                "This Idempotency-Key was already used for a different request.",
            )
        headers = {REPLAYED_HEADER: "true"}
        if stored.status_code >= 400:
            body = stored.response_body
            raise ApiError(stored.status_code, body["code"], body["message"], headers=headers)
        return stored.response_body, True

    row = session.get(IdempotencyKey, row_id)
    try:
        result = work()
    except ApiError as exc:
        if exc.commit_first:
            row.status_code, row.response_body = exc.status_code, exc.body
        raise
    row.status_code = success_status
    row.response_body = result.model_dump(mode="json", by_alias=True)
    return result, False
