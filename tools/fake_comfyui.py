"""Small persistent ComfyUI HTTP fixture for bake-off tests."""

import argparse
import base64
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import time
import uuid


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+"
    "Av4N70a4AAAAAElFTkSuQmCC"
)
GRAPH = Path(__file__).resolve().parents[1] / "workflows/klein/t2i.api.json"


class FakeComfyUI(HTTPServer):
    def __init__(self, port, state, graph, interrupted, version="0.44.0", object_info=None):
        self.state = state
        self.version = version
        self.free_calls = []
        self.peak_active = 0
        self.requests = []
        self.classes = json.loads(object_info.read_text()) if object_info else {
            node["class_type"]: {"name": node["class_type"]}
            for node in json.loads(graph.read_text()).values()
        }
        if isinstance(self.classes, list):
            self.classes = {name: {"name": name} for name in self.classes}
        self.jobs = json.loads(state.read_text()) if state.exists() else {}
        self.duration = float(os.getenv("FAKE_JOB_SECONDS", "5"))
        for pid, job in list(self.jobs.items()):
            if job["status"] == "running":
                if interrupted == "drop":
                    del self.jobs[pid]
                else:
                    job["status"] = interrupted
        self.save()
        super().__init__(("127.0.0.1", port), Handler, bind_and_activate=True)

    def save(self):
        staging = self.state.with_suffix(".tmp")
        staging.write_text(json.dumps(self.jobs))
        staging.replace(self.state)

    def tick(self):
        for job in self.jobs.values():
            if job["status"] == "running":
                if time.time() < job["deadline"]:
                    return
                job["status"] = "success"
                self.save()
        for job in self.jobs.values():
            if job["status"] == "pending":
                job.update(status="running", deadline=time.time() + self.duration)
                self.save()
                break

    def service_actions(self):
        self.tick()

    def history(self):
        return {
            pid: {
                "prompt": job["entry"],
                "status": {
                    "completed": job["status"] == "success",
                    "status_str": job["status"],
                    "messages": [] if job["status"] == "success" else [
                        ["execution_error", {"prompt_id": pid, "exception_message": "Fake restarted"}]
                    ],
                },
                "outputs": {"10": {"images": [
                    {"filename": f"{pid}.png", "subfolder": "", "type": "output"}
                ]}} if job["status"] == "success" else {},
            }
            for pid, job in self.jobs.items()
            if job["status"] in ("success", "error")
        }


class Handler(BaseHTTPRequestHandler):
    def respond(self, data, status=200):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "image/png" if isinstance(data, bytes) else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0].removeprefix("/api")
        server = self.server
        server.requests.append(("GET", path))
        server.tick()
        if path == "/system_stats":
            self.respond({"system": {"comfyui_version": server.version}, "devices": []})
        elif path == "/object_info":
            self.respond(server.classes)
        elif path == "/_fake/metrics":
            self.respond({"peak_active": server.peak_active})
        elif path == "/queue":
            self.respond({
                f"queue_{status}": [job["entry"] for job in server.jobs.values() if job["status"] == status]
                for status in ("running", "pending")
            })
        elif path == "/history":
            self.respond(server.history())
        elif path.startswith("/history/"):
            pid = path.rsplit("/", 1)[1]
            self.respond({key: value for key, value in server.history().items() if key == pid})
        elif path == "/view":
            self.respond(PNG)
        else:
            self.respond({"error": "unsupported endpoint"}, 404)

    def do_POST(self):
        path = self.path.removeprefix("/api")
        server = self.server
        server.requests.append(("POST", path))
        if path == "/free":
            body = self.read_body()
            server.free_calls.append(json.loads(body) if body else {})
            self.respond({})
            return
        if path == "/upload/image":
            self.upload_image()
            return
        if path.startswith("/_fake/drop/"):
            server.jobs.pop(path.rsplit("/", 1)[1], None)
            server.save()
            self.respond({})
            return
        if path != "/prompt":
            self.respond({"error": "unsupported endpoint"}, 404)
            return
        try:
            request = json.loads(self.read_body())
            graph = request["prompt"]
            if not isinstance(graph, dict) or not graph:
                raise ValueError("prompt must be a nonempty object")
        except (KeyError, TypeError, ValueError):
            self.respond({"error": "invalid prompt"}, 400)
            return
        extra_data = dict(request.get("extra_data", {}))
        if "client_id" in request:
            extra_data["client_id"] = request["client_id"]
        pid = str(uuid.uuid4())
        number = len(server.jobs)
        server.jobs[pid] = {
            "status": "pending",
            "entry": [number, pid, graph, extra_data, []],
        }
        active = sum(job["status"] in ("running", "pending") for job in server.jobs.values())
        server.peak_active = max(server.peak_active, active)
        server.save()
        server.tick()
        self.respond({"prompt_id": pid, "number": number, "node_errors": {}})


    def read_body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def upload_image(self):
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {self.headers.get('Content-Type', '')}\r\n\r\n".encode()
            + self.read_body()
        )
        parts = {part.get_param("name", header="content-disposition"): part
                 for part in message.iter_parts()}
        image = parts.get("image")
        name = Path(image.get_filename() or "").name if image else ""
        subfolder = parts["subfolder"].get_content() if "subfolder" in parts else ""
        kind = parts["type"].get_content() if "type" in parts else "input"
        if (not name or name == ".." or Path(subfolder).is_absolute()
                or ".." in Path(subfolder).parts or kind not in {"input", "temp", "output"}):
            self.respond({"error": "invalid upload"}, 400)
            return
        target = self.server.state.parent / kind / subfolder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(image.get_payload(decode=True))
        self.respond({"name": name, "subfolder": subfolder, "type": kind})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18188)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--graph", type=Path, default=GRAPH)
    parser.add_argument("--interrupted", choices=("error", "success", "drop"), default="error")
    parser.add_argument("--version", default="0.44.0")
    parser.add_argument("--object-info", type=Path)
    args = parser.parse_args()
    state = args.state or Path(f"fake-{args.port}.json")
    with FakeComfyUI(args.port, state, args.graph, args.interrupted, args.version, args.object_info) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
