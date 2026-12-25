"""SQLite persistence.

Tenant isolation rule: request handlers never write SQL. They get a `Repo`
bound to the caller's tenant, and every query in `Repo` filters on tenant_id.
The only cross-tenant code paths are the module-level admin helpers below
(tenant/key provisioning, key lookup) and the outbox worker.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  accepted_areas TEXT NOT NULL,
  default_jurisdiction TEXT NOT NULL DEFAULT 'ON',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys(
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  key_hash TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL CHECK(role IN ('intake','staff','admin')),
  label TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS parties(
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  name TEXT NOT NULL,
  name_norm TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('client','adverse')),
  matter_ref TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_parties_tenant ON parties(tenant_id);
CREATE TABLE IF NOT EXISTS intakes(
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  status TEXT NOT NULL,
  raw_text TEXT NOT NULL,
  contact_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT,
  failure TEXT,
  decision_note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intakes_tenant ON intakes(tenant_id, created_at);
CREATE TABLE IF NOT EXISTS workflow_runs(
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  intake_id TEXT NOT NULL REFERENCES intakes(id),
  status TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  error TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS step_traces(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  run_id TEXT NOT NULL REFERENCES workflow_runs(id),
  step TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  status TEXT NOT NULL,
  input_redacted TEXT,
  output_redacted TEXT,
  error TEXT,
  latency_ms INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox(
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  intake_id TEXT NOT NULL REFERENCES intakes(id),
  payload_json TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT NOT NULL,
  last_error TEXT,
  result_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback(
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  intake_id TEXT NOT NULL REFERENCES intakes(id),
  verdict TEXT NOT NULL CHECK(verdict IN ('correct','incorrect')),
  field TEXT,
  expected TEXT,
  note TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  resource TEXT NOT NULL,
  detail_json TEXT NOT NULL,
  ts TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

INTAKE_FIELDS = {"status", "result_json", "failure", "decision_note"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def connect(path: str) -> sqlite3.Connection:
    # isolation_level=None: autocommit; multi-statement units use transaction().
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT. Re-entrant: joins an open transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# ---- cross-tenant admin helpers (provisioning and authentication only) ----

def create_tenant(conn, name: str, accepted_areas: list[str], default_jurisdiction: str = "ON") -> str:
    tid = new_id("ten")
    conn.execute(
        "INSERT INTO tenants(id,name,accepted_areas,default_jurisdiction,created_at) VALUES(?,?,?,?,?)",
        (tid, name, json.dumps(accepted_areas), default_jurisdiction, now_iso()),
    )
    return tid


def create_api_key(conn, tenant_id: str, role: str, label: str = "", key: str | None = None) -> str:
    """Returns the plaintext key once. Only its SHA-256 hash is stored.

    `key` is for the public demo only, where the key is published on purpose.
    """
    from .security import hash_key, new_api_key

    key = key or new_api_key()
    conn.execute(
        "INSERT INTO api_keys(id,tenant_id,key_hash,role,label,created_at) VALUES(?,?,?,?,?,?)",
        (new_id("key"), tenant_id, hash_key(key), role, label, now_iso()),
    )
    return key


def lookup_api_key(conn, key_hash: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, tenant_id, role FROM api_keys WHERE key_hash=? AND revoked_at IS NULL",
        (key_hash,),
    ).fetchone()


def revoke_api_key(conn, tenant_id: str, key_id: str) -> bool:
    cur = conn.execute(
        "UPDATE api_keys SET revoked_at=? WHERE id=? AND tenant_id=? AND revoked_at IS NULL",
        (now_iso(), key_id, tenant_id),
    )
    return cur.rowcount == 1


def count_runs_since(conn, since_iso: str) -> int:
    """Workflow runs across all tenants since a timestamp. Used only for the spend cap."""
    return conn.execute("SELECT COUNT(*) FROM workflow_runs WHERE started_at>=?", (since_iso,)).fetchone()[0]


# ---- tenant-scoped repository ----

class Repo:
    def __init__(self, conn: sqlite3.Connection, tenant_id: str):
        self.conn = conn
        self.tenant_id = tenant_id

    def tenant(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM tenants WHERE id=?", (self.tenant_id,)).fetchone()
        return {**dict(row), "accepted_areas": json.loads(row["accepted_areas"])}

    # parties (conflict list)
    def add_party(self, name: str, name_norm: str, role: str, matter_ref: str | None) -> str:
        pid = new_id("pty")
        self.conn.execute(
            "INSERT INTO parties(id,tenant_id,name,name_norm,role,matter_ref,created_at) VALUES(?,?,?,?,?,?,?)",
            (pid, self.tenant_id, name, name_norm, role, matter_ref, now_iso()),
        )
        return pid

    def list_parties(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM parties WHERE tenant_id=?", (self.tenant_id,)
        ).fetchall()

    # intakes
    def create_intake(self, text: str, contact: dict) -> str:
        iid = new_id("int")
        ts = now_iso()
        self.conn.execute(
            "INSERT INTO intakes(id,tenant_id,status,raw_text,contact_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (iid, self.tenant_id, "processing", text, json.dumps(contact), ts, ts),
        )
        return iid

    def get_intake(self, intake_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM intakes WHERE id=? AND tenant_id=?", (intake_id, self.tenant_id)
        ).fetchone()

    def list_intakes(self, limit: int = 100) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM intakes WHERE tenant_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (self.tenant_id, limit),
        ).fetchall()

    def update_intake(self, intake_id: str, only_if_undecided: bool = False, **fields: Any) -> bool:
        """`only_if_undecided` makes the write a no-op once a lawyer has approved or rejected,
        so a workflow run that finishes late cannot overwrite a decision."""
        bad = set(fields) - INTAKE_FIELDS
        if bad:
            raise ValueError(f"not updatable: {bad}")
        sets = ", ".join(f"{k}=?" for k in fields)
        guard = " AND status NOT IN ('approved','rejected')" if only_if_undecided else ""
        cur = self.conn.execute(
            f"UPDATE intakes SET {sets}, updated_at=? WHERE id=? AND tenant_id=?{guard}",
            (*fields.values(), now_iso(), intake_id, self.tenant_id),
        )
        return cur.rowcount == 1

    # workflow runs and traces
    def create_run(self, intake_id: str, provider: str, model: str, prompt_version: str) -> str:
        rid = new_id("run")
        self.conn.execute(
            "INSERT INTO workflow_runs(id,tenant_id,intake_id,status,provider,model,prompt_version,started_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (rid, self.tenant_id, intake_id, "running", provider, model, prompt_version, now_iso()),
        )
        return rid

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        self.conn.execute(
            "UPDATE workflow_runs SET status=?, error=?, finished_at=? WHERE id=? AND tenant_id=?",
            (status, error, now_iso(), run_id, self.tenant_id),
        )

    def add_trace(self, run_id: str, step: str, attempt: int, status: str, input_redacted: str | None,
                  output_redacted: str | None, error: str | None, latency_ms: int) -> None:
        self.conn.execute(
            "INSERT INTO step_traces(tenant_id,run_id,step,attempt,status,input_redacted,output_redacted,"
            "error,latency_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (self.tenant_id, run_id, step, attempt, status, input_redacted, output_redacted, error,
             latency_ms, now_iso()),
        )

    def runs_with_traces(self, intake_id: str) -> list[dict]:
        runs = self.conn.execute(
            "SELECT * FROM workflow_runs WHERE intake_id=? AND tenant_id=? ORDER BY started_at, rowid",
            (intake_id, self.tenant_id),
        ).fetchall()
        out = []
        for run in runs:
            steps = self.conn.execute(
                "SELECT step,attempt,status,input_redacted,output_redacted,error,latency_ms,created_at "
                "FROM step_traces WHERE run_id=? AND tenant_id=? ORDER BY id",
                (run["id"], self.tenant_id),
            ).fetchall()
            out.append({**dict(run), "steps": [dict(s) for s in steps]})
        return out

    # lawyer feedback on an analysis
    def add_feedback(self, intake_id: str, verdict: str, field: str | None, expected: str | None,
                     note: str, actor: str) -> str:
        fid = new_id("fb")
        self.conn.execute(
            "INSERT INTO feedback(id,tenant_id,intake_id,verdict,field,expected,note,actor,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (fid, self.tenant_id, intake_id, verdict, field, expected, note, actor, now_iso()),
        )
        return fid

    def list_feedback(self, intake_id: str | None = None) -> list[sqlite3.Row]:
        sql = ("SELECT f.*, i.raw_text FROM feedback f JOIN intakes i ON i.id=f.intake_id AND i.tenant_id=f.tenant_id "
               "WHERE f.tenant_id=?")
        args: list = [self.tenant_id]
        if intake_id:
            sql += " AND f.intake_id=?"
            args.append(intake_id)
        return self.conn.execute(sql + " ORDER BY f.created_at DESC, f.rowid DESC", args).fetchall()

    # outbox
    def enqueue_outbox(self, intake_id: str, payload: dict) -> str:
        oid = new_id("out")
        ts = now_iso()
        self.conn.execute(
            "INSERT INTO outbox(id,tenant_id,intake_id,payload_json,idempotency_key,status,next_attempt_at,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (oid, self.tenant_id, intake_id, json.dumps(payload), f"intake:{intake_id}", "pending", ts, ts, ts),
        )
        return oid

    def outbox_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM outbox WHERE tenant_id=? GROUP BY status", (self.tenant_id,)
        ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    def list_outbox(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id,intake_id,status,attempts,next_attempt_at,last_error,result_json,updated_at "
            "FROM outbox WHERE tenant_id=? ORDER BY created_at DESC",
            (self.tenant_id,),
        ).fetchall()
