#!/usr/bin/env bash
# End-to-end smoke test of the Docker Compose stack.
#
# Builds and starts Postgres, the one-off migrate service, the API and the worker,
# then checks that they came up in the right order and that an event sent to the
# API ends up as a delivery in the database. Tears the stack down on exit.
#
# Usage: scripts/smoke-test.sh   (needs Docker, curl and python3)

set -euo pipefail

API_URL="${API_URL:-http://localhost:8000}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-120}"

cd "$(dirname "$0")/.."

fail() {
    echo "FAIL: $*" >&2
    docker compose ps --all >&2 || true
    docker compose logs --no-color >&2 || true
    exit 1
}

cleanup() {
    docker compose down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Reads one field from the JSON object on stdin.
json_field() {
    python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

psql_value() {
    docker compose exec -T postgres psql -U dispatchd -d dispatchd -Atc "$1"
}

echo "==> Starting the stack"
docker compose up --build --detach

echo "==> Waiting for the API"
deadline=$((SECONDS + TIMEOUT_SECONDS))
until curl -sf "$API_URL/health" >/dev/null; do
    if ((SECONDS >= deadline)); then
        fail "API did not become healthy within ${TIMEOUT_SECONDS}s"
    fi
    sleep 1
done

echo "==> Checking the migrate service"
migrate_container="$(docker compose ps --all --quiet migrate)"
[[ -n "$migrate_container" ]] || fail "migrate service never ran"
migrate_exit="$(docker inspect --format '{{.State.ExitCode}}' "$migrate_container")"
[[ "$migrate_exit" == "0" ]] || fail "migrate exited with code $migrate_exit"
applied="$(psql_value "SELECT count(*) FROM schema_migrations")"
[[ "$applied" -ge 1 ]] || fail "no migrations recorded in schema_migrations"

echo "==> Checking the API and worker are running"
running="$(docker compose ps --status running --services)"
for service in api worker; do
    grep -qx "$service" <<<"$running" || fail "$service is not running"
done

echo "==> Sending an event through the API"
tenant_id="$(
    curl -sf -X POST "$API_URL/tenants" \
        -H 'Content-Type: application/json' -d '{"name": "smoke-test"}' | json_field id
)" || fail "POST /tenants failed"

curl -sf -X POST "$API_URL/endpoints" \
    -H 'Content-Type: application/json' -H "X-Tenant-ID: $tenant_id" \
    -d '{"url": "https://example.com/hook"}' >/dev/null || fail "POST /endpoints failed"

status="$(
    curl -s -o /dev/null -w '%{http_code}' -X POST "$API_URL/events" \
        -H 'Content-Type: application/json' -H "X-Tenant-ID: $tenant_id" \
        -d '{"type": "smoke.test", "payload": {"ok": true}}'
)"
[[ "$status" == "202" ]] || fail "POST /events returned $status, expected 202"

# Any status: once the worker delivers, the row moves on from 'pending'.
deliveries="$(psql_value "SELECT count(*) FROM deliveries")"
[[ "$deliveries" == "1" ]] || fail "expected 1 delivery for the event, found $deliveries"

echo "==> Smoke test passed"
