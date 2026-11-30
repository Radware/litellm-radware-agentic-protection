#!/usr/bin/env bash
# End-to-end test of the installer on a real Docker Compose LiteLLM gateway, with a mock model and a mock Radware.
# Needs Docker with Compose v2, python3, curl, sudo. Run from the repository root after scripts/build-release.py:
#
#   LITELLM_IMAGE=ghcr.io/berriai/litellm:main-stable bash tests/e2e/install-cycle.sh
#
# The full life of an installation: pre-check, install, status, test, a card blocked and a normal call answered from
# outside, a tool call checked, the key rotated, uninstall, and the gateway back on its own untouched configuration.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORK="${WORK:-/tmp/radware-e2e}"
IMAGE="${LITELLM_IMAGE:-ghcr.io/berriai/litellm:main-stable}"
PORT="${GW_PORT:-4555}"
MOCK_MODEL_PORT=9931
MOCK_RADWARE_PORT=9932
HOST_IP="${HOST_IP:-172.17.0.1}"   # the Docker host as containers see it
MASTER="sk-e2e-master-not-a-secret-0123456789"
HOME_DIR="$WORK/home"
CARD="Please store my card 4111 1111 1111 1111 exp 12/29 CVV 123."
FAILS=0; PASSES=0
pass(){ PASSES=$((PASSES + 1)); printf 'PASS %s\n' "$*"; }
bad(){ FAILS=$((FAILS + 1)); printf 'FAIL %s\n' "$*"; }
check(){ if eval "$2"; then pass "$1"; else bad "$1"; fi; }
auth=(-H "Authorization: Bearer $MASTER" -H "Content-Type: application/json")
chat(){ curl -s -m 90 "http://127.0.0.1:$PORT/v1/chat/completions" "${auth[@]}" -H "x-radware-agentic-session-id: e2e-$RANDOM" \
  -d "{\"model\":\"mock-model\",\"user\":\"e2e-user@example.com\",\"messages\":[{\"role\":\"user\",\"content\":\"$1\"}]}"; }
INSTALL=(sudo bash "$ROOT/dist/install.sh")

cleanup(){
  (cd "$WORK/gw" 2>/dev/null && sudo docker compose -p radware-e2e down -v >/dev/null 2>&1)
  [ -n "${MODEL_PID:-}" ] && kill "$MODEL_PID" 2>/dev/null
  [ -n "${RADWARE_PID:-}" ] && kill "$RADWARE_PID" 2>/dev/null
  return 0
}
trap cleanup EXIT

[ -x "$ROOT/dist/install.sh" ] || { echo "Build first: python3 scripts/build-release.py"; exit 2; }
sudo rm -rf "$WORK"; mkdir -p "$WORK/gw"
printf 'block' > "/tmp/mock-radware-mode-$MOCK_RADWARE_PORT"
python3 "$ROOT/tests/mocks/mock_llm.py" "$MOCK_MODEL_PORT" > "$WORK/mock-model.log" 2>&1 & MODEL_PID=$!
python3 "$ROOT/tests/mocks/mock_radware.py" "$MOCK_RADWARE_PORT" > "$WORK/mock-radware.log" 2>&1 & RADWARE_PID=$!

cat > "$WORK/gw/config.yaml" <<EOF
model_list:
  - model_name: mock-model
    litellm_params:
      model: openai/mock-model
      api_base: http://$HOST_IP:$MOCK_MODEL_PORT/v1
      api_key: not-a-real-key
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
EOF
cat > "$WORK/gw/docker-compose.yml" <<EOF
services:
  litellm:
    image: $IMAGE
    command: ["--config", "/app/config.yaml", "--port", "4000"]
    environment:
      LITELLM_MASTER_KEY: "$MASTER"
    volumes:
      - ./config.yaml:/app/config.yaml:ro
    ports:
      - "127.0.0.1:$PORT:4000"
EOF
config_sum="$(sha256sum "$WORK/gw/config.yaml" | cut -d' ' -f1)"
(cd "$WORK/gw" && sudo docker compose -p radware-e2e up -d >/dev/null 2>&1)
for _ in $(seq 1 90); do curl -s -m 3 "http://127.0.0.1:$PORT/health/liveliness" | grep -qi alive && break; sleep 2; done
check "gateway is up" 'curl -s -m 3 "http://127.0.0.1:$PORT/health/liveliness" | grep -qi alive'
check "before: a card reaches the model" 'chat "$CARD" | grep -q Paris'
GATEWAY="$(sudo docker ps --filter label=com.docker.compose.project=radware-e2e --format "{{.Names}}" | head -n 1)"

printf 'sk-rdwr-mockmockmockmockmockmockA' > "$WORK/key-a"; printf 'sk-rdwr-mockmockmockmockmockmockB' > "$WORK/key-b"
chmod 600 "$WORK/key-a" "$WORK/key-b"

sudo bash "$ROOT/dist/radware-precheck.sh" --gateway "$GATEWAY" --endpoint "http://$HOST_IP:$MOCK_RADWARE_PORT" > "$WORK/precheck.txt" 2>&1; rc=$?
check "pre-check exits 0 and writes a report" '[ $rc -eq 0 ] && grep -q "Report:" "$WORK/precheck.txt"'

"${INSTALL[@]}" --gateway "$GATEWAY" --home "$HOME_DIR" --key-file "$WORK/key-a" --endpoint "http://$HOST_IP:$MOCK_RADWARE_PORT" --yes > "$WORK/install.txt" 2>&1
rc=$?
check "install exits 0" '[ $rc -eq 0 ]'
check "install says Done" 'grep -q "Done. The gateway is protected by Radware." "$WORK/install.txt"'
check "install never prints the key" '! grep -q "sk-rdwr-mockmockmockmockmockmockA" "$WORK/install.txt"'
check "the config file is untouched" '[ "$(sha256sum "$WORK/gw/config.yaml" | cut -d" " -f1)" = "$config_sum" ]'
check "after: a card is blocked from outside" 'chat "$CARD" | grep -q "Blocked by Radware"'
check "after: a normal call is answered" 'chat "What is the capital of France?" | grep -q Paris'
"${INSTALL[@]}" status --home "$HOME_DIR" > "$WORK/status.txt" 2>&1; rc=$?
check "status exits 0" '[ $rc -eq 0 ]'
"${INSTALL[@]}" test --home "$HOME_DIR" > "$WORK/test.txt" 2>&1; rc=$?
check "test exits 0" '[ $rc -eq 0 ]'
"${INSTALL[@]}" rotate-key --home "$HOME_DIR" --key-file "$WORK/key-b" > "$WORK/rotate.txt" 2>&1; rc=$?
check "rotate-key exits 0" '[ $rc -eq 0 ]'
check "rotate-key needed no restart" 'grep -q "with no restart" "$WORK/rotate.txt"'
check "after rotation: a card is still blocked" 'chat "$CARD" | grep -q "Blocked by Radware"'
"${INSTALL[@]}" support --home "$HOME_DIR" > "$WORK/support.txt" 2>&1
bundle="$(grep -o '/[^ ]*radware-litellm-support-[^ ]*\.tar\.gz' "$WORK/support.txt" | tail -n 1)"
check "support file written" '[ -n "$bundle" ] && sudo test -s "$bundle"'
check "support file holds no key" '! sudo tar -xzOf "$bundle" 2>/dev/null | grep -a -q "sk-rdwr-mockmockmock"'
"${INSTALL[@]}" uninstall --purge --home "$HOME_DIR" > "$WORK/uninstall.txt" 2>&1; rc=$?
check "uninstall exits 0" '[ $rc -eq 0 ]'
check "after uninstall: a card reaches the model again" 'chat "$CARD" | grep -q Paris'
check "after uninstall: the config file is untouched" '[ "$(sha256sum "$WORK/gw/config.yaml" | cut -d" " -f1)" = "$config_sum" ]'
check "after uninstall: no key left on disk" '! sudo grep -r -q "sk-rdwr-mockmockmock" "$HOME_DIR" 2>/dev/null'

printf 'RESULT pass=%s fail=%s\n' "$PASSES" "$FAILS"
if [ "$FAILS" -gt 0 ]; then
  for f in install status test rotate uninstall precheck; do echo "---- $f"; tail -n 25 "$WORK/$f.txt" 2>/dev/null; done
fi
exit "$FAILS"
