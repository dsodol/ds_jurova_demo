"""Append-only, hash-chained audit log (one chain per tenant).

Each entry stores the hash of the previous entry, so editing or removing a
row breaks every later hash. Database triggers also reject UPDATE and DELETE.
Details must hold identifiers and statuses only, never client PII.
"""
from __future__ import annotations

import hashlib
import json

from .db import now_iso, transaction

GENESIS = "0" * 64


def _digest(prev: str, tenant_id: str, actor: str, action: str, resource: str, detail_json: str, ts: str) -> str:
    body = json.dumps([prev, tenant_id, actor, action, resource, detail_json, ts], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def append(conn, tenant_id: str, actor: str, action: str, resource: str, detail: dict | None = None) -> None:
    detail_json = json.dumps(detail or {}, sort_keys=True)
    with transaction(conn):  # write lock held between reading the tail and inserting
        row = conn.execute(
            "SELECT hash FROM audit_log WHERE tenant_id=? ORDER BY seq DESC LIMIT 1", (tenant_id,)
        ).fetchone()
        prev = row["hash"] if row else GENESIS
        ts = now_iso()
        conn.execute(
            "INSERT INTO audit_log(tenant_id,actor,action,resource,detail_json,ts,prev_hash,hash) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (tenant_id, actor, action, resource, detail_json, ts, prev,
             _digest(prev, tenant_id, actor, action, resource, detail_json, ts)),
        )


def entries(conn, tenant_id: str, limit: int = 200) -> list[dict]:
    rows = conn.execute(
        "SELECT seq,actor,action,resource,detail_json,ts,hash FROM audit_log "
        "WHERE tenant_id=? ORDER BY seq DESC LIMIT ?",
        (tenant_id, limit),
    ).fetchall()
    return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]


def verify(conn, tenant_id: str) -> dict:
    prev = GENESIS
    count = 0
    for r in conn.execute("SELECT * FROM audit_log WHERE tenant_id=? ORDER BY seq", (tenant_id,)):
        expected = _digest(prev, r["tenant_id"], r["actor"], r["action"], r["resource"], r["detail_json"], r["ts"])
        if r["prev_hash"] != prev or r["hash"] != expected:
            return {"ok": False, "entries": count, "first_bad_seq": r["seq"]}
        prev = r["hash"]
        count += 1
    return {"ok": True, "entries": count, "first_bad_seq": None}
