"""A stand-in for the model's web service, on this computer. The real Claude Code talks to it, so a test sees exactly
what an assistant would be sent, and nothing is paid. `brain(text, turn, body)` returns a reply text or a tool call."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def words(x) -> str:
    """All text in part of a request, unescaped (Windows paths stay readable)."""
    if isinstance(x, str):
        return x
    return "\n".join(words(v) for v in (x.values() if isinstance(x, dict) else x) if isinstance(v, (str, dict, list)))


class Model:
    def __init__(self, brain):
        self.brain, self.bodies = brain, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, data: bytes, kind="application/json", code=200):
                self.send_response(code)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send(b"{}", code=404)

            def do_HEAD(self):
                self._send(b"")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
                if not self.path.split("?")[0].endswith("/v1/messages"):
                    return self._send(b'{"input_tokens": 1}')
                outer.bodies.append(body)
                self._send(outer.answer(body), "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.server.server_port}",
                    "ANTHROPIC_API_KEY": "sk-test-not-a-key", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, body: dict) -> bytes:
        turn = 0   # tool results since the user's last own words
        for m in body["messages"]:
            if m["role"] == "user" and isinstance(m["content"], list):
                turn = turn + 1 if any(c.get("type") == "tool_result" for c in m["content"]) else 0
        act = self.brain(words(body["messages"]), turn, body)
        if isinstance(act, str):
            block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": act}
        else:
            block = {"type": "tool_use", "id": f"toolu_{len(self.bodies)}", "name": act[0], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(act[1])}
        stop = "end_turn" if isinstance(act, str) else "tool_use"
        usage = {"input_tokens": 1000, "output_tokens": 1}
        events = [{"type": "message_start", "message": {
                       "id": f"msg_{len(self.bodies)}", "type": "message", "role": "assistant", "model": body["model"],
                       "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}},
                  {"type": "content_block_start", "index": 0, "content_block": block},
                  {"type": "content_block_delta", "index": 0, "delta": delta},
                  {"type": "content_block_stop", "index": 0},
                  {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                   "usage": {"output_tokens": 100}},
                  {"type": "message_stop"}]
        return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
