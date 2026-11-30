#!/usr/bin/env python3
"""A stand-in for the Radware digester, for failure tests the real service cannot produce on demand
(not shipped). The behaviour comes from a file, so a test can change it between runs.

    /tmp/mock-radware-mode, or /tmp/mock-radware-mode-<port> for one instance, holds one of:
      block            blocks prompts with a test card, allows the rest (a normal service)
      allow            never blocks (a policy with the guardrails off)
      401, 500         that HTTP status, always
      garbage          200 with a body that is not JSON
      key-check-only   blocks only the installer's own key check: a gateway that looks fine but is not
      allow-after:N    blocks the first N gateway prompts with a test card, then allows
      block-tools      blocks every tool call and the prompts with a test card
      allow-google     blocks a test card, except in the installer's check of the Google format
      503-after-key-check  answers the installer's key check, then 503 to everything: Radware going down mid-install
      lost-answer      the service as measured when an answer gets lost: the first check of a test card in a session
                       answers 500 although it was evaluated, and a repeat in that conversation is allowed

Usage: mock_radware.py <port>
"""
import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COUNT = {"gateway": 0}
SEEN = set()
LOST = set()
PORT = sys.argv[1] if len(sys.argv) > 1 else ""


def mode():
    for path in (f"/tmp/mock-radware-mode-{PORT}", "/tmp/mock-radware-mode"):
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            continue
    return "block"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, data, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        current = mode()
        if not body.get("ApiKey"):
            self._send(401, b'{"message":"no key"}')
            return
        if current in ("401", "500"):
            self._send(int(current), b'{"message":"mock"}')
            return
        if current == "garbage":
            self._send(200, b"<html>not json</html>", "text/html")
            return
        if current == "503-after-key-check" and body.get("UserIdentifier") != "radware-installer-check":
            self._send(503, b'{"message":"mock"}')
            return
        prompt = str(body.get("UserPrompt") or "")
        from_key_check = body.get("UserIdentifier") == "radware-installer-check"
        dangerous = "4111 1111 1111 1111" in prompt
        blocked = dangerous
        if current == "allow":
            blocked = False
        elif current == "block-tools":
            blocked = dangerous or bool(body.get("ToolName"))
        elif current == "lost-answer" and dangerous and not from_key_check and not body.get("ToolName"):
            conversation = str(body.get("ConversationID"))
            repeat = conversation in SEEN
            SEEN.add(conversation)
            session = conversation.split("~")[0]
            if session not in LOST:
                LOST.add(session)
                self._send(500, b'{"message":"mock"}')
                return
            blocked = not repeat
        elif current == "allow-google":
            blocked = dangerous and "-google" not in str(body.get("ConversationID"))
        elif current == "key-check-only":
            blocked = dangerous and from_key_check
        elif current.startswith("allow-after:"):
            if dangerous and not from_key_check:
                COUNT["gateway"] += 1
                blocked = COUNT["gateway"] <= int(current.split(":")[1])
        event = f"Mock-Agent-{int(time.time())}-{uuid.uuid4().hex[:6]}" if blocked else ""
        self._send(200, json.dumps({"IsBlocked": blocked, "EventId": event}).encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), Handler).serve_forever()
