"""Unit tests for installer/helper.py: the parts that decide what a customer's gateway gets started with.
No Docker and no LiteLLM needed. Run: python -m unittest discover -s tests -p "test_installer_helper.py"
"""
import copy
import importlib.util
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("radware_installer_helper", os.path.join(ROOT, "installer", "helper.py"))
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

WRAPPER = "/app/radware-litellm.yaml"
HOME = "/opt/radware-litellm"


def inspect_doc(**changes):
    doc = {
        "Id": "abcdef0123456789abcdef",
        "Name": "/gw",
        "Config": {"Hostname": "abcdef012345", "Image": "their/gw:1", "User": "", "WorkingDir": "/app", "Env": ["A=1", "LITELLM_MASTER_KEY=sk-secret-value"],
                   "Entrypoint": ["litellm"], "Cmd": ["--config", "/app/config.yaml", "--port", "4000"], "Labels": {"team": "ai", "com.docker.compose.project": "p"}},
        "HostConfig": {"Binds": ["/srv/config.yaml:/app/config.yaml:ro"], "NetworkMode": "gwnet", "PortBindings": {"4000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4000"}]},
                       "RestartPolicy": {"Name": "always", "MaximumRetryCount": 0}, "Memory": 2147483648, "ShmSize": 67108864},
        "NetworkSettings": {"Networks": {"gwnet": {"Aliases": ["gw", "abcdef012345"]}, "other": {}}},
        "Mounts": [{"Type": "bind", "Source": "/srv/config.yaml", "Destination": "/app/config.yaml", "RW": False}],
    }
    doc.update(changes)
    return doc


def values_after(args, flag):
    return [args[i + 1] for i, item in enumerate(args) if item == flag]


class ConfigArgument(unittest.TestCase):
    def test_every_way_of_passing_it(self):
        for argv, expected in ((["--config", "/a.yaml"], "/a.yaml"), (["--config=/a.yaml"], "/a.yaml"), (["-c", "/a.yaml"], "/a.yaml"),
                               (["--port", "1"], ""), ([], ""), (None, "")):
            self.assertEqual(helper.read_config_arg(argv), expected, argv)

    def test_shell_dash_c_is_not_the_config(self):
        self.assertEqual(helper.read_config_arg(["sh", "-c", "exec something"]), "")

    def test_inside_a_shell_command(self):
        argv = ["-c", "export A=1; exec litellm --config /a.yaml --port 4000"]
        self.assertEqual(helper.read_config_arg(argv), "/a.yaml")
        swapped = helper.swap_config_arg(argv, WRAPPER)
        self.assertIn(f"--config {WRAPPER} --port 4000", swapped[1])
        self.assertIn("export A=1", swapped[1])

    def test_facts(self):
        self.assertEqual(helper.resolve_gateway_args(["litellm"], ["--config", "c.yaml", "--port", "5"], {}, "/w")["path"], "/w/c.yaml")
        self.assertEqual(helper.resolve_gateway_args(["litellm"], ["--config", "/c.yaml", "--port", "5"], {}, "/w")["port"], "5")
        by_env = helper.resolve_gateway_args(["litellm"], [], {"CONFIG_FILE_PATH": "/e.yaml", "PORT": "7"}, "/w")
        self.assertEqual((by_env["where"], by_env["source"], by_env["path"], by_env["port"]), ("env", "env", "/e.yaml", "7"))
        self.assertEqual(helper.resolve_gateway_args([], [], {"LITELLM_CONFIG_BUCKET_NAME": "b"}, "/")["source"], "bucket")
        self.assertEqual(helper.resolve_gateway_args([], ["--num_workers", "3"], {}, "/")["workers"], "3")
        self.assertEqual(helper.resolve_gateway_args(["sh"], ["-c", "exec litellm --port 9"], {}, "/")["port"], "9")


class StartingAndRestoring(unittest.TestCase):
    def round_trip(self, entrypoint, cmd, env, where, config):
        new_entry, new_cmd, new_env = helper.new_argv(entrypoint, cmd, env, where, WRAPPER)
        self.assertIn(WRAPPER, " ".join(new_entry + new_cmd) + " ".join(new_env.values()))
        back = helper.restored_start(new_entry, new_cmd, new_env, config, WRAPPER)
        self.assertEqual(back, (entrypoint, cmd, env))

    def test_on_the_command(self):
        self.round_trip(["litellm"], ["--config", "/c.yaml", "--port", "4"], {"A": "1"}, "cmd", "/c.yaml")

    def test_equals_form(self):
        self.round_trip(["litellm"], ["--config=/c.yaml"], {}, "cmd", "/c.yaml")

    def test_on_the_entrypoint(self):
        self.round_trip(["litellm", "--config", "/c.yaml"], ["--port", "4"], {}, "entrypoint", "/c.yaml")

    def test_in_the_environment(self):
        self.round_trip(["litellm"], ["--port", "4"], {"CONFIG_FILE_PATH": "/c.yaml"}, "env", "/c.yaml")

    def test_no_config_at_all(self):
        self.round_trip(["litellm"], ["--port", "4"], {}, "none", "")

    def test_inside_a_shell_command(self):
        self.round_trip(["sh"], ["-c", "exec litellm --config /c.yaml --port 4"], {}, "cmd", "/c.yaml")

    def test_another_port_for_the_temporary_copy(self):
        _, cmd, _ = helper.new_argv(["litellm"], ["--config", "/c.yaml", "--port", "4"], {}, "cmd", WRAPPER, 5)
        self.assertEqual(cmd, ["--config", WRAPPER, "--port", "5"])
        _, cmd, _ = helper.new_argv(["litellm"], ["--config", "/c.yaml"], {}, "cmd", WRAPPER, 5)
        self.assertEqual(cmd, ["--config", WRAPPER, "--port", "5"])


class RunArguments(unittest.TestCase):
    def build(self, doc=None, **options):
        options.setdefault("wrapper_path", WRAPPER)
        options.setdefault("where", "cmd")
        return helper.run_args_from_inspect(doc or inspect_doc(), options)

    def test_faithful_copy(self):
        args, extra, _ = self.build(mounts=[f"{HOME}/key:/etc/radware-agentic:ro"], env_file="/tmp/e")
        self.assertEqual(args[:4], ["run", "-d", "--name", "gw"])
        self.assertEqual(values_after(args, "--network"), ["gwnet"])
        self.assertEqual(values_after(args, "--network-alias"), ["gw"][:0] or [])  # the name and the id are added by Docker itself
        self.assertEqual(values_after(args, "--publish"), ["127.0.0.1:4000:4000/tcp"])
        self.assertEqual(values_after(args, "--restart"), ["always"])
        self.assertEqual(values_after(args, "--memory"), ["2147483648"])
        self.assertEqual(sorted(values_after(args, "--volume")), sorted(["/srv/config.yaml:/app/config.yaml:ro", f"{HOME}/key:/etc/radware-agentic:ro"]))
        self.assertEqual(extra, ["other"])
        self.assertEqual(args[args.index("their/gw:1"):], ["their/gw:1", "--config", WRAPPER, "--port", "4000"])
        self.assertEqual(values_after(args, "--entrypoint"), ["litellm"])

    def test_secrets_stay_off_the_command_line(self):
        args, _, lines = self.build(env_file="/tmp/e")
        self.assertNotIn("sk-secret-value", " ".join(args))
        self.assertEqual(values_after(args, "--env-file"), ["/tmp/e"])
        self.assertIn("LITELLM_MASTER_KEY=sk-secret-value", lines)

    def test_a_value_an_env_file_cannot_hold(self):
        doc = inspect_doc()
        doc["Config"]["Env"] = ["PEM=line one\nline two", "OK=1", "SPACE=  padded "]
        args, _, lines = self.build(doc, env_file="/tmp/e")
        self.assertEqual(sorted(values_after(args, "--env")), sorted(["PEM=line one\nline two", "SPACE=  padded "]))
        self.assertEqual(lines, ["OK=1"])

    def test_temporary_copy(self):
        args, extra, _ = self.build(name="gw-radware-canary", canary=True)
        self.assertEqual(args[3], "gw-radware-canary")
        for flag in ("--publish", "--restart", "--network-alias", "--hostname"):
            self.assertEqual(values_after(args, flag), [], flag)
        self.assertNotIn("com.docker.compose.project=p", values_after(args, "--label"))
        self.assertIn("team=ai", values_after(args, "--label"))
        self.assertIn("--no-healthcheck", args)
        self.assertNotIn("--rm", args)  # its logs explain a failure
        self.assertEqual(extra, [])

    def test_private_selinux_label_is_not_taken_from_the_running_gateway(self):
        doc = inspect_doc()
        doc["HostConfig"]["Binds"] = ["/srv/conf:/app/conf:ro,Z", "/srv/data:/data:Z", "/srv/shared:/shared:z"]
        args, _, _ = self.build(doc, name="gw-radware-canary", canary=True)
        self.assertEqual(sorted(values_after(args, "--volume")), sorted(["/srv/conf:/app/conf:ro", "/srv/data:/data", "/srv/shared:/shared:z"]))
        self.assertIn("label=disable", values_after(args, "--security-opt"))
        # The real container keeps exactly what it had.
        args, _, _ = self.build(doc)
        self.assertEqual(sorted(values_after(args, "--volume")), sorted(["/srv/conf:/app/conf:ro,Z", "/srv/data:/data:Z", "/srv/shared:/shared:z"]))
        self.assertNotIn("label=disable", values_after(args, "--security-opt"))

    def test_podman_private_label_from_its_create_command(self):
        # podman reports a :Z mount as "rprivate,rbind" and keeps the :Z only in its create command (RHEL 9, podman 5.8).
        doc = inspect_doc()
        doc["HostConfig"]["Binds"] = ["/srv/conf:/app/conf:rprivate,rbind", "/srv/shared:/shared:rprivate,rbind"]
        doc["Config"]["CreateCommand"] = ["podman", "run", "-d", "--name", "gw", "-v", "/srv/conf:/app/conf:Z", "--volume=/srv/shared:/shared:z", "their/gw:1"]
        args, _, _ = self.build(doc, name="gw-radware-canary", canary=True)
        self.assertEqual(sorted(values_after(args, "--volume")), sorted(["/srv/conf:/app/conf:rprivate,rbind", "/srv/shared:/shared:rprivate,rbind"]))
        self.assertIn("label=disable", values_after(args, "--security-opt"))
        # The real container gets the :Z back, so it labels the folder for itself as the old one did.
        args, _, _ = self.build(doc)
        self.assertEqual(sorted(values_after(args, "--volume")), sorted(["/srv/conf:/app/conf:rprivate,rbind,Z", "/srv/shared:/shared:rprivate,rbind"]))
        self.assertNotIn("label=disable", values_after(args, "--security-opt"))
        # Docker keeps the option in Binds already: nothing is added twice.
        doc["HostConfig"]["Binds"] = ["/srv/conf:/app/conf:ro,Z"]
        args, _, _ = self.build(doc)
        self.assertEqual(values_after(args, "--volume"), ["/srv/conf:/app/conf:ro,Z"])

    def test_refresh_does_not_mount_twice(self):
        doc = inspect_doc()
        doc["HostConfig"]["Binds"].append(f"{HOME}/key:/etc/radware-agentic:ro")
        args, _, _ = self.build(doc, mounts=[f"{HOME}/key:/etc/radware-agentic:ro,z"])
        self.assertEqual(sorted(values_after(args, "--volume")), sorted(["/srv/config.yaml:/app/config.yaml:ro", f"{HOME}/key:/etc/radware-agentic:ro,z"]))

    def test_restore_from_the_running_container(self):
        doc = inspect_doc()
        doc["Config"]["Cmd"] = ["--config", WRAPPER, "--port", "4000"]
        doc["HostConfig"]["Binds"] += [f"{HOME}/key:/etc/radware-agentic:ro", f"{HOME}/runtime/m.py:/app/m.py:ro"]
        args, _, _ = helper.run_args_from_inspect(doc, {"restore": {"config_path": "/app/config.yaml", "wrapper_path": WRAPPER, "home": HOME}})
        self.assertEqual(values_after(args, "--volume"), ["/srv/config.yaml:/app/config.yaml:ro"])
        self.assertEqual(args[args.index("their/gw:1"):], ["their/gw:1", "--config", "/app/config.yaml", "--port", "4000"])

    def test_podman_defaults_are_not_passed_on(self):
        doc = inspect_doc()
        doc["HostConfig"].update(Runtime="oci", IpcMode="shareable", PidMode="private", UsernsMode="private", Ulimits=[{"Name": "RLIMIT_NOFILE", "Soft": 10, "Hard": 20}])
        args, _, _ = self.build(doc)
        for flag in ("--runtime", "--ipc", "--pid", "--userns"):
            self.assertEqual(values_after(args, flag), [], flag)
        self.assertEqual(values_after(args, "--ulimit"), ["nofile=10:20"])
        doc["HostConfig"].update(Runtime="kata", PidMode="host")
        args, _, _ = self.build(doc)
        self.assertEqual(values_after(args, "--runtime"), ["kata"])
        self.assertEqual(values_after(args, "--pid"), ["host"])

    def test_host_network_and_anonymous_volume(self):
        doc = inspect_doc()
        doc["HostConfig"]["NetworkMode"] = "host"
        doc["HostConfig"]["PortBindings"] = {}
        doc["NetworkSettings"]["Networks"] = {"host": {}}
        doc["Mounts"].append({"Type": "volume", "Name": "abc123", "Destination": "/data", "RW": True})
        args, extra, _ = self.build(doc)
        self.assertEqual(values_after(args, "--network"), ["host"])
        self.assertIn("abc123:/data", values_after(args, "--volume"))
        self.assertEqual(extra, [])

    def test_default_network_is_not_named(self):
        doc = inspect_doc()
        doc["HostConfig"]["NetworkMode"] = "default"
        doc["NetworkSettings"]["Networks"] = {"bridge": {}}
        args, _, _ = self.build(doc)
        self.assertEqual(values_after(args, "--network"), [])


def apply_patch(document, patch):
    """Enough of RFC 6902 to run the patches through."""
    document = copy.deepcopy(document)
    for operation in patch:
        parts = operation["path"].split("/")[1:]
        target = document
        for part in parts[:-1]:
            target = target[int(part)] if isinstance(target, list) else target[part]
        last = parts[-1]
        if isinstance(target, list):
            if operation["op"] == "remove":
                del target[int(last)]
            elif last == "-":
                target.append(operation["value"])
            elif operation["op"] == "add":
                target.insert(int(last), operation["value"])
            else:
                target[int(last)] = operation["value"]
        elif operation["op"] == "remove":
            del target[last]
        else:
            target[last] = operation["value"]
    return document


def deployment(container=None, volumes=True, metadata=True):
    item = {"name": "litellm", "image": "their/gw:1", "args": ["--config", "/etc/litellm/config.yaml", "--port", "4000"],
            "env": [{"name": "A", "value": "1"}], "volumeMounts": [{"name": "cfg", "mountPath": "/etc/litellm"}]}
    item.update(container or {})
    template = {"spec": {"containers": [item, {"name": "sidecar", "image": "x"}], **({"volumes": [{"name": "cfg", "configMap": {"name": "c"}}]} if volumes else {})}}
    if metadata:
        template["metadata"] = {"labels": {"app": "x"}, "annotations": {"mine": "1"}}
    return {"metadata": {"name": "litellm"}, "spec": {"replicas": 2, "template": template}}


class KubernetesPatches(unittest.TestCase):
    def options(self, **more):
        base = {"container": "litellm", "secret": "radware-agentic-key", "key_dir": "/etc/radware-agentic", "files_configmap": "radware-agentic-files",
                "cfg_dir": "/etc/litellm", "where": "args", "wrapper_path": "/etc/litellm/radware-litellm.yaml", "files_hash": "abc"}
        base.update(more)
        return base

    def run_cmd(self, function, options, document):
        import contextlib
        import io
        import base64 as b64
        out = io.StringIO()
        original_stdin = helper.sys.stdin
        helper.sys.stdin = io.StringIO(json.dumps(document))
        try:
            with contextlib.redirect_stdout(out):
                function([json.dumps(options)])
        finally:
            helper.sys.stdin = original_stdin
        for line in out.getvalue().splitlines():
            key, _, value = line.partition("\t")
            if key == "patch":
                return json.loads(b64.b64decode(value))
        self.fail("no patch")

    def round_trip(self, original, where, config_path):
        options = self.options(where=where)
        patched = apply_patch(original, self.run_cmd(helper.cmd_k8s_patch, options, original))
        container = patched["spec"]["template"]["spec"]["containers"][0]
        self.assertTrue(any(m["mountPath"] == "/etc/radware-agentic" for m in container["volumeMounts"]))
        self.assertIn("/etc/litellm/radware-litellm.yaml", json.dumps(container))
        self.assertEqual(patched["spec"]["template"]["spec"]["containers"][1], original["spec"]["template"]["spec"]["containers"][1])
        undo = {"container": "litellm", "config_path": config_path, "wrapper_path": options["wrapper_path"]}
        back = apply_patch(patched, self.run_cmd(helper.cmd_k8s_unpatch, undo, patched))
        return patched, back

    def strip_empty(self, document):
        document = copy.deepcopy(document)
        return self._strip_empty(document)

    def _strip_empty(self, document):
        # An annotation map or a list the patch had to create stays behind empty, which Kubernetes treats as absent.
        document = copy.deepcopy(document)
        template = document["spec"]["template"]
        for key in ("annotations",):
            if template.get("metadata", {}).get(key) == {}:
                del template["metadata"][key]
        for holder, key in ((template["spec"], "volumes"), (template["spec"]["containers"][0], "volumeMounts")):
            if holder.get(key) == []:
                del holder[key]
        if template.get("metadata") == {}:
            del template["metadata"]
        return document

    def test_args(self):
        original = deployment()
        patched, back = self.round_trip(original, "args", "/etc/litellm/config.yaml")
        self.assertEqual(self.strip_empty(back), original)
        # The folder is a read-only ConfigMap mount, so both sets of files arrive through one projected volume.
        volume = patched["spec"]["template"]["spec"]["volumes"][0]
        self.assertEqual(volume, {"name": "cfg", "projected": {"sources": [{"configMap": {"name": "c"}}, {"configMap": {"name": "radware-agentic-files"}}]}})
        paths = [m["mountPath"] for m in patched["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]]
        self.assertEqual(sorted(paths), ["/etc/litellm", "/etc/radware-agentic"])

    def test_config_folder_from_a_secret_with_a_mode(self):
        original = deployment()
        original["spec"]["template"]["spec"]["volumes"][0] = {"name": "cfg", "secret": {"secretName": "s", "defaultMode": 420, "items": [{"key": "a", "path": "config.yaml"}]}}
        patched, back = self.round_trip(original, "args", "/etc/litellm/config.yaml")
        self.assertEqual(self.strip_empty(back), original)
        self.assertEqual(patched["spec"]["template"]["spec"]["volumes"][0]["projected"],
                         {"defaultMode": 420, "sources": [{"secret": {"name": "s", "items": [{"key": "a", "path": "config.yaml"}]}}, {"configMap": {"name": "radware-agentic-files"}}]})

    def test_config_folder_already_projected(self):
        original = deployment()
        original["spec"]["template"]["spec"]["volumes"][0] = {"name": "cfg", "projected": {"sources": [{"configMap": {"name": "c"}}]}}
        patched, back = self.round_trip(original, "args", "/etc/litellm/config.yaml")
        self.assertEqual(self.strip_empty(back), original)
        self.assertEqual(len(patched["spec"]["template"]["spec"]["volumes"][0]["projected"]["sources"]), 2)

    def test_single_file_mount_of_the_config(self):
        # The Helm chart's shape: the folder itself is not a volume, so files can be mounted beside the config.
        original = deployment({"volumeMounts": [{"name": "cfg", "mountPath": "/etc/litellm/config.yaml", "subPath": "config.yaml"}]})
        patched, back = self.round_trip(original, "args", "/etc/litellm/config.yaml")
        self.assertEqual(self.strip_empty(back), original)
        mounts = patched["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
        self.assertIn({"name": "radware-agentic-files", "mountPath": "/etc/litellm/radware-litellm.yaml", "subPath": "radware-litellm.yaml", "readOnly": True}, mounts)
        self.assertEqual(patched["spec"]["template"]["spec"]["volumes"][0], original["spec"]["template"]["spec"]["volumes"][0])

    def test_command(self):
        original = deployment({"command": ["litellm", "--config", "/etc/litellm/config.yaml"], "args": ["--port", "4000"]})
        _, back = self.round_trip(original, "command", "/etc/litellm/config.yaml")
        self.assertEqual(self.strip_empty(back), original)

    def test_env(self):
        original = deployment({"args": ["--port", "4000"], "env": [{"name": "CONFIG_FILE_PATH", "value": "/etc/litellm/config.yaml"}]})
        _, back = self.round_trip(original, "env", "/etc/litellm/config.yaml")
        self.assertEqual(self.strip_empty(back), original)

    def test_no_config_no_lists_no_metadata(self):
        original = deployment({"args": None, "volumeMounts": None, "env": None}, volumes=False, metadata=False)
        original["spec"]["template"]["spec"]["containers"][0] = {"name": "litellm", "image": "their/gw:1"}
        patched = apply_patch(original, self.run_cmd(helper.cmd_k8s_patch, self.options(where="none"), original))
        self.assertEqual(patched["spec"]["template"]["spec"]["containers"][0]["args"], ["--config", "/etc/litellm/radware-litellm.yaml"])

    def test_refresh_adds_nothing_twice(self):
        original = deployment()
        options = self.options()
        once = apply_patch(original, self.run_cmd(helper.cmd_k8s_patch, options, original))
        again = self.run_cmd(helper.cmd_k8s_patch, dict(options, files_hash="def"), once)
        twice = apply_patch(once, again)
        self.assertEqual(twice["spec"]["template"]["spec"]["volumes"], once["spec"]["template"]["spec"]["volumes"])
        self.assertEqual(twice["spec"]["template"]["spec"]["containers"][0]["volumeMounts"], once["spec"]["template"]["spec"]["containers"][0]["volumeMounts"])
        self.assertEqual(twice["spec"]["template"]["metadata"]["annotations"]["radware-agentic-files"], "def")

    def test_non_root_pod_can_read_the_key(self):
        original = deployment()
        original["spec"]["template"]["spec"]["securityContext"] = {"runAsUser": 1000, "fsGroup": 1000}
        patch = self.run_cmd(helper.cmd_k8s_patch, self.options(uid="1000"), original)
        secret = next(op["value"] for op in patch if op["path"].endswith("/volumes/-") and op["value"]["name"] == "radware-agentic-key")
        self.assertEqual(secret["secret"]["defaultMode"], 0o440)
        del original["spec"]["template"]["spec"]["securityContext"]
        patch = self.run_cmd(helper.cmd_k8s_patch, self.options(uid="1000"), original)
        secret = next(op["value"] for op in patch if op["path"].endswith("/volumes/-") and op["value"]["name"] == "radware-agentic-key")
        self.assertEqual(secret["secret"]["defaultMode"], 0o444)


class Inspect(unittest.TestCase):
    def test_podman_entrypoint_is_a_string(self):
        import io
        doc = inspect_doc()
        doc["Config"]["Entrypoint"] = "python -m litellm"
        original = helper.sys.stdin
        helper.sys.stdin = io.StringIO(json.dumps([doc]))
        try:
            info = helper.load_inspect()
        finally:
            helper.sys.stdin = original
        self.assertEqual(info["Config"]["Entrypoint"], ["python", "-m", "litellm"])

    def facts_of(self, doc):
        import contextlib
        import io
        out, original = io.StringIO(), helper.sys.stdin
        helper.sys.stdin = io.StringIO(json.dumps([doc]))
        try:
            with contextlib.redirect_stdout(out):
                helper.cmd_inspect_docker([])
        finally:
            helper.sys.stdin = original
        return dict(line.split("\t", 1) for line in out.getvalue().splitlines())

    def test_compose_files_relative_to_the_project_folder(self):
        # podman-compose writes the file names relative to the project folder, Docker Compose writes full paths.
        doc = inspect_doc()
        doc["Config"]["Labels"].update({"com.docker.compose.project.working_dir": "/srv/pc",
                                        "com.docker.compose.project.config_files": "docker-compose.yml,/etc/extra.yml"})
        self.assertEqual(self.facts_of(doc)["compose_files"], "/srv/pc/docker-compose.yml,/etc/extra.yml")
        doc["Config"]["Labels"]["com.docker.compose.project.config_files"] = "/srv/pc/compose.yaml"
        self.assertEqual(self.facts_of(doc)["compose_files"], "/srv/pc/compose.yaml")


class ErrorsAndText(unittest.TestCase):
    def test_classify(self):
        for text, kind in (("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", "tls"), ("[Errno -2] Name or service not known", "dns"),
                           ("Temporary failure in name resolution", "dns"), ("407 Proxy Authentication Required", "proxy_auth"),
                           ("Tunnel connection failed: 403", "proxy"), ("timed out", "timeout"), ("All connection attempts failed", "connect"), ("something else", "other")):
            self.assertEqual(helper.classify_http_error(Exception(text))[0], kind, text)

    def test_routes_are_classified(self):
        kind = helper.route_kind
        self.assertEqual(kind("/v1/chat/completions"), ("/v1/chat/completions", "inspected"))
        self.assertEqual(kind("/chat/completions?x=1"), ("/chat/completions", "inspected"))
        self.assertEqual(kind("/v1/messages"), ("/v1/messages", "inspected"))
        self.assertEqual(kind("/v1/responses"), ("/v1/responses", "inspected"))
        self.assertEqual(kind("/v1beta/models/gemini-2.0-flash%3AgenerateContent?key=secret"), ("/v1beta/models/*:generateContent", "inspected"))
        self.assertEqual(kind("/models/a/b:streamGenerateContent"), ("/models/*:streamGenerateContent", "inspected"))
        self.assertEqual(kind("/openai/deployments/prod-gpt/chat/completions"), ("/openai/deployments/*/chat/completions", "inspected"))
        self.assertEqual(kind("/vertex_ai/v1/projects/p/locations/l/publishers/google/models/g:generateContent"), ("/vertex_ai/*", "uncovered"))
        self.assertEqual(kind("/anthropic/v1/messages"), ("/anthropic/*", "prompt_only"))
        self.assertEqual(kind("/openai/v1/chat/completions"), ("/openai/*", "prompt_only"))
        self.assertEqual(kind("/v1beta/interactions"), ("/v1beta/interactions", "prompt_only"))
        self.assertEqual(kind("/v1/threads/t1/messages"), ("/v1/threads/*", "uncovered"))
        self.assertEqual(kind("/interactions"), ("/interactions", "prompt_only"))
        self.assertEqual(kind("/openai_passthrough/v1/responses"), ("/openai_passthrough/*", "prompt_only"))
        self.assertEqual(kind("/backend-api/codex/responses"), ("/backend-api/codex/*", "prompt_only"))
        self.assertEqual(kind("/cursor/chat/completions"), ("/cursor/chat/completions", "inspected"))
        self.assertEqual(kind("/cursor/v0/agents"), ("/cursor/*", "prompt_only"))
        self.assertEqual(kind("/my-server/mcp"), ("/*/mcp", "uncovered"))
        self.assertEqual(kind("/toolset/one/mcp"), ("/*/mcp", "uncovered"))
        self.assertEqual(kind("/azure/v1/batches"), ("/*/batches", "uncovered"))
        self.assertEqual(kind("/v1/rag/query"), ("/v1/rag/*", "uncovered"))
        self.assertEqual(kind("/queue/chat/completions"), ("/queue/*", "uncovered"))
        for quiet in ("/v1/embeddings", "/embeddings", "/openai/deployments/x/embeddings", "/v1/messages/count_tokens",
                      "/v1beta/models/g:countTokens", "/key/generate", "/health/liveliness", "/v1/models"):
            self.assertIsNone(kind(quiet), quiet)

    def test_routes_depend_on_the_version(self):
        self.assertEqual(helper.route_kind("/v1beta/models/g:generateContent", (1, 83, 9), False), ("/v1beta/models/*:generateContent", "closed"))
        self.assertEqual(helper.route_kind("/v1/messages", (1, 74, 9)), ("/v1/messages", "prompt_only"))
        self.assertEqual(helper.route_kind("/v1/messages", (1, 79, 0)), ("/v1/messages", "inspected"))
        self.assertEqual(helper.route_kind("/v1beta/models/g:generateContent", (1, 74, 9)), ("/v1beta/models/*:generateContent", "inspected"))
        self.assertEqual(helper.route_kind("/v1beta/models/g:streamGenerateContent", (1, 74, 9)), ("/v1beta/models/*:streamGenerateContent", "prompt_only"))
        # A customer's report: their Responses calls on /openai/v1/responses. Fully checked from 1.98 (route-matrix 2026-11-05);
        # on 1.83.9 and 1.90.1 a non-streamed tool call there reached the caller.
        self.assertEqual(helper.route_kind("/openai/v1/responses", (1, 104, 0)), ("/openai/v1/responses", "inspected"))
        self.assertEqual(helper.route_kind("/openai/v1/responses", (1, 98, 0)), ("/openai/v1/responses", "inspected"))
        self.assertEqual(helper.route_kind("/openai/v1/responses", (1, 90, 1)), ("/openai/*", "prompt_only"))
        self.assertEqual(helper.route_kind("/openai/v1/responses", (1, 79, 0)), ("/openai/*", "prompt_only"))
        self.assertEqual(helper.route_kind("/openai/v1/responses"), ("/openai/*", "prompt_only"))
        self.assertEqual(helper.route_kind("/openai/v1/chat/completions", (1, 104, 0)), ("/openai/*", "prompt_only"))

    def test_routes_in_log_hold_paths_and_counts_only(self):
        log = [
            'INFO:     10.0.0.1:1 - "POST /v1/chat/completions HTTP/1.1" 200 OK',
            'INFO:     10.0.0.1:1 - "POST /v1/chat/completions HTTP/1.1" 400 Bad Request',
            'INFO:     10.0.0.1:1 - "POST /v1beta/models/secret-model%3AgenerateContent?key=abc HTTP/1.1" 200 OK',
            'INFO:     10.0.0.1:1 - "POST /anthropic/v1/messages HTTP/1.1" 200 OK',
            'INFO:     10.0.0.1:1 - "GET /v1/models HTTP/1.1" 200 OK',
            'INFO:     10.0.0.1:1 - "POST /v1beta/models/x%3AstreamGenerateContent HTTP/1.1" 404 Not Found',
            'INFO:     10.0.0.1:1 - "WebSocket /v1/responses" 403',
            'INFO:     10.0.0.1:1 - "WebSocket /v1/realtime" [accepted]',
            'some other line with /v1/messages in it',
        ]
        found = helper.routes_in_log(log)
        self.assertEqual(found["inspected"], {"/v1/chat/completions": 2, "/v1beta/models/*:generateContent": 1})
        self.assertEqual(found["prompt_only"], {"/anthropic/*": 1})
        self.assertEqual(found["uncovered"], {"WebSocket /v1/realtime": 1})
        self.assertNotIn("secret-model", json.dumps(found))
        self.assertNotIn("abc", json.dumps(found))

    def test_credentials_are_stripped(self):
        self.assertEqual(helper.strip_credentials("http://u:p@proxy:8080"), "http://***@proxy:8080")
        self.assertEqual(helper.strip_credentials("http://proxy:8080"), "http://proxy:8080")
        self.assertEqual(helper.strip_credentials("http://u:p/a@b@proxy:8080"), "http://***@proxy:8080")
        self.assertEqual(helper.strip_credentials("u:p@proxy:8080"), "***@proxy:8080")

    def test_routes_in_a_json_log(self):
        log = [r'2026-11-03T01:36:48Z {"message": "172.17.0.1:33784 - \"POST /v1/chat/completions HTTP/1.1\" 200", "level": "INFO"}',
               r'2026-11-03T01:36:49Z {"message": "172.17.0.1:33784 - \"GET /health/readiness HTTP/1.1\" 200", "level": "INFO"}',
               'not a request line']
        counts = {"lines": 0, "requests": 0}
        found = helper.routes_in_log(log, counts=counts)
        self.assertEqual(found["inspected"], {"/v1/chat/completions": 1})
        self.assertEqual(counts, {"lines": 3, "requests": 2})

    def test_a_websocket_path_is_not_kept_unless_it_is_a_known_route(self):
        log = ['INFO: "WebSocket /v1/responses" 101', 'INFO: "WebSocket /realtime/some-token-value/x" 101']
        self.assertEqual(helper.routes_in_log(log)["uncovered"], {"WebSocket /v1/responses": 1, "WebSocket /*": 1})

    def test_event_id(self):
        self.assertEqual(helper.find_event_id("stopped. Event ID: Agent-One-1793536129-9uropp"), "Agent-One-1793536129-9uropp")
        self.assertEqual(helper.find_event_id("nothing"), "")


MOUNTS = ["/opt/radware-litellm/key:/etc/radware-agentic:ro",
          "/opt/radware-litellm/runtime/radware_agentic_guardrail.py:/app/radware_agentic_guardrail.py:ro"]
# Shaped like a vendor's config/docker-compose.local.yml from an on-premise install (lab copy).
LOCAL_YML = """services:
  litellm:
    environment:
      APP_BACKEND_URL: http://app-backend:8080
    labels:
      app.example.component: llm-gateway   # theirs
"""
CONFIG_YML = """model_list:
  - model_name: gpt
    litellm_params:
      model: azure/gpt
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
litellm_settings:
  callbacks: usage_hook.proxy_handler_instance
"""


def parse(text):
    import yaml
    return yaml.safe_load(text) or {}


class OwnLinesInTheirFiles(unittest.TestCase):
    """PERSIST-IN-1: the protection kept in the files a deployment keeps (2026-11-08)."""

    def round_trip(self, text, service="litellm"):
        added = helper.add_compose_mounts(text, service, MOUNTS)
        volumes = parse(added)["services"][service]["volumes"]
        self.assertEqual(volumes[-2:], MOUNTS)
        removed, count = helper.remove_compose_mounts(added, service, MOUNTS)
        self.assertGreater(count, 0)
        self.assertEqual(removed, text)
        return added

    def test_under_their_service(self):
        added = self.round_trip(LOCAL_YML)
        self.assertIn("labels:\n      app.example.component: llm-gateway   # theirs", added)
        self.assertTrue(all(line.endswith(helper.OWN_MARK) or line.strip() == helper.OWN_NOTE
                            for line in added.splitlines() if line not in LOCAL_YML.splitlines()))
        self.assertEqual(parse(added)["services"]["litellm"]["environment"], {"APP_BACKEND_URL": "http://app-backend:8080"})

    def test_after_their_own_volumes(self):
        text = "services:\n  litellm:\n    volumes:\n      - ./a:/a\n      - type: bind\n        source: ./b\n        target: /b\n    image: x\n"
        added = self.round_trip(text)
        self.assertEqual(parse(added)["services"]["litellm"]["volumes"][:2], ["./a:/a", {"type": "bind", "source": "./b", "target": "/b"}])

    def test_a_list_at_its_key_indent(self):
        self.round_trip("services:\n  litellm:\n    volumes:\n    - ./a:/a\n    image: x\n")

    def test_no_such_service_yet(self):
        added = self.round_trip("services:\n  db:\n    image: postgres\n")
        self.assertEqual(parse(added)["services"]["db"], {"image": "postgres"})

    def test_no_services_and_an_empty_file(self):
        self.round_trip("x-common: &c\n  restart: always\n")
        self.round_trip("")

    def test_windows_line_endings_stay(self):
        added = self.round_trip(LOCAL_YML.replace("\n", "\r\n"))
        self.assertNotIn("\n", added.replace("\r\n", ""))

    def test_adding_twice_gives_one_copy(self):
        once = helper.add_compose_mounts(LOCAL_YML, "litellm", MOUNTS)
        self.assertEqual(helper.add_compose_mounts(once, "litellm", MOUNTS), once)

    def test_written_on_one_line_is_left_alone(self):
        for text in ("services:\n  litellm:\n    volumes: [./a:/a]\n", "services:\n  litellm: {image: x}\n", "services: {}\n"):
            with self.assertRaises(helper.Unsupported):
                helper.add_compose_mounts(text, "litellm", MOUNTS)

    def test_something_already_at_our_target(self):
        with self.assertRaises(helper.Unsupported):
            helper.add_compose_mounts("services:\n  litellm:\n    volumes:\n      - ./x:/etc/radware-agentic\n", "litellm", MOUNTS)

    def test_their_later_volume_in_their_list_stays(self):
        added = helper.add_compose_mounts("services:\n  litellm:\n    volumes:\n      - ./a:/a\n", "litellm", MOUNTS)
        edited = added + "      - ./c:/c\n"
        removed, _ = helper.remove_compose_mounts(edited, "litellm", MOUNTS)
        self.assertEqual(parse(removed)["services"]["litellm"]["volumes"], ["./a:/a", "./c:/c"])

    def test_their_volume_under_our_key_stops_the_removal(self):
        added = helper.add_compose_mounts(LOCAL_YML, "litellm", MOUNTS)
        lines = added.splitlines()
        last_ours = max(i for i, line in enumerate(lines) if line.endswith(helper.OWN_MARK))
        lines.insert(last_ours + 1, "      - ./c:/c")
        with self.assertRaises(helper.Unsupported):
            helper.remove_compose_mounts("\n".join(lines) + "\n", "litellm", MOUNTS)

    def test_guardrail_at_the_end_of_their_config(self):
        added = helper.add_config_guardrail(CONFIG_YML)
        self.assertEqual(parse(added)["guardrails"], [helper.OWN_GUARDRAIL])
        self.assertTrue(added.startswith(CONFIG_YML))
        removed, count = helper.remove_config_guardrail(added)
        self.assertEqual((removed, count > 0), (CONFIG_YML, True))
        self.assertEqual(helper.add_config_guardrail(added), added)

    def test_guardrail_after_theirs(self):
        text = CONFIG_YML + "guardrails:\n  - guardrail_name: theirs\n    litellm_params:\n      guardrail: x.Y\n      mode: pre_call\nrouter_settings:\n  a: 1\n"
        added = helper.add_config_guardrail(text)
        self.assertEqual([g["guardrail_name"] for g in parse(added)["guardrails"]], ["theirs", "radware-agentic"])
        self.assertEqual(parse(added)["router_settings"], {"a": 1})
        self.assertEqual(helper.remove_config_guardrail(added)[0], text)

    def test_guardrail_cases_left_alone(self):
        for text in ("guardrails: []\n", "guardrails:\n  - guardrail_name: radware-agentic\n    litellm_params: {guardrail: x.Y}\n", "- a\n", "a:\n\tb: 1\n"):
            with self.assertRaises(helper.Unsupported):
                helper.add_config_guardrail(text)

    def test_nothing_to_remove(self):
        self.assertEqual(helper.remove_config_guardrail(CONFIG_YML), (CONFIG_YML, 0))
        self.assertEqual(helper.remove_compose_mounts(LOCAL_YML, "litellm", MOUNTS), (LOCAL_YML, 0))


class RadwareCallTests(unittest.TestCase):
    def test_the_key_check_sends_the_key_only_in_the_authorization_header(self):
        # 0.5.2: Radware counts a body ApiKey as its old API (2026-12).
        sent = {}

        class Client:
            def post(self, url, json=None, headers=None, **kw):
                sent.update(url=url, json=json, headers=headers)
                return "answer"

        self.assertEqual(helper.radware_call(Client(), "https://radware.example/", "sk-rdwr-k1", "p", "c"), "answer")
        self.assertEqual(sent["url"], "https://radware.example" + helper.DIGESTER_PATH)
        self.assertEqual(sent["headers"], {"Authorization": "Bearer sk-rdwr-k1"})
        self.assertNotIn("ApiKey", sent["json"])
        self.assertNotIn("sk-rdwr-k1", json.dumps(sent["json"]))


if __name__ == "__main__":
    unittest.main()
