#!/usr/bin/env python3
"""A model for lab tests (not shipped): deterministic, free, no provider account.

Chat Completions and Responses API, streamed and not, plus the native Anthropic Messages and Google
generateContent shapes for pass-through routes, and embeddings. When the request names tools and forces one, the answer
is a call to that tool. Every request path is appended to /tmp/mock-llm-paths. Usage: mock_llm.py <port>
"""
import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ANSWER = "Paris."


def forced_tool(body):
    choice = body.get("tool_choice")
    tools = body.get("tools") or []
    # A weather question always gets a tool call, whatever a LiteLLM version kept of the tools on its way here,
    # so a test of the tool check cannot pass only because no tool call came back.
    if choice != "none" and "weather" in json.dumps(body.get("messages") or body.get("input") or "").lower():
        return ((tools[0].get("function") or {}).get("name") or tools[0].get("name")) if tools and isinstance(tools[0], dict) else "get_weather"
    if not tools or choice in (None, "none", "auto"):
        return None
    if isinstance(choice, dict):
        return (choice.get("function") or {}).get("name") or choice.get("name")
    first = tools[0]
    return (first.get("function") or {}).get("name") or first.get("name")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _sse(self, events):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        for event in events:
            self.wfile.write(event.encode())
            self.wfile.flush()

    def do_GET(self):
        if self.path.endswith("/models"):
            self._json(200, {"object": "list", "data": [{"id": "mock-model", "object": "model"}]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        path = self.path.split("?")[0]
        with open("/tmp/mock-llm-paths", "a", encoding="utf-8") as handle:
            handle.write(f"{path} prompt-seen={'4111' in json.dumps(body)}\n")
        if path.endswith("/chat/completions"):
            self._chat(body)
        elif path.endswith("/responses"):
            self._responses(body)
        elif path.endswith("/embeddings"):
            self._json(200, {"object": "list", "model": body.get("model", "mock-model"), "usage": {"prompt_tokens": 1, "total_tokens": 1},
                             "data": [{"object": "embedding", "index": 0, "embedding": [0.0, 0.0, 0.0]}]})
        elif path.endswith("/messages"):
            self._anthropic(body)
        elif path.endswith(":generateContent") or path.endswith(":streamGenerateContent"):
            self._google(body, path.endswith(":streamGenerateContent"))
        else:
            self._json(404, {"error": "not found"})

    def _anthropic(self, body):
        mid = f"msg_{uuid.uuid4().hex[:12]}"
        tools = body.get("tools") or []
        tool = (body.get("tool_choice") or {}).get("name") or (tools[0].get("name") if tools and body.get("tool_choice") else None)
        block = {"type": "tool_use", "id": "toolu_1", "name": tool, "input": {"city": "Paris"}} if tool else {"type": "text", "text": ANSWER}
        usage = {"input_tokens": 5, "output_tokens": 3}
        if not body.get("stream"):
            self._json(200, {"id": mid, "type": "message", "role": "assistant", "model": body.get("model", "mock-model"), "content": [block],
                             "stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None, "usage": usage})
            return
        def frame(kind, data):
            return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"
        events = [frame("message_start", {"message": {"id": mid, "type": "message", "role": "assistant", "model": body.get("model", "mock-model"),
                                                      "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}})]
        if tool:
            events.append(frame("content_block_start", {"index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": tool, "input": {}}}))
            events.append(frame("content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"city": "Paris"})}}))
        else:
            events.append(frame("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}))
            events.append(frame("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": ANSWER}}))
        events.append(frame("content_block_stop", {"index": 0}))
        events.append(frame("message_delta", {"delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 3}}))
        events.append(frame("message_stop", {}))
        self._sse(events)

    def _google(self, body, stream):
        declared = [d for t in body.get("tools") or [] for d in t.get("functionDeclarations") or []]
        forced = ((body.get("toolConfig") or {}).get("functionCallingConfig") or {}).get("mode") == "ANY"
        part = {"functionCall": {"name": declared[0]["name"], "args": {"city": "Paris"}}} if declared and forced else {"text": ANSWER}
        answer = {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP", "index": 0}],
                  "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "totalTokenCount": 8}, "modelVersion": "mock-model"}
        if stream:
            self._sse([f"data: {json.dumps(answer)}\n\n"])
        else:
            self._json(200, answer)

    def _chat(self, body):
        cid, created, model = f"chatcmpl-{uuid.uuid4().hex[:12]}", int(time.time()), body.get("model", "mock-model")
        tool = forced_tool(body)
        usage = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
        arguments = json.dumps({"city": "Paris"})
        if not body.get("stream"):
            message = {"role": "assistant", "content": ANSWER}
            finish = "stop"
            if tool:
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_mock1", "type": "function", "function": {"name": tool, "arguments": arguments}}]}
                finish = "tool_calls"
            self._json(200, {"id": cid, "object": "chat.completion", "created": created, "model": model,
                             "choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": usage})
            return

        def chunk(delta, finish=None):
            return "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                                          "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"

        events = [chunk({"role": "assistant", "content": ""})]
        if tool:
            events.append(chunk({"tool_calls": [{"index": 0, "id": "call_mock1", "type": "function", "function": {"name": tool, "arguments": ""}}]}))
            events.append(chunk({"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}))
            events.append(chunk({}, "tool_calls"))
        else:
            events.append(chunk({"content": ANSWER}))
            events.append(chunk({}, "stop"))
        events.append("data: [DONE]\n\n")
        self._sse(events)

    def _responses(self, body):
        rid, created, model = f"resp_{uuid.uuid4().hex[:12]}", int(time.time()), body.get("model", "mock-model")
        tool = forced_tool(body)
        usage = {"input_tokens": 5, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 3,
                 "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 8}
        if tool:
            item = {"id": "fc_mock1", "type": "function_call", "status": "completed", "call_id": "call_mock1",
                    "name": tool, "arguments": json.dumps({"city": "Paris"})}
        else:
            item = {"id": "msg_mock1", "type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": ANSWER, "annotations": []}]}

        def response(status, output):
            return {"id": rid, "object": "response", "created_at": created, "status": status, "model": model,
                    "output": output, "usage": usage if status == "completed" else None, "error": None,
                    "incomplete_details": None, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                    "temperature": 1.0, "top_p": 1.0, "metadata": {}, "text": {"format": {"type": "text"}},
                    "instructions": None, "max_output_tokens": None, "previous_response_id": None, "reasoning": None,
                    "truncation": "disabled", "user": None}

        if not body.get("stream"):
            self._json(200, response("completed", [item]))
            return
        events = [{"type": "response.created", "response": response("in_progress", [])},
                  {"type": "response.in_progress", "response": response("in_progress", [])},
                  {"type": "response.output_item.added", "output_index": 0, "item": dict(item, status="in_progress")}]
        if tool:
            events.append({"type": "response.function_call_arguments.done", "item_id": item["id"], "output_index": 0, "arguments": item["arguments"]})
        else:
            where = {"item_id": item["id"], "output_index": 0, "content_index": 0}
            events.append({"type": "response.output_text.delta", **where, "delta": ANSWER, "logprobs": []})
            events.append({"type": "response.output_text.done", **where, "text": ANSWER, "logprobs": []})
        events.append({"type": "response.output_item.done", "output_index": 0, "item": item})
        events.append({"type": "response.completed", "response": response("completed", [item])})
        self._sse(f"event: {e['type']}\ndata: {json.dumps(dict(e, sequence_number=n))}\n\n" for n, e in enumerate(events))


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), Handler).serve_forever()
