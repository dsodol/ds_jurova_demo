"""Adapter for a Clio-style practice-management REST API.

The request shapes follow Clio Manage's v4 conventions ({"data": {...}} bodies,
/api/v4/contacts.json and /api/v4/matters.json) and are exercised against the
mock in mock_crm.py. Before pointing this at a real Clio account, check field
names and OAuth scopes against Clio's current API reference, and confirm how
duplicate creates are prevented: this adapter sends an Idempotency-Key header,
which the mock honours but a real API may not.
"""
from __future__ import annotations

import time
from typing import Callable

import httpx

from .base import CRMError


class ClioLikeAdapter:
    name = "clio"

    def __init__(self, base_url: str = "", token: str = "", client: httpx.Client | None = None,
                 max_retries: int = 3, sleep: Callable[[float], None] = time.sleep):
        self._client = client or httpx.Client(base_url=base_url, timeout=10.0)
        self._auth = {"Authorization": f"Bearer {token}"}
        self._max_retries = max_retries
        self._sleep = sleep

    def _post(self, path: str, data: dict, idempotency_key: str) -> dict:
        last = "unknown"
        for attempt in range(1, self._max_retries + 1):
            delay = min(8.0, 0.5 * 2 ** (attempt - 1))
            try:
                resp = self._client.post(path, json={"data": data},
                                         headers={**self._auth, "Idempotency-Key": idempotency_key})
            except httpx.TransportError as exc:
                last = f"transport error: {type(exc).__name__}"
            else:
                if resp.status_code < 300:
                    return resp.json()["data"]
                if resp.status_code == 429 or resp.status_code >= 500:
                    last = f"http {resp.status_code}"
                    retry_after = resp.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        delay = min(30.0, float(retry_after))
                else:
                    # 4xx other than 429: retrying the same request cannot help.
                    raise CRMError(f"http {resp.status_code} from {path}: {resp.text[:200]}", retryable=False)
            if attempt < self._max_retries:
                self._sleep(delay)
        raise CRMError(f"{path} failed after {self._max_retries} attempts ({last})", retryable=True)

    def push_intake(self, payload: dict, idempotency_key: str) -> dict:
        contact: dict = {"name": payload["client_name"] or "Unknown (web intake)", "type": "Person"}
        if payload.get("email"):
            contact["email_addresses"] = [{"name": "Other", "address": payload["email"], "default_email": True}]
        if payload.get("phone"):
            contact["phone_numbers"] = [{"name": "Other", "number": payload["phone"], "default_number": True}]
        created_contact = self._post("/api/v4/contacts.json", contact, f"{idempotency_key}:contact")
        matter = {
            "client": {"id": created_contact["id"]},
            "description": f"[{payload['practice_area']}] {payload['summary']}"[:1000],
            "status": "Pending",
            "custom_number": payload["intake_id"],
        }
        created_matter = self._post("/api/v4/matters.json", matter, f"{idempotency_key}:matter")
        return {"contact_id": created_contact["id"], "matter_id": created_matter["id"]}
