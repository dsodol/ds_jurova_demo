"""Transactional outbox for CRM delivery.

Approving an intake writes the outbox row in the same transaction as the
status change, so an approved intake can never be "lost" between our database
and the CRM. Delivery is retried with backoff and is idempotent on the
intake id. This worker is one of the two deliberate cross-tenant code paths.

Several workers may run at once (the background task after an approval, a
manual flush, the polling worker). Each row is claimed with a compare-and-set
UPDATE before it is sent, so only one worker sends it. A claim is a lease: if
a worker dies mid-send, the row becomes claimable again after LEASE_SECONDS.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from .. import audit
from ..security import redact
from .base import CRMAdapter, CRMError

log = logging.getLogger("intakeflow.outbox")
LEASE_SECONDS = 300


def deliver_pending(conn, adapter: CRMAdapter, max_attempts: int, now: datetime | None = None,
                    tenant_id: str | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    lease_expired = (now - timedelta(seconds=LEASE_SECONDS)).isoformat(timespec="seconds")
    sql = ("SELECT * FROM outbox WHERE ((status='pending' AND next_attempt_at<=?) "
           "OR (status='sending' AND updated_at<?))")
    args: list = [stamp, lease_expired]
    if tenant_id:
        sql += " AND tenant_id=?"
        args.append(tenant_id)
    counts = {"delivered": 0, "retry": 0, "dead": 0}
    for row in conn.execute(sql + " ORDER BY created_at", args).fetchall():
        claimed = conn.execute(
            "UPDATE outbox SET status='sending', updated_at=? WHERE id=? AND status=? AND updated_at=?",
            (stamp, row["id"], row["status"], row["updated_at"]),
        ).rowcount
        if not claimed:
            continue  # another worker got there first
        attempts = row["attempts"] + 1
        try:
            result = adapter.push_intake(json.loads(row["payload_json"]), row["idempotency_key"])
        except CRMError as exc:
            dead = not exc.retryable or attempts >= max_attempts
            status = "dead" if dead else "pending"
            next_at = (now + timedelta(seconds=30 * 2 ** attempts)).isoformat(timespec="seconds")
            conn.execute(
                "UPDATE outbox SET status=?, attempts=?, next_attempt_at=?, last_error=?, updated_at=? WHERE id=?",
                (status, attempts, next_at, redact(str(exc)), stamp, row["id"]),
            )
            counts["dead" if dead else "retry"] += 1
            if dead:
                log.error("outbox dead-lettered id=%s intake=%s", row["id"], row["intake_id"])
                audit.append(conn, row["tenant_id"], "system:outbox", "crm.delivery_failed", row["intake_id"],
                             {"outbox_id": row["id"], "attempts": attempts})
            continue
        conn.execute(
            "UPDATE outbox SET status='delivered', attempts=?, result_json=?, last_error=NULL, updated_at=? "
            "WHERE id=?",
            (attempts, json.dumps(result), stamp, row["id"]),
        )
        audit.append(conn, row["tenant_id"], "system:outbox", "crm.delivered", row["intake_id"],
                     {"outbox_id": row["id"], "crm": adapter.name, **result})
        counts["delivered"] += 1
    return counts
