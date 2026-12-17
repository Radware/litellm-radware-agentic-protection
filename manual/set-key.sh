#!/usr/bin/env bash
# Radware Agentic AI Protection for LiteLLM - set or replace the Radware API key of a hand-made installation on Docker
# or Podman, and choose the Radware endpoint the checks go to. It lives in the folder that holds the module and
# settings.json, the folder your gateway mounts at /etc/radware-agentic. No restart is needed: the module reads the key
# and the endpoint again when they change.
#
#   sudo bash radware/set-key.sh                  asks for the key (hidden), checks it with Radware, then uses it
#   sudo bash radware/set-key.sh --check          checks the key in use, on the endpoint in use
#   sudo bash radware/set-key.sh --endpoint show  shows which Radware endpoint the checks go to
#   sudo bash radware/set-key.sh --endpoint URL   sends the checks to another Radware endpoint (eu = the default one)
#
# Options: --gateway NAME (the gateway container, found by itself when one running container mounts this folder);
# --no-check (save without asking Radware).
# The check sends Radware one harmless test text from inside the gateway, the way the module does. A key, or a deployment,
# that Radware refuses, or a check that gets no answer, changes nothing: what is in use stays.
set -uo pipefail
dir="$(cd "$(dirname "$0")" && pwd -P)"
gateway=""; mode="set"; verify="yes"; target=""
EU_URL="https://api-agentic-eu.radwarecloud.com"
while [ $# -gt 0 ]; do
  case "$1" in
    --check) mode="check"; shift ;;
    --no-check) verify="no"; shift ;;
    --endpoint) mode="endpoint"; target="${2:-}"; [ -n "$target" ] || { echo "Use --endpoint show, --endpoint eu or --endpoint https://..." >&2; exit 64; }; shift 2 ;;
    --gateway) gateway="${2:?--gateway needs the container name}"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 64 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "Run it with sudo." >&2; exit 1; }
if command -v docker >/dev/null 2>&1; then ctr=docker; elif command -v podman >/dev/null 2>&1; then ctr=podman; else
  echo "Neither docker nor podman is here. This script is for a gateway that runs in a container." >&2; exit 1; fi

# The running container that mounts exactly this folder at /etc/radware-agentic; --gateway names it when there are several.
find_gateway(){
  local id found="" source
  for id in $("$ctr" ps -q 2>/dev/null); do
    source="$("$ctr" inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/radware-agentic"}}{{.Source}}{{end}}{{end}}' "$id" 2>/dev/null)"
    if [ -n "$source" ] && [ "$(realpath -e "$source" 2>/dev/null)" = "$dir" ]; then
      found="$found $("$ctr" inspect -f '{{.Name}}' "$id" | sed 's#^/##')"
    fi
  done
  # shellcheck disable=SC2086
  set -- $found
  case $# in
    1) gateway="$1" ;;
    0) return 1 ;;
    *) echo "Several running containers mount this folder:$found. Name one with --gateway NAME." >&2; exit 64 ;;
  esac
}
[ -n "$gateway" ] || find_gateway || true

# The gateway runs with exactly this folder mounted at /etc/radware-agentic, which it does once the deploy has run.
# Another gateway of that name, or one with a folder of that path from somewhere else, does not count.
mounted(){
  local source
  [ -n "$gateway" ] || return 1
  [ "$("$ctr" inspect -f '{{.State.Running}}' "$gateway" 2>/dev/null)" = "true" ] || return 1
  source="$("$ctr" inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/radware-agentic"}}{{.Source}}{{end}}{{end}}' "$gateway" 2>/dev/null)"
  [ -n "$source" ] && [ "$(realpath -e "$source" 2>/dev/null)" = "$dir" ]
}

region(){ case "${1%/}" in "$EU_URL") echo "default" ;; *) echo "custom" ;; esac; }

# The deployment in use, read the way the module reads it: the endpoint file, then api_base in settings.json, then EU.
current(){
  local value=""
  [ -s "$dir/endpoint" ] && value="$(head -n 1 "$dir/endpoint" | tr -d '[:space:]')"
  case "$value" in https://*) echo "${value%/}"; return ;; esac
  value="$(sed -n 's/.*"api_base"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$dir/settings.json" 2>/dev/null | head -n 1)"
  value="${value:-$EU_URL}"; echo "${value%/}"
}

ask_radware(){ # a file of this folder, optionally a deployment; prints one sentence; exit 0 accepted, 1 refused, 2 no answer, 3 unexpected answer
  "$ctr" exec -u 0 -i "$gateway" python - "/etc/radware-agentic/$1" "${2:-}" <<'PY'
import json, ssl, sys, urllib.error, urllib.request
EU = "https://api-agentic-eu.radwarecloud.com"
try:
    key = open(sys.argv[1], encoding="utf-8").read().strip()
except OSError:
    print("The gateway does not see the key file, so it could not be checked."); sys.exit(2)
try:
    settings = json.load(open("/etc/radware-agentic/settings.json", encoding="utf-8"))
except Exception:
    settings = {}
def base_of(value):
    value = (value or "").strip().rstrip("/")
    return value[:-len("/llmp/digester/agentic-api")] if value.endswith("/llmp/digester/agentic-api") else value
def from_file():
    try:
        value = open(settings.get("api_base_file") or "/etc/radware-agentic/endpoint", encoding="utf-8").read().strip()
    except OSError:
        return ""
    return value if value.startswith("https://") and not any(ch.isspace() for ch in value) else ""
chosen = sys.argv[2] if len(sys.argv) > 2 else ""
base = base_of(chosen or from_file() or settings.get("api_base") or EU)
# HOST-MOVE-1: a fallback deployment in settings.json, asked only when the main one refuses the key (401). A chosen
# deployment, or one set in the endpoint file, never falls back.
fallback = base_of(settings.get("api_base_fallback")) if not chosen and not from_file() else ""
name = lambda b: {EU: "the default Radware endpoint"}.get(b, b)
body = {"UserPrompt": "Radware key check", "UserIdentifier": "radware-key-check", "ConversationID": "radware-key-check"}
handlers = [urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=settings.get("ca_file") or None))]
if settings.get("proxy_url"):
    handlers.append(urllib.request.ProxyHandler({"https": settings["proxy_url"], "http": settings["proxy_url"]}))
def ask(target):
    # The key goes only in the Authorization header, as the module sends it (0.5.2).
    request = urllib.request.Request(target + "/llmp/digester/agentic-api", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    with urllib.request.build_opener(*handlers).open(request, timeout=20) as response:
        return json.loads(response.read() or b"{}")
try:
    try:
        answer, used = ask(base), base
    except urllib.error.HTTPError as error:
        if error.code != 401 or not fallback or fallback == base:
            raise
        answer, used = ask(fallback), fallback
    if isinstance(answer, dict) and isinstance(answer.get("IsBlocked"), bool):
        if used == base:
            print("Radware accepts the key on %s (%s)." % (name(used), used)); sys.exit(0)
        print("Radware accepts the key on %s (%s), through the fallback." % (name(used), used)); sys.exit(0)
    print("Radware answered, but not with a verdict."); sys.exit(3)
except urllib.error.HTTPError as error:
    print("Radware refuses the key on %s (HTTP %s)." % (name(base), error.code)); sys.exit(1)
except Exception as error:
    print("Radware did not answer from the gateway (%s)." % type(error).__name__); sys.exit(2)
PY
}

if [ "$mode" = "endpoint" ]; then
  cur="$(current)"
  case "$target" in
    show) echo "The checks go to the $(region "$cur") Radware endpoint ($cur)."; exit 0 ;;
    eu|EU|default) url="$EU_URL" ;;
    https://*)
      url="${target%/}"
      case "$url" in *[[:space:]]*) echo "The endpoint must be one https:// address." >&2; exit 64 ;; esac
      ;;
    *) echo "Use --endpoint show, --endpoint eu or --endpoint https://..." >&2; exit 64 ;;
  esac
  back="$cur"
  grep -q '"api_base_file"' "$dir/settings.json" 2>/dev/null || {
    echo "This installation's settings.json has no api_base_file, so the module would not follow the choice. Add \"api_base_file\": \"/etc/radware-agentic/endpoint\" to it first."; exit 1; }
  if [ "$cur" = "$url" ]; then echo "The checks already go to $url. Nothing was changed."; exit 0; fi
  result=""
  if [ "$verify" = "yes" ]; then
    [ -s "$dir/agentic.key" ] || { echo "There is no key in $dir/agentic.key yet. Run: sudo bash $dir/set-key.sh"; exit 1; }
    mounted || { echo "No running gateway mounts this folder at /etc/radware-agentic. Start it (for example docker compose up -d) first."; exit 1; }
    result="$(ask_radware agentic.key "$url")"; rc=$?
    if [ "$rc" != 0 ]; then
      echo "$result Nothing was changed: the checks still go to $cur."
      [ "$rc" = 1 ] && echo "This key is not known there. Check the endpoint address with Radware."
      exit 1
    fi
  fi
  if ! { printf '%s\n' "$url" > "$dir/endpoint.new" && chmod 644 "$dir/endpoint.new" && mv -f "$dir/endpoint.new" "$dir/endpoint"; }; then
    rm -f "$dir/endpoint.new"; echo "Could not write $dir/endpoint. Nothing was changed."; exit 1
  fi
  echo "${result:+$result }From the next request the checks go to $url. No restart is needed."
  echo "To go back: sudo bash $dir/set-key.sh --endpoint $back"
  exit 0
fi

if [ "$mode" = "check" ]; then
  [ -s "$dir/agentic.key" ] || { echo "There is no key in $dir/agentic.key yet. Run: sudo bash $dir/set-key.sh"; exit 1; }
  mounted || { echo "No running gateway mounts this folder at /etc/radware-agentic. Start it (for example docker compose up -d) first."; exit 1; }
  # The module runs as the gateway's user: a key saved before the gateway ran may belong to root only.
  # Python, which every LiteLLM image has: the official image has no standalone test command.
  if ! "$ctr" exec "$gateway" python -c "open('/etc/radware-agentic/agentic.key').read()" >/dev/null 2>&1; then
    uid="$("$ctr" exec "$gateway" id -u 2>/dev/null | tr -d '[:space:]')"
    case "$uid" in
      ''|*[!0-9]*) echo "The gateway's user cannot read the key file, and its user id is unknown. Make $dir/agentic.key readable by it."; exit 1 ;;
      *) chown "$uid" "$dir/agentic.key" && chmod 400 "$dir/agentic.key" && echo "The key file now belongs to the gateway's user (uid $uid), so the module can read it." ;;
    esac
  fi
  ask_radware agentic.key; exit $?
fi

if [ -t 0 ]; then read -rsp "Radware API key: " key; echo; else IFS= read -r key || true; fi
key="$(printf '%s' "$key" | tr -d '[:space:]')"
[ -n "$key" ] || { echo "No key was entered. Nothing was changed."; exit 1; }
umask 077
new="$dir/agentic.key.new"
printf '%s\n' "$key" > "$new"; unset key
# The key file belongs to the user the gateway runs as (uid 65532 in LiteLLM's image since 1.111), read-only for it: a non-root gateway
# could not read a root-only file. The same owner as the key in use, or as the running gateway's user.
owner=""; owner_from=""
if [ -f "$dir/agentic.key" ]; then owner="$(stat -c '%u' "$dir/agentic.key" 2>/dev/null)"; fi
if mounted; then
  owner="$("$ctr" exec "$gateway" id -u 2>/dev/null | tr -d '[:space:]')"
elif [ ! -f "$dir/agentic.key" ]; then
  # Before the first deploy no gateway mounts this folder yet. The LiteLLM gateway that runs now, when there is exactly
  # one, is the one that will: its user gets the key, so the module can read it from the first request after the deploy.
  running=""
  for id in $("$ctr" ps -q 2>/dev/null); do
    case "$("$ctr" inspect -f '{{.Config.Image}} {{join .Config.Cmd " "}} {{join .Config.Entrypoint " "}}' "$id" 2>/dev/null)" in
      *litellm*) running="$running $id" ;;
    esac
  done
  # shellcheck disable=SC2086
  set -- $running
  if [ $# -eq 1 ]; then
    owner="$("$ctr" exec "$1" id -u 2>/dev/null | tr -d '[:space:]')"
    owner_from="$("$ctr" inspect -f '{{.Name}}' "$1" 2>/dev/null | sed 's#^/##')"
  fi
fi
case "$owner" in ''|*[!0-9]*) owner=""; owner_from="" ;; esac
if [ -n "$owner" ]; then chown "$owner" "$new" 2>/dev/null || true; fi
chmod 400 "$new"
if [ "$verify" = "yes" ] && mounted; then
  result="$(ask_radware agentic.key.new)"; rc=$?
  if [ "$rc" != 0 ]; then
    rm -f "$new"
    echo "$result Nothing was changed: the key in use stays."
    [ "$rc" = 2 ] && echo "Try again later, or save it without the check: sudo bash $dir/set-key.sh --no-check"
    exit 1
  fi
  mv -f "$new" "$dir/agentic.key"
  echo "$result It is in use from the next request; no restart is needed."
elif [ "$verify" = "yes" ]; then
  mv -f "$new" "$dir/agentic.key"
  if [ -n "$owner_from" ]; then echo "Key saved, readable by uid $owner, the user $owner_from runs as."; else echo "Key saved."; fi
  echo "The gateway does not run with this folder yet; after the deploy, check it: sudo bash $dir/set-key.sh --check"
else
  mv -f "$new" "$dir/agentic.key"
  echo "Key saved without a check."
fi
