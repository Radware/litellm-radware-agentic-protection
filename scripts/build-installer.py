#!/usr/bin/env python3
"""Builds the one file customers receive: dist/install.sh, with the helper and the module inside it,
plus dist/SHA256SUMS. Usage: build-installer.py [version]"""
import base64
import hashlib
import os
import re
import stat
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_bytes(*parts):
    with open(os.path.join(ROOT, *parts), "rb") as handle:
        return handle.read().replace(b"\r\n", b"\n")


module = read_bytes("litellm", "radware_agentic_guardrail.py")
helper = read_bytes("installer", "helper.py")
template = read_bytes("installer", "install.sh.in").decode("utf-8")
module_version = re.search(rb'__version__ = "([^"]+)"', module).group(1).decode()
version = sys.argv[1] if len(sys.argv) > 1 else module_version

for name, data in (("module", module), ("helper", helper), ("template", template.encode("utf-8"))):
    bad = [dash for dash in ("\u2014", "\u2013") if dash in data.decode("utf-8")]
    if bad:
        raise SystemExit(f"{name} contains a long dash; use a normal hyphen")

replacements = {
    "@@VERSION@@": version,
    "@@MODULE_SHA@@": hashlib.sha256(module).hexdigest(),
    "@@HELPER_B64@@": base64.b64encode(helper).decode(),
    "@@MODULE_B64@@": base64.b64encode(module).decode(),
}
for marker, value in replacements.items():
    if template.count(marker) != 1:
        raise SystemExit(f"expected {marker} once in install.sh.in")
    template = template.replace(marker, value)

dist = os.path.join(ROOT, "dist")
os.makedirs(dist, exist_ok=True)
target = os.path.join(dist, "install.sh")
with open(target, "w", encoding="utf-8", newline="\n") as handle:
    handle.write(template)
os.chmod(target, os.stat(target).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
digest = hashlib.sha256(template.encode("utf-8")).hexdigest()
with open(os.path.join(dist, "SHA256SUMS"), "w", encoding="utf-8", newline="\n") as handle:
    handle.write(f"{digest}  install.sh\n")
print(f"dist/install.sh version {version}, {len(template)} bytes, sha256 {digest}")
