# The pre-check's own commands. They read and count, and they print no prompt, answer, user name or secret.
# build-precheck.py puts this after the read-only parts of helper.py, so a name not defined here comes from there.

import collections
import datetime
import io
import resource
import signal
import tarfile
import urllib.request

# If the client that started this is killed, this process must not stay behind inside the gateway.
signal.alarm(300)

HIDDEN = "<hidden>"
SECRET_WORD = re.compile(r"key|token|secret|pass|pwd|credential|auth|database_url|dsn|conn|salt|cert|license|webhook", re.I)
LLM_VARIABLE = re.compile(r"LITELLM|LLM|OPENAI|ANTHROPIC|GEMINI|GOOGLE_(API|APPLICATION|CLOUD)|VERTEX|AZURE|MODEL|BASE_?URL|API_BASE|GATEWAY", re.I)
SAFE_STRING_SETTINGS = {"user_header_name", "custom_auth", "ui_access_mode", "master_key_header", "litellm_key_header_name",
                        "proxy_budget_rescheduler_min_time", "cache", "drop_params", "turn_off_message_logging"}
PROVIDER_HOSTS = {"anthropic": ["api.anthropic.com"], "openai": ["api.openai.com"], "gemini": ["generativelanguage.googleapis.com"],
                  "vertex_ai": ["aiplatform.googleapis.com", "oauth2.googleapis.com"]}
EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Labels and annotations can hold anything, such as a proxy's password hash. Only those that explain a deployment stay.
KEEP_LABEL = re.compile(r"^(com\.docker\.compose\.|com\.docker\.swarm\.|io\.kubernetes\.|org\.opencontainers\.image\.(version|title|source|revision)$|app\.kubernetes\.io/|helm\.sh/|meta\.helm\.sh/"
                        r"|argocd\.argoproj\.io/|kustomize\.toolkit\.fluxcd\.io/|helm\.toolkit\.fluxcd\.io/|deployment\.kubernetes\.io/)")
# What the installer's replacement of a plain container does not carry over.
NOT_CARRIED = ("Links", "VolumesFrom", "DeviceRequests", "DeviceCgroupRules")
# Measured: about 170 MB to load LiteLLM in a separate process.
MODULE_LOAD_NEEDS_MB = 300
PROVIDER_HOST = re.compile(r"(^|\.)(openai\.com|anthropic\.com|googleapis\.com|azure\.com|cognitive\.microsoft\.com|amazonaws\.com|cohere\.ai|mistral\.ai)$", re.I)
TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})")
ACCESS = re.compile(r'(\S+):\d+ - "(\w+) (\S+) HTTP/[\d.]+" (\d+)')
STARTED = re.compile(r"Uvicorn running on|Application startup complete")
# What the report shows of a command line, which can hold a literal key: the program, and LiteLLM's own options.
COMMAND_OPTIONS = ("--config", "-c", "--port", "--num_workers", "--host", "-m")
COMMAND_FLAGS = ("--run_gunicorn", "--run_hypercorn", "--detailed_debug", "--debug")
PLAIN_WORD = re.compile(r"^[A-Za-z0-9_./:-]{1,120}$")
USER_AGENT = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,30}")
LOGIN_IN_ADDRESS = re.compile(rb"[A-Za-z][A-Za-z0-9+.-]*://(\S*)@")
# A database password of "litellm" is common, and replacing that word everywhere would leave nothing to read.
NOT_SECRET_WORDS = (b"litellm", b"postgres", b"postgresql", b"python", b"python3", b"radware", b"gateway", b"localhost", b"docker", b"openai", b"config", b"default", b"models")


def host_of(url):
    try:
        parsed = urllib.parse.urlparse(url if "://" in str(url) else f"//{url}")
        return (parsed.hostname or "") + (f":{parsed.port}" if parsed.port else "")
    except ValueError:
        return ""


def resolved(value):
    """A setting's real value: LiteLLM's os.environ/NAME form is read from the gateway's environment."""
    text = "" if value is None else str(value)
    if text.startswith("os.environ/"):
        return os.environ.get(text.split("/", 1)[1], "")
    return text


def load_config_merged(path):
    """The config with its includes, the way LiteLLM merges them."""
    config = load_yaml(path)
    if not isinstance(config, dict):
        return {}
    for item in config.get("include") or []:
        included = str(item) if str(item).startswith("/") else os.path.join(os.path.dirname(path), str(item))
        try:
            extra = load_yaml(included)
        except Exception:
            continue
        for name, value in (extra or {}).items():
            if isinstance(value, list) and isinstance(config.get(name), list):
                config[name] = config[name] + value
            elif name not in config:
                config[name] = value
    return config


def truthy(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def describe_setting(name, value):
    if value is None:
        return "null"
    if SECRET_WORD.search(str(name)):
        return "set"
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(sorted(str(k) for k in value)) + "}"
    if isinstance(value, list):
        return f"list of {len(value)}"
    return str(value) if str(name) in SAFE_STRING_SETTINGS else "set"


def model_hosts(provider, target, params):
    """Where calls for this model go, so reaching them can be tested. Names only, nothing is sent to them here."""
    hosts = []
    base = resolved(params.get("api_base") or params.get("base_url"))
    if base:
        hosts.append(("http://" if base.lower().startswith("http://") else "") + host_of(base))
    elif provider == "vertex_ai":
        location = resolved(params.get("vertex_location")) or os.environ.get("VERTEXAI_LOCATION", "")
        if location and location != "global":
            hosts.append(f"{location}-aiplatform.googleapis.com")
        hosts.extend(PROVIDER_HOSTS["vertex_ai"])
    elif provider in PROVIDER_HOSTS:
        hosts.extend(PROVIDER_HOSTS[provider])
    elif provider == "azure" and os.environ.get("AZURE_API_BASE"):
        hosts.append(host_of(os.environ["AZURE_API_BASE"]))
    return [host for host in hosts if host]


def cmd_config_summary(args):
    """The configuration's shape: which models go where, which settings exist. Never a copy of the file."""
    path = args[0]
    try:
        config = load_config_merged(path)
    except Exception as error:
        emit("parse_error", f"{type(error).__name__}"[:100])
        return
    hosts = set()
    for entry in config.get("model_list") or []:
        if not isinstance(entry, dict):
            continue
        params = entry.get("litellm_params") or {}
        target = str(params.get("model") or "")
        provider = target.split("/", 1)[0] if "/" in target else ""
        found = model_hosts(provider, target, params)
        hosts.update(found)
        emit("model", f"name={entry.get('model_name')} target={target} provider={provider or 'unknown'} hosts={','.join(found)} "
                      f"location={resolved(params.get('vertex_location'))} api_version={resolved(params.get('api_version'))} "
                      f"params={','.join(sorted(str(k) for k in params))}")
    for section in ("general_settings", "litellm_settings", "router_settings"):
        for name, value in sorted((config.get(section) or {}).items(), key=lambda item: str(item[0])):
            emit(section, f"{name}={describe_setting(name, value)}")
    for entry in config.get("guardrails") or []:
        if isinstance(entry, dict):
            params = entry.get("litellm_params") or {}
            emit("guardrail", f"name={entry.get('guardrail_name')} type={params.get('guardrail')} mode={params.get('mode')} default_on={params.get('default_on')}")
    for entry in (config.get("general_settings") or {}).get("pass_through_endpoints") or []:
        if isinstance(entry, dict):
            emit("pass_through", f"path={entry.get('path')} target={host_of(resolved(entry.get('target')))}")
    for name in sorted((config.get("mcp_servers") or {}) if isinstance(config.get("mcp_servers"), dict) else []):
        emit("mcp_server", name)
    emit("environment_variables", ",".join(sorted(str(k) for k in (config.get("environment_variables") or {}))))
    emit("includes", ",".join(str(i) for i in config.get("include") or []))
    emit("top_keys", ",".join(sorted(str(k) for k in config)))
    emit("provider_hosts", ",".join(sorted(hosts)))


def cmd_probe_readonly(args):
    """Like the installer's probe, without its write test: writable is asked of the system, not tried."""
    emit("python", sys.version.split()[0])
    emit("python_path", sys.executable)
    for package in ("litellm", "httpx", "fastapi", "starlette", "PyYAML", "prisma", "cryptography"):
        emit("pkg_" + package.lower(), package_version(package))
    emit("uid", os.getuid())
    emit("gid", os.getgid())
    emit("cwd", os.getcwd())
    emit("hostname", socket.gethostname())
    emit("tmp_writable", "yes" if os.access("/tmp", os.W_OK) else "no")
    for name in SAFE_ENV_VALUES:
        if os.environ.get(name):
            emit("env_" + name.lower(), os.environ[name])
    for name in PROXY_ENV:
        if os.environ.get(name):
            emit("env_" + name.lower(), strip_credentials(os.environ[name]))
    emit("has_master_key_env", "yes" if os.environ.get("LITELLM_MASTER_KEY") else "no")
    emit("has_database_url", "yes" if os.environ.get("DATABASE_URL") else "no")
    emit("has_bucket_config", "yes" if os.environ.get("LITELLM_CONFIG_BUCKET_NAME") else "no")
    emit("env_names", ",".join(sorted(name for name in os.environ)))


def known_values(paths):
    """Every value here that could be a secret, as bytes: secret-named settings of the environment and the configuration,
    and the login inside any address. They stay in this process."""
    found = set()

    def add(name, value):
        if SECRET_WORD.search(name) and name not in SAFE_STRING_SETTINGS:
            found.add(value)
        for login in LOGIN_IN_ADDRESS.findall(value):
            found.update((login, login.partition(b":")[2]))

    def walk(name, value):
        if isinstance(value, dict):
            for key, item in value.items():
                walk(str(key), item)
        elif isinstance(value, list):
            for item in value:
                walk(name, item)
        elif value is not None and not isinstance(value, (bool, int, float)):
            add(name, resolved(value).encode("utf-8", "surrogateescape"))

    for name, value in os.environb.items():
        add(name.decode("utf-8", "replace"), value)
    for path in paths:
        try:
            walk("", load_config_merged(path))
        except Exception:
            pass
    usable = set()
    for value in found:
        for line in [value] + value.splitlines():
            line = line.strip()
            if len(line) < 6 or line.lower() in NOT_SECRET_WORDS or (line.isdigit() and len(line) < 10) or (line.startswith(b"/") and os.path.exists(line)):
                continue
            usable.add(line)
    return usable


def written_forms(value):
    """The ways a value can appear in text."""
    forms = {value, urllib.parse.quote_from_bytes(value, safe=b"").encode(), urllib.parse.quote_from_bytes(value).encode()}
    for encoded in (base64.b64encode(value), base64.urlsafe_b64encode(value)):
        forms.update((encoded, encoded.rstrip(b"=")))
    try:
        forms.add(json.dumps(value.decode("utf-8")).strip('"').encode())
    except UnicodeDecodeError:
        pass
    return forms


def cmd_scrub(args):
    """stdin: the report as a tar. stdout: the same, with every known value of this gateway replaced in every file.
    The values stay in this process, so the machine that runs the pre-check never holds them."""
    values = known_values(args)
    forms = sorted({form for value in values for form in written_forms(value)}, key=len, reverse=True)
    places = 0
    source = tarfile.open(fileobj=sys.stdin.buffer, mode="r|")
    files = []
    for member in source:
        data = source.extractfile(member).read() if member.isfile() else None
        for form in forms if data is not None else ():
            places += data.count(form)
            data = data.replace(form, b"<redacted>")
        files.append((member, data))
    target = tarfile.open(fileobj=sys.stdout.buffer, mode="w|")
    for member, data in files:
        if data is None:
            target.addfile(member)
            continue
        if member.name.endswith("/REPORT.txt"):
            data += f"\nscrub_by_value                     {len(values)} known values, {places} places replaced\n".encode()
        member.size = len(data)
        target.addfile(member, io.BytesIO(data))
    target.close()
    sys.stdout.buffer.flush()


def memory_room_mb():
    """How much more this container can hold: what its limit leaves, or what the machine has available."""
    def number(path):
        try:
            with open(path, encoding="ascii") as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            return None

    def inactive(path, name):
        try:
            with open(path, encoding="ascii") as handle:
                return next((int(line.split()[1]) for line in handle if line.startswith(name + " ")), 0)
        except (OSError, ValueError, IndexError):
            return 0

    # The container's own folder too: with the host's cgroup namespace its limit is not at the top.
    folders = ["/sys/fs/cgroup"]
    try:
        with open("/proc/self/cgroup", encoding="ascii") as handle:
            folders.extend("/sys/fs/cgroup" + line.strip().split(":", 2)[2] for line in handle if line.startswith("0::") and line.strip() != "0::/")
    except (OSError, IndexError):
        pass
    room = []
    for folder in folders:
        limit, used = number(folder + "/memory.max"), number(folder + "/memory.current")
        if limit and used is not None and limit < 1 << 50:
            room.append((limit - used + inactive(folder + "/memory.stat", "inactive_file")) // 1048576)
    limit, used = number("/sys/fs/cgroup/memory/memory.limit_in_bytes"), number("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if limit and used is not None and limit < 1 << 50:
        room.append((limit - used + inactive("/sys/fs/cgroup/memory/memory.stat", "total_inactive_file")) // 1048576)
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            room.extend(int(line.split()[1]) // 1024 for line in handle if line.startswith("MemAvailable:"))
    except (OSError, ValueError, IndexError):
        pass
    return min(room) if room else None


def cmd_module_load(args):
    """stdin: the module, base64. Loads it in a separate process of the gateway's Python, without its shared files."""
    source = base64.b64decode(sys.stdin.read())
    room = memory_room_mb()
    if room is None or room < MODULE_LOAD_NEEDS_MB:
        emit("module_loaded", "skipped")
        emit("module_skip_reason", f"{room if room is not None else 'unknown'} MB free, about {MODULE_LOAD_NEEDS_MB} MB needed")
        return
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"  # importing LiteLLM otherwise fetches its price list from the internet
    try:
        module = types.ModuleType("radware_agentic_guardrail")
        module.__file__ = MODULE_NAME
        sys.modules["radware_agentic_guardrail"] = module
        exec(compile(source, MODULE_NAME, "exec"), module.__dict__)
        # This load test leaves nothing behind: no shared files, no diagnostics, and no change to any route.
        module._shared_verdict_dir = lambda: None
        module.RadwareAgenticGuardrail._log = lambda self, record: None
        guard = module.RadwareAgenticGuardrail(guardrail_name="radware-agentic", event_hook=["pre_call", "post_call"], default_on=True,
                                               allow_responses_websocket=True, allow_uninspected_routes=True, api_key="placeholder")
        from litellm.integrations.custom_guardrail import CustomGuardrail
        emit("module_loaded", "yes")
        emit("module_version", module.__version__)
        emit("is_custom_guardrail", isinstance(guard, CustomGuardrail))
        emit("module_load_peak_mb", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
    except BaseException as error:
        emit("module_loaded", "no")
        emit("module_error", f"{type(error).__name__}: {error}"[:600])
        emit_b64("module_traceback", traceback.format_exc())


def count_list(counter, limit=12):
    return ",".join(f"{name}={count}" for name, count in counter.most_common(limit))


def fetch_spend_rows(client, base, headers):
    """A small sample of the gateway's own call records, newest first. Only counts leave this function.
    The last day first, which asks the least of its database, and the last week if that day was empty."""
    now = datetime.datetime.now(datetime.timezone.utc)
    found = None
    for days in (1, 7):
        window = {"start_date": (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S"), "end_date": now.strftime("%Y-%m-%d %H:%M:%S")}
        query = urllib.parse.urlencode({**window, "page": 1, "page_size": 100})
        for path in ("/spend/logs/v2", "/spend/logs/ui"):
            status, data, _ = request_json(client, "GET", f"{base}{path}?{query}", headers)
            if status == 200 and isinstance(data, dict) and isinstance(data.get("data"), list):
                found = (data["data"], data.get("total"), path, days)
                break
        if found and found[0]:
            break
    return found or (None, None, "", 0)


def summarize_spend(rows, total, path, days):
    """Answers, from what really happened: do calls carry a user and a session, on which API, to which provider?"""
    emit("spend_source", path)
    emit("spend_window_days", days)
    emit("spend_total_in_window", total)
    emit("spend_sampled", len(rows))
    call_types, providers, routes, statuses, models, clients, hours = (collections.Counter() for _ in range(7))
    users, end_users, sessions = set(), set(), set()
    prompt_tokens = []
    # What the module would name as the user in the portal, in its own order. A master key's user is everybody's.
    identity_sources = collections.Counter()
    identities = set()
    identity_email = 0
    with_user = with_end_user = end_user_email = with_key_email = with_session = with_opencode = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        metadata = row.get("metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = {}
        metadata = metadata if isinstance(metadata, dict) else {}
        call_types[str(row.get("call_type"))] += 1
        providers[str(row.get("custom_llm_provider"))] += 1
        models[str(row.get("model_group") or row.get("model"))] += 1
        statuses[str(row.get("status"))] += 1
        route = metadata.get("user_api_key_request_route")
        if route:
            routes[str(route)] += 1
        # Who calls: the first word of its User-Agent, such as opencode or OpenAI.
        client = USER_AGENT.match(str(metadata.get("user_agent") or ""))
        if client:
            clients[client.group(0)] += 1
        started = str(row.get("startTime") or "")
        if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}", started):
            hours[started[11:13]] += 1
        if isinstance(row.get("prompt_tokens"), int):
            prompt_tokens.append(row["prompt_tokens"])
        key_user = "" if str(row.get("user") or "") in ("", "default_user_id") else str(row["user"])
        identity = next(((source, str(value)) for source, value in (("request", row.get("end_user")), ("key_email", metadata.get("user_api_key_user_email")),
                                                                     ("key_user", key_user), ("key_alias", metadata.get("user_api_key_alias"))) if value), None)
        if identity:
            identity_sources[identity[0]] += 1
            identities.add(identity[1])
            identity_email += 1 if EMAIL_SHAPE.match(identity[1]) else 0
        else:
            identity_sources["nobody"] += 1
        if row.get("user"):
            with_user += 1
            users.add(str(row["user"]))
        if row.get("end_user"):
            with_end_user += 1
            end_users.add(str(row["end_user"]))
            if EMAIL_SHAPE.match(str(row["end_user"])):
                end_user_email += 1
        if metadata.get("user_api_key_user_email"):
            with_key_email += 1
        if row.get("session_id"):
            with_session += 1
            sessions.add(str(row["session_id"]))
        if "x-opencode-session-id" in json.dumps(row, default=str).lower():
            with_opencode += 1
    emit("spend_call_types", count_list(call_types))
    emit("spend_providers", count_list(providers))
    emit("spend_models", count_list(models))
    emit("spend_routes", count_list(routes))
    emit("spend_clients", count_list(clients))
    emit("spend_calls_per_hour_utc", ",".join(f"{hour:02d}={hours.get(f'{hour:02d}', 0)}" for hour in range(24)))
    emit("spend_statuses", count_list(statuses))
    emit("spend_identity_sources", count_list(identity_sources))
    emit("spend_distinct_identities", len(identities))
    emit("spend_identity_is_email", identity_email)
    emit("spend_with_key_user", with_user)
    emit("spend_distinct_key_users", len(users))
    emit("spend_with_end_user", with_end_user)
    emit("spend_distinct_end_users", len(end_users))
    emit("spend_end_user_is_email", end_user_email)
    emit("spend_with_key_email", with_key_email)
    emit("spend_with_session", with_session)
    emit("spend_distinct_sessions", len(sessions))
    emit("spend_with_opencode_session_header", with_opencode)
    if prompt_tokens:
        prompt_tokens.sort()
        emit("spend_prompt_tokens_median", prompt_tokens[len(prompt_tokens) // 2])
        emit("spend_prompt_tokens_max", prompt_tokens[-1])


def cmd_gateway_facts(args):
    """stdin: a LiteLLM key, or an empty line. Read-only questions to the gateway, on its own port. No model is called."""
    port, config_path = args[0], (args + [""])[1]
    key, source = gateway_key(config_path, read_stdin_secret())
    emit("key_source", source)
    if not str(port).isdigit():
        emit("gateway_error", "the port is not a number")
        emit("result", "no_answer")
        return
    base = f"http://127.0.0.1:{port}"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with gateway_client(timeout=25.0) as client:
        try:
            status, data, _ = request_json(client, "GET", f"{base}/health/readiness", {})
            emit("readiness_status", status)
            # The key goes only to what answers as LiteLLM, on a port that was worked out from its command line.
            if not isinstance(data, dict) or not ("litellm_version" in data or ("status" in data and "db" in data)):
                emit("gateway_error", "what answers on this port does not look like LiteLLM")
                emit("result", "no_answer")
                return
            if isinstance(data, dict):
                emit("readiness", data.get("status"))
                emit("db", data.get("db"))
                emit("cache", data.get("cache"))
                emit("reported_version", data.get("litellm_version"))
                emit("callbacks", ",".join(str(c) for c in data.get("success_callbacks") or []))
        except Exception as error:
            emit("gateway_error", type(error).__name__)
            emit("result", "no_answer")
            return
        # Measured: with check_provider_endpoint on, a question about the models makes LiteLLM list a wildcard model's
        # provider. Then the models come from the configuration only, and the key is tested on the guardrails.
        try:
            asks_provider = truthy((load_config_merged(config_path).get("litellm_settings") or {}).get("check_provider_endpoint")) if config_path else False
        except Exception:
            asks_provider = True
        emit("models_from", "configuration only (check_provider_endpoint is on)" if asks_provider else "gateway")
        status, data, _ = request_json(client, "GET", f"{base}/guardrails/list" if asks_provider else f"{base}/model/info", headers)
        emit("models_status", status)
        if status != 200:
            emit("result", "no_key" if status in (400, 401, 403, 500) else "error")
            return
        emit("result", "ok")
        hosts = set()
        if isinstance(data, dict) and not asks_provider:
            emit("models_count", len(data.get("data") or []))
            for item in (data.get("data") or [])[:200]:
                params = item.get("litellm_params") or {}
                info = item.get("model_info") or {}
                target = str(params.get("model") or "")
                provider = str(info.get("litellm_provider") or (target.split("/", 1)[0] if "/" in target else "unknown"))
                found = model_hosts(provider, target, params)
                hosts.update(found)
                emit("model", f"name={item.get('model_name')} target={target} provider={provider} mode={info.get('mode')} "
                              f"hosts={','.join(found)} from_db={info.get('db_model')} tools={info.get('supports_function_calling')}")
        emit("provider_hosts", ",".join(sorted(hosts)))
        status, data, _ = request_json(client, "GET", f"{base}/guardrails/list", headers)
        if status == 200 and isinstance(data, dict):
            emit("guardrails", ",".join(str(g.get("guardrail_name")) for g in data.get("guardrails") or [] if isinstance(g, dict)))
        status, data, _ = request_json(client, "GET", f"{base}/user/list?page=1&page_size=1", headers)
        if status == 200 and isinstance(data, dict):
            emit("users_total", data.get("total"))
        status, data, _ = request_json(client, "GET", f"{base}/key/list?page=1&size=100&return_full_object=true", headers)
        if status == 200 and isinstance(data, dict):
            keys = [k for k in data.get("keys") or [] if isinstance(k, dict)]
            emit("keys_total", data.get("total_count"))
            emit("keys_with_user", sum(1 for k in keys if k.get("user_id")))
            emit("keys_with_email", sum(1 for k in keys if k.get("user_email") or (k.get("user") or {}).get("user_email")))
        try:
            rows, total, path, days = fetch_spend_rows(client, base, headers)
            if rows is not None:
                summarize_spend(rows, total, path, days)
            else:
                emit("spend_source", "not available")
        except Exception as error:
            emit("spend_source", f"not available ({type(error).__name__})")


def proxy_for(name, named):
    """The proxy this host is reached through: the one named on the command line, or the gateway's environment."""
    if named:
        return named
    found = urllib.request.getproxies_environment()
    if not found or urllib.request.proxy_bypass_environment(name, found):
        return ""
    return found.get("https") or found.get("all") or ""


def open_to(name, port, proxy, timeout=8):
    """A connection to this host, through the proxy when there is one, the way the gateway's own calls go."""
    if not proxy:
        return socket.create_connection((name, port), timeout=timeout)
    parsed = urllib.parse.urlparse(proxy)
    raw = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=timeout)
    request = [f"CONNECT {name}:{port} HTTP/1.1", f"Host: {name}:{port}"]
    if parsed.username:
        login = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}"
        request.append("Proxy-Authorization: Basic " + base64.b64encode(login.encode()).decode())
    raw.sendall(("\r\n".join(request) + "\r\n\r\n").encode())
    answer = raw.recv(4096).decode("latin-1").split("\r\n", 1)[0]
    if " 200 " not in f"{answer} ":
        raw.close()
        raise OSError(f"proxy answered {answer[:40]!r}")
    return raw


def who_signed(name, port, proxy):
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with open_to(name, port, proxy) as raw, context.wrap_socket(raw, server_hostname=name) as tls:
            binary = tls.getpeercert(True)
        try:
            from cryptography import x509
            return x509.load_der_x509_certificate(binary).issuer.rfc4514_string()
        except Exception:
            return "unknown"
    except Exception as error:
        return f"unavailable ({type(error).__name__})"


def trust_stores():
    """Where this gateway's Python can find trusted certificates: its default, what its environment names, and certifi."""
    yield ssl.create_default_context()
    for name in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE"):
        if os.environ.get(name):
            try:
                yield ssl.create_default_context(cafile=os.environ[name])
            except (OSError, ssl.SSLError):
                pass
    try:
        import certifi
        yield ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass


def probe_host(host, named_proxy):
    """Name, connection and TLS only, to learn who answers. Nothing else is sent."""
    plain = host.startswith("http://")
    name, _, port_text = host[len("http://"):].partition(":") if plain else host.partition(":")
    port = int(port_text) if port_text.isdigit() else (80 if plain else 443)
    parts = [f"host={host}"]
    proxy = proxy_for(name, named_proxy)
    if proxy:
        parts.append("via_proxy=yes")
        # Only a plain HTTP proxy is spoken to here: to another kind, a password would go out unprotected or fail.
        if urllib.parse.urlparse(proxy).scheme != "http":
            parts.append("tls_trusted=unknown(this kind of proxy is not tried here)")
            return " ".join(parts)
    else:
        try:
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(name, port, proto=socket.IPPROTO_TCP)})
            parts.append(f"dns={','.join(addresses[:3])}")
            if any(address.startswith("127.") or address == "::1" for address in addresses):
                parts.append("dns_answer_is_local=yes")
        except OSError as error:
            parts.append(f"dns=failed({type(error).__name__})")
            return " ".join(parts)
    started = time.monotonic()
    try:
        with open_to(name, port, proxy):
            parts.append(f"tcp_ms={int((time.monotonic() - started) * 1000)}")
    except OSError as error:
        parts.append(f"tcp=failed({type(error).__name__}: {error})"[:120] if proxy else f"tcp=failed({type(error).__name__})")
        return " ".join(parts)
    if plain:
        parts.append("tls=not used, plain HTTP")
        return " ".join(parts)
    parts.append(f"tls_issuer={who_signed(name, port, proxy)!r}")
    reason = ""
    for context in trust_stores():
        try:
            with open_to(name, port, proxy) as raw, context.wrap_socket(raw, server_hostname=name):
                parts.append("tls_trusted=yes")
                return " ".join(parts)
        except ssl.SSLError as error:
            reason = getattr(error, "reason", None) or type(error).__name__
        except OSError as error:
            parts.append(f"tls_trusted=unknown({type(error).__name__})")
            return " ".join(parts)
    parts.append(f"tls_trusted=no({reason})")
    return " ".join(parts)


def cmd_host_probe(args):
    """stdin: a proxy named on the command line, or an empty line."""
    named_proxy = read_stdin_secret()
    emit("proxy_in_gateway", strip_credentials(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""))
    for host in args:
        emit("reach", probe_host(host, named_proxy))


def cmd_traffic(args):
    """stdin: the gateway's log with timestamps. Paths, counts and hours only: no line of it is kept or printed."""
    started_at = args[0] if args else ""
    routes, statuses, hours, days = (collections.Counter() for _ in range(4))
    clients = set()
    lines = errors = requests = 0
    version = litellm_version()
    first_text = last_text = start_line = ""
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace").replace('\\"', '"')  # JSON_LOGS escapes the quotes
        lines += 1
        requests += 1 if REQUEST_LINE.search(line) else 0
        stamp = TIMESTAMP.match(line)
        if stamp:
            text = f"{stamp.group(1)}T{stamp.group(2)}:{stamp.group(3)}:{stamp.group(4)}"
            first_text = first_text or text
            last_text = text
            if not start_line and STARTED.search(line) and text[:19] >= started_at[:19]:
                start_line = text
        if " ERROR" in line or '"level": "ERROR"' in line or "Traceback" in line:
            errors += 1
        match = ACCESS.search(line)
        if not match:
            continue
        # 404 and 405: no such route here, so no traffic, as in the installer's own route report.
        kind = route_kind(match.group(3), version, True) if match.group(2) == "POST" and match.group(4) not in ("404", "405") else None
        if kind:
            routes[kind[0]] += 1
            statuses[f"{kind[0]} {match.group(4)}"] += 1
            clients.add(match.group(1))
            if stamp:
                hours[stamp.group(2)] += 1
                days[stamp.group(1)] += 1
    emit("log_lines", lines)
    emit("log_from", first_text)
    emit("log_to", last_text)
    emit("request_lines", requests)
    emit("error_lines", errors)
    emit("routes", count_list(routes, 20))
    emit("statuses", count_list(statuses, 30))
    emit("clients_distinct", len(clients))
    emit("calls_per_day", ",".join(f"{day}={days[day]}" for day in sorted(days)))
    if hours:
        emit("calls_per_hour_utc", ",".join(f"{hour:02d}={hours.get(f'{hour:02d}', 0)}" for hour in range(24)))
    if started_at and start_line:
        try:
            begin = datetime.datetime.strptime(started_at[:19], "%Y-%m-%dT%H:%M:%S")
            ready = datetime.datetime.strptime(start_line[:19], "%Y-%m-%dT%H:%M:%S")
            emit("start_seconds", int((ready - begin).total_seconds()))
        except ValueError:
            pass


def hide_env(item):
    """A 'NAME=value' or {'name','value'}: the value stays only for the few settings that explain a failure."""
    if isinstance(item, str):
        name, _, value = item.partition("=")
        return item if name in SAFE_ENV_VALUES or name in ("PATH", "HOME", "LANG", "PYTHONPATH", "VIRTUAL_ENV") else f"{name}={HIDDEN}"
    if isinstance(item, dict) and "value" in item and item.get("name") not in SAFE_ENV_VALUES:
        item = dict(item)
        item["value"] = HIDDEN
    return item


def as_words(words):
    if isinstance(words, str):
        return words.split()
    return [str(word) for word in words] if isinstance(words, list) else []


def shown_command(words):
    """A command line can hold a literal key: only the program and LiteLLM's own known options are shown."""
    shown, keep_next = [], False
    for index, word in enumerate(words):
        name, equals, value = word.partition("=")
        if word in COMMAND_OPTIONS:
            shown.append(word)
            keep_next = True
            continue
        if word in COMMAND_FLAGS or ((keep_next or index == 0) and PLAIN_WORD.match(word)) or (equals and name in COMMAND_OPTIONS and PLAIN_WORD.match(value)):
            shown.append(word)
        else:
            shown.append(HIDDEN)
        keep_next = False
    return shown


def hide_labels(labels):
    if not isinstance(labels, dict):
        return labels
    return {name: value if KEEP_LABEL.match(str(name)) else HIDDEN for name, value in labels.items() if not str(name).endswith("last-applied-configuration")}


def keep(source, names):
    return {name: source[name] for name in names if isinstance(source, dict) and name in source}


def cmd_sanitize_docker(args):
    """stdin: docker inspect output. Prints only the fields that explain a deployment: what a runtime adds never shows."""
    shown = []
    for item in json.load(sys.stdin):
        config, host, state = (item.get(part) or {} for part in ("Config", "HostConfig", "State"))
        network = item.get("NetworkSettings") or {}
        shown.append({
            **keep(item, ("Name", "Created", "Image", "RestartCount", "Driver", "Platform")),
            "Command": shown_command(as_words(config.get("Entrypoint")) + as_words(config.get("Cmd"))),
            "State": {**keep(state, ("Status", "Running", "Restarting", "OOMKilled", "ExitCode", "StartedAt")), "Health": (state.get("Health") or {}).get("Status")},
            "Config": {**keep(config, ("Image", "User", "WorkingDir", "ExposedPorts", "StopSignal", "StopTimeout", "Tty", "OpenStdin")),
                       "Env": [hide_env(entry) for entry in config.get("Env") or []],
                       "Labels": hide_labels(config.get("Labels")),
                       "Healthcheck": keep(config.get("Healthcheck") or {}, ("Interval", "Timeout", "Retries", "StartPeriod"))},
            "HostConfig": {**keep(host, ("NetworkMode", "RestartPolicy", "Memory", "MemorySwap", "MemoryReservation", "NanoCpus", "CpuShares", "CpuQuota", "PidsLimit",
                                         "ReadonlyRootfs", "Privileged", "CapAdd", "CapDrop", "SecurityOpt", "UsernsMode", "IpcMode", "PidMode", "Runtime", "PortBindings",
                                         "ExtraHosts", "Dns", "DnsSearch", "Init", "OomKillDisable", "Links", "VolumesFrom", "GroupAdd")),
                           "LogDriver": (host.get("LogConfig") or {}).get("Type")},
            "Mounts": [keep(mount, ("Type", "Name", "Source", "Destination", "Mode", "RW")) for mount in item.get("Mounts") or []],
            "Networks": sorted(network.get("Networks") or {}),
            "Ports": network.get("Ports"),
        })
    sys.stdout.write(json.dumps(shown, indent=1, sort_keys=True))


def shown_probe(probe):
    shown = keep(probe, ("initialDelaySeconds", "periodSeconds", "timeoutSeconds", "failureThreshold"))
    if isinstance(probe.get("httpGet"), dict):
        shown["httpGet"] = {"path": str(probe["httpGet"].get("path") or "").split("?")[0], "port": probe["httpGet"].get("port")}
    if "tcpSocket" in probe:
        shown["tcpSocket"] = probe["tcpSocket"]
    if "exec" in probe:
        shown["exec"] = HIDDEN
    return shown


def shown_container(container):
    shown = keep(container, ("name", "image", "imagePullPolicy", "ports", "resources", "volumeMounts", "securityContext", "workingDir", "envFrom"))
    shown["command"] = shown_command(as_words(container.get("command")) + as_words(container.get("args")))
    shown["env"] = [hide_env(entry) for entry in container.get("env") or []]
    for probe in ("livenessProbe", "readinessProbe", "startupProbe"):
        if isinstance(container.get(probe), dict):
            shown[probe] = shown_probe(container[probe])
    return shown


def shown_volume(volume):
    shown = {"name": volume.get("name"), "kinds": sorted(name for name in volume if name != "name")}
    for kind, field in (("configMap", "name"), ("secret", "secretName"), ("persistentVolumeClaim", "claimName"), ("hostPath", "path")):
        if isinstance(volume.get(kind), dict):
            shown[kind] = volume[kind].get(field)
    return shown


def cmd_sanitize_k8s(args):
    """stdin: a Kubernetes resource as JSON. Prints only the fields that explain a deployment."""
    data = json.load(sys.stdin)
    metadata, spec = data.get("metadata") or {}, data.get("spec") or {}
    template = spec.get("template") or {}
    pod = template.get("spec") or {}
    template_metadata = template.get("metadata") or {}
    sys.stdout.write(json.dumps({
        **keep(data, ("kind", "apiVersion")),
        "metadata": {**keep(metadata, ("name", "namespace", "generation")), "labels": hide_labels(metadata.get("labels")), "annotations": hide_labels(metadata.get("annotations"))},
        "spec": {**keep(spec, ("replicas", "strategy", "updateStrategy", "paused", "serviceName")),
                 "template": {"metadata": {"labels": hide_labels(template_metadata.get("labels")), "annotations": hide_labels(template_metadata.get("annotations"))},
                              "spec": {**keep(pod, ("serviceAccountName", "hostNetwork", "dnsPolicy", "runtimeClassName", "priorityClassName", "securityContext", "imagePullSecrets", "nodeSelector")),
                                       "containers": [shown_container(item) for item in pod.get("containers") or []],
                                       "initContainers": [shown_container(item) for item in pod.get("initContainers") or []],
                                       "volumes": [shown_volume(item) for item in pod.get("volumes") or []]}}},
        "status": keep(data.get("status") or {}, ("replicas", "readyReplicas", "availableReplicas", "updatedReplicas")),
    }, indent=1, sort_keys=True))


def cmd_unusual_options(args):
    """stdin: docker inspect output."""
    host = json.load(sys.stdin)[0].get("HostConfig") or {}
    emit("not_carried", ",".join(name for name in NOT_CARRIED if host.get(name)))
