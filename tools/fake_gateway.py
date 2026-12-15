"""Local OpenAI-compatible fixture with echo completions."""

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import time


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.messages = getattr(self.server, "messages", [])
        self.server.messages.append(request["messages"])
        time.sleep(self.server.delay)
        if self.server.fail:
            self.send_error(500)
            return
        body = json.dumps({
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": request["model"],
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": request["messages"][-1]["content"]},
                "finish_reason": "stop",
            }],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=14000)
    parser.add_argument("--fail", action="store_true")
    parser.add_argument("--delay", type=float, default=0)
    args = parser.parse_args()
    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.fail = args.fail
        server.delay = args.delay
        server.serve_forever()


if __name__ == "__main__":
    main()
