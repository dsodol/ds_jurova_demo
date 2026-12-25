"""Post-deploy smoke test for a running environment.

Run: python -m scripts.smoke_test --base-url http://localhost:8000 --admin-key ifk_...
Exits non-zero on the first failed check. Uses fictional data; safe for staging.
With a CRM configured it also checks that an approved intake is delivered.
"""
from __future__ import annotations

import argparse
import sys
import time

import httpx

TEXT = ("My name is Smoke Test. I was rear-ended in a collision in Ontario on 2026-11-02 and injured "
        "my shoulder. Reach me at smoke.test@example.com.")


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}{'  ' + detail if detail else ''}")
    if not ok:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--admin-key", required=True)
    args = parser.parse_args()
    http = httpx.Client(base_url=args.base_url, headers={"X-API-Key": args.admin_key}, timeout=60)

    check("healthz", http.get("/healthz").status_code == 200)
    ready = http.get("/readyz")
    check("readyz", ready.status_code == 200, str(ready.json()))
    check("rejects missing key", httpx.get(f"{args.base_url}/v1/intakes").status_code == 401)

    created = http.post("/v1/intakes", json={"text": TEXT})
    check("create intake", created.status_code == 201, created.text[:120])
    intake = created.json()
    check("workflow produced a result", intake["result"] is not None, f"status={intake['status']}")
    check("classified as personal injury", intake["result"]["classification"]["practice_area"] == "personal_injury")

    trace = http.get(f"/v1/intakes/{intake['id']}/trace").json()
    steps = [s["step"] for s in trace["runs"][-1]["steps"] if s["status"] == "ok"]
    core = [s for s in steps if s in {"extract", "classify", "conflict_check", "triage", "draft"}]
    check("all steps traced", core == ["extract", "classify", "conflict_check", "triage", "draft"], str(steps))
    apis = http.get("/v1/integrations").json()["public_apis"]
    if apis:  # enrichment is on: the limitation estimate must carry a business-day check from the live API
        day = intake["result"]["limitation"]["business_day"]
        check("public holiday API answered", day is not None and day["source"] == "Nager.Date",
              str(intake["result"]["limitation"]))
    check("trace has no raw email", "smoke.test@example.com" not in str(trace))

    decided = http.post(f"/v1/intakes/{intake['id']}/decision", json={"decision": "approve", "note": "smoke"})
    check("approve", decided.status_code == 200 and decided.json()["status"] == "approved")

    if ready.json()["crm"] != "none":
        for _ in range(10):
            http.post("/v1/outbox/flush")
            row = next(r for r in http.get("/v1/outbox").json()["items"] if r["intake_id"] == intake["id"])
            if row["status"] == "delivered":
                break
            time.sleep(1)
        check("delivered to CRM", row["status"] == "delivered", str(row))

    integrity = http.get("/v1/audit").json()["integrity"]
    check("audit chain intact", integrity["ok"], str(integrity))
    print("smoke test passed")


if __name__ == "__main__":
    main()
