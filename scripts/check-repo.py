#!/usr/bin/env python3
"""Repository hygiene, run by CI on every push: what must never be published.

- no long dashes (normal hyphens only, house style);
- no Windows line endings in text files;
- no Radware or provider keys;
- no private addresses, customer or person names from internal work;
- every shell script parses (bash -n), and the version is the same everywhere.
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEXT = (".py", ".sh", ".in", ".md", ".yaml", ".yml", ".json", ".txt", ".toml", ".cfg", "")
SKIP_DIRS = {".git", "dist", "__pycache__", ".venv", "node_modules"}
KEYS = re.compile(r"sk-rdwr-[A-Za-z0-9]{8,}|sk-proj-[A-Za-z0-9]{8,}|AIza[0-9A-Za-z_\-]{20,}")
PRIVATE = re.compile(r"\b10\.210\.\d+\.\d+\b|\b10\.247\.\d+\.\d+\b")
# Internal names that have no place in the public repository (lower case; matched as words).
NAMES = ("bynet", "script.it", "scriptit", "yuri", "lior shkiller", "seanr@", "sean-out-of-path", "sean-in-path",
         "sean_demo_agentic", "radware-virtual-machine")
ALLOWED_KEY_EXAMPLES = ("sk-rdwr-...", "sk-rdwr-mock")


def files():
    for base, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in names:
            path = os.path.join(base, name)
            if os.path.splitext(name)[1].lower() in TEXT and not name.endswith((".docx", ".pdf")):
                yield path


def main() -> int:
    problems = []
    for path in files():
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        with open(path, "rb") as handle:
            data = handle.read()
        if b"\r\n" in data:
            problems.append(f"{rel}: Windows line endings")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if rel == "scripts/check-repo.py":
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if "—" in line or "–" in line:
                problems.append(f"{rel}:{number}: long dash, use a normal hyphen")
            for match in KEYS.finditer(line):
                if not match.group(0).startswith(ALLOWED_KEY_EXAMPLES):
                    problems.append(f"{rel}:{number}: looks like a real key")
            if PRIVATE.search(line):
                problems.append(f"{rel}:{number}: private lab address")
            if rel.endswith(".md") and "@@" in line:
                problems.append(f"{rel}:{number}: an unfilled placeholder (@@)")
            lower = line.lower()
            for name in NAMES:
                if re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", lower):
                    problems.append(f"{rel}:{number}: internal name '{name}'")
    for script in ("manual/set-key.sh", "installer/install.sh.in", "installer/precheck.sh.in"):
        result = subprocess.run(["bash", "-n", os.path.join(ROOT, script)], capture_output=True, text=True)
        if result.returncode:
            problems.append(f"{script}: bash -n failed: {result.stderr.strip()[:200]}")
    with open(os.path.join(ROOT, "litellm", "radware_agentic_guardrail.py"), encoding="utf-8") as handle:
        version = re.search(r'__version__ = "([^"]+)"', handle.read()).group(1)
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as handle:
        if f"## [{version}]" not in handle.read():
            problems.append(f"CHANGELOG.md has no section for {version}")
    for problem in problems:
        print(problem)
    print(f"check-repo: {len(problems)} problem(s), version {version}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
