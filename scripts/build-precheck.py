#!/usr/bin/env python3
"""Builds dist/radware-precheck.sh: the one read-only file customers run before the installation.

It takes the discovery code the installer itself uses, so the pre-check predicts what the installer will find, and
leaves everything else out: a function the shared code needs but this file does not define stops the build, and so
does any command that could change something. Usage: build-precheck.py [version]"""
import ast
import hashlib
import os
import re
import stat
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# From install.sh.in, unchanged.
SHARED_SHELL = ["sed_escape", "redact_script", "a_secret_is_in", "redact_stream", "explain_start_failure", "as_uid", "as_process", "python_in_container", "find_containers",
                "k8s_lacks_litellm", "k8s_pythons", "find_kubernetes", "find_processes", "find_gateway", "stop_if_restart_loop", "assert_gateway_is_stable", "load_gateway_facts",
                "compose_usable", "compose_matches_running", "proxy_candidates", "find_starting_unit", "unit_starts_gateway"]
# The installer's support file holds log lines, and this report never does.
SHARED_WORDING = [('log_block "$text"', ":"), ("See the gateway log lines in the support file.", "Its own log on this machine says why."),
                  ("Please send the support file to Radware.", "Please send this report to Radware.")]
# From helper.py, with what they use.
SHARED_PYTHON = ["cmd_inspect_docker", "cmd_inspect_k8s", "cmd_config_info", "cmd_net", "cmd_routes"]
# The shared code asks for "probe" and "module-check": here they are the versions that write nothing.
COMMANDS = {"probe": "cmd_probe_readonly", "scrub": "cmd_scrub", "inspect-docker": "cmd_inspect_docker",
            "inspect-k8s": "cmd_inspect_k8s", "config-info": "cmd_config_info", "config-summary": "cmd_config_summary",
            "module-check": "cmd_module_load", "gateway-facts": "cmd_gateway_facts", "net": "cmd_net", "host-probe": "cmd_host_probe",
            "routes": "cmd_routes", "traffic": "cmd_traffic", "sanitize-docker": "cmd_sanitize_docker", "sanitize-k8s": "cmd_sanitize_k8s",
            "unusual-options": "cmd_unusual_options"}
# Words that must never appear in this file's own code, outside the Radware module it carries for the load test.
# "--dry-run up" only reports what up would do; the shared code runs it only where Compose lists --dry-run.
FORBIDDEN = [r"\btouch\b", r"\bsudo -E\b", r"\bdocker run\b", r"\$CTR\" (run|rm|stop|start|restart|create|cp|rename|update)\b",
             r"\bcompose(?![^\n]*--dry-run up)[^\n]* up\b", r"\bkubectl[^\n]* (apply|patch|delete|create|replace|rollout)\b", r"\bKUBECTL[^\n]* (apply|patch|delete|create|replace|rollout)\b",
             r"\bhelm (upgrade|install|uninstall)\b", r"\bsystemctl (daemon-reload|restart|start|stop|enable|disable)\b",
             r"chat/completions\"", r"\bcmd_baseline\b", r"\bcmd_gateway_test\b", r"\bcmd_verdict\b", r"\bcmd_put_file\b", r"\bk8s_patch\b",
             r"\bTEST_PROMPT\b", r"\bBENIGN_PROMPT\b"]


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8", newline="") as handle:
        return handle.read().replace("\r\n", "\n")


def shell_functions(text):
    """{name: source} for the functions of a script written with 'name(){' at the start of a line."""
    found = {}
    for match in re.finditer(r"^([a-z_][a-z0-9_]*)\(\)\{(.*)$", text, re.M):
        name = match.group(1)
        if match.group(2).rstrip().endswith("}") and not match.group(2).rstrip().endswith("{ }"):
            end = match.end()
        else:
            closing = text.find("\n}", match.end())
            if closing < 0:
                raise SystemExit(f"no end for {name}")
            end = closing + 2
        found[name] = text[match.start():end]
    return found


def python_closure(source, roots, defined_elsewhere):
    """The imports of helper.py and the top-level definitions the roots need, in their original order."""
    tree = ast.parse(source)
    tops, keep, pending = {}, set(), list(roots)
    imports = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif isinstance(node, ast.FunctionDef):
            tops[node.name] = node
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            tops[node.targets[0].id] = node
    while pending:
        name = pending.pop()
        if name in keep or name not in tops or name in defined_elsewhere:
            continue
        keep.add(name)
        pending.extend(child.id for child in ast.walk(tops[name]) if isinstance(child, ast.Name))
    lines = source.splitlines()
    chosen = [node for node in tree.body if (isinstance(node, ast.FunctionDef) and node.name in keep)
              or (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in keep)]
    parts = ["\n".join(lines[node.lineno - 1:node.end_lineno]) for node in imports + chosen]
    return "\n\n".join(parts), keep


def build_helper():
    source = read("installer", "helper.py")
    own = read("installer", "precheck_helper.py")
    own_tree = ast.parse(own)
    own_names = {node.name for node in own_tree.body if isinstance(node, ast.FunctionDef)}
    own_names |= {node.targets[0].id for node in own_tree.body if isinstance(node, ast.Assign)}
    needed = [child.id for child in ast.walk(own_tree) if isinstance(child, ast.Name)]
    extracted, _ = python_closure(source, SHARED_PYTHON + needed + ["emit", "emit_b64", "load_environ_from_pid"], own_names)
    commands = ",\n".join(f'    "{name}": {function}' for name, function in COMMANDS.items())
    main_start = source.index("def main():")
    main_end = source.index('if __name__ == "__main__":')
    return f'"""The pre-check\'s helper: runs with the gateway\'s own Python, reads and counts. Output is key<TAB>value lines."""\n{extracted}\n\n\n{own}\n\nCOMMANDS = {{\n{commands},\n}}\n\n\n{source[main_start:main_end]}{source[main_end:]}'


def main():
    template = read("installer", "precheck.sh.in")
    installer = read("installer", "install.sh.in")
    module = read("litellm", "radware_agentic_guardrail.py")
    helper = build_helper()
    compile(helper, "precheck-helper", "exec")
    all_functions = shell_functions(installer)
    own_functions = shell_functions(template)
    missing = [name for name in SHARED_SHELL if name not in all_functions]
    if missing:
        raise SystemExit(f"not in install.sh.in: {missing}")
    shared = "\n\n".join(all_functions[name] for name in SHARED_SHELL)
    for old, new in SHARED_WORDING:
        shared = shared.replace(old, new)
    if '"$CTR" logs' in shared.replace('text="$("$CTR" logs --tail 40 "$GW_ID" 2>&1 || true)"', ""):
        raise SystemExit("the shared code reads the gateway's log in a new place: check that no line of it reaches the report")
    # Nothing here may reach a function of the installer that was left out.
    usable = set(SHARED_SHELL) | set(own_functions)
    without_text = re.sub(r'"[^"\n]*"', '""', shared)
    for name in all_functions:
        if name not in usable and re.search(rf"(?:^|[;&|(!{{]|\bthen\b|\bdo\b|\belse\b)[ \t]*{re.escape(name)}(?:[ \t;]|$)", without_text, re.M):
            raise SystemExit(f"the shared code calls {name}, which the pre-check does not have")
    version = sys.argv[1] if len(sys.argv) > 1 else re.search(r'__version__ = "([^"]+)"', module).group(1)
    own_code = template.replace("@@SHARED_FUNCTIONS@@", shared)
    code_to_check = "\n".join(line for line in (own_code + "\n" + helper).splitlines() if not line.lstrip().startswith("#"))
    for pattern in FORBIDDEN:
        hit = re.search(pattern, code_to_check)
        if hit:
            raise SystemExit(f"the pre-check must not contain {pattern!r}: {hit.group(0)!r}")
    for marker in ("RADWARE_HELPER_END", "RADWARE_MODULE_END"):
        if marker in helper or marker in module:
            raise SystemExit(f"{marker} appears inside an embedded file")
    for name, data in (("template", template), ("helper", helper), ("module", module)):
        if "\u2014" in data or "\u2013" in data:
            raise SystemExit(f"{name} contains a long dash; use a normal hyphen")
    text = own_code.replace("@@VERSION@@", version).replace("@@HELPER@@", helper).replace("@@MODULE@@", module.rstrip("\n"))
    dist = os.path.join(ROOT, "dist")
    os.makedirs(dist, exist_ok=True)
    target = os.path.join(dist, "radware-precheck.sh")
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.chmod(target, os.stat(target).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with open(target + ".sha256", "w", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{digest}  radware-precheck.sh\n")
    print(f"dist/radware-precheck.sh version {version}, {len(text)} bytes, sha256 {digest}")


main()
