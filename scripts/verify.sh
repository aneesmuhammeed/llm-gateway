#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
BASE_URL="${BASE_URL%/}"
: "${ADMIN_SECRET:?Set ADMIN_SECRET environment variable before running verify.sh}"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

read_http_status() {
  local header_file="$1"
  awk '/^HTTP\// { code=$2 } END { print code }' "$header_file" | tr -d '\r'
}

extract_json_string() {
  local json="$1"
  local field="$2"
  printf '%s' "$json" | sed -n "s/.*\"${field}\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p"
}

extract_json_number() {
  local json="$1"
  local field="$2"
  printf '%s' "$json" | sed -n "s/.*\"${field}\"[[:space:]]*:[[:space:]]*\([0-9.eE+-]*\).*/\1/p"
}

echo "1. Checking GET /health..."
curl -sS -D "$TMP_DIR/health.hdr" -o "$TMP_DIR/health.json" "$BASE_URL/health"
HEALTH_STATUS=$(read_http_status "$TMP_DIR/health.hdr")
if [ "$HEALTH_STATUS" != "200" ]; then
  echo "FAIL: GET /health returned $HEALTH_STATUS: $(cat "$TMP_DIR/health.json")"
  exit 1
fi
echo "PASS: GET /health -> 200"

echo "2. Checking POST /v1/chat/completions rejects invalid key (401)..."
curl -sS -D "$TMP_DIR/bad_key.hdr" -o "$TMP_DIR/bad_key.json" \
  -X POST "$BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer gw_invalid_test_key" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"hello"}]}'
BAD_STATUS=$(read_http_status "$TMP_DIR/bad_key.hdr")
if [ "$BAD_STATUS" != "401" ]; then
  echo "FAIL: Expected 401 for bad key, got $BAD_STATUS: $(cat "$TMP_DIR/bad_key.json")"
  exit 1
fi
echo "PASS: Invalid key -> 401"

echo "3. Creating test virtual key with INR 0.10 budget via POST /admin/keys..."
curl -sS -D "$TMP_DIR/create_key.hdr" -o "$TMP_DIR/create_key.json" \
  -X POST "$BASE_URL/admin/keys" \
  -H "X-Admin-Secret: $ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"name":"verify-key","budget_limit_inr":0.10}'
CREATE_STATUS=$(read_http_status "$TMP_DIR/create_key.hdr")
if [ "$CREATE_STATUS" != "201" ] && [ "$CREATE_STATUS" != "200" ]; then
  echo "FAIL: POST /admin/keys returned $CREATE_STATUS: $(cat "$TMP_DIR/create_key.json")"
  exit 1
fi
VIRTUAL_KEY=$(extract_json_string "$(cat "$TMP_DIR/create_key.json")" "api_key")
if [ -z "$VIRTUAL_KEY" ]; then
  echo "FAIL: Could not extract api_key from response: $(cat "$TMP_DIR/create_key.json")"
  exit 1
fi
echo "PASS: Created virtual key"

echo "4. Calling POST /v1/chat/completions with virtual key..."
curl -sS -D "$TMP_DIR/chat.hdr" -o "$TMP_DIR/chat.json" \
  -X POST "$BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Reply with OK"}]}'
CHAT_STATUS=$(read_http_status "$TMP_DIR/chat.hdr")
CHAT_BODY=$(cat "$TMP_DIR/chat.json")
if [ "$CHAT_STATUS" != "200" ]; then
  echo "FAIL: POST /v1/chat/completions returned $CHAT_STATUS: $CHAT_BODY"
  exit 1
fi
if ! printf '%s' "$CHAT_BODY" | grep -q '"gateway_meta"'; then
  echo "FAIL: Response missing gateway_meta: $CHAT_BODY"
  exit 1
fi
echo "PASS: Chat completion -> 200 with gateway_meta"

echo "5. Checking GET /usage shows non-zero spent_inr and at least 1 log entry..."
curl -sS -D "$TMP_DIR/usage.hdr" -o "$TMP_DIR/usage.json" \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  "$BASE_URL/usage"
USAGE_STATUS=$(read_http_status "$TMP_DIR/usage.hdr")
USAGE_BODY=$(cat "$TMP_DIR/usage.json")
if [ "$USAGE_STATUS" != "200" ]; then
  echo "FAIL: GET /usage returned $USAGE_STATUS: $USAGE_BODY"
  exit 1
fi
SPENT_INR=$(extract_json_number "$USAGE_BODY" "spent_inr")
TOTAL_REQS=$(extract_json_number "$USAGE_BODY" "total_requests")
if ! awk -v s="${SPENT_INR:-0}" 'BEGIN { exit !(s > 0) }'; then
  echo "FAIL: Expected spent_inr > 0, got '${SPENT_INR:-empty}': $USAGE_BODY"
  exit 1
fi
if ! awk -v n="${TOTAL_REQS:-0}" 'BEGIN { exit !(n >= 1) }'; then
  echo "FAIL: Expected total_requests >= 1, got '${TOTAL_REQS:-empty}': $USAGE_BODY"
  exit 1
fi
echo "PASS: GET /usage -> spent_inr=$SPENT_INR, total_requests=$TOTAL_REQS"

echo "6. Testing concurrent budget reservation with INR 0.06 key..."
curl -sS -D "$TMP_DIR/conc_key.hdr" -o "$TMP_DIR/conc_key.json" \
  -X POST "$BASE_URL/admin/keys" \
  -H "X-Admin-Secret: $ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"name":"verify-concurrent","budget_limit_inr":0.06}'
CONC_CREATE_STATUS=$(read_http_status "$TMP_DIR/conc_key.hdr")
if [ "$CONC_CREATE_STATUS" != "201" ] && [ "$CONC_CREATE_STATUS" != "200" ]; then
  echo "FAIL: Could not create concurrent test key ($CONC_CREATE_STATUS): $(cat "$TMP_DIR/conc_key.json")"
  exit 1
fi
CONC_KEY=$(extract_json_string "$(cat "$TMP_DIR/conc_key.json")" "api_key")

curl -sS -D "$TMP_DIR/conc_1.hdr" -o "$TMP_DIR/conc_1.json" \
  -X POST "$BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $CONC_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Say hi"}]}' &
PID1=$!

curl -sS -D "$TMP_DIR/conc_2.hdr" -o "$TMP_DIR/conc_2.json" \
  -X POST "$BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $CONC_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Say hi"}]}' &
PID2=$!

wait "$PID1" "$PID2"
STATUS_1=$(read_http_status "$TMP_DIR/conc_1.hdr")
STATUS_2=$(read_http_status "$TMP_DIR/conc_2.hdr")

if { [ "$STATUS_1" = "200" ] && [ "$STATUS_2" = "402" ]; } || \
   { [ "$STATUS_1" = "402" ] && [ "$STATUS_2" = "200" ]; }; then
  echo "PASS: Concurrent requests -> ($STATUS_1, $STATUS_2)"
else
  echo "FAIL: Expected one 200 and one 402, got ($STATUS_1, $STATUS_2)"
  echo "Response 1: $(cat "$TMP_DIR/conc_1.json")"
  echo "Response 2: $(cat "$TMP_DIR/conc_2.json")"
  exit 1
fi

echo "All verification checks passed."
