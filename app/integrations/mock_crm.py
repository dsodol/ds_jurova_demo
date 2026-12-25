"""Stand-in practice-management API for staging and tests.

Run: uvicorn --factory app.integrations.mock_crm:create_mock_crm --port 9000
MOCK_CRM_FAIL_FIRST=N makes the first N write requests return 503, to rehearse outages.
"""
from __future__ import annotations

import os

from fastapi import FastAPI, Header, HTTPException, Request


def create_mock_crm(fail_first: int | None = None, token: str | None = None) -> FastAPI:
    app = FastAPI(title="Mock practice-management API")
    state = {
        "contacts": {}, "matters": {}, "by_key": {}, "writes_seen": 0, "fail_kinds": set(),
        "fail_first": int(os.environ.get("MOCK_CRM_FAIL_FIRST", "0")) if fail_first is None else fail_first,
        "token": token or os.environ.get("MOCK_CRM_TOKEN", "staging-token"),
    }
    app.state.crm = state

    async def _create(kind: str, request: Request, authorization: str | None, idem: str | None) -> dict:
        if authorization != f"Bearer {state['token']}":
            raise HTTPException(401, "bad token")
        state["writes_seen"] += 1
        if state["writes_seen"] <= state["fail_first"] or kind in state["fail_kinds"]:
            raise HTTPException(503, "simulated outage", headers={"Retry-After": "0"})
        data = (await request.json()).get("data")
        if not isinstance(data, dict):
            raise HTTPException(422, "body must be {\"data\": {...}}")
        if kind == "contacts" and not data.get("name"):
            raise HTTPException(422, "name is required")
        if kind == "matters" and data.get("client", {}).get("id") not in state["contacts"]:
            raise HTTPException(422, "client.id must reference an existing contact")
        if idem and idem in state["by_key"]:
            return {"data": state["by_key"][idem]}  # replay: same record, nothing new created
        record = {"id": len(state[kind]) + 1 + (1000 if kind == "matters" else 0), **data}
        state[kind][record["id"]] = record
        if idem:
            state["by_key"][idem] = record
        return {"data": record}

    @app.post("/api/v4/contacts.json", status_code=201)
    async def create_contact(request: Request, authorization: str | None = Header(None),
                             idempotency_key: str | None = Header(None)):
        return await _create("contacts", request, authorization, idempotency_key)

    @app.post("/api/v4/matters.json", status_code=201)
    async def create_matter(request: Request, authorization: str | None = Header(None),
                            idempotency_key: str | None = Header(None)):
        return await _create("matters", request, authorization, idempotency_key)

    @app.get("/_debug/state")
    def debug_state():
        return {"contacts": len(state["contacts"]), "matters": len(state["matters"]),
                "writes_seen": state["writes_seen"]}

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app
