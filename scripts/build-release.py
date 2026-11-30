#!/usr/bin/env python3
"""Builds every file of a release into dist/ and one SHA256SUMS for all of them.

    python3 scripts/build-release.py [version]

dist/install.sh             the installer, with the module and its helper inside
dist/radware-precheck.sh    the read-only pre-check
dist/radware_agentic_guardrail.py, dist/settings.json, dist/set-key.sh   the hand-made kit
dist/SHA256SUMS             sha256sum -c SHA256SUMS --ignore-missing checks whichever files were downloaded
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")


def main() -> None:
    module = os.path.join(ROOT, "litellm", "radware_agentic_guardrail.py")
    with open(module, encoding="utf-8") as handle:
        module_version = re.search(r'__version__ = "([^"]+)"', handle.read()).group(1)
    version = sys.argv[1] if len(sys.argv) > 1 else module_version
    if version != module_version:
        raise SystemExit(f"version {version} differs from the module's __version__ {module_version}")
    shutil.rmtree(DIST, ignore_errors=True)
    for builder in ("build-installer.py", "build-precheck.py"):
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", builder), version], check=True)
    for extra in ("SHA256SUMS", "radware-precheck.sh.sha256"):  # replaced by the one SHA256SUMS below
        path = os.path.join(DIST, extra)
        if os.path.exists(path):
            os.remove(path)
    for source in (module, os.path.join(ROOT, "manual", "settings.json"), os.path.join(ROOT, "manual", "set-key.sh")):
        with open(source, "rb") as handle:
            data = handle.read().replace(b"\r\n", b"\n")
        with open(os.path.join(DIST, os.path.basename(source)), "wb") as handle:
            handle.write(data)
    os.chmod(os.path.join(DIST, "set-key.sh"), 0o755)
    lines = []
    for name in sorted(os.listdir(DIST)):
        with open(os.path.join(DIST, name), "rb") as handle:
            lines.append(f"{hashlib.sha256(handle.read()).hexdigest()}  {name}\n")
    with open(os.path.join(DIST, "SHA256SUMS"), "w", encoding="utf-8", newline="\n") as handle:
        handle.writelines(lines)
    print(f"release {version}:")
    print("".join(lines), end="")


if __name__ == "__main__":
    main()
