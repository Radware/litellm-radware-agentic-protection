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

# Running the installer again with a changed setting: the running gateway must load it, not only the files on disk.
# The module writes a record of every start (version, fail mode, key) to its diagnostics file in the gateway.
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/litellm/radware_agentic_guardrail.py")"
gw_id(){ sudo docker ps -q --filter label=com.docker.compose.project=radware-e2e --filter label=com.docker.compose.service=litellm | head -n 1; }
loaded(){ sudo docker exec "$(gw_id)" python -c "
import json
last = {}
for line in open('/tmp/radware-litellm-decisions.jsonl'):
    record = json.loads(line)
    if record.get('stage') == 'setup':
        last = record
print(last.get('version'), last.get('failMode'), last.get('keyPresent'))" 2>/dev/null; }
mock(){ printf '%s' "$1" > "/tmp/mock-radware-mode-$MOCK_RADWARE_PORT"; }
normal(){ chat "What is the capital of France? ($RANDOM$RANDOM)" | grep -q Paris; }
until_step(){ # step file pid: wait until the run in the background reaches that step, or ends
  local _i; for _i in $(seq 1 900); do grep -q "\[$1/7\]" "$2" 2>/dev/null && return 0; [ -e "/proc/$3" ] || return 1; sleep 0.5; done; return 1; }
check "before running again: the gateway runs this module in fail mode close" '[ "$(loaded)" = "$VERSION close True" ]'
before_id="$(gw_id)"
"${INSTALL[@]}" --home "$HOME_DIR" --fail-mode open --yes > "$WORK/fail-open.txt" 2>&1; rc=$?
check "fail mode open: exits 0" '[ $rc -eq 0 ]'
check "fail mode open: the gateway was recreated" '[ -n "$(gw_id)" ] && [ "$(gw_id)" != "$before_id" ]'
check "fail mode open: the running gateway loaded it, with its key" '[ "$(loaded)" = "$VERSION open True" ]'
mock 500
check "fail mode open: with Radware down, a card goes through" 'chat "$CARD" | grep -q Paris'
mock block
"${INSTALL[@]}" --home "$HOME_DIR" --fail-mode close --yes > "$WORK/fail-close.txt" 2>&1; rc=$?
check "fail mode close: exits 0" '[ $rc -eq 0 ]'
check "fail mode close: the running gateway loaded it, with its key" '[ "$(loaded)" = "$VERSION close True" ]'
mock 500
check "fail mode close: with Radware down, a normal call is stopped" '! normal'
mock block
check "fail mode close: with Radware back, a normal call is answered" 'normal'

# A run again that fails after it recreated the gateway puts the earlier installation back, in force.
"${INSTALL[@]}" --home "$HOME_DIR" --fail-mode open --yes > "$WORK/rerun-fails-late.txt" 2>&1 & pid=$!
until_step 7 "$WORK/rerun-fails-late.txt" "$pid"; mock allow; wait "$pid"; rc=$?; mock block
check "a run again that fails late: exits with an error" '[ $rc -ne 0 ]'
check "a run again that fails late: says the gateway was restored" 'grep -q "restored to how it was" "$WORK/rerun-fails-late.txt"'
check "a run again that fails late: the earlier fail mode is in force, with the key" '[ "$(loaded)" = "$VERSION close True" ]'
check "a run again that fails late: a normal call is answered" 'normal'
check "a run again that fails late: a card is blocked" 'chat "$CARD" | grep -q "Blocked by Radware"'

# A run again with a change that stops before it changes the gateway (no to "Apply this now?", or --dry-run) puts the
# files back under the running gateway: its key must stay in reach.
before_id="$(gw_id)"
"${INSTALL[@]}" --home "$HOME_DIR" --fail-mode open < /dev/null > "$WORK/rerun-declined.txt" 2>&1; rc=$?
check "a run again that is declined: stops, nothing changed" '[ $rc -eq 4 ] && grep -q "Stopped. Nothing was changed." "$WORK/rerun-declined.txt"'
check "a run again that is declined: the gateway was not touched" '[ "$(gw_id)" = "$before_id" ] && [ "$(loaded)" = "$VERSION close True" ]'
check "a run again that is declined: a normal call is answered (the key still in reach)" 'normal'
check "a run again that is declined: a card is blocked" 'chat "$CARD" | grep -q "Blocked by Radware"'
"${INSTALL[@]}" --home "$HOME_DIR" --fail-mode open --dry-run > "$WORK/rerun-dry.txt" 2>&1; rc=$?
check "a dry run with a change: exits 0, nothing changed" '[ $rc -eq 0 ] && grep -q "Dry run complete: nothing was changed" "$WORK/rerun-dry.txt"'
check "a dry run with a change: the gateway was not touched" '[ "$(gw_id)" = "$before_id" ] && [ "$(loaded)" = "$VERSION close True" ]'
check "a dry run with a change: a normal call is answered (the key still in reach)" 'normal'
check "a dry run with a change: the saved fail mode is still close" 'sudo grep -q "\"fail_mode\": *\"close\"" "$HOME_DIR/key/settings.json"'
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
