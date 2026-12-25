#!/usr/bin/env bash
# Boot the app and the mock CRM as local processes, seed demo data, run the smoke test.
# The mock CRM fails its first two writes, so a pass also proves retry handling.
# Used by CI and as a no-Docker way to run the staging stack.
set -euo pipefail
cd "$(dirname "$0")/.."

WORK=$(mktemp -d)
export DATABASE_PATH="$WORK/staging.db" APP_ENV=staging LLM_PROVIDER="${LLM_PROVIDER:-mock}"
export CRM_PROVIDER=clio CRM_BASE_URL=http://127.0.0.1:9000 CRM_TOKEN=staging-token
# Public-API lookups are off by default so CI does not depend on third parties.
# ENRICHMENT=on bash scripts/staging_check.sh also verifies the live holiday API.
export ENRICHMENT="${ENRICHMENT:-off}"

python -m scripts.seed > "$WORK/seed.txt"
MOCK_CRM_FAIL_FIRST=2 python -m uvicorn --factory app.integrations.mock_crm:create_mock_crm --port 9000 > "$WORK/crm.log" 2>&1 &
CRM_PID=$!
python -m uvicorn --factory app.main:create_app --port 8000 > "$WORK/app.log" 2>&1 &
APP_PID=$!
trap 'kill $CRM_PID $APP_PID 2>/dev/null || true; rm -rf "$WORK"' EXIT

for _ in $(seq 1 30); do
  if python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz'); u.urlopen('http://127.0.0.1:9000/healthz')" 2>/dev/null; then break; fi
  sleep 0.5
done

ADMIN_KEY=$(grep -m1 admin "$WORK/seed.txt" | awk '{print $2}')
python -m scripts.smoke_test --base-url http://127.0.0.1:8000 --admin-key "$ADMIN_KEY"
